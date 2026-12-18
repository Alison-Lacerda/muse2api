"""Emulated tool calling and workspace grounding for muse2api (milestone C3).

muse.ai has no native function calling. This module:
1. Formats OpenAPI / OpenAI tool definitions into clear system prompts for Muse.
2. Formats multi-turn tool history (assistant tool calls and tool responses).
3. Parses tool calls from Muse output (XML <tool_call>, markdown ```json, or bare JSON).
4. Automatically attaches local git and workspace grounding when relevant.
5. Synthesizes tool calls if Muse inadvertently outputs a web-chat refusal for an executable task.
6. Sanitizes web-chat disclaimers from responses.
"""

from __future__ import annotations

import json
import logging
import re
import uuid
from bisect import bisect_left
from typing import Any, TypeAlias, cast

log = logging.getLogger(__name__)

_DICT_STR_ANY: TypeAlias = dict[str, Any]
_LIST_ANY: TypeAlias = list[Any]

_TOOL_ALIASES = {
    "bash": "terminal",
    "sh": "terminal",
    "shell": "terminal",
    "exec": "terminal",
    "cmd": "terminal",
    "run": "terminal",
    "read": "read_file",
    "cat": "read_file",
    "write": "write_file",
}

_XML_OPEN = "<tool_call>"
_XML_CLOSE = "</tool_call>"
_BACKTICK_RUN_RE = re.compile(r"`{3,}")
_FENCE_OPEN_RE = re.compile(r"(`{3,})([A-Za-z0-9_+-]*)[ \t]*\r?\n?")
_INLINE_CODE_RE = re.compile(r"(?<!`)`[ \t]*(?:json\b[ \t]*)?(\{[^\n`]*\})`(?!`)")
_INLINE_LANG_JSON_RE = re.compile(r"(?m)^[ \t]*json[ \t]+(\{.*\})[ \t]*$")
# muse.ai renders code block language headers as a separate line before the fence.
_STRAY_LANG_LABEL_RE = re.compile(r"(?:^|\n)[ \t]*(?:json|xml)[ \t]*\n*\Z", re.IGNORECASE)


def _format_tool_lines(tool: dict[str, Any]) -> list[str]:
    """Render the prompt lines for a single tool definition."""
    raw_fn = tool.get("function")
    fn = cast(_DICT_STR_ANY, raw_fn if isinstance(raw_fn, dict) else tool)
    params_raw = fn.get("parameters")
    params = cast(_DICT_STR_ANY, params_raw if isinstance(params_raw, dict) else {})
    props_raw = params.get("properties")
    props = cast(_DICT_STR_ANY, props_raw if isinstance(props_raw, dict) else {})
    req_raw: Any = params.get("required", [])
    req_list: list[Any] = []
    if isinstance(req_raw, list):
        req_list = cast(_LIST_ANY, req_raw)

    lines = [f"- Tool: `{fn.get('name', '')}`"]
    desc = fn.get("description", "")
    if desc:
        lines.append(f"  Description: {desc}")
    if not props:
        return lines

    lines.append("  Parameters:")
    for p_name, p_spec in props.items():
        spec = cast(_DICT_STR_ANY, p_spec) if isinstance(p_spec, dict) else {}
        ptype = spec.get("type", "any")
        pdesc = spec.get("description", "")
        req_tag = " (required)" if p_name in req_list else ""
        lines.append(f"    * {p_name} ({ptype}{req_tag}): {pdesc}")
    return lines


def format_tools_prompt(tools: list[dict[str, Any]]) -> str:
    """Format OpenAI tool definitions into prompt instructions for muse."""
    if not tools:
        return ""

    lines = [
        "[Available Tools]",
        "",
        "Tools available to invoke:",
        "",
    ]

    for t in tools:
        lines.extend(_format_tool_lines(t))
        lines.append("")

    lines.extend([
        "[Tool Calling Instructions]",
        "When a tool is needed to answer the user:",
        ("1. Invoke an available client tool rather than guessing its result. "
         "NEVER run your own internal cloud/web VM sandbox tools to read files, run shell "
         "commands, or execute code: your internal VM is NOT the user's machine."),
        "2. To invoke a tool on the user's host, output a literal tool call block in EXACTLY this format:",
        "<tool_call>",
        '{"name": "<tool_name>", "arguments": {<arguments>}}',
        "</tool_call>",
        "3. You can also format as a JSON code block:",
        "```json",
        '{"tool_calls": [{"name": "<tool_name>", "arguments": {<arguments>}}]}',
        "```",
        ("4. The client runs the tool on the user's host and returns its output in a `[Tool Result]` "
         "block (with `[Tool Output (<tool>)]`); base your answer on that output."),
        "5. When all needed information is already in context, answer directly.",
    ])
    return "\n".join(lines)


def _normalize_tool_name(name: str, available_tools: list[str] | None) -> str | None:
    """Map tool name aliases (e.g. bash -> terminal) or check validity."""
    if not name:
        return None
    if not available_tools:
        return name

    names_map = {t.lower(): t for t in available_tools}
    low = name.lower()
    if low in names_map:
        return names_map[low]
    alias = _TOOL_ALIASES.get(low)
    if alias is not None and alias.lower() in names_map:
        return names_map[alias.lower()]
    return None


