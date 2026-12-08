"""Tests for automatic conversation keying, tool-result follow-ups, multi-thread
persistence, bubble-limit rollover, and OpenBot embedded system-block promotion.
"""

from __future__ import annotations

import itertools
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from muse2api.accounts.model import Account
from muse2api.app import create_app
from muse2api.config import Settings
from muse2api.core.prompt import (
    flatten_messages,
    followup_text,
    message_turns,
    turn_hashes,
)
from muse2api.drivers.base import ChatRequest, DriverCapabilities, MuseDriver
from muse2api.drivers.browser import dom
from muse2api.drivers.browser.driver import MAX_HOT_PAGES, BrowserDriver, _Tab
from muse2api.errors import UpstreamError, UpstreamTimeout


class _SpyDriver(MuseDriver):
    name = "spy"
    requires_account = False
    capabilities = DriverCapabilities(chat=True)

    def __init__(self) -> None:
        self.requests: list[ChatRequest] = []

    async def chat_stream(self, account: Account, req: ChatRequest) -> AsyncIterator[str]:
        self.requests.append(req)
        yield "ok"


def _make_client(tmp_path: Path, *, auto_conversation_key: bool) -> tuple[_SpyDriver, TestClient]:
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        data_dir=tmp_path / "data",
        api_key="test-key",
        admin_key="admin-key",
        driver="mock",
        auto_conversation_key=auto_conversation_key,
    )
    driver = _SpyDriver()
    return driver, TestClient(create_app(settings, driver))


# ------------------------------------------------------- conversation_key


def test_auto_conversation_key_unifies_multi_turn_and_separates_chats(tmp_path: Path):
    driver, client = _make_client(tmp_path, auto_conversation_key=True)
    headers = {"Authorization": "Bearer test-key"}
    admin = {"Authorization": "Bearer admin-key"}

    with client as c:
        other_key = c.post("/admin/keys", headers=admin, json={"name": "other"}).json()["api_key"]
        turn1 = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "first question"},
        ]
        turn2 = [
            *turn1,
            {"role": "assistant", "content": "first answer"},
            {"role": "user", "content": "follow up"},
        ]
        other_chat = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "completely different chat"},
        ]

        assert c.post("/v1/chat/completions", headers=headers, json={
            "model": "muse-chat", "messages": turn1,
        }).status_code == 200
        assert c.post("/v1/chat/completions", headers=headers, json={
            "model": "muse-chat", "messages": turn2,
        }).status_code == 200
        assert c.post("/v1/chat/completions", headers=headers, json={
            "model": "muse-chat", "messages": other_chat,
        }).status_code == 200
        assert c.post("/v1/chat/completions", headers=headers, json={
            "model": "muse-spark-1.3", "messages": turn1,
        }).status_code == 200
        assert c.post("/v1/chat/completions", headers={"Authorization": f"Bearer {other_key}"}, json={
            "model": "muse-chat", "messages": turn1,
        }).status_code == 200

    hints = [r.conversation_hint for r in driver.requests]
    assert hints[0] is not None and ":auto:" in hints[0]
    assert hints[0] == hints[1]  # turn 1 and turn 2 match
    assert hints[2] != hints[0]  # different first prompt -> different thread
    assert hints[3] != hints[0]  # different model -> different thread
    assert hints[4] != hints[0]  # different API key -> isolated thread


def test_session_headers_and_prompt_cache_key_override_when_auto_disabled(tmp_path: Path):
    driver, client = _make_client(tmp_path, auto_conversation_key=False)
    auth = {"Authorization": "Bearer test-key"}

    with client as c:
        assert c.post("/v1/chat/completions", headers={**auth, "X-Session-Id": "sess-1"}, json={
            "model": "muse-chat", "messages": [{"role": "user", "content": "hi"}],
        }).status_code == 200
        assert c.post("/v1/chat/completions", headers={**auth, "X-OpenCode-Session": "oc-9"}, json={
            "model": "muse-chat", "messages": [{"role": "user", "content": "hi"}],
        }).status_code == 200
        assert c.post("/v1/chat/completions", headers=auth, json={
            "model": "muse-chat",
            "prompt_cache_key": "pc-42",
            "messages": [{"role": "user", "content": "hi"}],
        }).status_code == 200
        assert c.post("/v1/responses", headers={**auth, "X-Conversation-Id": "resp-7"}, json={
            "model": "muse-chat", "input": "hi",
        }).status_code == 200

    assert [r.conversation_hint for r in driver.requests] == [
        "legacy:sess-1",
        "legacy:oc-9",
        "legacy:pc-42",
        "legacy:resp-7",
    ]


