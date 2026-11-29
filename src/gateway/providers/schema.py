"""Make a pydantic JSON schema readable by an agent without changing what it accepts.

pydantic writes nested models as ``$defs`` plus ``{"$ref": ...}``, and an optional model as
``anyOf: [{"$ref": ...}, {"type": "null"}]``. Agent clients often render a ``$ref`` as an opaque
``any`` (the agent cannot see the property names, enums or limits) and report a failed ``anyOf``
only as "not valid under any of the given schemas". :func:`normalize_schema` rewrites the schema
so that neither happens:

* every local ``#/$defs/...`` reference is replaced by the definition itself (siblings of the
  ``$ref``, such as a field's description or default, are kept and win);
* ``anyOf: [X, {"type": "null"}]`` becomes one schema with ``type: [X.type, "null"]``, so a
  validator names the failing property instead of reporting a failed alternative;
* a reference that would recurse is kept as a ``$ref`` with its (single) definition in ``$defs``.

Nothing is dropped: ``required``, ``enum``, limits, ``pattern``, ``default``, ``items``,
descriptions and ``additionalProperties`` are carried over unchanged, so the published contract
accepts exactly what the runtime model accepts.
"""

from __future__ import annotations

from typing import Any

_DEFS_PREFIX = "#/$defs/"
# Keys whose value is data (a literal), never a schema: never rewritten.
_LITERAL_KEYS = frozenset({"default", "const", "enum", "examples", "example"})
_UNION_KEYS = ("anyOf", "oneOf", "allOf", "$ref", "not", "if")


def normalize_schema(schema: dict[str, Any]) -> dict[str, Any]:
    defs: dict[str, Any] = schema.get("$defs") or {}
    recursive: set[str] = set()

    def walk(node: Any, stack: tuple[str, ...]) -> Any:
        if isinstance(node, list):
            return [walk(item, stack) for item in node]
        if not isinstance(node, dict):
            return node
        ref = node.get("$ref")
        if isinstance(ref, str) and ref.startswith(_DEFS_PREFIX):
            name = ref[len(_DEFS_PREFIX) :]
            if name not in defs:
                return dict(node)
            if name in stack:  # a cycle: keep the reference, define it once in $defs
                recursive.add(name)
                return dict(node)
            inlined = walk(defs[name], (*stack, name))
            siblings = {k: walk(v, stack) for k, v in node.items() if k != "$ref"}
            return _merge(inlined, siblings)
        out: dict[str, Any] = {}
        for key, value in node.items():
            if key == "$defs":
                continue
            out[key] = value if key in _LITERAL_KEYS else walk(value, stack)
        return _simplify(out)

    result = walk({k: v for k, v in schema.items() if k != "$defs"}, ())
    if recursive:
        result["$defs"] = {name: walk(defs[name], (name,)) for name in sorted(recursive)}
    return result


def _merge(base: Any, extra: dict[str, Any]) -> Any:
    if not isinstance(base, dict):
        return base
    return _simplify({**base, **extra})


def _simplify(node: dict[str, Any]) -> dict[str, Any]:
    """``allOf: [X]`` -> X, and ``anyOf: [X, null]`` -> ``type: [X.type, "null"]``."""
    all_of = node.get("allOf")
    if isinstance(all_of, list) and len(all_of) == 1 and isinstance(all_of[0], dict):
        rest = {k: v for k, v in node.items() if k != "allOf"}
        return _simplify({**all_of[0], **rest})
    any_of = node.get("anyOf")
    if isinstance(any_of, list) and len(any_of) == 2:
        nulls = [a for a in any_of if a == {"type": "null"}]
        others = [a for a in any_of if a != {"type": "null"}]
        if len(nulls) == 1 and len(others) == 1 and _plain_typed(others[0]):
            rest = {k: v for k, v in node.items() if k != "anyOf"}
            merged = {**others[0], **rest}  # the field's own description/default/title win
            merged["type"] = [others[0]["type"], "null"]
            if "const" in merged:  # a one-value Literal: null must stay allowed
                merged["enum"] = [merged.pop("const")]
            if isinstance(merged.get("enum"), list) and None not in merged["enum"]:
                merged["enum"] = [*merged["enum"], None]
            return merged
    return node


def _plain_typed(node: Any) -> bool:
    return (
        isinstance(node, dict)
        and isinstance(node.get("type"), str)
        and not any(key in node for key in _UNION_KEYS)
    )