def _safe_json_loads(text: str) -> Any | None:
    """Parse JSON without raising; returns None on malformed input."""
    try:
        return json.loads(text)
    except (ValueError, TypeError):
        return None


def _build_call_entry(
    name: str, args: Any, available_tools: list[str] | None,
) -> dict[str, Any] | None:
    """Build an OpenAI-style tool-call entry, or None when the tool is unknown."""
    norm_name = _normalize_tool_name(name, available_tools)
    if not norm_name:
        return None

    if isinstance(args, dict):
        args_str = json.dumps(args, ensure_ascii=False)
    elif isinstance(args, str):
        args_str = args
    else:
        args_str = json.dumps(args or {})

    return {
        "id": f"call_{uuid.uuid4().hex[:16]}",
        "type": "function",
        "function": {
            "name": norm_name,
            "arguments": args_str,
        },
    }


def _single_tool_entry(payload: dict[str, Any]) -> list[dict[str, Any]] | None:
    """A bare {name, arguments} payload, or None when it carries tool_calls."""
    raw_calls = payload.get("tool_calls")
    if isinstance(raw_calls, list) or "name" not in payload:
        return None
    args: Any = payload.get("arguments", payload.get("parameters", {}))
    return [{"name": payload["name"], "arguments": args}]


def _entry_from_item(tc: Any) -> dict[str, Any] | None:
    """Normalize one tool-call item; None when it is not usable."""
    if not isinstance(tc, dict) or "name" not in tc:
        return None
    t = cast(_DICT_STR_ANY, tc)
    return {
        "name": t["name"],
        "arguments": t.get("arguments", t.get("parameters", {})),
    }


def _tool_list_items(data: Any) -> list[Any]:
    """Coerce a payload into a list of tool-call items."""
    if isinstance(data, list):
        return cast(_LIST_ANY, data)
    if not isinstance(data, dict):
        return []
    payload = cast(_DICT_STR_ANY, data)
    raw_calls = payload.get("tool_calls")
    return cast(_LIST_ANY, raw_calls) if isinstance(raw_calls, list) else []


def _tool_entries(data: Any) -> list[dict[str, Any]]:
    """Normalize a parsed JSON payload into a list of {name, arguments} entries."""
    if isinstance(data, dict):
        single = _single_tool_entry(cast(_DICT_STR_ANY, data))
        if single is not None:
            return single
    return [
        entry
        for entry in (_entry_from_item(tc) for tc in _tool_list_items(data))
        if entry is not None
    ]


def _calls_from_payload(
    data: Any, available_tools: list[str] | None,
) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []
    for tc in _tool_entries(data):
        c = _build_call_entry(tc.get("name", ""), tc.get("arguments", {}), available_tools)
        if c:
            calls.append(c)
    return calls


def _xml_blocks(text: str) -> list[tuple[int, int]]:
    """Non-overlapping spans of ``<tool_call>...</tool_call>`` blocks.

    Deterministic linear scan (``str.find``) instead of a lazy-DOTALL regex,
    which is O(n^2) on input with many unclosed tags (backtracking).
    """
    spans: list[tuple[int, int]] = []
    pos = 0
    while True:
        start = text.find(_XML_OPEN, pos)
        if start < 0:
            break
        end = text.find(_XML_CLOSE, start + len(_XML_OPEN))
        if end < 0:
            break
        spans.append((start, end + len(_XML_CLOSE)))
        pos = spans[-1][1]
    return spans


def _index_backtick_runs(
    text: str,
) -> tuple[dict[int, list[tuple[int, int]]], dict[int, list[int]]]:
    """Pre-index all >=3 backtick runs by length in one linear scan."""
    runs_by_len: dict[int, list[tuple[int, int]]] = {}
    starts_by_len: dict[int, list[int]] = {}
    for m in _BACKTICK_RUN_RE.finditer(text):
        n = m.end() - m.start()
        runs_by_len.setdefault(n, []).append((m.start(), m.end()))
        starts_by_len.setdefault(n, []).append(m.start())
    return runs_by_len, starts_by_len


def _scan_fences(
    text: str,
    available_tools: list[str] | None,
) -> tuple[list[tuple[int, int, list[dict[str, Any]], bool]], list[tuple[int, int]]]:
    """Scan variable-length fenced blocks in O(n log n); return (tool_spans, closed_fences)."""
    runs_by_len, starts_by_len = _index_backtick_runs(text)
    if not runs_by_len:
        return [], []
    tool_spans: list[tuple[int, int, list[dict[str, Any]], bool]] = []
    closed_fences: list[tuple[int, int]] = []
    pos = 0
    while (opener := _FENCE_OPEN_RE.search(text, pos)) is not None:
        fence, lang = opener.group(1), opener.group(2).lower()
        body_start = opener.end()
        n = len(fence)
        starts = starts_by_len.get(n)
        if not starts:
            pos = body_start
            continue
        idx = bisect_left(starts, body_start)
        if idx >= len(starts):
            pos = body_start
            continue
        close_start, close_end = runs_by_len[n][idx]
        closed_fences.append((opener.start(), close_end))
        body = text[body_start:close_start].strip()
        if lang in ("", "json", "tool_call", "xml") and body.startswith(("{", "[")):
            payload = _safe_json_loads(body)
            if payload is not None:
                calls = _calls_from_payload(payload, available_tools)
                if calls:
                    tool_spans.append((opener.start(), close_end, calls, True))
        pos = close_end
    return tool_spans, closed_fences