# ------------------------------------------------------- followup_text & hashes


def test_followup_supports_hashed_prefix_and_tool_outputs():
    t1 = message_turns([
        {"role": "system", "content": "be helpful"},
        {"role": "user", "content": "check file"},
    ])
    hashed = turn_hashes(t1)

    t2_tool = message_turns([
        {"role": "system", "content": "be helpful"},
        {"role": "user", "content": "check file"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [{"type": "function", "function": {"name": "read", "arguments": "{}"}}],
        },
        {"role": "tool", "name": "read", "content": "line 1\nline 2"},
    ])
    out_single = followup_text(hashed, t2_tool, previous_hashed=True)
    assert out_single is not None
    assert "[Tool Result]\n[Tool Output (read)]\nline 1\nline 2" in out_single
    assert "<system_instructions>" in out_single

    t2_parallel = message_turns([
        {"role": "system", "content": "be helpful"},
        {"role": "user", "content": "check file"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {"type": "function", "function": {"name": "read", "arguments": '{"a":1}'}},
                {"type": "function", "function": {"name": "glob", "arguments": '{"b":2}'}},
            ],
        },
        {"role": "tool", "name": "read", "content": "alpha"},
        {"role": "tool", "name": "glob", "content": "beta"},
        {"role": "user", "content": "now summarize"},
    ])
    out_parallel = followup_text(hashed, t2_parallel, previous_hashed=True)
    assert out_parallel is not None
    assert "[Tool Output (read)]\nalpha" in out_parallel
    assert "[Tool Output (glob)]\nbeta" in out_parallel
    assert "[User]\nnow summarize" in out_parallel

    # Diverged prefix or duplicate 1-turn request returns None
    diverged = message_turns([
        {"role": "system", "content": "changed"},
        {"role": "user", "content": "check file"},
        {"role": "assistant", "content": "ok"},
        {"role": "user", "content": "next"},
    ])
    assert followup_text(hashed, diverged, previous_hashed=True) is None
    assert followup_text(hashed, t1, previous_hashed=True) is None

    # Assistant interleaved after a tool result cannot be flattened safely
    interleaved = message_turns([
        {"role": "system", "content": "be helpful"},
        {"role": "user", "content": "check file"},
        {"role": "assistant", "content": "calling"},
        {"role": "tool", "name": "read", "content": "alpha"},
        {"role": "assistant", "content": "done"},
        {"role": "user", "content": "thanks"},
    ])
    assert followup_text(hashed, interleaved, previous_hashed=True) is None


# ------------------------------------------------------- embedded OpenBot tags


def test_flatten_promotes_embedded_openbot_blocks_in_order():
    raw_user = (
        "<openbot-developer-instructions>\nYou are WiseBot.\n</openbot-developer-instructions>\n"
        "<openbot_saved_memories>\nMemory A\n</openbot_saved_memories>\n"
        "<openbot_section_teammates>\nNone\n</openbot_section_teammates>\n"
        "<openbot_saved_logins>\nVault\n</openbot_saved_logins>\n"
        "Continue this OpenBot conversation.\n\n--- current message ---\nQual seu nome?"
    )
    turns_before = message_turns([
        {"role": "system", "content": "Harness instructions"},
        {"role": "user", "content": raw_user},
    ])
    flat = flatten_messages([
        {"role": "system", "content": "Harness instructions"},
        {"role": "user", "content": raw_user},
    ], tools=[{"type": "function", "function": {"name": "read"}}])

    sys_part, body = flat.text.split("</system_instructions>", 1)
    assert "Harness instructions" in sys_part
    assert "<openbot-developer-instructions>\nYou are WiseBot.\n</openbot-developer-instructions>" in sys_part
    assert "<openbot_saved_memories>\nMemory A\n</openbot_saved_memories>" in sys_part
    assert "<openbot_section_teammates>\nNone\n</openbot_section_teammates>" in sys_part
    assert "<openbot_saved_logins>\nVault\n</openbot_saved_logins>" in sys_part
    order = [
        sys_part.index("Harness instructions"),
        sys_part.index("<openbot-developer-instructions>"),
        sys_part.index("<openbot_saved_memories>"),
        sys_part.index("<openbot_section_teammates>"),
        sys_part.index("<openbot_saved_logins>"),
    ]
    assert order == sorted(order)
    assert "<openbot-developer-instructions>" not in body
    assert "Qual seu nome?" in body
    assert "Follow the identity, persona, language, and rules defined in <system_instructions>" in body
    # Raw message_turns remains untouched for stable hashing/followup matching.
    assert "<openbot-developer-instructions>" in turns_before[1][1]


