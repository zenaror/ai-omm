"""Small client declarations, never authentication or inferred identity."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
import uuid

ORIGINS = frozenset({"agent", "automation", "local_client", "interactive_client", "unknown"})
PURPOSES = frozenset({"development", "administration", "research", "validation", "transport", "unknown"})
DELIVERIES = frozenset({"model", "mechanical", "unknown"})
request_usage_context = ContextVar("omm_usage_context", default=None)
REQUEST_USAGE_KEY = "omm.validated_usage_declaration"


def declaration(value):
    """Reject free text, extra fields and personal identifiers. No value echo."""
    if value is None:
        return None
    if not isinstance(value, dict) or set(value) - {"origin", "purpose", "delivery", "task"}:
        raise ValueError("Use apenas origem, finalidade, destino e tarefa aleatória permitidos.")
    result = {}
    for name, allowed in (("origin", ORIGINS), ("purpose", PURPOSES), ("delivery", DELIVERIES)):
        candidate = value.get(name, "unknown")
        if not isinstance(candidate, str) or candidate not in allowed:
            raise ValueError("Escolha uma categoria de uso permitida; não envie texto livre.")
        result[name] = candidate
    task = value.get("task")
    if task is not None:
        try:
            if not isinstance(task, str) or len(task) != 36:
                raise ValueError()
            identifier = uuid.UUID(task)
            if identifier.version != 4 or str(identifier) != task:
                raise ValueError()
        except (ValueError, AttributeError, TypeError):
            raise ValueError("A tarefa deve ser um UUID v4 aleatório, sem identificação pessoal.") from None
        result["task"] = task
    return result


def from_headers(headers):
    """Invalid optional declarations stay unknown; never block an application write."""
    value = {}
    for name in ("origin", "purpose", "delivery", "task"):
        key = ("x-omm-usage-" + name).encode("ascii")
        raw = headers.get(key)
        if raw is not None:
            if not isinstance(raw, bytes) or len(raw) > 64:
                return None
            try:
                value[name] = raw.decode("ascii")
            except UnicodeError:
                return None
    try:
        return declaration(value) if value else None
    except ValueError:
        return None


@contextmanager
def declared_usage(**fields):
    """Optional declaration for local Python integrations; not a billing identity."""
    marker = request_usage_context.set(declaration(fields))
    try:
        yield
    finally:
        request_usage_context.reset(marker)


def mechanical_headers():
    """A new random task per local transport operation, shared by its page requests."""
    return {"X-OMM-Usage-Origin": "local_client", "X-OMM-Usage-Purpose": "transport",
            "X-OMM-Usage-Delivery": "mechanical", "X-OMM-Usage-Task": str(uuid.uuid4())}


async def usage_request_middleware(context, call_next):
    """Use the current HTTP message, not context inherited by a session task.

    The authentication middleware attaches only the validated declaration to
    the request's scope. No HTTP request means stdio/local explicit context.
    """
    request = getattr(context, "request", None)
    if request is None:
        return await call_next(context)
    value = getattr(request, "scope", {}).get(REQUEST_USAGE_KEY)
    marker = request_usage_context.set(value)
    try:
        return await call_next(context)
    finally:
        request_usage_context.reset(marker)