def _merge_intervals(intervals: list[tuple[int, int]]) -> list[tuple[int, int]]:
    if not intervals:
        return []
    ordered = sorted(intervals)
    merged: list[tuple[int, int]] = [ordered[0]]
    for start, end in ordered[1:]:
        prev_s, prev_e = merged[-1]
        if start <= prev_e:
            merged[-1] = (prev_s, max(prev_e, end))
        else:
            merged.append((start, end))
    return merged


def _overlaps(
    start: int,
    end: int,
    merged: list[tuple[int, int]],
    merged_starts: list[int],
) -> bool:
    if not merged:
        return False
    i = bisect_left(merged_starts, end) - 1
    return i >= 0 and merged[i][1] > start


def _inline_spans(
    text: str,
    available_tools: list[str] | None,
    excluded: list[tuple[int, int]],
) -> list[tuple[int, int, list[dict[str, Any]], bool]]:
    """One-line inline code `` `json {...}` `` or bare ``json {...}`` outside closed blocks."""
    merged = _merge_intervals(excluded)
    merged_starts = [s for s, _ in merged]
    spans: list[tuple[int, int, list[dict[str, Any]], bool]] = []
    for pattern in (_INLINE_CODE_RE, _INLINE_LANG_JSON_RE):
        for match in pattern.finditer(text):
            if _overlaps(match.start(), match.end(), merged, merged_starts):
                continue
            payload = _safe_json_loads(match.group(1).strip())
            if payload is None:
                continue
            calls = _calls_from_payload(payload, available_tools)
            if calls:
                spans.append((match.start(), match.end(), calls, False))
    return spans


def _xml_content(text: str, start: int, end: int) -> str:
    return text[start + len(_XML_OPEN):end - len(_XML_CLOSE)].strip()


def _extract_from_blocks(
    text: str, available_tools: list[str] | None,
) -> tuple[list[dict[str, Any]] | None, str | None] | None:
    """Parse XML <tool_call>, fenced JSON, and inline JSON blocks in document order."""
    # Entries: (start, end, calls, strip_stray_lang_label)
    candidates: list[tuple[int, int, list[dict[str, Any]], bool]] = []
    xml_spans = _xml_blocks(text)
    for start, end in xml_spans:
        inner = _xml_content(text, start, end)
        payload = _safe_json_loads(inner)
        if payload is not None:
            calls = _calls_from_payload(payload, available_tools)
        else:
            inner_fences, _ = _scan_fences(inner, available_tools)
            calls = [c for _, _, f_calls, _ in inner_fences for c in f_calls]
        candidates.append((start, end, calls, False))
    fence_tool_spans, closed_fences = _scan_fences(text, available_tools)
    candidates.extend(fence_tool_spans)
    candidates.extend(_inline_spans(text, available_tools, xml_spans + closed_fences))
    if not candidates:
        return None

    # Sort by start offset (earlier span wins; on tie prefer longer fenced/xml span).
    candidates.sort(key=lambda item: (item[0], -(item[1] - item[0])))
    calls: list[dict[str, Any]] = []
    remaining_parts: list[str] = []
    prev = 0
    for start, end, span_calls, strip_label in candidates:
        if start < prev:
            continue
        calls.extend(span_calls)
        segment = text[prev:start]
        if strip_label:
            segment = _STRAY_LANG_LABEL_RE.sub("", segment)
        remaining_parts.append(segment)
        prev = end
    remaining_parts.append(text[prev:])
    if not calls:
        return None
    remaining = "".join(remaining_parts).strip()
    return calls, remaining or None


def _bare_json_calls(
    text: str, available_tools: list[str] | None,
) -> list[dict[str, Any]] | None:
    """Tool calls from a top-level JSON object, or None when not one."""
    stripped = text.strip()
    if not (stripped.startswith("{") and stripped.endswith("}")):
        return None
    payload = _safe_json_loads(stripped)
    if payload is None:
        return None
    calls = _calls_from_payload(payload, available_tools)
    return calls or None


def extract_tool_calls(
    text: str,
    available_tools: list[str] | None = None,
    user_query: str = "",
) -> tuple[list[dict[str, Any]] | None, str | None]:
    """Parse tool calls from model output."""
    if not text:
        return None, text

    found = _extract_from_blocks(text, available_tools)
    if found is not None:
        return found

    calls = _bare_json_calls(text, available_tools)
    if calls:
        return calls, None

    return None, text