def test_flatten_leaves_normal_prompts_untouched():
    assert flatten_messages([{"role": "user", "content": "hello"}]).text == "hello"
    # Unclosed tag is not stripped or mangled
    unclosed = "<openbot-developer-instructions>no closing tag\nhi"
    assert flatten_messages([{"role": "user", "content": unclosed}]).text == unclosed


# ------------------------------------------------------- browser multi-thread


class _FakeSession:
    closed = False

    def __init__(self) -> None:
        self.href = "about:blank"
        self.agent_count = 0
        self.navigated: list[str] = []

    async def close(self) -> None:
        self.closed = True

    async def send(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        if method == "Page.navigate" and params:
            url = str(params.get("url", ""))
            self.navigated.append(url)
            self.href = url
        return {}

    async def evaluate(self, script: str, timeout: float | None = None) -> Any:
        if script == "location.href":
            return self.href
        return {}


@pytest.fixture
def fast_driver(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[BrowserDriver, list[_Tab]]:
    import asyncio as _asyncio

    import muse2api.drivers.browser.driver as mod

    real_sleep = _asyncio.sleep
    monkeypatch.setattr(mod.asyncio, "sleep", lambda _: real_sleep(0))

    drv = BrowserDriver(Settings(
        _env_file=None,  # type: ignore[call-arg]
        data_dir=tmp_path,
        account_max_concurrency=1,
        warm_threads=0,
        hot_bubble_limit=4,
    ))
    ids = itertools.count()
    opened: list[_Tab] = []

    async def fake_open(account: Account) -> _Tab:
        t = _Tab(account.id, "ctx", f"t{next(ids)}", _FakeSession())  # type: ignore[arg-type]
        opened.append(t)
        return t

    monkeypatch.setattr(drv, "_open_tab", fake_open)
    return drv, opened


async def test_hot_pages_store_hashes_and_evict_oldest(fast_driver):
    drv, _ = fast_driver
    acc = Account(id="a1", cookies={"hatch_sess": "x"})
    tab = await drv._checkout(acc)
    long_secret_text = "VERY_LONG_PROMPT_CONTENT_" * 20

    for idx in range(MAX_HOT_PAGES + 5):
        req = ChatRequest(
            prompt=long_secret_text,
            model="muse-chat",
            conversation_hint=f"k:auto:{idx}",
            turns=[("user", f"{long_secret_text}-{idx}")],
        )
        drv._save_hot(tab, acc, req, f"https://muse.ai/thread/{idx}")

    pages = acc.meta["hot_pages"]
    assert len(pages) == MAX_HOT_PAGES
    assert "k:auto:0" not in pages
    assert f"k:auto:{MAX_HOT_PAGES + 4}" in pages
    sample = pages[f"k:auto:{MAX_HOT_PAGES + 4}"]
    assert "turns" not in sample
    assert "turn_hashes" in sample
    assert long_secret_text not in str(acc.meta)


async def test_interleaved_conversations_reopen_each_thread_and_continue_tools(fast_driver, monkeypatch):
    drv, _ = fast_driver
    acc = Account(id="a2", cookies={"hatch_sess": "x"})

    sent: list[str] = []
    reopened: list[str] = []
    fresh_opens: list[str] = []
    page_state = {"agentCount": 0, "hasInput": True, "generating": False, "tail": ""}

    async def fake_new_thread(tab: _Tab) -> None:
        drv._forget(tab)
        fresh_opens.append("new")
        tab.session.href = "https://muse.ai/thread/new"  # type: ignore[attr-defined]

    async def fake_attach(tab: _Tab, images: list[Any]) -> None:
        pass

    async def fake_send(tab: _Tab, prompt: str) -> None:
        sent.append(prompt)
        if prompt == "FULL-A1":
            tab.session.href = "https://muse.ai/thread/convA"  # type: ignore[attr-defined]
        elif prompt == "FULL-B1":
            tab.session.href = "https://muse.ai/thread/convB"  # type: ignore[attr-defined]

    async def fake_state(tab: _Tab) -> dict[str, Any]:
        return dict(page_state)

    async def fake_on_thread(tab: _Tab) -> bool:
        return tab.session.href == tab.thread_url and not drv._chat_blocked(page_state)  # type: ignore[attr-defined]

    async def fake_open_saved(tab: _Tab) -> None:
        reopened.append(tab.thread_url)
        tab.session.href = tab.thread_url  # type: ignore[attr-defined]

    monkeypatch.setattr(drv, "_new_thread", fake_new_thread)
    monkeypatch.setattr(drv, "_attach", fake_attach)
    monkeypatch.setattr(drv, "_send", fake_send)
    monkeypatch.setattr(drv, "_state", fake_state)
    monkeypatch.setattr(drv, "_on_thread", fake_on_thread)
    monkeypatch.setattr(drv, "_open_saved", fake_open_saved)

    # Turn A1
    t1_a = message_turns([{"role": "user", "content": "hello A"}])
    req_a1 = ChatRequest(prompt="FULL-A1", model="muse-chat", conversation_hint="k:A", turns=t1_a)
    tab, _ = await drv._begin_chat(acc, req_a1)
    drv._save_hot(tab, acc, req_a1, "https://muse.ai/thread/convA")
    await drv._checkin(tab)

    # Turn B1 (same single tab, switches away from convA)
    t1_b = message_turns([{"role": "user", "content": "hello B"}])
    req_b1 = ChatRequest(prompt="FULL-B1", model="muse-chat", conversation_hint="k:B", turns=t1_b)
    tab, _ = await drv._begin_chat(acc, req_b1)
    drv._save_hot(tab, acc, req_b1, "https://muse.ai/thread/convB")
    await drv._checkin(tab)

    # Turn A2 returns (reopens convA and sends only the follow-up)
    t2_a = message_turns([
        {"role": "user", "content": "hello A"},
        {"role": "assistant", "content": "hi A"},
        {"role": "user", "content": "follow A"},
    ])
    req_a2 = ChatRequest(prompt="FULL-A2", model="muse-chat", conversation_hint="k:A", turns=t2_a)
    tab, _ = await drv._begin_chat(acc, req_a2)
    drv._save_hot(tab, acc, req_a2, "https://muse.ai/thread/convA")
    await drv._checkin(tab)

    # Turn A3 tool result continues on the active convA tab without reopening or new thread
    t3_a = message_turns([
        {"role": "user", "content": "hello A"},
        {"role": "assistant", "content": "hi A"},
        {"role": "user", "content": "follow A"},
        {"role": "assistant", "content": None, "tool_calls": [
            {"type": "function", "function": {"name": "read", "arguments": "{}"}},
        ]},
        {"role": "tool", "name": "read", "content": "file contents"},
    ])
    req_a3 = ChatRequest(prompt="FULL-A3", model="muse-chat", conversation_hint="k:A", turns=t3_a)
    tab, _ = await drv._begin_chat(acc, req_a3)
    await drv._checkin(tab)

    assert len(fresh_opens) == 2
    assert reopened == ["https://muse.ai/thread/convA"]
    assert sent[0] == "FULL-A1"
    assert sent[1] == "FULL-B1"
    assert sent[2] == "follow A"
    assert "[Tool Result]\n[Tool Output (read)]\nfile contents" in sent[3]


async def test_bubble_limit_rolls_over_immediately_without_reopen_timeout(fast_driver, monkeypatch):
    drv, _ = fast_driver
    acc = Account(id="a3", cookies={"hatch_sess": "x"})
    tab = await drv._checkout(acc)
    tab.hint = "k:A"
    tab.turns = message_turns([{"role": "user", "content": "hi"}])
    tab.thread_url = "https://muse.ai/thread/full"
    tab.session.href = "https://muse.ai/thread/full"  # type: ignore[attr-defined]
    await drv._checkin(tab)

    reopen_calls = []
    fresh_calls = []
    sent = []

    async def fake_state(t: _Tab) -> dict[str, Any]:
        count = 0 if t.session.href == "https://muse.ai/thread/new" else 4  # type: ignore[attr-defined]
        return {"agentCount": count, "hasInput": True, "generating": False, "tail": ""}

    async def fake_eval(script: str, timeout: float | None = None) -> Any:
        if script == "location.href":
            return tab.session.href  # type: ignore[attr-defined]
        return {"ready": True, "hasInput": True, "path": "/thread/full", "head": ""}

    async def fail_if_called(t: _Tab) -> None:
        reopen_calls.append(t.thread_url)
        raise AssertionError("_open_saved must not be called when already on blocked thread")

    async def fake_new(t: _Tab) -> None:
        drv._forget(t)
        fresh_calls.append("new")
        t.session.href = "https://muse.ai/thread/new"  # type: ignore[attr-defined]

    tab.session.evaluate = fake_eval  # type: ignore[method-assign]
    monkeypatch.setattr(drv, "_state", fake_state)
    monkeypatch.setattr(drv, "_open_saved", fail_if_called)
    monkeypatch.setattr(drv, "_new_thread", fake_new)
    monkeypatch.setattr(drv, "_attach", lambda t, imgs: _noop())
    monkeypatch.setattr(drv, "_send", lambda t, p: _append(sent, p))

    turns2 = message_turns([
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "ok"},
        {"role": "user", "content": "turn 2"},
    ])
    await drv._begin_chat(acc, ChatRequest(
        prompt="FULL-FALLBACK", model="muse-chat", conversation_hint="k:A", turns=turns2,
    ))
    assert reopen_calls == []
    assert fresh_calls == ["new"]
    assert sent == ["FULL-FALLBACK"]


async def test_reopen_timeout_falls_back_to_fresh_thread(fast_driver, monkeypatch):
    drv, _ = fast_driver
    acc = Account(id="a4", cookies={"hatch_sess": "x"})
    tab = await drv._checkout(acc)
    tab.hint = "k:A"
    tab.turns = message_turns([{"role": "user", "content": "hi"}])
    tab.thread_url = "https://muse.ai/thread/gone"
    tab.session.href = "https://muse.ai/thread/other"  # type: ignore[attr-defined]
    await drv._checkin(tab)

    sent = []
    fresh_calls = []

    async def fake_open_saved(t: _Tab) -> None:
        raise UpstreamTimeout("saved conversation did not become ready")

    async def fake_new(t: _Tab) -> None:
        drv._forget(t)
        fresh_calls.append("new")

    monkeypatch.setattr(drv, "_on_thread", lambda t: _const(False))
    monkeypatch.setattr(drv, "_live_continuation", lambda t: _const(False))
    monkeypatch.setattr(drv, "_open_saved", fake_open_saved)
    monkeypatch.setattr(drv, "_new_thread", fake_new)
    monkeypatch.setattr(drv, "_state", lambda t: _const({}))
    monkeypatch.setattr(drv, "_attach", lambda t, imgs: _noop())
    monkeypatch.setattr(drv, "_send", lambda t, p: _append(sent, p))

    turns2 = message_turns([
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "ok"},
        {"role": "user", "content": "turn 2"},
    ])
    await drv._begin_chat(acc, ChatRequest(
        prompt="FULL-RECOVERY", model="muse-chat", conversation_hint="k:A", turns=turns2,
    ))
    assert fresh_calls == ["new"]
    assert sent == ["FULL-RECOVERY"]


