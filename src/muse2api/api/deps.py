from __future__ import annotations

import hashlib
import hmac
import json

from fastapi import Request

from ..errors import Unauthorized
from ..services.container import Services

_INVALID_OR_MISSING_API_KEY = "invalid or missing API key"


def get_services(request: Request) -> Services:
    return request.app.state.services


def _bearer(request: Request) -> str:
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return request.headers.get("x-api-key", "").strip()


def _check(provided: str, expected: str) -> None:
    if not expected or not hmac.compare_digest(provided.encode(), expected.encode()):
        raise Unauthorized(_INVALID_OR_MISSING_API_KEY)


def _matches(provided: str, expected: str) -> bool:
    return bool(expected) and hmac.compare_digest(provided.encode(), expected.encode())


def _identify(request: Request, key_id: str, key_name: str) -> None:
    # Read by the request-log middleware.
    request.state.key_id = key_id
    request.state.key_name = key_name


def require_api_key(request: Request) -> None:
    """Accept the admin key, the legacy single ``api_key``, or any active stored key."""
    svc = get_services(request)
    s = svc.settings
    provided = _bearer(request)
    if not provided:
        raise Unauthorized(_INVALID_OR_MISSING_API_KEY)

    # The admin key is a superset of the API key.
    if _matches(provided, s.admin_key):
        _identify(request, "admin", "admin")
        return
    if _matches(provided, s.api_key):
        _identify(request, "legacy", "legacy")
        return
    key = svc.keys.verify(provided)
    if key is not None:
        svc.keys.touch(key)
        _identify(request, key.id, key.name)
        return

    raise Unauthorized(_INVALID_OR_MISSING_API_KEY)


_SESSION_HEADERS = ("x-session-id", "x-opencode-session", "x-conversation-id")


def _anchor_turns(turns: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """Leading system/developer turns up to and including the first non-system turn."""
    anchor: list[tuple[str, str]] = []
    for role, text in turns:
        anchor.append((role, text))
        if role not in ("system", "developer"):
            break
    return anchor


def _auto_conversation_id(model: str, turns: list[tuple[str, str]]) -> str | None:
    anchor = _anchor_turns(turns)
    if not anchor:
        return None
    payload = json.dumps(
        {"model": model, "anchor": anchor},
        ensure_ascii=False,
        separators=(",", ":"),
    )
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    return f"auto:{digest[:24]}"


def conversation_key(
    request: Request,
    user: str | None,
    *,
    model: str = "",
    turns: list[tuple[str, str]] | None = None,
    prompt_cache_key: str | None = None,
) -> str | None:
    """The browser driver continues a muse.ai thread only for a non-empty key. Scoping
    ``user`` by the API key keeps two keys that send the same ``user`` apart."""
    key_id = getattr(request.state, "key_id", "")
    explicit = (user or "").strip() or (prompt_cache_key or "").strip()
    if not explicit:
        for header in _SESSION_HEADERS:
            val = request.headers.get(header, "").strip()
            if val:
                explicit = val
                break
    if explicit:
        return f"{key_id}:{explicit}"
    if turns and get_services(request).settings.auto_conversation_key:
        auto_id = _auto_conversation_id(model, turns)
        if auto_id:
            return f"{key_id}:{auto_id}"
    return None


def require_admin_key(request: Request) -> None:
    _check(_bearer(request), get_services(request).settings.effective_admin_key)


def public_base(request: Request) -> str:
    base = get_services(request).settings.public_base
    return base.rstrip("/") if base else str(request.base_url).rstrip("/")
