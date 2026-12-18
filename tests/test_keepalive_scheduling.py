"""Session keepalive cadence and side effects.

muse2api A also skips accounts renewed recently ("only when due"); this keepalive
has no such rule (it renews every usable account each interval), so only the
shared intent is tested: which accounts it renews, that maintenance never counts
as use, and that a renewal's wake outcome reaches the pool's routing."""

from __future__ import annotations

import asyncio
import contextlib
import time
from pathlib import Path

from muse2api.accounts import Account, AccountPool, AccountStatus, JsonAccountStore
from muse2api.accounts.keepalive import keepalive_loop, renew_account
from muse2api.drivers.base import SessionInfo
from muse2api.drivers.mock import MockDriver
from muse2api.errors import FeatureNotImplemented, UpstreamAuthError, UpstreamError


class RecordingDriver(MockDriver):
    def __init__(self, meta: dict | None = None) -> None:
        super().__init__(delay=0)
        self.calls: list[str] = []
        self.meta = meta or {"session_status": "assigned"}
        self.two_rounds = asyncio.Event()

    async def renew_session(self, account: Account) -> SessionInfo:
        self.calls.append(account.id)
        if len(self.calls) >= 2:
            self.two_rounds.set()
        return SessionInfo(ok=True, cookies={"hatch_sess": "rotated"}, meta=dict(self.meta))


async def _pool(tmp_path: Path):
    pool = AccountPool(JsonAccountStore(tmp_path / "acc.json"))
    await pool.upsert(Account(id="on", cookies={"hatch_sess": "x"}, last_used_at=1234.0,
                              success_count=7))
    await pool.upsert(Account(id="off", cookies={"hatch_sess": "x"}, enabled=False))
    await pool.upsert(Account(id="bad", cookies={"hatch_sess": "x"},
                              status=AccountStatus.INVALID))
    return pool


async def test_loop_renews_only_usable_accounts_each_interval(tmp_path: Path):
    pool, driver = await _pool(tmp_path), RecordingDriver()
    task = asyncio.create_task(keepalive_loop(pool, driver, 0.01))
    try:
        await asyncio.wait_for(driver.two_rounds.wait(), 2)
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
    assert driver.calls[:2] == ["on", "on"]
    assert set(driver.calls) == {"on"}


async def test_loop_waits_one_interval_before_the_first_round(tmp_path: Path):
    pool, driver = await _pool(tmp_path), RecordingDriver()
    task = asyncio.create_task(keepalive_loop(pool, driver, 60))
    await asyncio.sleep(0.05)
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    assert driver.calls == []


async def test_maintenance_does_not_count_as_use(tmp_path: Path):
    pool, driver = await _pool(tmp_path), RecordingDriver()
    result = await renew_account(pool, driver, "on")
    acc = pool.get("on")
    assert result["ok"] and acc.cookies["hatch_sess"] == "rotated"  # type: ignore[attr-defined]
    assert acc.last_used_at == 1234.0 and acc.success_count == 7  # type: ignore[attr-defined]
    assert acc.meta["renewed_at"] > time.time() - 5  # type: ignore[attr-defined]
    assert pool.stats()["inflight"] == 0


async def test_unconfirmed_wake_from_keepalive_blocks_video(tmp_path: Path):
    pool = await _pool(tmp_path)
    driver = RecordingDriver({"session_status": "assigned", "vm_wake_ok": False,
                              "vm_state_after": "SUSPENDED"})
    await renew_account(pool, driver, "on")
    acc = pool.get("on")
    assert acc.meta["vm_wake_ok"] is False and acc.meta["vm_state_after"] == "SUSPENDED"  # type: ignore[attr-defined]
    assert acc.meta["kind_blocked_until"]["video"] > time.time()  # type: ignore[attr-defined]

    driver.meta = {"session_status": "assigned", "vm_wake_ok": True, "vm_state_after": "RUNNING"}
    await renew_account(pool, driver, "on")
    assert "video" not in acc.meta["kind_blocked_until"]  # type: ignore[attr-defined]


