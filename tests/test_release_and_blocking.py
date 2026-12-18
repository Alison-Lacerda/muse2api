"""Tabs are released with their account; tracker hosts are blocked in Chromium."""

from __future__ import annotations

import asyncio
import itertools
from pathlib import Path
from typing import Any, cast

import pytest

from muse2api.accounts import Account
from muse2api.config import Settings
from muse2api.drivers.browser.chromium import (
    ChromiumProcess,
    blocked_url_patterns,
    host_resolver_rules,
)
from muse2api.drivers.browser.driver import BrowserDriver, _Tab


class _FakeSession:
    closed = False

    async def close(self) -> None:
        self.closed = True


@pytest.fixture
def driver(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> BrowserDriver:
    drv = BrowserDriver(Settings(_env_file=None, data_dir=tmp_path, account_max_concurrency=3))  # type: ignore[call-arg]
    ids = itertools.count()

    async def fake_open(account: Account) -> _Tab:
        return _Tab(account.id, "ctx", f"t{next(ids)}", _FakeSession())  # type: ignore[arg-type]

    monkeypatch.setattr(drv, "_open_tab", fake_open)
    return drv


ACC = Account(id="a0", cookies={"hatch_sess": "x"})
OTHER = Account(id="a1", cookies={"hatch_sess": "y"})


async def test_release_closes_idle_tabs_and_keeps_other_accounts(driver: BrowserDriver) -> None:
    a1, a2 = await driver._checkout(ACC), await driver._checkout(ACC)
    b1 = await driver._checkout(OTHER)
    for t in (a1, a2, b1):
        await driver._checkin(t)
    await driver.release_account(ACC.id)
    assert a1.closed and a2.closed and a1.session.closed  # type: ignore[attr-defined]
    assert not b1.closed
    assert (await driver.health())["tabs"] == 1


async def test_release_closes_a_busy_tab_at_checkin(driver: BrowserDriver) -> None:
    busy = await driver._checkout(ACC)
    await driver.release_account(ACC.id)
    assert not busy.closed and busy.stale  # the running request keeps its tab
    await driver._checkin(busy)
    assert busy.closed
    assert (await driver.health())["tabs"] == 0


async def test_release_cancels_warming(driver: BrowserDriver) -> None:
    started = asyncio.Event()

    async def slow_warm(account: Account) -> None:  # noqa: ARG001
        started.set()
        await asyncio.sleep(3600)

    driver._warming[ACC.id] = task = asyncio.create_task(slow_warm(ACC))
    await started.wait()
    await driver.release_account(ACC.id)
    assert task.cancelled() and ACC.id not in driver._warming


async def test_release_of_unknown_account_is_a_noop(driver: BrowserDriver) -> None:
    await driver.release_account("nope")
    assert (await driver.health())["tabs"] == 0


def test_block_hosts_are_cleaned_and_deduplicated(tmp_path: Path) -> None:
    s = Settings(_env_file=None, data_dir=tmp_path,  # type: ignore[call-arg]
                 browser_block_hosts=" Foo.com, *.bar.net ,,foo.com, .baz.org. ")
    assert s.block_hosts == ("foo.com", "bar.net", "baz.org")
    assert Settings(_env_file=None, data_dir=tmp_path, browser_block_hosts="").block_hosts == ()  # type: ignore[call-arg]


def test_default_blocks_the_pixel_iframes(tmp_path: Path) -> None:
    hosts = Settings(_env_file=None, data_dir=tmp_path).block_hosts  # type: ignore[call-arg]
    assert "fbthirdpartypixel.com" in hosts and "stripe.network" in hosts
    assert not any("muse.ai" in h for h in hosts)


def test_safe_warm_defaults(tmp_path: Path) -> None:
    s = Settings(_env_file=None, data_dir=tmp_path)  # type: ignore[call-arg]
    assert s.warm_threads == 0
    assert s.warm_prompt == "Ready."


def test_rules_and_patterns_cover_subdomains() -> None:
    assert host_resolver_rules(("a.com",)) == "MAP a.com ~NOTFOUND, MAP *.a.com ~NOTFOUND"
    assert blocked_url_patterns(("a.com",)) == ["*://a.com/*", "*://*.a.com/*"]


def test_chrome_args_carry_blocking_and_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MUSE2API_NO_SANDBOX", "1")
    proc = ChromiumProcess("chromium", 9222, tmp_path / "p",
                           block_hosts=("a.com",), site_isolation=False)
    args = proc._chrome_args()
    assert "--host-resolver-rules=MAP a.com ~NOTFOUND, MAP *.a.com ~NOTFOUND" in args
    assert "--disable-features=IsolateOrigins,site-per-process" in args
    assert "--no-sandbox" in args
    assert args[-1] == "about:blank"
    plain = ChromiumProcess("chromium", 9222, tmp_path / "p")._chrome_args()
    assert not any(a.startswith(("--host-resolver-rules", "--disable-features")) for a in plain)


class _RecordingDriver:
    """Wraps the mock driver's release_account to record which accounts were released."""

    def __init__(self) -> None:
        self.released: list[str] = []

    async def __call__(self, account_id: str) -> None:
        self.released.append(account_id)


def test_admin_releases_tabs_on_delete_disable_and_new_cookies(settings: Settings) -> None:
    from fastapi.testclient import TestClient

    from muse2api.app import create_app
    from muse2api.drivers.mock import MockDriver

    drv = MockDriver(delay=0)
    rec = _RecordingDriver()
    drv.release_account = cast(Any, rec)
    admin = {"Authorization": f"Bearer {settings.admin_key}"}

    with TestClient(create_app(settings, drv)) as c:
        acc_id = c.post("/admin/accounts", headers=admin, json={
            "label": "a1", "cookies": {"hatch_sess": "c1"},
        }).json()["account"]["id"]
        assert c.patch(f"/admin/accounts/{acc_id}", headers=admin,
                       json={"cookies": {"hatch_sess": "c1"}}).status_code == 200
        assert rec.released == []
        assert c.patch(f"/admin/accounts/{acc_id}", headers=admin,
                       json={"cookies": {"hatch_sess": "c2"}}).status_code == 200
        assert c.patch(f"/admin/accounts/{acc_id}", headers=admin,
                       json={"enabled": False}).status_code == 200
        assert c.patch(f"/admin/accounts/{acc_id}", headers=admin,
                       json={"enabled": True}).status_code == 200
        assert c.delete(f"/admin/accounts/{acc_id}", headers=admin).status_code == 200

    assert rec.released == [acc_id, acc_id, acc_id]


async def test_release_marks_opening_tab_stale_and_disposes_orphan_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    drv = BrowserDriver(Settings(_env_file=None, data_dir=tmp_path, account_max_concurrency=2))  # type: ignore[call-arg]
    opened_started = asyncio.Event()
    allow_finish = asyncio.Event()

    async def slow_open(account: Account) -> _Tab:
        opened_started.set()
        await allow_finish.wait()
        return _Tab(account.id, "ctx", "t-opening", _FakeSession())  # type: ignore[arg-type]

    monkeypatch.setattr(drv, "_open_tab", slow_open)
    checkout_task = asyncio.create_task(drv._checkout(ACC))
    await opened_started.wait()
    await drv.release_account(ACC.id)
    allow_finish.set()
    tab = await checkout_task
    assert tab.stale is True
    await drv._checkin(tab)
    assert tab.closed is True

    # Orphaned browser context (no tabs and no opening tabs) is disposed directly.
    disposed: list[tuple[str, dict[str, Any] | None]] = []

    class _FakeBrowser:
        closed = False

        async def send(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
            disposed.append((method, params))
            return {}

    drv._browser = cast(Any, _FakeBrowser())
    drv._contexts[OTHER.id] = "ctx-orphan"
    await drv.release_account(OTHER.id)
    assert OTHER.id not in drv._contexts
    assert disposed == [("Target.disposeBrowserContext", {"browserContextId": "ctx-orphan"})]


async def test_finish_stream_skips_prewarm_when_tab_stale(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from muse2api.drivers.base import ChatRequest

    drv = BrowserDriver(Settings(_env_file=None, data_dir=tmp_path, warm_threads=1))  # type: ignore[call-arg]
    prewarmed: list[str] = []
    monkeypatch.setattr(drv, "prewarm", lambda account: prewarmed.append(account.id))

    stale_tab = _Tab(ACC.id, "ctx", "t1", _FakeSession())  # type: ignore[arg-type]
    stale_tab.busy = True
    stale_tab.stale = True
    req = ChatRequest(prompt="hi", model="muse-chat", turns=[("user", "hi")])
    await drv._finish_stream(stale_tab, ACC, req, finished=False)
    assert prewarmed == []
    assert stale_tab.closed is True

    fresh_tab = _Tab(ACC.id, "ctx", "t2", _FakeSession())  # type: ignore[arg-type]
    fresh_tab.busy = True
    await drv._finish_stream(fresh_tab, ACC, req, finished=False)
    assert prewarmed == [ACC.id]
