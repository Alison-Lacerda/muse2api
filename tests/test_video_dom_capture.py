"""Unit tests for page <video> fallback capture, pending-card bounds, and MIME guards."""

from __future__ import annotations

import asyncio
import base64
import logging
from typing import Any

import pytest

from muse2api.config import Settings
from muse2api.drivers.browser import dom
from muse2api.drivers.browser.driver import BrowserDriver, _Tab
from muse2api.errors import UpstreamError


class _ScriptedMediaSession:
    """Fake CDP session returning scripted CHAT_STATE snapshots and tracking clicks/fetches."""

    closed = False

    def __init__(self, states: list[dict[str, Any]], *, fetch_result: dict[str, Any] | None = None,
                 click_result: bool = True) -> None:
        self.states = list(states)
        self.fetch_result = fetch_result or {"ok": True, "mime": "video/mp4", "b64": ""}
        self.click_result = click_result
        self.click_calls = 0
        self.fetch_urls: list[str] = []

    async def close(self) -> None:
        self.closed = True

    async def evaluate(self, expr: str, **_kwargs: Any) -> Any:
        if expr == dom.CHAT_STATE:
            return self.states.pop(0) if len(self.states) > 1 else self.states[0]
        if expr == dom.CLICK_LAST_VIDEO_ATTACHMENT:
            self.click_calls += 1
            return self.click_result
        if "await fetch(" in expr:
            self.fetch_urls.append(expr)
            return self.fetch_result
        return {}


@pytest.fixture
def driver(tmp_path) -> BrowserDriver:
    return BrowserDriver(Settings(_env_file=None, data_dir=tmp_path))  # type: ignore[call-arg]


def _make_tab(states: list[dict[str, Any]], *, fetch_result: dict[str, Any] | None = None,
              click_result: bool = True) -> tuple[_Tab, _ScriptedMediaSession]:
    session = _ScriptedMediaSession(
        states, fetch_result=fetch_result, click_result=click_result,
    )
    tab = _Tab("a0", "ctx", "t0", session)  # type: ignore[arg-type]
    return tab, session


def _install_fake_clock(monkeypatch: pytest.MonkeyPatch, step: float = 1.0) -> list[float]:
    import muse2api.drivers.browser.driver as mod

    now = [0.0]
    real_sleep = asyncio.sleep

    def monotonic() -> float:
        return now[0]

    async def fast_sleep(_delay: float) -> None:
        now[0] += step
        await real_sleep(0)

    monkeypatch.setattr(mod.time, "monotonic", monotonic)
    monkeypatch.setattr(mod.asyncio, "sleep", fast_sleep)
    return now


def test_dom_scripts_contain_expected_video_hooks():
    assert "pageVideos" in dom.CHAT_STATE
    assert "readyState" in dom.CHAT_STATE
    assert "parentTid" in dom.CHAT_STATE
    assert "hatch-chat-attachment-presentation-video" in dom.CLICK_LAST_VIDEO_ATTACHMENT


async def test_real_cdp_payload_captures_outside_ready_video_ignoring_base(
    driver: BrowserDriver, monkeypatch: pytest.MonkeyPatch,
):
    _install_fake_clock(monkeypatch, step=0.6)
    base = {
        "agentCount": 0,
        "lastMessageId": "",
        "attachments": [],
        "pageVideos": [
            {"src": "blob:https://muse.ai/old-video", "w": 640, "h": 360, "readyState": 4, "parentTid": ""},
        ],
    }
    thumb_att = {
        "tid": "hatch-chat-attachment-presentation-video",
        "kind": "image",
        "src": "blob:https://muse.ai/thumb-only",
        "w": 498,
        "h": 280,
    }
    snap = {
        "agentCount": 1,
        "lastMessageId": "m1",
        "lastText": "Here is your video.",
        "generating": False,
        "approval": False,
        "attachments": [thumb_att],
        "pageVideos": [
            {"src": "blob:https://muse.ai/old-video", "w": 640, "h": 360, "readyState": 4, "parentTid": ""},
            {
                "src": "blob:https://muse.ai/85260368-panel",
                "w": 1280,
                "h": 720,
                "readyState": 4,
                "parentTid": "hatch-status-panel-sliding-surface",
            },
            {
                "src": "blob:https://muse.ai/85260368-main",
                "w": 1280,
                "h": 720,
                "readyState": 4,
                "parentTid": "",
            },
        ],
    }
    tab, session = _make_tab([snap])
    att = await driver._wait_media(tab, base, "video", 600.0, on_progress=None, cancel=None)
    assert att["src"] == "blob:https://muse.ai/85260368-main"
    assert att["kind"] == "video"
    assert att["w"] == 1280 and att["h"] == 720
    assert session.click_calls == 0