async def test_driver_without_renewal_is_skipped(tmp_path: Path):
    class NoRenew(MockDriver):
        async def renew_session(self, account):
            raise FeatureNotImplemented("no renewal")

    pool = await _pool(tmp_path)
    result = await renew_account(pool, NoRenew(), "on")
    assert result == {"ok": False, "error": "no renewal"}
    assert "renewed_at" not in pool.get("on").meta  # type: ignore[attr-defined]


async def test_auth_error_cools_before_marking_invalid_and_recovers(tmp_path: Path):
    class FlakyAuthDriver(MockDriver):
        def __init__(self) -> None:
            super().__init__(delay=0)
            self.fail_mode: str | None = "auth"

        async def renew_session(self, account: Account) -> SessionInfo:
            if self.fail_mode == "auth":
                raise UpstreamAuthError("session rejected (HTTP 401)")
            if self.fail_mode == "transient":
                raise UpstreamError("upstream timeout")
            return SessionInfo(ok=True, cookies={"hatch_sess": "fresh"})

    pool = await _pool(tmp_path)
    drv = FlakyAuthDriver()

    r1 = await renew_account(pool, drv, "on", auth_failure_threshold=3, auth_cooldown=15.0)
    acc = pool.get("on")
    assert r1["status"] == "cooling" and r1["auth_failures"] == 1
    assert acc is not None and acc.status == AccountStatus.COOLING

    r2 = await renew_account(pool, drv, "on", auth_failure_threshold=3, auth_cooldown=15.0)
    assert r2["status"] == "cooling" and r2["auth_failures"] == 2
    assert acc.status == AccountStatus.COOLING

    # A transient UpstreamError must not advance auth_failures or mark INVALID.
    drv.fail_mode = "transient"
    rt = await renew_account(pool, drv, "on", auth_failure_threshold=3)
    assert rt["transient"] is True
    assert acc.status == AccountStatus.COOLING
    assert acc.meta["auth_failures"] == 2

    # 3rd consecutive auth error flips to INVALID.
    drv.fail_mode = "auth"
    r3 = await renew_account(pool, drv, "on", auth_failure_threshold=3)
    assert r3["status"] == "invalid" and r3["auth_failures"] == 3
    assert acc.status == AccountStatus.INVALID

    # Recovery clears status, cooldown, last_error, and auth failure counters.
    drv.fail_mode = None
    ok = await renew_account(pool, drv, "on", auth_failure_threshold=3)
    assert ok["ok"] is True
    assert acc.status == AccountStatus.ACTIVE
    assert acc.cooldown_until == 0.0 and acc.last_error is None
    assert "auth_failures" not in acc.meta


async def test_loop_probes_invalid_account_when_retry_interval_set(tmp_path: Path):
    pool = await _pool(tmp_path)
    driver = RecordingDriver()
    bad = pool.get("bad")
    assert bad is not None
    bad.meta["last_auth_error_at"] = 1.0  # long ago

    task = asyncio.create_task(
        keepalive_loop(pool, driver, 0.01, auth_failure_threshold=3, invalid_retry_interval=60.0),
    )
    try:
        await asyncio.wait_for(driver.two_rounds.wait(), 2)
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    assert "bad" in driver.calls
    assert bad.status == AccountStatus.ACTIVE


async def test_already_invalid_stays_invalid_on_auth_probe_failure(tmp_path: Path):
    class FailingAuth(MockDriver):
        async def renew_session(self, account: Account) -> SessionInfo:
            raise UpstreamAuthError("still invalid")

    pool = await _pool(tmp_path)
    res = await renew_account(pool, FailingAuth(), "bad", auth_failure_threshold=3)
    bad = pool.get("bad")
    assert res["status"] == "invalid"
    assert bad is not None and bad.status == AccountStatus.INVALID


async def test_successful_keepalive_preserves_quota_cooldown(tmp_path: Path):
    pool = await _pool(tmp_path)
    acc = pool.get("on")
    assert acc is not None
    quota_until = time.time() + 3600
    acc.status = AccountStatus.COOLING
    acc.cooldown_until = quota_until
    acc.last_error = "out of quota"

    await renew_account(pool, RecordingDriver(), "on", auth_failure_threshold=3)
    assert acc.status == AccountStatus.COOLING
    assert acc.cooldown_until == quota_until
    assert acc.last_error == "out of quota"


