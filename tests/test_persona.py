"""Tests for persona reinforcement configuration, prompt prefixing, and API routing."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from muse2api.accounts.model import Account
from muse2api.app import create_app
from muse2api.config import Settings, get_settings
from muse2api.core.prompt import flatten_messages, followup_text, message_turns, persona_prefix
from muse2api.drivers.base import ChatRequest, DriverCapabilities, MuseDriver


class _CapturingDriver(MuseDriver):
    name = "capturing"
    requires_account = False
    capabilities = DriverCapabilities(chat=True)

    def __init__(self) -> None:
        self.requests: list[ChatRequest] = []

    async def chat_stream(self, account: Account, req: ChatRequest) -> AsyncIterator[str]:  # noqa: ARG002
        self.requests.append(req)
        yield "ok"


def _make_settings(tmp_path: Path, **overrides: object) -> Settings:
    return Settings(
        _env_file=None,  # type: ignore[call-arg]
        data_dir=tmp_path / "data",
        api_key="test-key",
        admin_key="admin-key",
        driver="mock",
        **overrides,  # type: ignore[arg-type]
    )


def test_persona_prefix_defaults_empty(tmp_path: Path) -> None:
    s = _make_settings(tmp_path)
    assert s.persona_prompt == ""
    assert s.persona_file is None
    assert persona_prefix(s) == ""


def test_blank_persona_file_env_is_unset(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MUSE2API_PERSONA_FILE", "   ")
    s = _make_settings(tmp_path)
    assert s.persona_file is None
    assert persona_prefix(s) == ""


def test_persona_prefix_inline_overrides_file(tmp_path: Path) -> None:
    persona_path = tmp_path / "persona.md"
    persona_path.write_text("From file", encoding="utf-8")
    s = _make_settings(tmp_path, persona_prompt="  Inline Muse  ", persona_file=persona_path)
    assert persona_prefix(s) == "Inline Muse"


def test_persona_prefix_reads_utf8_file(tmp_path: Path) -> None:
    persona_path = tmp_path / "persona.md"
    persona_path.write_text("\nVocê é o Muse.\n", encoding="utf-8")
    s = _make_settings(tmp_path, persona_file=persona_path)
    assert persona_prefix(s) == "Você é o Muse."


def test_persona_prefix_missing_file_logs_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    missing = tmp_path / "missing-persona.md"
    s = _make_settings(tmp_path, persona_file=missing)
    with caplog.at_level(logging.WARNING):
        result = persona_prefix(s)
    assert result == ""
    assert "MUSE2API_PERSONA_FILE" in caplog.text


def test_persona_prefix_no_args_reads_cached_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    get_settings.cache_clear()
    try:
        monkeypatch.setenv("MUSE2API_DATA_DIR", str(tmp_path / "data"))
        monkeypatch.setenv("MUSE2API_PERSONA_PROMPT", "Muse via env")
        assert persona_prefix() == "Muse via env"
    finally:
        get_settings.cache_clear()


def test_shipped_muse_persona_file_valid(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parent.parent
    persona_path = repo_root / "prompts" / "muse_persona.md"
    assert persona_path.is_file()
    s = _make_settings(tmp_path, persona_file=persona_path)
    text = persona_prefix(s)
    assert "Muse" in text
    assert "<tool_call>" in text
    assert "[Tool Result]" in text
    assert "português do Brasil" in text
    assert "staging" in text.lower()
    assert "\u2014" not in text


def test_flatten_messages_prepends_persona_before_system_instructions() -> None:
    persona = "Você é o Muse, assistente em português do Brasil."
    messages = [
        {"role": "system", "content": "Base harness rules."},
        {
            "role": "user",
            "content": (
                "<openbot-developer-instructions>\nDeveloper block.\n</openbot-developer-instructions>\n"
                "Verifique a fila."
            ),
        },
    ]
    tools = [{"type": "function", "function": {"name": "read", "description": "Read a file"}}]

    flat = flatten_messages(messages, tools=tools, persona=persona)

    assert flat.text.startswith(f"{persona}\n\n<system_instructions>\n")
    assert flat.text.count(persona) == 1
    sys_block, body = flat.text.split("</system_instructions>", 1)
    assert "Base harness rules." in sys_block
    assert "<openbot-developer-instructions>\nDeveloper block.\n</openbot-developer-instructions>" in sys_block
    assert "[Available Tools]" in sys_block
    assert "Verifique a fila." in body


def test_flatten_messages_lone_user_and_system_only_with_persona() -> None:
    persona = "Muse Persona"
    lone = flatten_messages([{"role": "user", "content": "Oi"}], persona=persona)
    assert lone.text == "Muse Persona\n\nOi"

    sys_only = flatten_messages([{"role": "system", "content": "Keep rules"}], persona=persona)
    assert sys_only.text == "Muse Persona\n\n<system_instructions>\nKeep rules\n</system_instructions>"


def test_flatten_messages_empty_stays_empty_with_persona() -> None:
    flat = flatten_messages([{"role": "user", "content": "   "}], persona="Muse Persona")
    assert flat.text == ""
    assert flat.images == []


def test_flatten_messages_persona_idempotent() -> None:
    persona = "Muse SOUL"
    flat = flatten_messages(
        [
            {"role": "system", "content": f"{persona}\nExtra system rule"},
            {"role": "user", "content": "Olá"},
        ],
        persona=persona,
    )
    assert flat.text.count(persona) == 1
    assert flat.text.startswith("<system_instructions>\n")


def test_followup_turns_do_not_reinject_persona(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    get_settings.cache_clear()
    try:
        monkeypatch.setenv("MUSE2API_DATA_DIR", str(tmp_path / "data"))
        monkeypatch.setenv("MUSE2API_PERSONA_PROMPT", "Muse Persona")
        t1 = message_turns([
            {"role": "system", "content": "Sys"},
            {"role": "user", "content": "Turn 1"},
        ])
        t2 = message_turns([
            {"role": "system", "content": "Sys"},
            {"role": "user", "content": "Turn 1"},
            {"role": "assistant", "content": "Reply 1"},
            {"role": "user", "content": "Turn 2"},
        ])
        assert all("Muse Persona" not in text for _, text in t1)
        follow = followup_text(t1, t2)
        assert follow == "Turn 2"
    finally:
        get_settings.cache_clear()


def test_chat_completions_prepends_persona_prompt_and_file(tmp_path: Path) -> None:
    driver_inline = _CapturingDriver()
    s_inline = _make_settings(tmp_path / "inline", persona_prompt="Muse Inline")
    with TestClient(create_app(s_inline, driver_inline)) as client:
        r = client.post(
            "/v1/chat/completions",
            headers={"Authorization": "Bearer test-key"},
            json={
                "model": "muse-chat",
                "messages": [
                    {"role": "system", "content": "SYS-A"},
                    {"role": "user", "content": "Olá"},
                ],
            },
        )
    assert r.status_code == 200
    assert driver_inline.requests[0].prompt == (
        "Muse Inline\n\n<system_instructions>\nSYS-A\n</system_instructions>\n\nOlá"
    )

    pfile = tmp_path / "persona.md"
    pfile.write_text("Muse File Persona", encoding="utf-8")
    driver_file = _CapturingDriver()
    s_file = _make_settings(tmp_path / "file", persona_file=pfile)
    with TestClient(create_app(s_file, driver_file)) as client:
        r2 = client.post(
            "/v1/chat/completions",
            headers={"Authorization": "Bearer test-key"},
            json={
                "model": "muse-chat",
                "messages": [
                    {"role": "system", "content": "SYS-B"},
                    {"role": "user", "content": "Tudo bem?"},
                ],
            },
        )
    assert r2.status_code == 200
    assert driver_file.requests[0].prompt == (
        "Muse File Persona\n\n<system_instructions>\nSYS-B\n</system_instructions>\n\nTudo bem?"
    )


def test_responses_prepends_persona_before_instructions(tmp_path: Path) -> None:
    driver = _CapturingDriver()
    s = _make_settings(tmp_path, persona_prompt="Muse Resp")
    with TestClient(create_app(s, driver)) as client:
        r = client.post(
            "/v1/responses",
            headers={"Authorization": "Bearer test-key"},
            json={
                "model": "muse-chat",
                "instructions": "SYS-RESP",
                "input": "Oi",
            },
        )
    assert r.status_code == 200
    assert driver.requests[0].prompt == (
        "Muse Resp\n\n<system_instructions>\nSYS-RESP\n</system_instructions>\n\nOi"
    )


def test_chat_completions_empty_message_still_400_with_persona(tmp_path: Path) -> None:
    driver = _CapturingDriver()
    s = _make_settings(tmp_path, persona_prompt="Muse Inline")
    with TestClient(create_app(s, driver)) as client:
        r = client.post(
            "/v1/chat/completions",
            headers={"Authorization": "Bearer test-key"},
            json={
                "model": "muse-chat",
                "messages": [{"role": "user", "content": "   "}],
            },
        )
    assert r.status_code == 400
    assert driver.requests == []