async def test_page_video_ranking_and_direct_attachment_precedence(
    driver: BrowserDriver, monkeypatch: pytest.MonkeyPatch,
):
    _install_fake_clock(monkeypatch, step=0.6)
    thumb_att = {
        "tid": "hatch-chat-attachment-presentation-video",
        "kind": "image",
        "src": "blob:https://muse.ai/thumb",
        "w": 498,
        "h": 280,
    }

    # 1. Panel-only video is captured when no outside video exists.
    panel_only = {
        "agentCount": 1,
        "lastMessageId": "m1",
        "generating": False,
        "attachments": [thumb_att],
        "pageVideos": [
            {"src": "blob:https://muse.ai/not-ready", "w": 0, "h": 0, "readyState": 0, "parentTid": ""},
            {
                "src": "blob:https://muse.ai/panel-ready",
                "w": 1280,
                "h": 720,
                "readyState": 4,
                "parentTid": "hatch-status-panel-sliding-surface",
            },
        ],
    }
    tab, _ = _make_tab([panel_only])
    att = await driver._wait_media(
        tab, {"agentCount": 0, "attachments": [], "pageVideos": []},
        "video", 60.0, on_progress=None, cancel=None,
    )
    assert att["src"] == "blob:https://muse.ai/panel-ready"

    # 2. Higher readyState wins over parentTid == "".
    higher_ready_wins = {
        **panel_only,
        "pageVideos": [
            {"src": "blob:https://muse.ai/outside-rs1", "w": 640, "h": 360, "readyState": 1, "parentTid": ""},
            {"src": "blob:https://muse.ai/panel-rs4", "w": 1280, "h": 720, "readyState": 4,
             "parentTid": "hatch-status-panel-sliding-surface"},
        ],
    }
    tab2, _ = _make_tab([higher_ready_wins])
    att2 = await driver._wait_media(
        tab2, {"agentCount": 0, "attachments": [], "pageVideos": []},
        "video", 60.0, on_progress=None, cancel=None,
    )
    assert att2["src"] == "blob:https://muse.ai/panel-rs4"

    # 3. Equal readyState and parentTid == "" picks the latest in DOM order.
    latest_wins = {
        **panel_only,
        "pageVideos": [
            {"src": "blob:https://muse.ai/first", "w": 640, "h": 360, "readyState": 4, "parentTid": ""},
            {"src": "blob:https://muse.ai/second", "w": 1280, "h": 720, "readyState": 4, "parentTid": ""},
        ],
    }
    tab3, _ = _make_tab([latest_wins])
    att3 = await driver._wait_media(
        tab3, {"agentCount": 0, "attachments": [], "pageVideos": []},
        "video", 60.0, on_progress=None, cancel=None,
    )
    assert att3["src"] == "blob:https://muse.ai/second"

    # 4. Direct <video> attachment (_fresh_attachment) takes priority over pageVideos.
    direct_video = {
        "tid": "hatch-chat-attachment-presentation-video",
        "kind": "video",
        "src": "blob:https://muse.ai/direct-att",
        "w": 1920,
        "h": 1080,
    }
    tab4, _ = _make_tab([{
        **panel_only,
        "attachments": [direct_video],
        "pageVideos": [{"src": "blob:https://muse.ai/other", "w": 640, "h": 360, "readyState": 4, "parentTid": ""}],
    }])
    att4 = await driver._wait_media(
        tab4, {"agentCount": 0, "attachments": [], "pageVideos": []},
        "video", 60.0, on_progress=None, cancel=None,
    )
    assert att4 == direct_video


