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
    try:
        info = await driver.renew_session(acc)
    except FeatureNotImplemented as exc:
        return {"ok": False, "error": exc.message}
    except UpstreamAuthError as exc:
        failures = int(acc.meta.get("auth_failures", 0)) + 1
        now = time.time()
        acc.meta["auth_failures"] = failures
        acc.meta["last_auth_error_at"] = now
        acc.last_error = exc.message
        if failures >= max(1, auth_failure_threshold):
            acc.status = AccountStatus.INVALID
        else:
            acc.status = AccountStatus.COOLING
            acc.cooldown_until = max(acc.cooldown_until, now + auth_cooldown)
        await pool.upsert(acc)
        return {
            "ok": False,
            "error": exc.message,
            "status": acc.status.value,
            "auth_failures": failures,
        }
    except UpstreamError as exc:
        acc.last_error = exc.message
        acc.meta["last_renew_error_at"] = time.time()
        await pool.upsert(acc)
        return {"ok": False, "error": exc.message, "transient": True}

    acc.cookies.update(info.cookies)
    acc.cookie_expires.update(info.cookie_expires)
    acc.meta.update(info.meta)
    acc.meta["renewed_at"] = time.time()
    acc.meta.pop("auth_failures", None)
    acc.meta.pop("last_auth_error_at", None)
    acc.meta.pop("last_renew_error_at", None)
    if acc.status in (AccountStatus.INVALID, AccountStatus.COOLING):
        acc.status = AccountStatus.ACTIVE
        acc.cooldown_until = 0.0
        acc.last_error = None
    note_wake(acc, info.meta)
    await pool.upsert(acc)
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
                last_probe = float(acc.meta.get("last_auth_error_at") or acc.meta.get("renewed_at") or 0.0)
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
