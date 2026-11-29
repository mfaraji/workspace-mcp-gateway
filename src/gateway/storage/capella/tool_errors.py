"""Map storage errors to the stable ``ToolError`` codes tools return to the model."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from gateway.providers.registry import ToolError
from gateway.storage.capella import errors as storage_errors_mod

NOT_FOUND_MESSAGE = "Not found."


@contextmanager
def storage_errors(not_found: str = NOT_FOUND_MESSAGE) -> Iterator[None]:
    """Re-raise storage errors as ``ToolError`` with stable codes and safe messages."""
    try:
        yield
    except storage_errors_mod.DocumentNotFound:
        raise ToolError("not_found", not_found) from None
    except storage_errors_mod.StorageError as exc:
        raise ToolError(exc.error_code, str(exc)) from None


def classify_storage_error(exc: Exception) -> str | None:
    """Connector error classifier: fallback for storage errors escaping a handler."""
    if isinstance(exc, storage_errors_mod.StorageError):
        return exc.error_code
    try:
        from couchbase.exceptions import CouchbaseException
    except ImportError:  # pragma: no cover
        return None
    if isinstance(exc, CouchbaseException):
        from gateway.storage.capella.client import translate_exception

        return translate_exception(exc).error_code
    return None
