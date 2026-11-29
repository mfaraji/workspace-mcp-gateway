"""A stateful in-memory wger server for the coaching tests: routines, days, slots, entries and
their prescription configs, the date sequence, plus seedable logs, weights and diary.

Unlike ``wger_fakes.FakeWger`` (canned replies) this one keeps state, assigns ids on POST,
cascades deletes, enforces wger's one-config-per-(entry, iteration) rule and resolves the
``date-sequence-display`` the way the planner relies on it. Each API key gets its own world, so
isolation between users can be tested. ``fail`` injects an HTTP error on the Nth matching call.
"""

from __future__ import annotations

import itertools
import json
import re
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any

import httpx

from gateway.providers.wger.client import WgerClient
from gateway.providers.wger.coaching import snapshot as snap

BASE = "https://wger.test"
CONFIG_ENDPOINTS = {snap.endpoint(key): key for key in snap.CONFIG_KEYS}
_OPS = {"r", "+", "-"}


@dataclass
class Call:
    method: str
    path: str
    params: dict[str, str]
    json: Any
    key: str


@dataclass
class _Failure:
    method: str
    pattern: re.Pattern[str]
    nth: int
    status: int
    seen: int = 0
    times: int = 1
    fired: int = 0
    lost_reply: bool = False  # the request is applied, then the connection times out
    timeout: bool = False  # the request times out before it is applied


@dataclass
class World:
    """One wger user's data."""

    ids: dict[str, itertools.count] = field(default_factory=dict)
    routines: dict[int, dict[str, Any]] = field(default_factory=dict)
    days: dict[int, dict[str, Any]] = field(default_factory=dict)
    slots: dict[int, dict[str, Any]] = field(default_factory=dict)
    entries: dict[int, dict[str, Any]] = field(default_factory=dict)
    configs: dict[str, dict[int, dict[str, Any]]] = field(default_factory=dict)
    logs: list[dict[str, Any]] = field(default_factory=list)
    sessions: list[dict[str, Any]] = field(default_factory=list)
    weights: list[dict[str, Any]] = field(default_factory=list)
    measurements: list[dict[str, Any]] = field(default_factory=list)
    categories: list[dict[str, Any]] = field(default_factory=list)
    diary: list[dict[str, Any]] = field(default_factory=list)
    nutrition_plans: list[dict[str, Any]] = field(default_factory=list)
    ingredients: dict[int, dict[str, Any]] = field(default_factory=dict)
    exercises: dict[int, str] = field(default_factory=dict)
    profile: dict[str, Any] = field(default_factory=lambda: {"weight_unit": "kg", "height": 180})

    def next_id(self, table: str) -> int:
        return next(self.ids.setdefault(table, itertools.count(1)))

    # -- seeding helpers -----------------------------------------------------------------------

    def add_exercises(self, **named: str) -> None:
        for key, name in named.items():
            self.exercises[int(key.removeprefix("e"))] = name

    def add_log(self, when: str, exercise: int, reps: float, weight: float, **extra: Any) -> None:
        self.logs.append(
            {
                "id": f"log-{len(self.logs) + 1}",
                "date": f"{when}T12:00:00",
                "exercise": exercise,
                "repetitions": str(reps),
                "repetitions_unit": 1,
                "weight": str(weight),
                "weight_unit": 1,
                "rir": None,
                "routine": None,
                "slot_entry": None,
                "iteration": None,
                **extra,
            }
        )

    def add_nutrition_plan(self, start: str, end: str | None = None, **goals: Any) -> str:
        """A wger nutrition plan; ``goals`` are goal_energy, goal_protein, ... (None = unset)."""
        plan_id = f"00000000-0000-4000-8000-{len(self.nutrition_plans) + 1:012d}"
        self.nutrition_plans.append(
            {
                "id": plan_id,
                "creation_date": start,
                "start": start,
                "end": end,
                "description": f"plan {len(self.nutrition_plans) + 1}",
                "only_logging": False,
                "goal_energy": None,
                "goal_protein": None,
                "goal_carbohydrates": None,
                "goal_fat": None,
                "goal_fiber": None,
                **goals,
            }
        )
        return plan_id

    def add_weight(self, when: str, kilograms: float) -> None:
        self.weights.append({"id": len(self.weights) + 1, "date": when, "weight": str(kilograms)})