async def test_virtualized_dom_detects_new_reply_by_message_id_when_count_flat(fast_driver, monkeypatch):
    """When muse.ai virtualises off-screen bubbles (agentCount stays 4 or shrinks),
    a new data-message-id still delivers the new reply without leaking the old one."""
    drv, _ = fast_driver
    acc = Account(id="a5", cookies={"hatch_sess": "x"})
    tab = await drv._checkout(acc)

    base = {
        "agentCount": 4,
        "lastMessageId": "assistant-msg-004",
        "lastText": "OLD REPLY",
        "generating": False,
    }
    snapshots = iter([
        # Still showing previous message while request starts
        {"agentCount": 4, "lastMessageId": "assistant-msg-004", "lastText": "OLD REPLY", "generating": True},
        # New message item mounted, thinking indicator only (no bubble text yet), count even shrank to 3
        {"agentCount": 3, "lastMessageId": "assistant-msg-005", "lastText": "", "generating": True},
        # Streaming new reply while virtualised count stays capped at 4
        {"agentCount": 4, "lastMessageId": "assistant-msg-005", "lastText": "NEW ", "generating": True},
        {"agentCount": 4, "lastMessageId": "assistant-msg-005", "lastText": "NEW REPLY", "generating": False},
        {"agentCount": 4, "lastMessageId": "assistant-msg-005", "lastText": "NEW REPLY", "generating": False},
        {"agentCount": 4, "lastMessageId": "assistant-msg-005", "lastText": "NEW REPLY", "generating": False},
        {"agentCount": 4, "lastMessageId": "assistant-msg-005", "lastText": "NEW REPLY", "generating": False},
    ])
    last_snap = {"agentCount": 4, "lastMessageId": "assistant-msg-005", "lastText": "NEW REPLY", "generating": False}

    async def fake_state(t: _Tab) -> dict[str, Any]:
        return next(snapshots, last_snap)

    monkeypatch.setattr(drv, "_state", fake_state)
    req = ChatRequest(prompt="follow", model="muse-chat", timeout=5.0, first_token_timeout=2.0)
    chunks = [snap async for snap in drv._poll_reply(tab, base, req)]
    assert chunks[-1] == "NEW REPLY"
    assert all("OLD" not in c for c in chunks)
    await drv._checkin(tab)


