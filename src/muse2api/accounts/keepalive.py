"""Background session keepalive.

muse.ai sessions expire unless refreshed; this loop periodically asks the active
driver to renew each account and merges refreshed cookies back into the pool.
Drivers that do not support renewal simply raise ``FeatureNotImplemented`` and
the loop skips them.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from ..drivers.base import MuseDriver
from ..errors import FeatureNotImplemented, UpstreamAuthError, UpstreamError
from ..upstream.muse import SESSION_COOKIES
from .model import AccountStatus
from .pool import AccountPool, note_wake

log = logging.getLogger(__name__)


async def renew_account(
    pool: AccountPool,
    driver: MuseDriver,
    account_id: str,
    *,
    auth_failure_threshold: int = 1,
    auth_cooldown: float = 30.0,
) -> dict[str, Any]:
    acc = pool.get(account_id)
    if acc is None:
        return {"ok": False, "error": "not found"}
    initial_cookies = dict(acc.cookies)
    snapshot = acc.model_copy(deep=True)

    def _current_unchanged():
        current = pool.get(account_id)
        if current is None or current.cookies != initial_cookies:
            return None
        return current

    try:
        info = await driver.renew_session(snapshot)
    except FeatureNotImplemented as exc:
        return {"ok": False, "error": exc.message}
    except UpstreamAuthError as exc:
        current = _current_unchanged()
        if current is None:
            return {"ok": False, "skipped": True, "reason": "account changed during renewal"}
        failures = int(current.meta.get("auth_failures", 0)) + 1
        now = time.time()
        current.meta["auth_failures"] = failures
        current.meta["last_auth_error_at"] = now
        current.last_error = exc.message
        if current.status == AccountStatus.INVALID or failures >= max(1, auth_failure_threshold):
            current.status = AccountStatus.INVALID
            current.meta.pop("auth_cooldown_until", None)
        else:
            auth_until = now + auth_cooldown
            current.status = AccountStatus.COOLING
            if auth_until >= current.cooldown_until:
                current.cooldown_until = auth_until
                current.meta["auth_cooldown_until"] = auth_until
        await pool.upsert(current)
        return {
            "ok": False,
            "error": exc.message,
            "status": current.status.value,
            "auth_failures": failures,
        }
    except UpstreamError as exc:
        current = _current_unchanged()
        if current is None:
            return {"ok": False, "skipped": True, "reason": "account changed during renewal"}
        current.last_error = exc.message
        current.meta["last_renew_error_at"] = time.time()
        await pool.upsert(current)
        return {"ok": False, "error": exc.message, "transient": True}

    current = _current_unchanged()
    if current is None:
        return {"ok": False, "skipped": True, "reason": "account changed during renewal"}

    current.cookies.update(info.cookies)
    for name, exp in info.cookie_expires.items():
        if name in SESSION_COOKIES and name in current.cookie_expires:
            continue
        current.cookie_expires[name] = exp
    current.meta.update(info.meta)
    current.meta["renewed_at"] = time.time()
    current.meta.pop("auth_failures", None)
    current.meta.pop("last_auth_error_at", None)
    current.meta.pop("last_renew_error_at", None)
    auth_cd = current.meta.pop("auth_cooldown_until", None)
    if current.status == AccountStatus.INVALID:
        current.status = AccountStatus.ACTIVE
        current.cooldown_until = 0.0
        current.last_error = None
    elif (
        current.status == AccountStatus.COOLING
        and auth_cd is not None
        and current.cooldown_until <= float(auth_cd)
    ):
        current.status = AccountStatus.ACTIVE
        current.cooldown_until = 0.0
        current.last_error = None
    note_wake(current, info.meta)
    await pool.upsert(current)
    return {"ok": info.ok, "meta": info.meta}


async def keepalive_loop(
    pool: AccountPool,
    driver: MuseDriver,
    interval: float,
    *,
    auth_failure_threshold: int = 1,
    invalid_retry_interval: float = 0.0,
) -> None:
    log.info("keepalive loop started (interval=%ss)", interval)
    while True:
        await asyncio.sleep(interval)
        now = time.time()
        for acc in pool.all():
            if not acc.enabled:
                continue
            if acc.status == AccountStatus.INVALID:
                if invalid_retry_interval <= 0:
                    continue
                last_probe = max(
                    float(acc.meta.get(k) or 0.0)
                    for k in ("last_auth_error_at", "last_renew_error_at", "renewed_at")
                )
                if now - last_probe < invalid_retry_interval:
                    continue
            try:
                result = await renew_account(
                    pool,
                    driver,
                    acc.id,
                    auth_failure_threshold=auth_failure_threshold,
                )
                log.info("keepalive %s -> %s", acc.id, result.get("ok"))
            except Exception:
                log.exception("keepalive failed for %s", acc.id)