async def test_renew_skips_save_when_account_deleted_or_updated_mid_await(tmp_path: Path):
    class RacingDriver(MockDriver):
        def __init__(self, action) -> None:
            super().__init__(delay=0)
            self.action = action

        async def renew_session(self, account: Account) -> SessionInfo:
            await self.action()
            return SessionInfo(ok=True, cookies={"hatch_sess": "stale_rotated"})

    # 1. Deleted during await -> never resurrected.
    pool1 = await _pool(tmp_path / "p1")
    res1 = await renew_account(pool1, RacingDriver(lambda: pool1.remove("on")), "on")
    assert res1["skipped"] is True
    assert pool1.get("on") is None

    # 2. Replaced with newer cookies during await -> newer cookies preserved.
    pool2 = await _pool(tmp_path / "p2")

    async def swap_cookies() -> None:
        fresh = pool2.get("on")
        assert fresh is not None
        fresh.cookies["hatch_sess"] = "brand_new"
        await pool2.upsert(fresh)

    res2 = await renew_account(pool2, RacingDriver(swap_cookies), "on")
    assert res2["skipped"] is True
    assert pool2.get("on").cookies["hatch_sess"] == "brand_new"  # type: ignore[union-attr]


async def test_loop_backs_off_invalid_probe_after_transient_error(tmp_path: Path):
    class TransientFailDriver(MockDriver):
        def __init__(self) -> None:
            super().__init__(delay=0)
            self.calls: list[str] = []

        async def renew_session(self, account: Account) -> SessionInfo:
            self.calls.append(account.id)
            raise UpstreamError("502 bad gateway")

    pool = await _pool(tmp_path)
    bad = pool.get("bad")
    assert bad is not None
    bad.meta["last_auth_error_at"] = 1.0
    drv = TransientFailDriver()

    task = asyncio.create_task(
        keepalive_loop(pool, drv, 0.01, auth_failure_threshold=3, invalid_retry_interval=300.0),
    )
    try:
        await asyncio.sleep(0.08)
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    assert drv.calls.count("bad") == 1
    assert drv.calls.count("on") >= 2
    assert bad.status == AccountStatus.INVALID
    assert bad.meta["last_renew_error_at"] > 1.0


async def test_renew_account_preserves_login_expiry_for_session_cookies(tmp_path: Path):
    class ExpiryDriver(MockDriver):
        async def renew_session(self, account: Account) -> SessionInfo:
            return SessionInfo(
                ok=True,
                cookies={"hatch_sess": "same", "hatch_vml": "v2"},
                cookie_expires={"hatch_sess": 9999999, "hatch_vml": 2000},
            )

    pool = await _pool(tmp_path)
    acc = pool.get("on")
    assert acc is not None
    acc.cookie_expires = {"hatch_sess": 1500, "hatch_vml": 1000}

    await renew_account(pool, ExpiryDriver(), "on")
    assert acc.cookie_expires["hatch_sess"] == 1500
    assert acc.cookie_expires["hatch_vml"] == 2000


async def test_auth_error_during_quota_cooldown_preserves_quota_on_next_success(tmp_path: Path):
    class FlakyOnceDriver(MockDriver):
        def __init__(self) -> None:
            super().__init__(delay=0)
            self.calls = 0

        async def renew_session(self, account: Account) -> SessionInfo:
            self.calls += 1
            if self.calls == 1:
                raise UpstreamAuthError("temporary 401")
            return SessionInfo(ok=True, cookies={"hatch_sess": "fresh"})

    pool = await _pool(tmp_path)
    acc = pool.get("on")
    assert acc is not None
    quota_until = time.time() + 3600
    acc.status = AccountStatus.COOLING
    acc.cooldown_until = quota_until
    acc.last_error = "out of quota"

    drv = FlakyOnceDriver()
    await renew_account(pool, drv, "on", auth_failure_threshold=3, auth_cooldown=60.0)
    assert acc.status == AccountStatus.COOLING
    assert acc.cooldown_until == quota_until
    assert "auth_cooldown_until" not in acc.meta

    await renew_account(pool, drv, "on", auth_failure_threshold=3, auth_cooldown=60.0)
    assert acc.status == AccountStatus.COOLING
    assert acc.cooldown_until == quota_until