async def test_failed_stream_evicts_hot_page_so_retry_starts_fresh(fast_driver, monkeypatch):
    """A 504 timeout during chat_stream must evict hot_pages[hint] so OpenCode retries
    on a clean fresh thread instead of looping forever on the poisoned thread."""
    drv, _ = fast_driver
    acc = Account(id="a6", cookies={"hatch_sess": "x"})
    tab = await drv._checkout(acc)
    t1 = message_turns([{"role": "user", "content": "turn 1"}])
    req1 = ChatRequest(prompt="FULL-1", model="muse-chat", conversation_hint="k:stuck", turns=t1)
    drv._save_hot(tab, acc, req1, "https://muse.ai/thread/stuck-thread")
    await drv._checkin(tab)

    assert "k:stuck" in acc.meta["hot_pages"]

    async def fake_begin(account: Account, req: ChatRequest):
        t = await drv._checkout(account)
        return t, {"agentCount": 4, "lastMessageId": "assistant-msg-4", "lastText": "prev"}

    async def timeout_poll(t: _Tab, base: dict[str, Any], req: ChatRequest):
        raise UpstreamTimeout("no first token from assistant")
        yield ""  # pragma: no cover

    monkeypatch.setattr(drv, "_begin_chat", fake_begin)
    monkeypatch.setattr(drv, "_poll_reply", timeout_poll)

    t2 = message_turns([
        {"role": "user", "content": "turn 1"},
        {"role": "assistant", "content": "ok"},
        {"role": "user", "content": "turn 2"},
    ])
    req2 = ChatRequest(prompt="FULL-2", model="muse-chat", conversation_hint="k:stuck", turns=t2)
    with pytest.raises(UpstreamTimeout):
        _ = [delta async for delta in drv.chat_stream(acc, req2)]

    assert "k:stuck" not in acc.meta.get("hot_pages", {})
    assert acc.meta.get("hot_page") is None