async def test_anti_draft_guard_ignores_page_video_while_generating_without_card(
    driver: BrowserDriver, monkeypatch: pytest.MonkeyPatch,
):
    _install_fake_clock(monkeypatch, step=0.6)
    generating_draft = {
        "agentCount": 1,
        "lastMessageId": "m1",
        "lastText": "Rendering frames...",
        "generating": True,
        "attachments": [],
        "pageVideos": [
            {"src": "blob:https://muse.ai/draft-preview", "w": 320, "h": 180, "readyState": 4, "parentTid": ""},
        ],
    }
    stale_no_new_reply = {
        "agentCount": 0,
        "lastMessageId": "",
        "lastText": "",
        "generating": False,
        "attachments": [],
        "pageVideos": [
            {"src": "blob:https://muse.ai/stray", "w": 320, "h": 180, "readyState": 4, "parentTid": ""},
        ],
    }
    finished_reply = {
        "agentCount": 1,
        "lastMessageId": "m1",
        "lastText": "Video ready.",
        "generating": False,
        "attachments": [],
        "pageVideos": [
            {"src": "blob:https://muse.ai/final-video", "w": 1280, "h": 720, "readyState": 4, "parentTid": ""},
        ],
    }

    tab, _ = _make_tab([generating_draft, stale_no_new_reply, generating_draft, finished_reply])
    base = {"agentCount": 0, "lastMessageId": "", "attachments": [], "pageVideos": []}
    ctx: dict[str, Any] = {
        "base_atts": 0,
        "base_video_srcs": set(),
        "base_count": 0,
        "base_id": "",
        "grace": 90.0,
        "denied": False,
        "asked": False,
        "text_done_at": None,
        "pending_idle_since": None,
        "video_card_clicked": False,
        "busy": False,
    }

    # During generating=True with no video card, draft pageVideo must NOT be captured.
    outcome, payload = await driver._step_media(tab, generating_draft, "video", ctx)
    assert outcome == "continue" and payload is None
    assert ctx["busy"] is True

    # Even with generating=False, no new reply and no video card must NOT capture.
    outcome, payload = await driver._step_media(tab, stale_no_new_reply, "video", ctx)
    assert outcome == "continue" and payload is None

    # Full _wait_media run waits out generating=True and captures only on finished new reply.
    att = await driver._wait_media(tab, base, "video", 60.0, on_progress=None, cancel=None)
    assert att["src"] == "blob:https://muse.ai/final-video"


async def test_one_shot_fallback_click_after_5s_and_then_captures(
    driver: BrowserDriver, monkeypatch: pytest.MonkeyPatch,
):
    _install_fake_clock(monkeypatch, step=2.0)
    thumb_att = {
        "tid": "hatch-chat-attachment-presentation-video",
        "kind": "image",
        "src": "blob:https://muse.ai/thumb",
        "w": 498,
        "h": 280,
    }
    pending_snap = {
        "agentCount": 1,
        "lastMessageId": "m1",
        "lastText": "Video ready.",
        "generating": False,
        "attachments": [thumb_att],
        "pageVideos": [],
    }
    mounted_snap = {
        **pending_snap,
        "pageVideos": [
            {"src": "blob:https://muse.ai/mounted-after-click", "w": 1280, "h": 720, "readyState": 4, "parentTid": ""},
        ],
    }
    # Step=2s per poll:
    # t=2 (idle_for=0), t=4 (idle_for=2), t=6 (idle_for=4), t=8 (idle_for=6 >= 5 -> click #1),
    # t=10 (still pending, no 2nd click), t=12 (still pending, no 2nd click), t=14 (video mounts).
    states = [
        pending_snap, pending_snap, pending_snap, pending_snap,
        pending_snap, pending_snap, mounted_snap,
    ]
    tab, session = _make_tab(states)
    att = await driver._wait_media(
        tab, {"agentCount": 0, "attachments": [], "pageVideos": []},
        "video", 600.0, on_progress=None, cancel=None,
    )
    assert att["src"] == "blob:https://muse.ai/mounted-after-click"
    assert session.click_calls == 1