def _value(row: dict[str, Any]) -> str:
    return f"{float(row['value']):.2f}"


class RoutineWger:
    def __init__(self) -> None:
        self.worlds: dict[str, World] = {}
        self.calls: list[Call] = []
        self.failures: list[_Failure] = []

    def world(self, key: str = "key-a") -> World:
        return self.worlds.setdefault(key, World())

    def client(self, key: str = "key-a") -> WgerClient:
        return WgerClient(BASE, key, http=httpx.Client(transport=httpx.MockTransport(self.handler)))

    def fail(
        self,
        method: str,
        pattern: str,
        *,
        nth: int = 1,
        status: int = 500,
        times: int = 1,
        lost_reply: bool = False,
        timeout: bool = False,
    ) -> None:
        """Answer ``status`` to the ``nth`` request matching ``method`` and ``pattern``.

        ``lost_reply`` applies the request and then times out (the caller cannot know it
        worked); ``timeout`` times out without applying it.
        """
        self.failures.append(
            _Failure(
                method.upper(),
                re.compile(pattern),
                nth,
                status,
                times=times,
                lost_reply=lost_reply,
                timeout=timeout,
            )
        )

    def of(self, method: str, pattern: str, key: str | None = None) -> list[Call]:
        rx = re.compile(pattern)
        return [
            c
            for c in self.calls
            if c.method == method and rx.fullmatch(c.path) and (key is None or c.key == key)
        ]

    def writes(self, key: str | None = None) -> list[Call]:
        return [
            c
            for c in self.calls
            if c.method in ("POST", "PATCH", "DELETE") and (key is None or c.key == key)
        ]

    # -- HTTP ----------------------------------------------------------------------------------

    def handler(self, request: httpx.Request) -> httpx.Response:
        auth = request.headers.get("Authorization", "")
        key = auth.removeprefix("Token ")
        path = request.url.path.removeprefix("/api/v2").strip("/")
        body = json.loads(request.content) if request.content else None
        call = Call(request.method, path, dict(request.url.params), body, key)
        self.calls.append(call)
        if not auth.startswith("Token "):
            return httpx.Response(401, json={"detail": "no token"})
        for rule in self.failures:
            if rule.method == request.method and rule.pattern.fullmatch(path):
                rule.seen += 1
                if rule.seen >= rule.nth and rule.fired < rule.times:
                    rule.fired += 1
                    if rule.timeout:
                        raise httpx.ReadTimeout("injected timeout", request=request)
                    if rule.lost_reply:
                        try:
                            self._route(self.world(key), request.method, path, call.params, body)
                        except _Http:
                            pass
                        raise httpx.ReadTimeout("reply lost", request=request)
                    return httpx.Response(rule.status, text="injected failure")
        try:
            status, payload = self._route(self.world(key), request.method, path, call.params, body)
        except _Http as exc:
            return httpx.Response(exc.status, json={"detail": exc.detail})
        return (
            httpx.Response(status, json=payload) if payload is not None else httpx.Response(status)
        )

    # -- routing -------------------------------------------------------------------------------

    def _route(
        self, w: World, method: str, path: str, params: dict[str, str], body: Any
    ) -> tuple[int, Any]:
        parts = path.split("/")
        head = parts[0]
        if head == "userprofile":
            return 200, w.profile
        if head == "language":
            return 200, _page([{"id": 2, "short_name": "en"}], {})
        if head == "exerciseinfo":
            rows = [
                {
                    "id": i,
                    "translations": [{"language": 2, "name": n}],
                    "category": {"name": "Arms"},
                }
                for i, n in sorted(w.exercises.items())
            ]
            wanted = {int(x) for x in params["id__in"].split(",")} if "id__in" in params else None
            rows = [r for r in rows if wanted is None or r["id"] in wanted]
            return 200, _page(rows, {})
        if head in CONFIG_ENDPOINTS:
            return self._config(w, method, head, parts, body, params)
        table = {
            "routine": w.routines,
            "day": w.days,
            "slot": w.slots,
            "slot-entry": w.entries,
        }.get(head)
        if table is not None:
            return self._resource(w, method, head, table, parts, params, body)
        simple = {
            "workoutlog": w.logs,
            "workoutsession": w.sessions,
            "weightentry": w.weights,
            "measurement": w.measurements,
            "measurement-category": w.categories,
            "nutritiondiary": w.diary,
            "nutritionplan": w.nutrition_plans,
        }
        if head in simple and method == "GET" and len(parts) == 1:
            return 200, _page(simple[head], params)
        if head in ("ingredientinfo", "ingredientweightunit", "nutritionplan") and len(parts) == 2:
            if head == "ingredientinfo" and int(parts[1]) in w.ingredients:
                return 200, w.ingredients[int(parts[1])]
            raise _Http(404, "not found")
        raise _Http(404, f"no fake route for {method} {path}")

    def _resource(
        self,
        w: World,
        method: str,
        name: str,
        table: dict[int, dict[str, Any]],
        parts: list[str],
        params: dict[str, str],
        body: Any,
    ) -> tuple[int, Any]:
        if len(parts) == 1:
            if method == "GET":
                rows = [self._plain(name, r) for r in table.values()]
                return 200, _page(rows, params)
            if method == "POST":
                return 201, self._plain(name, self._create(w, name, table, body))
            raise _Http(405, "method not allowed")
        ident = int(parts[1])
        row = table.get(ident)
        if row is None:
            raise _Http(404, "not found")
        if len(parts) == 3 and name == "routine":
            if parts[2] == "structure":
                return 200, self._structure(w, row)
            if parts[2] == "date-sequence-display":
                return 200, self._sequence(w, row)
            raise _Http(404, "not found")
        if method == "GET":
            return 200, self._plain(name, row)
        if method == "PATCH":
            row.update({k: v for k, v in body.items() if k != "id"})
            return 200, self._plain(name, row)
        if method == "DELETE":
            self._cascade(w, name, ident)
            return 204, None
        raise _Http(405, "method not allowed")

    def _create(self, w: World, name: str, table: dict[int, dict], body: dict) -> dict[str, Any]:
        if name == "routine":
            if not body.get("name") or not body.get("start") or not body.get("end"):
                raise _Http(400, "name, start and end are required")
            start, end = date.fromisoformat(body["start"]), date.fromisoformat(body["end"])
            if (end - start).days > 120 or end < start:
                raise _Http(400, "invalid routine dates")
        parents = {
            "day": ("routine", w.routines),
            "slot": ("day", w.days),
            "slot-entry": ("slot", w.slots),
        }
        if name in parents:
            field_name, parent = parents[name]
            if body.get(field_name) not in parent:
                raise _Http(400, f"unknown {field_name}")
        row = {"id": w.next_id(name), **body}
        if name == "routine":
            row["created"] = datetime.now(UTC).isoformat()
            row.setdefault("is_template", False)  # wger's model defaults
            row.setdefault("is_public", False)
            row.setdefault("fit_in_week", False)
        table[row["id"]] = row
        return row

    def _cascade(self, w: World, name: str, ident: int) -> None:
        if name == "routine":
            for day in [d for d in w.days.values() if d.get("routine") == ident]:
                self._cascade(w, "day", day["id"])
            w.routines.pop(ident, None)
        elif name == "day":
            for slot in [s for s in w.slots.values() if s.get("day") == ident]:
                self._cascade(w, "slot", slot["id"])
            w.days.pop(ident, None)
        elif name == "slot":
            for entry in [e for e in w.entries.values() if e.get("slot") == ident]:
                self._cascade(w, "slot-entry", entry["id"])
            w.slots.pop(ident, None)
        elif name == "slot-entry":
            for table in w.configs.values():
                for cid in [i for i, r in table.items() if r["slot_entry"] == ident]:
                    del table[cid]
            w.entries.pop(ident, None)
            for log in w.logs:  # logs survive; their link to the entry is cleared (SET_NULL)
                if log.get("slot_entry") == ident:
                    log["slot_entry"] = None

    @staticmethod
    def _plain(name: str, row: dict[str, Any]) -> dict[str, Any]:
        return dict(row)

    def _config(
        self, w: World, method: str, endpoint: str, parts: list[str], body: Any, params: dict
    ) -> tuple[int, Any]:
        table = w.configs.setdefault(endpoint, {})
        if len(parts) == 1:
            if method == "GET":
                return 200, _page(list(table.values()), params)
            if method != "POST":
                raise _Http(405, "method not allowed")
            if body.get("slot_entry") not in w.entries:
                raise _Http(400, "unknown slot_entry")
            if not 0 <= float(body["value"]) <= 3000 or int(body["iteration"]) < 1:
                raise _Http(400, "value or iteration out of range")
            if any(
                r["slot_entry"] == body["slot_entry"] and r["iteration"] == body["iteration"]
                for r in table.values()
            ):
                raise _Http(400, "a config already exists for this slot entry and iteration")
            op = body.get("operation", "r")
            if op not in _OPS:
                raise _Http(400, "bad operation")
            row = {
                "id": w.next_id(endpoint),
                "slot_entry": body["slot_entry"],
                "iteration": int(body["iteration"]),
                "value": body["value"],
                "operation": "r" if int(body["iteration"]) == 1 else op,
                "step": "na" if op == "r" else body.get("step", "abs"),
                "repeat": bool(body.get("repeat", False)),
                "requirements": None,
            }
            table[row["id"]] = row
            return 201, row
        row = table.get(int(parts[1]))
        if row is None:
            raise _Http(404, "not found")
        if method == "PATCH":
            row.update(
                {
                    k: v
                    for k, v in body.items()
                    if k in ("value", "operation", "step", "repeat", "iteration")
                }
            )
            return 200, row
        if method == "DELETE":
            del table[row["id"]]
            return 204, None
        return 200, row

    # -- views ---------------------------------------------------------------------------------

    def _entry_view(self, w: World, entry: dict[str, Any]) -> dict[str, Any]:
        view = {
            "id": entry["id"],
            "slot": entry["slot"],
            "exercise": entry["exercise"],
            "order": entry.get("order", 1),
            "comment": entry.get("comment", ""),
            "type": entry.get("type", "normal"),
            "repetition_unit": entry.get("repetition_unit"),
            "weight_unit": entry.get("weight_unit"),
        }
        for endpoint, key in CONFIG_ENDPOINTS.items():
            rows = [
                {**r, "value": _value(r)}
                for r in w.configs.get(endpoint, {}).values()
                if r["slot_entry"] == entry["id"]
            ]
            view[snap.CONFIG_KEYS[key]] = sorted(rows, key=lambda r: r["iteration"])
        return view

    def _structure(self, w: World, routine: dict[str, Any]) -> dict[str, Any]:
        days = []
        for day in sorted(
            (d for d in w.days.values() if d["routine"] == routine["id"]),
            key=lambda d: d.get("order", 0),
        ):
            slots = []
            for slot in sorted(
                (s for s in w.slots.values() if s["day"] == day["id"]),
                key=lambda s: s.get("order", 0),
            ):
                entries = [
                    self._entry_view(w, e)
                    for e in sorted(
                        (e for e in w.entries.values() if e["slot"] == slot["id"]),
                        key=lambda e: e.get("order", 0),
                    )
                ]
                slots.append({**slot, "entries": entries})
            days.append({**day, "slots": slots})
        return {**routine, "days": days}

    def _resolve(self, w: World, entry_id: int, endpoint: str, iteration: int) -> float | None:
        rows = {
            r["iteration"]: r
            for r in w.configs.get(endpoint, {}).values()
            if r["slot_entry"] == entry_id
        }
        value: float | None = None
        rule: dict[str, Any] | None = None
        for i in range(1, iteration + 1):
            row = rows.get(i)
            if row is not None:
                v = float(row["value"])
                if row["operation"] == "r" or value is None:
                    value = v
                else:
                    value += v if row["operation"] == "+" else -v
                rule = row if row["repeat"] and row["operation"] != "r" else None
            elif rule is not None:
                v = float(rule["value"])
                value = (value or 0) + (v if rule["operation"] == "+" else -v)
        return value

    def _sequence(self, w: World, routine: dict[str, Any]) -> list[dict[str, Any]]:
        days = sorted(
            (d for d in w.days.values() if d["routine"] == routine["id"]),
            key=lambda d: d.get("order", 0),
        )
        if not days:
            return []
        start, end = date.fromisoformat(routine["start"]), date.fromisoformat(routine["end"])
        out = []
        for offset in range((end - start).days + 1):
            day = days[offset % len(days)]
            iteration = offset // len(days) + 1
            slots = []
            for slot in sorted(
                (s for s in w.slots.values() if s["day"] == day["id"]),
                key=lambda s: s.get("order", 0),
            ):
                sets = []
                for entry in sorted(
                    (e for e in w.entries.values() if e["slot"] == slot["id"]),
                    key=lambda e: e.get("order", 0),
                ):
                    values = {
                        key: self._resolve(w, entry["id"], ep, iteration)
                        for ep, key in CONFIG_ENDPOINTS.items()
                    }
                    sets.append(
                        {
                            "slot_entry_id": entry["id"],
                            "exercise": entry["exercise"],
                            "sets": int(values["sets"]) if values["sets"] is not None else 1,
                            "max_sets": values["max_sets"],
                            "weight": values["weight"],
                            "max_weight": values["max_weight"],
                            "weight_unit": entry.get("weight_unit"),
                            "repetitions": values["repetitions"],
                            "max_repetitions": values["max_repetitions"],
                            "repetitions_unit": entry.get("repetition_unit"),
                            "rir": values["rir"],
                            "max_rir": values["max_rir"],
                            "rest": values["rest"],
                            "max_rest": values["max_rest"],
                            "type": entry.get("type", "normal"),
                            "comment": entry.get("comment", ""),
                        }
                    )
                slots.append({"comment": slot.get("comment", ""), "sets": sets})
            out.append(
                {
                    "iteration": iteration,
                    "date": (start + timedelta(days=offset)).isoformat(),
                    "label": None,
                    "day": {
                        "id": day["id"],
                        "name": day.get("name"),
                        "description": day.get("description", ""),
                        "is_rest": bool(day.get("is_rest")),
                        "order": day.get("order"),
                    },
                    "slots": slots,
                }
            )
        return out