def test_tools_prompt_folded_into_system_instructions_with_tool_result_label():
    tools = [{
        "type": "function",
        "function": {"name": "read", "description": "Read a file"},
    }]
    flat = flatten_messages([
        {"role": "system", "content": "Base harness rules."},
        {"role": "user", "content": "Olá, Muse!"},
    ], tools=tools)
    assert flat.text.startswith("<system_instructions>\n")
    sys_part, body = flat.text.split("</system_instructions>", 1)
    assert "[Available Tools]" in sys_part
    assert "[Tool Calling Instructions]" in sys_part
    assert "`[Tool Result]`" in sys_part
    assert "[System]" not in body
    assert "[User]\nOlá, Muse!" in body


async def test_open_saved_waits_for_hydration_and_loaded_history_before_returning(
    fast_driver, monkeypatch,
):
    drv, _ = fast_driver
    acc = Account(id="a7", cookies={"hatch_sess": "x"})

    class _ReopenSession(_FakeSession):
        def __init__(self, steps: list[tuple[dict[str, Any], dict[str, Any]]]) -> None:
            super().__init__()
            self.steps = steps
            self.calls = 0

        async def evaluate(self, script: str, timeout: float | None = None) -> Any:
            if script == "location.href":
                return self.href
            if "path: location.pathname" in script:
                idx = min(self.calls, len(self.steps) - 1)
                self.calls += 1
                return self.steps[idx][0]
            if "agentCount" in script:
                idx = min(max(self.calls - 1, 0), len(self.steps) - 1)
                return self.steps[idx][1]
            return {}

    def _steps(agent_count: int) -> list[tuple[dict[str, Any], dict[str, Any]]]:
        not_ready = {"ready": False, "hasInput": True, "path": "/thread/t1", "head": ""}
        ready_page = {"ready": True, "hasInput": True, "path": "/thread/t1", "head": ""}
        return [
            (not_ready, {"agentCount": 0, "lastMessageId": "", "lastText": "", "generating": False, "tail": ""}),
            (ready_page, {"agentCount": 0, "lastMessageId": "", "lastText": "", "generating": False, "tail": ""}),
            (ready_page, {"agentCount": agent_count, "lastMessageId": "msg-7", "lastText": "", "generating": False, "tail": ""}),
            (ready_page, {"agentCount": agent_count, "lastMessageId": "msg-7", "lastText": "OLD REPLY", "generating": False, "tail": ""}),
        ]

    # Scenario A: known last_message_id returns once hydration + msg-7 text render
    sess_a = _ReopenSession(_steps(3))
    tab_a = _Tab(acc.id, "ctx", "ta", sess_a)  # type: ignore[arg-type]
    tab_a.thread_url = "https://muse.ai/thread/t1"
    tab_a.last_message_id = "msg-7"
    await drv._open_saved(tab_a)
    assert sess_a.calls == 4

    # Scenario B: without last_message_id, waits 2 extra stability polls after text renders
    sess_b = _ReopenSession(_steps(3))
    tab_b = _Tab(acc.id, "ctx", "tb", sess_b)  # type: ignore[arg-type]
    tab_b.thread_url = "https://muse.ai/thread/t1"
    await drv._open_saved(tab_b)
    assert sess_b.calls == 6

    # Scenario C: reopened thread at hot_bubble_limit fails fast so caller rolls over
    sess_c = _ReopenSession([_steps(4)[-1]])
    tab_c = _Tab(acc.id, "ctx", "tc", sess_c)  # type: ignore[arg-type]
    tab_c.thread_url = "https://muse.ai/thread/t1"
    with pytest.raises(UpstreamTimeout, match="blocked or full"):
        await drv._open_saved(tab_c)
    assert sess_c.calls == 1