async def test_download_rejects_image_mime_for_video_and_accepts_valid_media(
    driver: BrowserDriver,
):
    raw_b64 = base64.b64encode(b"fake-bytes").decode()
    for bad_mime in ("image/webp", "image/png", "IMAGE/JPEG", "image/png; charset=binary"):
        tab, _ = _make_tab([], fetch_result={"ok": True, "mime": bad_mime, "b64": raw_b64})
        with pytest.raises(UpstreamError, match="expected video media"):
            await driver._download(tab, {"src": "blob:x", "w": 498, "h": 280}, "video")

    # Valid video/mp4 succeeds.
    tab_ok, _ = _make_tab([], fetch_result={"ok": True, "mime": "video/mp4", "b64": raw_b64})
    res_vid = await driver._download(tab_ok, {"src": "blob:v", "w": 1280, "h": 720}, "video")
    assert res_vid.kind == "video" and res_vid.mime == "video/mp4" and res_vid.data == b"fake-bytes"

    # image/* remains valid when kind == "image".
    tab_img, _ = _make_tab([], fetch_result={"ok": True, "mime": "image/webp", "b64": raw_b64})
    res_img = await driver._download(tab_img, {"src": "blob:i", "w": 512, "h": 512}, "image")
    assert res_img.kind == "image" and res_img.mime == "image/webp"


async def test_stuck_pending_attachment_caps_wait_at_grace_and_logs_diagnostics(
    driver: BrowserDriver, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
):
    now = _install_fake_clock(monkeypatch, step=5.0)
    thumb_att = {
        "tid": "hatch-chat-attachment-presentation-video",
        "kind": "image",
        "src": "blob:https://muse.ai/thumb-stuck",
        "w": 498,
        "h": 280,
    }
    stuck_snap = {
        "agentCount": 1,
        "lastMessageId": "m1",
        "lastText": "Done.",
        "generating": False,
        "attachments": [thumb_att],
        "pageVideos": [
            {"src": "blob:https://muse.ai/zero-ready", "w": 0, "h": 0, "readyState": 0, "parentTid": ""},
        ],
    }
    tab, session = _make_tab([stuck_snap])

    caplog.set_level(logging.WARNING)
    with pytest.raises(UpstreamError, match="remained pending without ready media"):
        await driver._wait_media(
            tab, {"agentCount": 0, "attachments": [], "pageVideos": []},
            "video", 600.0, on_progress=None, cancel=None,
        )

    # Stopped right after grace (90s), nowhere near 600s or 1500s (25 min).
    assert 90.0 < now[0] <= 105.0
    assert session.click_calls == 1
    assert any("attachments=" in rec.message and "pageVideos=" in rec.message for rec in caplog.records)

    # Verify generating=True resets pending_idle_since and keeps busy=True,
    # whereas exceeding grace clears busy=False before raising.
    ctx: dict[str, Any] = {
        "base_atts": 0,
        "base_video_srcs": set(),
        "base_count": 0,
        "base_id": "",
        "grace": 90.0,
        "denied": False,
        "asked": False,
        "text_done_at": None,
        "pending_idle_since": 10.0,
        "video_card_clicked": True,
        "busy": False,
    }
    active_snap = {**stuck_snap, "generating": True}
    outcome, _ = await driver._step_media(tab, active_snap, "video", ctx)
    assert outcome == "continue"
    assert ctx["pending_idle_since"] is None
    assert ctx["busy"] is True

    # Now stop generating and let idle_for cross grace: busy must become False.
    now[0] = 200.0
    await driver._step_media(tab, stuck_snap, "video", ctx)
    assert ctx["pending_idle_since"] == 200.0
    assert ctx["busy"] is True
    now[0] = 291.0
    with pytest.raises(UpstreamError):
        await driver._step_media(tab, stuck_snap, "video", ctx)
    assert ctx["busy"] is False