class _Http(Exception):
    def __init__(self, status: int, detail: str) -> None:
        self.status, self.detail = status, detail


def _truthy(value: str) -> Any:
    return {"true": True, "false": False}.get(value, value)


def _page(rows: list[dict[str, Any]], params: dict[str, str]) -> dict[str, Any]:
    out = list(rows)
    for name, wanted in params.items():
        if name in ("limit", "offset", "ordering", "language__code", "name__search"):
            continue
        if name.endswith("__gte"):
            field_name = name.removesuffix("__gte")
            out = [r for r in out if str(r.get(field_name))[:10] >= wanted[:10]]
        elif name.endswith("__lt"):
            field_name = name.removesuffix("__lt")
            out = [r for r in out if str(r.get(field_name))[:10] < wanted[:10]]
        elif name.endswith("__in"):
            field_name = name.removesuffix("__in")
            allowed = set(wanted.split(","))
            out = [r for r in out if str(r.get(field_name)) in allowed]
        else:
            expected = _truthy(wanted)
            out = [r for r in out if r.get(name) == expected or str(r.get(name)) == wanted]
    ordering = params.get("ordering")
    if ordering:
        field_name = ordering.lstrip("-")
        out.sort(key=lambda r: str(r.get(field_name)), reverse=ordering.startswith("-"))
    offset = int(params.get("offset") or 0)
    limit = int(params.get("limit") or len(out))
    return {"count": len(out), "next": None, "results": out[offset : offset + limit]}