def test_is_new_reply_rejects_same_message_id_even_if_agent_count_grows():
    assert BrowserDriver._is_new_reply({"agentCount": 7, "lastMessageId": "msg-4"}, 4, "msg-4") is False
    assert BrowserDriver._is_new_reply({"agentCount": 4, "lastMessageId": "msg-5"}, 4, "msg-4") is True
    assert BrowserDriver._is_new_reply({"agentCount": 5, "lastMessageId": ""}, 4, "msg-4") is True


async def test_poll_reply_uses_tab_last_message_id_and_persists_new_id(fast_driver, monkeypatch):
    drv, _ = fast_driver
    acc = Account(id="a8", cookies={"hatch_sess": "x"})
    tab = await drv._checkout(acc)
    tab.last_message_id = "msg-old"

    base = {"agentCount": 0, "lastMessageId": "", "lastText": ""}
    snapshots = iter([
        {"agentCount": 7, "lastMessageId": "msg-old", "lastText": "STALE OLD REPLY", "generating": False},
        {"agentCount": 7, "lastMessageId": "msg-old", "lastText": "STALE OLD REPLY", "generating": False},
        {"agentCount": 8, "lastMessageId": "msg-new", "lastText": "FRESH REPLY", "generating": False},
    ])
    last_snap = {"agentCount": 8, "lastMessageId": "msg-new", "lastText": "FRESH REPLY", "generating": False}

    async def fake_state(t: _Tab) -> dict[str, Any]:
        return next(snapshots, last_snap)

    monkeypatch.setattr(drv, "_state", fake_state)
    req = ChatRequest(prompt="follow", model="muse-chat", timeout=5.0, first_token_timeout=2.0)
    chunks = [snap async for snap in drv._poll_reply(tab, base, req)]
    assert chunks[-1] == "FRESH REPLY"
    assert all("STALE" not in c for c in chunks)
    assert tab.last_message_id == "msg-new"

    req_hot = ChatRequest(
        prompt="follow", model="muse-chat", conversation_hint="k:persist",
        turns=message_turns([{"role": "user", "content": "hi"}]),
    )
    drv._save_hot(tab, acc, req_hot, "https://muse.ai/thread/t-persist")
    await drv._checkin(tab)

    restored = await drv._checkout(acc, prefer=lambda t: not t.has_state)
    drv._forget(restored)
    drv._load_hot(restored, acc, "k:persist")
    assert restored.last_message_id == "msg-new"
    await drv._checkin(restored)


async def test_send_falls_back_and_fails_when_click_does_not_clear_input(fast_driver, monkeypatch):
    import muse2api.drivers.browser.driver as mod

    drv, _ = fast_driver
    acc = Account(id="a9", cookies={"hatch_sess": "x"})
    clock = itertools.count(1.0, 0.5)
    monkeypatch.setattr(mod.time, "monotonic", lambda: next(clock))

    class _StuckSendSession(_FakeSession):
        def __init__(self) -> None:
            super().__init__()
            self.keys: list[str] = []

        async def send(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
            if method == "Input.dispatchKeyEvent" and params:
                self.keys.append(str(params.get("key") or ""))
            return await super().send(method, params)

        async def evaluate(self, script: str, timeout: float | None = None) -> Any:
            if "no-input" in script:
                return {"ok": True, "len": 5}
            if "return 'missing'" in script:
                return "clicked"
            if script == dom.INPUT_EMPTY:
                return False
            return {}

    sess = _StuckSendSession()
    tab = _Tab(acc.id, "ctx", "t-stuck", sess)  # type: ignore[arg-type]
    with pytest.raises(UpstreamError, match="did not submit"):
        await drv._send(tab, "hello")
    assert "Enter" in sess.keys


async def test_fallback_tab_evicts_least_recently_used_tab(tmp_path, monkeypatch):
    import muse2api.drivers.browser.driver as mod

    clock = itertools.count(10.0, 1.0)
    monkeypatch.setattr(mod.time, "monotonic", lambda: next(clock))

    drv = BrowserDriver(Settings(
        _env_file=None,  # type: ignore[call-arg]
        data_dir=tmp_path,
        account_max_concurrency=2,
        warm_threads=0,
    ))
    ids = itertools.count()

    async def fake_open(account: Account) -> _Tab:
        return _Tab(account.id, "ctx", f"t{next(ids)}", _FakeSession())  # type: ignore[arg-type]

    monkeypatch.setattr(drv, "_open_tab", fake_open)
    acc = Account(id="a10", cookies={"hatch_sess": "x"})

    t1 = await drv._checkout(acc)
    t2 = await drv._checkout(acc)
    t1.hint, t1.turns = "h1", [("user", "1")]
    t2.hint, t2.turns = "h2", [("user", "2")]
    await drv._checkin(t2)  # older last_used_at
    await drv._checkin(t1)  # newer last_used_at

    # Re-touch t1 so t2 stays strictly older (LRU)
    got_t1 = await drv._checkout(acc, prefer=lambda t: t.has_state and t.hint == "h1")
    assert got_t1 is t1
    await drv._checkin(got_t1)

    # New conversation "h3" cannot open a 3rd tab; must evict LRU (t2), keeping t1
    evicted = await drv._checkout(acc, prefer=lambda t: t.has_state and t.hint == "h3")
    assert evicted is t2
    await drv._checkin(evicted)


async def _noop() -> None:
    return None


async def _const(value: Any) -> Any:
    return value


async def _append(target: list[str], value: str) -> None:
    target.append(value)
