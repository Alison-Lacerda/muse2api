"""Browser driver: operates the muse.ai web client in headless Chromium over CDP.

Design notes
------------
* One Chromium process; each account gets its own *browser context* (isolated
  cookie jar), so switching accounts never requires clearing cookies.
* One tab per account, reused across requests. Per-account serialisation is
  guaranteed by the account pool (``MUSE2API_ACCOUNT_MAX_CONCURRENCY=1``).
* A follow-up from the same user stays on that tab when the new ``messages``
  continue the conversation already on the page. Anything else opens a fresh
  thread, so two users never share a page.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import logging
import os
import subprocess
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any, Literal, cast
from urllib.parse import urlsplit

from ...accounts.model import Account
from ...config import Settings
from ...core.prompt import followup_text, turn_hashes
from ...errors import (
    Muse2APIError,
    UpstreamAuthError,
    UpstreamError,
    UpstreamQuotaError,
    UpstreamRefused,
    UpstreamTimeout,
)
from ...upstream import muse
from ..base import (
    ChatRequest,
    DriverCapabilities,
    ImageRequest,
    InputImage,
    MediaResult,
    MuseDriver,
    ProgressCallback,
    SessionInfo,
    VideoRequest,
)
from . import dom, html_markdown
from .cdp import CDPError, CDPSession
from .chromium import ChromiumProcess, blocked_url_patterns, find_chromium
from .html_markdown import html_to_markdown

log = logging.getLogger(__name__)

# Opt-in per-request tracing (MUSE2API_DEBUG_PROMPT=1): which thread a request
# went to (new or reused), the full prompt as sent, the fill length the page
# reported, and the bubble counts/index the reply was read from. Prompts are
# user content already in transit; credentials are never logged.
_DEBUG_PROMPT = os.environ.get("MUSE2API_DEBUG_PROMPT", "") not in ("", "0")


def _prompt_debug(message: str) -> None:
    if _DEBUG_PROMPT:
        log.info("prompt-debug %s", message)


POLL_INTERVAL = 0.15
STABLE_POLLS_DONE = 4
STABLE_POLLS_FORCE = 40
# Past this many assistant bubbles the page gets slow and a new thread is cheaper.
HOT_BUBBLE_LIMIT = 16
MAX_HOT_PAGES = 30
# A new thread often shows "Connecting..." for 10-30s and then answers normally.
STALL_GIVE_UP = 45.0
QUOTA_CACHE_SECONDS = 1800.0


def quota_cache_seconds() -> float:
    """``MUSE2API_QUOTA_CACHE_S`` (read here: config.py has no knob for it)."""
    try:
        return max(0.0, float(os.environ.get("MUSE2API_QUOTA_CACHE_S", QUOTA_CACHE_SECONDS)))
    except ValueError:
        return QUOTA_CACHE_SECONDS


class AccountBusy(Muse2APIError):
    """Every tab of the account is serving a request; a quota read never takes one over."""

    status_code = 409
    error_type = "server_error"
    code = "account_busy"


def is_thread_url(url: str) -> bool:
    """A real muse conversation, not the empty "new thread" page."""
    path = urlsplit(url).path.rstrip("/")
    return path.startswith("/thread/") and path != "/thread/new"


def _common_prefix(a: str, b: str) -> str:
    limit = min(len(a), len(b))
    i = 0
    while i < limit and a[i] == b[i]:
        i += 1
    return a[:i]


class SnapshotDeltas:
    """Turn cumulative page snapshots into append-only stream deltas.

    The page's reply text is not prefix-stable while it grows (a closing
    code fence or ``**`` marker moves as lines are added), so a delta taken
    straight from one snapshot can contradict the next. Only the prefix two
    consecutive snapshots agree on is stable enough to send, and only when
    it extends what the client already received (``sent``): a delta is
    never emitted that is not an extension of ``sent``, so joining the
    deltas can never duplicate or garble text. ``finish`` flushes the
    remainder once the reply is final, or returns ``None`` when the final
    text diverges from ``sent`` (the difference cannot be retracted).
    """

    def __init__(self) -> None:
        self.sent = ""
        self._previous = ""

    def feed(self, current: str) -> str:
        stable = _common_prefix(self._previous, current)
        self._previous = current
        if len(stable) > len(self.sent) and stable.startswith(self.sent):
            delta = stable[len(self.sent):]
            self.sent = stable
            return delta
        return ""

    def finish(self, final: str) -> str | None:
        if final.startswith(self.sent):
            delta = final[len(self.sent):]
            self.sent = final
            return delta
        return None


@dataclass
class Tab:
    account_id: str
    context_id: str
    target_id: str
    session: CDPSession
    hint: str | None = None
    turns: list[tuple[str, str]] = field(default_factory=list[tuple[str, str]])
    turn_hashes: list[tuple[str, str]] = field(default_factory=list[tuple[str, str]])
    image_count: int = 0
    thread_url: str = ""
    last_message_id: str = ""
    last_used_at: float = 0.0
    quota_note: str = ""
    """Last ignored quota-hint snippet, so a page polled every 0.6s logs it once."""
    warm: bool = False
    """The page shows a started thread holding only the warm-up exchange."""
    busy: bool = False
    stale: bool = False
    """Cookies were renewed; close this tab once it is idle."""
    closed: bool = False

    @property
    def has_state(self) -> bool:
        return bool(self.turns or self.turn_hashes or self.thread_url)


_Tab = Tab

_DRIVER_PATH = Path(__file__).resolve()
_HTML_MARKDOWN_PATH = Path(html_markdown.__file__).resolve()


def _git_commit() -> str:
    """Short commit of the checkout this code runs from; 'unknown' otherwise."""
    for parent in Path(__file__).resolve().parents:
        if not (parent / ".git").exists():
            continue
        try:
            done = subprocess.run(
                ["git", "-C", str(parent), "rev-parse", "--short", "HEAD"],
                capture_output=True, text=True, timeout=5, check=False)
            if done.returncode == 0 and done.stdout.strip():
                return done.stdout.strip()
        except (OSError, subprocess.SubprocessError):
            pass
        break
    return "unknown"


class BrowserDriver(MuseDriver):
    name = "browser"
    capabilities = DriverCapabilities(
        chat=True, chat_images=True, image=True, image_edit=True, video=True, renew_session=True,
        quota=True,
    )

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._chromium: ChromiumProcess | None = None
        self._browser: CDPSession | None = None
        # One browser context (cookie jar) per account, holding up to
        # account_max_concurrency tabs; each request checks one tab out.
        self._contexts: dict[str, str] = {}
        self._tabs: dict[str, list[Tab]] = {}
        self._opening: dict[str, int] = {}
        self._tab_cond = asyncio.Condition()
        self._ctx_lock = asyncio.Lock()
        # Last quota snapshot per account (see ``quota``) and the lock serialising reads.
        self._quota_cache: dict[str, dict[str, Any]] = {}
        self._quota_locks: dict[str, asyncio.Lock] = {}
        self._warming: dict[str, asyncio.Task[None]] = {}
        self._generations: dict[str, int] = {}

    # ------------------------------------------------------------ lifecycle
    async def startup(self) -> None:
        # Build identity first: if a stale gateway is still running somewhere,
        # its log shows a different commit/paths than the code just deployed.
        log.info("browser driver build: commit=%s driver.py=%s html_markdown=%s",
                 _git_commit(), _DRIVER_PATH, _HTML_MARKDOWN_PATH)
        exe = find_chromium(self.settings.chromium_path)
        self._chromium = ChromiumProcess(
            exe, self.settings.cdp_port, self.settings.profile_dir,
            headless=self.settings.headless, proxy=self.settings.browser_proxy,
            data_dir=self.settings.data_dir,
            block_hosts=self.settings.block_hosts,
            site_isolation=self.settings.browser_site_isolation,
        )
        ws_url = await self._chromium.start()
        self._browser = await CDPSession.connect(ws_url)
        log.info("browser driver ready")

    async def shutdown(self) -> None:
        for task in self._warming.values():
            task.cancel()
        for tabs in self._tabs.values():
            for tab in tabs:
                await self._close_tab(tab)
        if self._browser:
            await self._browser.close()
        if self._chromium:
            await self._chromium.stop()

    async def health(self) -> dict[str, Any]:
        ok = self._browser is not None and not self._browser.closed
        tabs = [t for ts in self._tabs.values() for t in ts]
        return {"driver": self.name, "ok": ok, "tabs": len(tabs),
                "busy_tabs": sum(t.busy for t in tabs)}

    # ------------------------------------------------------------ tabs
    def _best_idle_tab(self, idle: list[Tab],
                       prefer: Callable[[Tab], bool] | None) -> Tab | None:
        """First idle tab matching ``prefer`` (any when ``prefer`` is None)."""
        return next((t for t in idle if prefer is None or prefer(t)), None)

    @staticmethod
    def _fallback_tab(idle: list[Tab]) -> Tab:
        """Least-recently-used idle tab without a conversation, else least-recently-used idle tab."""
        stateless = [t for t in idle if not t.has_state]
        pool = stateless or idle
        return min(pool, key=lambda t: t.last_used_at)

    def _claim_or_plan(self, account: Account, tabs: list[Tab], limit: int,
                       prefer: Callable[[Tab], bool] | None) -> tuple[Tab | None, bool]:
        """Return (tab to use, or None; whether to open a fresh tab)."""
        idle = [t for t in tabs if not t.busy]
        idle.sort(key=lambda t: not t.warm)
        match = self._best_idle_tab(idle, prefer)
        can_open = len(tabs) + self._opening.get(account.id, 0) < limit
        if match is not None or (idle and not can_open):
            tab = match if match is not None else self._fallback_tab(idle)
            tab.busy = True
            tab.last_used_at = time.monotonic()
            return tab, False
        if can_open:
            self._opening[account.id] = self._opening.get(account.id, 0) + 1
            return None, True
        return None, False

    def _drop_dead_tabs(self, tabs: list[Tab]) -> list[Tab]:
        """Remove closed/stale tabs from ``tabs`` and return them for disposal."""
        dead: list[Tab] = []
        for t in [t for t in tabs
                  if t.closed or (not t.busy and (t.stale or t.session.closed))]:
            tabs.remove(t)
            dead.append(t)
        return dead

    async def _checkout(self, account: Account,
                        prefer: Callable[[Tab], bool] | None = None) -> Tab:
        """Reserve an idle tab of ``account``, opening a new one while under the
        per-account limit. An idle tab matching ``prefer`` wins; without one, a new
        tab beats reusing (and so wiping) a tab that holds another conversation.
        Pair every call with ``_checkin``."""
        limit = max(1, self.settings.account_max_concurrency)
        dead: list[Tab] = []
        tab: Tab | None = None
        async with self._tab_cond:
            while True:
                tabs = self._tabs.setdefault(account.id, [])
                dead.extend(self._drop_dead_tabs(tabs))
                gen = self._generations.get(account.id, 0)
                tab, to_open = self._claim_or_plan(account, tabs, limit, prefer)
                if tab is not None or to_open:
                    break
                # The pool caps requests per account, so this only waits out a tab
                # that is still being closed.
                await self._tab_cond.wait()
        for t in dead:
            await self._close_tab(t)
        if tab:
            return tab
        try:
            tab = await self._open_tab(account)
        finally:
            async with self._tab_cond:
                self._opening[account.id] -= 1
                if tab:
                    if self._generations.get(account.id, 0) != gen:
                        tab.stale = True
                    tab.busy = True
                    tab.last_used_at = time.monotonic()
                    self._tabs.setdefault(account.id, []).append(tab)
                self._tab_cond.notify_all()
        if tab is None:
            message = f"failed to open a tab for account {account.id}"
            raise UpstreamError(message)
        log.info("opened tab %d for account %s", len(self._tabs[account.id]), account.id)
        return tab

    async def _checkin(self, tab: Tab) -> None:
        # Free the tab before taking the lock: a request cancelled while waiting for
        # the lock (client gone) must not leave its tab marked busy for good.
        tab.busy = False
        tab.last_used_at = time.monotonic()
        await asyncio.shield(self._notify_tabs())
        if tab.stale:
            await self._close_tab(tab)

    async def _notify_tabs(self) -> None:
        async with self._tab_cond:
            self._tab_cond.notify_all()

    async def _ensure_browser(self) -> CDPSession:
        if self._browser is not None and not self._browser.closed:
            return self._browser
        log.info("reconnecting browser / CDP session...")
        if self._chromium is None:
            message = "chromium process was never started"
            raise RuntimeError(message)
        ws_url = await self._chromium.start()
        self._browser = await CDPSession.connect(ws_url)
        self._contexts.clear()
        return self._browser

    async def _browser_send(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        """Send a CDP command, reconnecting once on transport-level failure."""
        browser = await self._ensure_browser()
        try:
            return await browser.send(method, params)
        except Exception:  # noqa: BLE001 - reconnect and retry once on transport errors
            browser = await self._ensure_browser()
            return await browser.send(method, params)

    async def _context(self, account: Account) -> str:
        async with self._ctx_lock:
            await self._ensure_browser()
            if ctx := self._contexts.get(account.id):
                return ctx
            res = await self._browser_send(
                "Target.createBrowserContext", {"disposeOnDetach": False},
            )
            self._contexts[account.id] = res["browserContextId"]
            return res["browserContextId"]

    async def _open_tab(self, account: Account) -> Tab:
        if missing := muse.missing_session_cookies(account.cookies):
            message = f"account is missing session cookies: {', '.join(missing)}"
            raise UpstreamAuthError(message)
        await self._ensure_browser()
        if self._chromium is None:
            message = "chromium process was never started"
            raise RuntimeError(message)
        context_id = await self._context(account)
        # A window per tab: Chromium throttles background tabs of a shared window,
        # which made parallel requests on one account run one after another.
        target = await self._browser_send(
            "Target.createTarget",
            {"url": "about:blank", "browserContextId": context_id, "newWindow": True},
        )
        target_id = target["targetId"]
        session = await CDPSession.connect(
            f"ws://127.0.0.1:{self._chromium.port}/devtools/page/{target_id}",
        )
        for domain in ("Page", "Runtime", "Network"):
            await session.send(f"{domain}.enable")
        if hosts := self.settings.block_hosts:
            # Backs up --host-resolver-rules, which a browser proxy bypasses.
            with contextlib.suppress(CDPError, TimeoutError):
                await session.send(
                    "Network.setBlockedURLs",
                    {"urls": blocked_url_patterns(hosts)},
                )
        await session.send("Emulation.setFocusEmulationEnabled", {"enabled": True})
        await session.send("Page.setWebLifecycleState", {"state": "active"})
        await self._set_cookies(session, account)
        return Tab(account.id, context_id, target_id, session)

    async def _close_tab(self, tab: Tab) -> None:
        """Idempotent; marks the tab closed first so a cancelled close never leaves it
        counted as open or busy."""
        if tab.closed:
            return
        tab.closed, tab.busy = True, False
        await asyncio.shield(self._dispose_tab(tab))

    async def _dispose_tab(self, tab: Tab) -> None:
        async with self._tab_cond:
            tabs = self._tabs.get(tab.account_id, [])
            if tab in tabs:
                tabs.remove(tab)
            last = not tabs and not self._opening.get(tab.account_id)
            context_id = self._contexts.pop(tab.account_id, None) if last else None
            self._tab_cond.notify_all()
        await tab.session.close()
        if self._browser and not self._browser.closed:
            with contextlib.suppress(Exception):
                await self._browser.send("Target.closeTarget", {"targetId": tab.target_id})
            if context_id:
                with contextlib.suppress(Exception):
                    await self._browser.send(
                        "Target.disposeBrowserContext", {"browserContextId": context_id},
                    )

    @staticmethod
    async def _read_cookies(session: CDPSession) -> tuple[dict[str, str], dict[str, int]]:
        """muse.ai cookies of the tab's browser context: values, and expiries of the
        ones that have one (session cookies report -1)."""
        res = await session.send("Network.getCookies", {"urls": [f"{muse.SITE}/"]})
        values: dict[str, str] = {}
        expires: dict[str, int] = {}
        for c in res.get("cookies") or []:
            name, value = c.get("name"), c.get("value")
            if not name or not value:
                continue
            values[name] = value
            if (exp := c.get("expires") or -1) > 0:
                expires[name] = int(exp)
        return values, expires

    @staticmethod
    async def _set_cookies(
        session: CDPSession,
        account: Account,
        *,
        only: set[str] | None = None,
    ) -> None:
        floor = time.time() + 3600
        for name, value in account.cookies.items():
            if not value or (only is not None and name not in only):
                continue
            exp = account.cookie_expires.get(name) or 0
            params = {
                "name": name,
                "value": value,
                "domain": ".muse.ai",
                "path": "/",
                "secure": True,
                # Never hand Chromium a past expiry; it would drop the cookie silently.
                "expires": exp if exp > floor else time.time() + 7 * 86400,
            }
            if name.startswith("__Host-"):
                # Chromium rejects __Host- cookies that carry a Domain attribute.
                params.pop("domain")
                params["url"] = "https://muse.ai/"
            await session.send("Network.setCookie", params)

    @staticmethod
    def _forget(tab: Tab) -> None:
        tab.warm = False
        tab.hint = None
        tab.turns = []
        tab.turn_hashes = []
        tab.image_count = 0
        tab.thread_url = ""
        tab.last_message_id = ""

    @staticmethod
    def _turn_pair_text(pair: Any) -> tuple[str, str] | None:
        """Render a (role, text) pair as strings when it really is a 2-item sequence."""
        try:
            first, second = pair
        except (TypeError, ValueError):
            return None
        return str(first), str(second)

    @staticmethod
    def _restore_pair_list(raw: Any) -> list[tuple[str, str]]:
        """Rebuild a saved list of (role, text_or_hash) pairs."""
        pairs: list[tuple[str, str]] = []
        if not isinstance(raw, list):
            return pairs
        for item in cast(list[Any], raw):
            if isinstance(item, (list, tuple)):
                converted = BrowserDriver._turn_pair_text(item)
                if converted is not None:
                    pairs.append(converted)
        return pairs

    @staticmethod
    def _restore_turns(hot: dict[str, Any]) -> list[tuple[str, str]]:
        """Rebuild the saved turn list from a hot-page record."""
        return BrowserDriver._restore_pair_list(hot.get("turns"))

    @staticmethod
    def _parse_image_count(hot: dict[str, Any]) -> int:
        try:
            return int(hot.get("image_count") or 0)
        except (TypeError, ValueError):
            return 0

    @staticmethod
    def _saved_hot_for_hint(account: Account, hint: str) -> dict[str, Any] | None:
        if not hint:
            return None
        pages = account.meta.get("hot_pages")
        if isinstance(pages, dict):
            entry = cast(dict[str, Any], pages).get(hint)
            if isinstance(entry, dict):
                return cast(dict[str, Any], entry)
        hot = account.meta.get("hot_page")
        if isinstance(hot, dict):
            hot_dict = cast(dict[str, Any], hot)
            if (hot_dict.get("hint") or "") == hint:
                return hot_dict
        return None

    def _saved_matches_request(self, saved: dict[str, Any], req: ChatRequest) -> bool:
        if not saved.get("url"):
            return False
        if len(req.images) < self._parse_image_count(saved):
            return False
        turns = self._restore_turns(saved)
        if turns:
            return bool(followup_text(turns, req.turns))
        hashes = self._restore_pair_list(saved.get("turn_hashes"))
        if hashes:
            return bool(followup_text(hashes, req.turns, previous_hashed=True))
        return False

    def _load_hot(self, tab: Tab, account: Account, hint: str = "") -> None:
        """Restore the saved conversation for ``hint`` after a restart or tab switch."""
        if not hint or tab.turns or tab.turn_hashes or tab.thread_url:
            return
        hot_dict = self._saved_hot_for_hint(account, hint)
        if hot_dict is None:
            return
        tab.warm = False
        tab.turns = self._restore_turns(hot_dict)
        tab.turn_hashes = self._restore_pair_list(hot_dict.get("turn_hashes"))
        tab.hint = hot_dict.get("hint") or None
        tab.thread_url = str(hot_dict.get("url") or "")
        tab.last_message_id = str(hot_dict.get("last_message_id") or "")
        tab.image_count = self._parse_image_count(hot_dict)

    def _save_hot(self, tab: Tab, account: Account, req: ChatRequest, url: str,
                  last_message_id: str = "") -> None:
        if url:
            tab.thread_url = url
        if last_message_id:
            tab.last_message_id = last_message_id
        hashes = turn_hashes(req.turns)
        tab.hint = req.conversation_hint
        tab.turns = req.turns
        tab.turn_hashes = hashes
        tab.image_count = len(req.images)
        record: dict[str, Any] = {
            "hint": req.conversation_hint or "",
            "turn_hashes": [list(item) for item in hashes],
            "url": tab.thread_url,
            "last_message_id": tab.last_message_id,
            "image_count": tab.image_count,
            "updated_at": time.time(),
        }
        account.meta["hot_page"] = record
        if req.conversation_hint:
            raw_pages = account.meta.get("hot_pages")
            pages = dict(cast(dict[str, Any], raw_pages)) if isinstance(raw_pages, dict) else {}
            pages[req.conversation_hint] = record
            if len(pages) > MAX_HOT_PAGES:
                by_age = sorted(
                    pages.items(),
                    key=lambda kv: float(kv[1].get("updated_at") or 0.0) if isinstance(kv[1], dict) else 0.0,
                )
                for old_key, _ in by_age[: len(pages) - MAX_HOT_PAGES]:
                    pages.pop(old_key, None)
            account.meta["hot_pages"] = pages

    async def _href(self, tab: Tab) -> str:
        try:
            return (await tab.session.evaluate("location.href")) or ""
        except CDPError:
            return ""

    def _same_thread(self, href: str, tab: Tab) -> bool:
        """``href`` is a real conversation page, matching the tab's saved thread."""
        if not is_thread_url(href):
            return False
        if not tab.thread_url:
            return True
        return urlsplit(href).path.rstrip("/") == urlsplit(tab.thread_url).path.rstrip("/")

    def _chat_blocked(self, state: dict[str, Any]) -> bool:
        """True when the page cannot take another message right now."""
        if state.get("generating"):
            return True
        if any(hint in state.get("tail", "") for hint in dom.STALL_HINTS):
            return True
        return (state.get("agentCount") or 0) >= self.settings.hot_bubble_limit

    async def _on_thread(self, tab: Tab) -> bool:
        """The open page is the saved conversation and can take another message."""
        href = await self._href(tab)
        if not self._same_thread(href, tab):
            return False
        try:
            page: dict[str, Any] = await tab.session.evaluate(dom.PAGE_STATE) or {}
            state = await self._state(tab)
        except CDPError:
            return False
        if not (page.get("ready") and page.get("hasInput")
                and "Connecting..." not in (page.get("head") or "")):
            return False
        if (tab.thread_url or tab.has_state) and (
            (state.get("agentCount") or 0) <= 0 or not state.get("lastText")
        ):
            return False
        return not self._chat_blocked(state)

    _SOFT_NAV_TIMEOUT = 8.0

    async def _soft_new_thread(self, tab: Tab) -> bool:
        """Switch an already loaded muse.ai page to a blank thread without reloading it.
        False means the caller should fall back to a full navigation."""
        with contextlib.suppress(CDPError, TimeoutError):
            if not await tab.session.evaluate(dom.SOFT_NEW_THREAD, timeout=5.0):
                return False
            deadline = time.monotonic() + self._SOFT_NAV_TIMEOUT
            while time.monotonic() < deadline:
                await asyncio.sleep(0.25)
                if await tab.session.evaluate(dom.FRESH_THREAD, timeout=5.0):
                    return True
        return False

    async def _new_thread(self, tab: Tab) -> None:
        self._forget(tab)
        if await self._soft_new_thread(tab):
            return
        await tab.session.send("Page.navigate", {"url": muse.NEW_THREAD_URL})
        deadline = time.monotonic() + self.settings.page_ready_timeout
        state: dict[str, Any] = {}
        while time.monotonic() < deadline:
            await asyncio.sleep(0.25)
            # A busy page can leave Runtime.evaluate unanswered while it loads; poll again.
            with contextlib.suppress(CDPError, TimeoutError):
                state = await tab.session.evaluate(dom.PAGE_STATE, timeout=5.0) or {}
                # Ready is not enough: the app may have redirected the
                # navigation back to the previous thread, whose composer would
                # silently take this request's prompt.
                if state.get("ready") and state.get("path") == "/thread/new":
                    return
        head = (state.get("head") or "").lower()
        if any(h in head for h in dom.LOGIN_HINTS):
            message = "muse.ai redirected to login; cookies are no longer valid"
            raise UpstreamAuthError(message)
        message = "muse.ai page did not become ready"
        raise UpstreamTimeout(message)

    # ------------------------------------------------------------ input
    async def _attach(self, tab: Tab, images: list[InputImage]) -> None:
        for idx, img in enumerate(images):
            ext = img.mime.split("/")[-1].replace("jpeg", "jpg")
            res: dict[str, Any] | None = await tab.session.evaluate(
                dom.attach_file(base64.b64encode(img.data).decode(), img.mime, f"input_{idx}.{ext}"),
            )
            if not (res or {}).get("ok"):
                message = f"failed to attach image: {(res or {}).get('err')}"
                raise UpstreamError(message)
        if images:
            await asyncio.sleep(1.0)

    async def _send(self, tab: Tab, prompt: str) -> None:
        res: dict[str, Any] | None = await tab.session.evaluate(dom.fill_input(prompt))
        if not (res or {}).get("ok"):
            message = f"cannot fill chat input: {(res or {}).get('err')}"
            raise UpstreamError(message)
        _prompt_debug(f"fill page_len={(res or {}).get('len')} prompt_len={len(prompt)}")
        if (res or {}).get("len") != len(prompt):
            log.warning("chat input holds %s chars, prompt has %s — the page "
                        "truncated the prompt", (res or {}).get("len"), len(prompt))
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if await tab.session.evaluate(dom.CLICK_SEND) == "clicked":
                clear_deadline = time.monotonic() + 2.0
                while time.monotonic() < clear_deadline:
                    if await tab.session.evaluate(dom.INPUT_EMPTY):
                        return
                    await asyncio.sleep(0.1)
                log.warning("send button click did not clear input; trying Enter fallback")
                break
            await asyncio.sleep(0.1)
        for kind in ("keyDown", "keyUp"):
            await tab.session.send(
                "Input.dispatchKeyEvent",
                {"type": kind, "key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13,
                 **({"text": "\r"} if kind == "keyDown" else {})},
            )
        await asyncio.sleep(0.5)
        if not await tab.session.evaluate(dom.INPUT_EMPTY):
            message = "send button not found and Enter did not submit"
            raise UpstreamError(message)

    def _quota_hint_snippet(self, tail: str) -> tuple[str, str] | None:
        """(hit, snippet) when the page tail carries a quota hint."""
        low = tail.lower()
        hit = next((h for h in dom.QUOTA_HINTS if h in low), None)
        if hit is None:
            return None
        i = low.find(hit)
        snippet = " ".join(tail[max(0, i - 120):i + 120].split())
        return hit, snippet

    async def _state(self, tab: Tab) -> dict[str, Any]:
        state: dict[str, Any] = await tab.session.evaluate(dom.CHAT_STATE) or {}
        # The bubble's innerText is the *rendered* text: markdown markers are
        # lost and zero-width renderer artifacts leak in. Convert the bubble's
        # HTML back to markdown so lastText is the reply's source form. The
        # rendered text stays as the fallback if conversion ever fails.
        if state.get("lastHtml"):
            try:
                state["lastText"] = html_to_markdown(state["lastHtml"]) \
                    or state.get("lastText", "")
            except Exception:  # noqa: BLE001 - polling must not die on one bad page
                log.warning("bubble HTML to markdown failed; using rendered text",
                            exc_info=True)
        tail = state.get("tail", "")
        hint = self._quota_hint_snippet(tail)
        if hint is None:
            return state
        hit, snippet = hint
        # The page tail also holds the prompt and the thread-history sidebar, and
        # matching it cooled down accounts whose images muse.ai went on to deliver.
        # Only a finished agent reply that says so counts; anything else is logged.
        reply = state.get("lastText", "").lower()
        if not state.get("generating") and hit in reply:
            log.warning("quota hint %r in reply on %s: %s", hit,
                        tab.thread_url or "new thread", snippet)
            message = f"muse.ai reports the account is out of quota: …{snippet}…"
            raise UpstreamQuotaError(message)
        if snippet != tab.quota_note:
            tab.quota_note = snippet
            log.info("ignoring quota hint %r outside the reply on %s: %s", hit,
                     tab.thread_url or "new thread", snippet)
        return state

    async def _prepare(self, tab: Tab, prompt: str, images: list[InputImage]) -> dict[str, Any]:
        await self._new_thread(tab)
        base = await self._state(tab)
        await self._attach(tab, images)
        await self._send(tab, prompt)
        return base

    async def _deny_approvals(self, tab: Tab) -> None:
        denied: list[Any] = await tab.session.evaluate(dom.DENY_APPROVALS) or []
        for what in denied:
            log.info("denied muse.ai %s", str(what).lower())

    # ------------------------------------------------------------ chat
    async def _live_continuation(self, tab: Tab) -> bool:
        """This tab already shows the stored conversation, even if its URL is still /thread/new."""
        last_user = next((text for role, text in reversed(tab.turns) if role == "user"), "")
        if not last_user:
            return False
        try:
            page: dict[str, Any] = await tab.session.evaluate(dom.PAGE_STATE) or {}
            if not page.get("hasInput"):
                return False
            state = await self._state(tab)
            present = await tab.session.evaluate(
                f"!!(document.body && document.body.innerText.includes({dom.q(last_user[:80])}))",
            )
        except CDPError:
            return False
        return bool(present) and not self._chat_blocked(state)

    async def _open_saved(self, tab: Tab) -> None:
        tab.warm = False
        await tab.session.send("Page.navigate", {"url": tab.thread_url})
        deadline = time.monotonic() + self.settings.page_ready_timeout
        prev_sig: tuple[int, str, int] | None = None
        stable = 0
        while time.monotonic() < deadline:
            await asyncio.sleep(0.25)
            href = await self._href(tab)
            if not self._same_thread(href, tab):
                prev_sig, stable = None, 0
                continue
            try:
                page: dict[str, Any] = await tab.session.evaluate(dom.PAGE_STATE, timeout=5.0) or {}
                if not (page.get("ready") and page.get("hasInput")
                        and "Connecting..." not in (page.get("head") or "")):
                    prev_sig, stable = None, 0
                    continue
                state = await self._state(tab)
            except (CDPError, TimeoutError):
                prev_sig, stable = None, 0
                continue
            agent_count = int(state.get("agentCount") or 0)
            last_id = str(state.get("lastMessageId") or "")
            last_text = str(state.get("lastText") or "")
            if agent_count <= 0 or not last_text:
                prev_sig, stable = None, 0
                continue
            if self._chat_blocked(state):
                message = "saved conversation is blocked or full"
                raise UpstreamTimeout(message)
            if tab.last_message_id and last_id == tab.last_message_id:
                return
            sig = (agent_count, last_id, len(last_text))
            if sig == prev_sig:
                stable += 1
                if stable >= 2:
                    return
            else:
                prev_sig, stable = sig, 0
        message = "saved conversation did not become ready"
        raise UpstreamTimeout(message)

    async def _pick_chat_tab(self, account: Account, req: ChatRequest) -> Tab:
        """Select a tab for the request: named conversations reuse their tab."""
        hint = req.conversation_hint or ""
        if hint:
            # A named conversation reuses the tab already holding it; a saved
            # thread reopens on a cold stateless tab without burning a warm one;
            # a brand-new conversation takes a warm thread when available.
            def owned(t: Tab) -> bool:
                return t.has_state and (t.hint or "") == hint

            def cold_stateless(t: Tab) -> bool:
                return not t.has_state and not t.warm

            def warm_or_owned(t: Tab) -> bool:
                return owned(t) or t.warm

            has_own = any(owned(t) for t in self._tabs.get(account.id, []))
            if has_own:
                prefer = owned
            else:
                saved = self._saved_hot_for_hint(account, hint)
                prefer = (
                    cold_stateless
                    if saved is not None and self._saved_matches_request(saved, req)
                    else warm_or_owned
                )
            return await self._checkout(account, prefer=prefer)
        # No identity (no `user` field): never latch onto a tab another
        # anonymous request was using, or two clients without `user`
        # would share one thread. Prefer a fresh/stateless tab instead.
        return await self._checkout(account, prefer=lambda t: not t.has_state)

    @staticmethod
    def _evict_saved_hot(account: Account, hint: str | None) -> None:
        """Drop any persisted hot-page entry for ``hint`` so retries start clean."""
        if not hint:
            return
        saved = account.meta.get("hot_page")
        if isinstance(saved, dict) and (cast(dict[str, Any], saved).get("hint") or "") == hint:
            account.meta.pop("hot_page", None)
        pages = account.meta.get("hot_pages")
        if isinstance(pages, dict):
            cast(dict[str, Any], pages).pop(hint, None)

    @staticmethod
    def _is_new_reply(st: dict[str, Any], base_count: int, base_id: str = "") -> bool:
        """True when ``st`` carries a newer assistant turn than ``(base_count, base_id)``."""
        last_id = str(st.get("lastMessageId") or "")
        if last_id and base_id:
            return last_id != base_id
        return (st.get("agentCount") or 0) > base_count

    async def _open_fresh_thread(self, tab: Tab, account: Account, hint: str) -> bool:
        """Drop any stale hot-page hint and start a thread on ``tab``.

        True when a new thread was navigated to (not a warm one)."""
        self._evict_saved_hot(account, hint)
        if tab.warm:
            log.info("using a warm thread")
            _prompt_debug("thread=warm (started thread, warm-up history only)")
            self._forget(tab)
            return False
        log.info("opening a new thread")
        _prompt_debug("thread=new")
        await self._new_thread(tab)
        return True

    async def _continue_existing_thread(self, tab: Tab, follow: str,
                                        images: list[InputImage]) -> tuple[str, list[InputImage]] | None:
        """Continue the tab's thread when usable; else return None to open fresh."""
        _prompt_debug("thread=reused (follow-up on the saved conversation)")
        if await self._on_thread(tab) or await self._live_continuation(tab):
            log.info("reusing hot page %s", tab.thread_url or "open page")
            return follow, images[tab.image_count:]
        if self._same_thread(await self._href(tab), tab):
            log.info("hot page %s is blocked or full; rolling over to a fresh thread", tab.thread_url)
            return None
        if tab.thread_url:
            log.info("reopening %s", tab.thread_url)
            try:
                await self._open_saved(tab)
            except UpstreamTimeout:
                log.warning("reopening %s timed out; rolling over to a fresh thread", tab.thread_url)
                return None
            return follow, images[tab.image_count:]
        return None

    async def _try_continue(self, tab: Tab, req: ChatRequest, hint: str,
                            ) -> tuple[str, list[InputImage]] | None:
        """Attempt to continue the saved conversation; None when a fresh thread is needed."""
        same_owner = bool(hint) and (tab.hint or "") == hint
        if not ((tab.turns or tab.turn_hashes) and same_owner):
            return None
        if tab.turns:
            follow = followup_text(tab.turns, req.turns)
        else:
            follow = followup_text(tab.turn_hashes, req.turns, previous_hashed=True)
        if not (follow and len(req.images) >= tab.image_count):
            return None
        if not (tab.thread_url or await self._live_continuation(tab)):
            return None
        return await self._continue_existing_thread(tab, follow, req.images)

    async def _resolve_thread(self, tab: Tab, account: Account, req: ChatRequest,
                              hint: str) -> tuple[str, list[InputImage], bool]:
        """Decide whether to continue the tab's thread or open a fresh one.

        The flag is True when a new thread was navigated to."""
        if hint and (tab.hint or "") != hint and not any(
            t.has_state and (t.hint or "") == hint
            for t in self._tabs.get(account.id, [])
            if t is not tab
        ):
            saved = self._saved_hot_for_hint(account, hint)
            if saved is not None and self._saved_matches_request(saved, req):
                if tab.has_state:
                    self._forget(tab)
                self._load_hot(tab, account, hint)
        continued = await self._try_continue(tab, req, hint)
        if continued is not None:
            return (*continued, False)
        # Anonymous requests never continue a thread, even if the tab happens to
        # hold one: without an identity there is no way to know it is the same
        # client, so open a new thread and send the full prompt instead.
        fresh = await self._open_fresh_thread(tab, account, hint)
        return req.prompt, req.images, fresh

    async def _begin_chat(self, account: Account, req: ChatRequest):
        """Send ``req`` on the saved conversation when it continues that page."""
        hint = req.conversation_hint or ""
        tab = await self._pick_chat_tab(account, req)
        previous_url = ""
        with contextlib.suppress(Exception):  # the URL only feeds a guard
            previous_url = await self._href(tab)
        _prompt_debug(f"begin hint={hint!r} tab_url_before={previous_url!r} "
                      f"tab_warm={tab.warm} tab_turns={len(tab.turns)}")
        try:
            prompt, images, fresh = await self._resolve_thread(tab, account, req, hint)
            base = await self._state(tab)
            if fresh and base.get("agentCount"):
                # The navigation claimed a fresh thread but the page still
                # shows the previous conversation: sending here would post
                # into that thread, and polling could read its bubbles.
                log.warning("new thread still shows %s agent bubbles; "
                            "navigating again", base.get("agentCount"))
                await self._new_thread(tab)
                base = await self._state(tab)
                if base.get("agentCount"):
                    message = ("could not open a fresh thread: the page still "
                               "shows the previous conversation")
                    raise UpstreamError(message)
            if fresh:
                base["previousUrl"] = previous_url
            _prompt_debug(f"base agent_count={base.get('agentCount')} "
                          f"base_last_len={len(base.get('lastText', ''))} "
                          f"prompt_len={len(prompt)} prompt>>>{prompt}<<<")
            await self._attach(tab, images)
            await self._send(tab, prompt)
        except CDPError as exc:
            self._evict_saved_hot(account, hint)
            await self._close_tab(tab)
            await self._checkin(tab)
            message = f"browser error: {exc}"
            raise UpstreamError(message) from exc
        except BaseException:
            self._evict_saved_hot(account, hint)
            self._forget(tab)
            await self._checkin(tab)
            raise
        else:
            return tab, base

    def _enforce_stream_deadlines(self, req: ChatRequest, elapsed: float,
                                  *, got_first: bool) -> None:
        """Raise when the stream exceeds the overall or first-token deadlines."""
        if elapsed > req.timeout:
            message = "assistant reply timed out"
            raise UpstreamTimeout(message)
        if not got_first and elapsed > req.first_token_timeout:
            message = "no first token from assistant"
            raise UpstreamTimeout(message)

    @staticmethod
    def _raise_if_stalled(elapsed: float, st: dict[str, Any]) -> None:
        """Raise when the upstream workspace is stuck connecting."""
        if elapsed > STALL_GIVE_UP and any(h in st.get("tail", "") for h in dom.STALL_HINTS):
            message = "upstream workspace is stuck connecting"
            raise UpstreamTimeout(message)

    @staticmethod
    def _stream_settled(st: dict[str, Any], stable: int) -> bool:
        """True when the reply has been stable long enough to finalise."""
        return (not st.get("generating") and stable >= STABLE_POLLS_DONE) or stable >= STABLE_POLLS_FORCE

    async def _finish_stream(self, tab: Tab, account: Account, req: ChatRequest,
                             *, finished: bool) -> None:
        """Persist/release the tab after the stream ends."""
        # Only a named conversation is kept: an anonymous one can never be
        # continued, so holding it would just keep the tab from counting as fresh.
        if finished and req.conversation_hint:
            url = ""
            for _ in range(10):
                url = await self._href(tab)
                if is_thread_url(url):
                    break
                await asyncio.sleep(0.2)
            self._save_hot(tab, account, req, url if is_thread_url(url) else "")
            if tab.thread_url:
                log.info("saved hot page %s", tab.thread_url)
            else:
                log.info("reply finished but the thread url was not ready yet")
        else:
            self._evict_saved_hot(account, req.conversation_hint)
            self._forget(tab)
        was_stale = tab.stale
        await self._checkin(tab)
        if not was_stale:
            self.prewarm(account)

    async def _reject_previous_thread(self, tab: Tab, base: dict[str, Any]) -> None:
        """Refuse a first reply that arrived on the thread the request left."""
        previous = base.get("previousUrl") or ""
        if not (previous and is_thread_url(previous)):
            return
        current = await self._href(tab)
        if current and (urlsplit(current).path.rstrip("/")
                        == urlsplit(previous).path.rstrip("/")):
            message = "the page went back to the previous thread; its reply was discarded"
            raise UpstreamError(message)

    async def _poll_reply(self, tab: Tab, base: dict[str, Any],
                          req: ChatRequest) -> AsyncIterator[str]:
        """Yield each new reply snapshot until the reply is finished.

        Ends without a final yield when the request is cancelled; raises
        ``UpstreamTimeout`` on timeouts and a stalled page. The caller owns
        the tab's checkin via ``_finish_stream``.
        """
        base_count = base.get("agentCount", 0)
        base_id = str(base.get("lastMessageId") or "") or tab.last_message_id
        started = time.monotonic()
        last: str | None = None
        stable, got_first = 0, False
        while True:
            if req.cancel and req.cancel.is_set():
                return
            elapsed = time.monotonic() - started
            self._enforce_stream_deadlines(req, elapsed, got_first=got_first)
            await asyncio.sleep(POLL_INTERVAL)
            st = await self._state(tab)
            if st.get("approval"):
                await self._deny_approvals(tab)
                continue
            text = st.get("lastText", "")
            # Only a NEW bubble counts: a text change in an existing bubble
            # is the previous reply still rendering, never this request's.
            is_new = self._is_new_reply(st, base_count, base_id)
            if is_new and not got_first:
                await self._reject_previous_thread(tab, base)
            if not is_new or not text:
                self._raise_if_stalled(elapsed, st)
                continue
            got_first = True
            if text != last:
                last, stable = text, 0
                yield text
                continue
            stable += 1
            if self._stream_settled(st, stable):
                if last_id := str(st.get("lastMessageId") or ""):
                    tab.last_message_id = last_id
                _prompt_debug(
                    f"reply done agent_count={st.get('agentCount')} "
                    f"bubble_index={(st.get('agentCount') or 1) - 1} "
                    f"final_len={len(text)}")
                _prompt_debug(
                    f"final bubble html>>>{(st.get('lastHtml') or '')[:4000]}<<<")
                return

    async def chat_stream(self, account: Account, req: ChatRequest) -> AsyncIterator[str]:
        _prompt_debug(f"request mode=stream model={req.model} hint={req.conversation_hint!r}")
        tab, base = await self._begin_chat(account, req)
        deltas = SnapshotDeltas()
        final = ""
        finished = False
        try:
            async for text in self._poll_reply(tab, base, req):
                final = text
                delta = deltas.feed(text)
                if delta:
                    yield delta
            finished = not (req.cancel and req.cancel.is_set())
            if finished:
                tail = deltas.finish(final)
                if tail is None:
                    # The page replaced text the client already received; an
                    # append-only stream cannot retract it.
                    log.warning("final reply diverges from the streamed text "
                                "on %s; keeping the streamed prefix",
                                tab.thread_url or "new thread")
                elif tail:
                    yield tail
        except CDPError as exc:
            await self._close_tab(tab)
            message = f"browser error: {exc}"
            raise UpstreamError(message) from exc
        finally:
            await self._finish_stream(tab, account, req, finished=finished)

    async def chat_complete(self, account: Account, req: ChatRequest) -> str:
        """The final reply snapshot itself, not a join of streamed deltas."""
        _prompt_debug(f"request mode=complete model={req.model} hint={req.conversation_hint!r}")
        tab, base = await self._begin_chat(account, req)
        final = ""
        finished = False
        try:
            async for text in self._poll_reply(tab, base, req):
                final = text
            finished = not (req.cancel and req.cancel.is_set())
        except CDPError as exc:
            await self._close_tab(tab)
            message = f"browser error: {exc}"
            raise UpstreamError(message) from exc
        else:
            return final
        finally:
            await self._finish_stream(tab, account, req, finished=finished)

    # ------------------------------------------------------------ warm threads
    _WARM_REPLY_TIMEOUT = 90.0
    _WARM_RETRY_DELAY = 60.0
    _WARM_MAX_FAILED_ROUNDS = 3

    def prewarm(self, account: Account) -> None:
        """Top up ``account``'s warm threads in the background (``MUSE2API_WARM_THREADS``)."""
        if self.settings.warm_threads <= 0 or self._browser is None:
            return
        task = self._warming.get(account.id)
        if task and not task.done():
            return
        self._warming[account.id] = asyncio.create_task(self._fill_warm(account))

    async def _fill_warm(self, account: Account) -> None:
        """Warm the missing threads in parallel, round after round, until the account has
        enough. A failed round (a cold page load often times out) is retried after a
        pause, up to ``_WARM_MAX_FAILED_ROUNDS`` in a row."""
        failed = 0
        while True:
            batch: list[Tab] = []
            while (tab := await self._checkout_for_warming(account, len(batch))) is not None:
                batch.append(tab)
            if not batch:
                return
            results = await asyncio.gather(*(self._warm_one(account, t) for t in batch))
            if all(results):
                failed = 0
                continue
            failed += 1
            if failed >= self._WARM_MAX_FAILED_ROUNDS:
                return
            await asyncio.sleep(self._WARM_RETRY_DELAY)

    async def _warm_one(self, account: Account, tab: Tab) -> bool:
        try:
            await self._warm_up(tab)
        except Exception as exc:  # noqa: BLE001 - warmup failures are non-fatal
            self._forget(tab)
            if isinstance(exc, CDPError):
                await self._close_tab(tab)
            log.warning("warming a thread for %s failed: %s", account.id, exc)
            return False
        finally:
            await self._checkin(tab)
        log.info("warm thread ready for account %s", account.id)
        return True

    def _has_warm_slot(self, tabs: list[Tab], pending: int) -> bool:
        """The account still has warm threads missing (counting ``pending`` ones)."""
        return sum(t.warm for t in tabs) + pending < self.settings.warm_threads

    def _free_slots(self, account: Account, tabs: list[Tab]) -> int:
        """Idle tabs left for warming once one tab per live request is reserved."""
        idle = len([t for t in tabs if not (t.busy or t.stale or t.session.closed)])
        limit = max(1, self.settings.account_max_concurrency)
        return idle + limit - len(tabs) - self._opening.get(account.id, 0)

    async def _checkout_for_warming(self, account: Account, pending: int = 0) -> Tab | None:
        """A tab to warm, but only while the account has warm threads missing (counting
        the ``pending`` ones being warmed) and a slot is still left for a real request."""
        async with self._tab_cond:
            tabs = [t for t in self._tabs.get(account.id, []) if not t.closed]
            if not self._has_warm_slot(tabs, pending):
                return None
            if self._free_slots(account, tabs) < 2:
                return None
        return await self._checkout(account, prefer=lambda t: not t.has_state and not t.warm)

    async def _warm_up(self, tab: Tab) -> None:
        await self._new_thread(tab)
        base_state = await self._state(tab)
        base = base_state.get("agentCount", 0)
        base_id = str(base_state.get("lastMessageId") or "")
        await self._send(tab, self.settings.warm_prompt)
        deadline = time.monotonic() + self._WARM_REPLY_TIMEOUT
        last, stable = None, 0
        while time.monotonic() < deadline:
            await asyncio.sleep(POLL_INTERVAL)
            st = await self._state(tab)
            if st.get("approval"):
                await self._deny_approvals(tab)
                continue
            text = st.get("lastText", "")
            if not self._is_new_reply(st, base, base_id) or not text:
                continue
            if text != last:
                last, stable = text, 0
            elif not st.get("generating") and (stable := stable + 1) >= STABLE_POLLS_DONE:
                tab.warm = True
                return
        message = "no reply to the warm-up message"
        raise UpstreamTimeout(message)

    # ------------------------------------------------------------ media
    @staticmethod
    def _media_prompt(prompt: str, kind: str, size: str | None, duration: int | None = None) -> str:
        hints: list[str] = []
        if size:
            hints.append(f"aspect ratio {size}")
        if duration:
            hints.append(f"{duration} seconds long")
        verb = "Generate an image" if kind == "image" else "Generate a video"
        suffix = f" ({', '.join(hints)})" if hints else ""
        return f"{verb}{suffix}: {prompt}"

    # muse.ai posts a completion sentence ("Here's your video…") a few seconds
    # before the media attachment's blob src is ready, so a reply that is "text
    # only" right now may still be finalising. Keep waiting this long for the
    # attachment to appear/load before treating the reply as a refusal.
    _MEDIA_GRACE = MappingProxyType({"video": 90.0, "image": 8.0})
    # The timeout is soft while muse.ai is visibly still working (stop button
    # shown or attachment loading): giving up then threw away images that landed
    # a minute later, and the failover started the whole generation over.
    _OVERRUN_FACTOR = 2.5
    _VIDEO_CLICK_DELAY = 5.0

    async def _text_only_action(self, tab: Tab, kind: str, text: str, grace: float,
                                *, denied: bool, asked: bool) -> tuple[str, str | None]:
        """Handle a text-only reply: ask once, then probe for a link, else refuse."""
        if not asked:
            # The agent often finishes with the file only in its workspace:
            # after a denied upload, after post-processing that it shows as
            # an image gallery (raw, QC crops and final mixed together), or
            # when it recognises a repeat request and points at the earlier
            # file. Asking once gets the final file attached in chat.
            log.info("%s not attached (%s); asking for it in chat: %.120s", kind,
                     "denied approval" if denied else "text-only reply", text)
            await self._send(tab, f"Please attach the final {kind} file here in "
                                  "the chat" + (" instead of uploading it." if denied
                                                else ", as a single attachment."))
            return "ask", None
        probe: dict[str, Any] = await tab.session.evaluate(dom.LAST_BUBBLE_MEDIA) or {}
        links = [str(link) for link in cast(list[Any], probe.get("links", [])) if link]
        url = self._pick_media_url(links, kind)
        if url:
            log.info("%s delivered as link in text bubble: %s", kind, url)
            return "link", url
        log.info("%s: no media after %.0fs grace; links=%s html=%.300s",
                 kind, grace, links, probe.get("html", ""))
        return "refuse", text

    async def _settle_text_only(self, tab: Tab, st: dict[str, Any], kind: str,
                                ctx: dict[str, Any]) -> tuple[str, dict[str, Any] | None]:
        """Wait out text-only replies; ask once, then probe links or refuse."""
        text = st.get("lastText", "")
        if not (self._is_new_reply(st, ctx["base_count"], ctx.get("base_id", "")) and text
                and not st.get("generating")):
            ctx["text_done_at"] = None
            return "continue", None
        if ctx["text_done_at"] is None:
            ctx["text_done_at"] = time.monotonic()
        if time.monotonic() - ctx["text_done_at"] < ctx["grace"]:
            return "continue", None
        action, payload = await self._text_only_action(
            tab, kind, text, ctx["grace"], denied=ctx["denied"], asked=ctx["asked"])
        if action == "ask":
            ctx["asked"] = True
            ctx["text_done_at"] = None
            ctx["base_count"] = st.get("agentCount", 0)
            ctx["base_id"] = str(st.get("lastMessageId") or "")
            return "continue", None
        if action == "link":
            return "link", {"src": payload, "kind": kind}
        message = f"upstream replied with text only: {text[:200]}"
        raise UpstreamRefused(message)

    @staticmethod
    def _fresh_attachment(new_atts: list[Any], kind: str) -> dict[str, Any] | None:
        """First ready attachment of ``kind``, or None."""
        for a in new_atts:
            if not isinstance(a, dict):
                continue
            d = cast(dict[str, Any], a)
            if d.get("src") and d.get("kind") == kind:
                return d
        return None

    @staticmethod
    def _has_pending_attachment(new_atts: list[Any], kind: str) -> bool:
        """An attachment node for ``kind`` is present but its blob src is not ready."""
        for a in new_atts:
            if isinstance(a, dict) and kind in (cast(dict[str, Any], a).get("tid") or ""):
                return True
        return False

    @staticmethod
    def _video_srcs(state: dict[str, Any]) -> set[str]:
        """All non-empty ``<video>`` srcs reported in a ``CHAT_STATE`` snapshot."""
        srcs: set[str] = set()
        for item in state.get("pageVideos") or []:
            if isinstance(item, dict):
                src = str(cast(dict[str, Any], item).get("src") or "")
                if src:
                    srcs.add(src)
        return srcs

    @staticmethod
    def _fresh_page_video(page_videos: list[Any],
                          base_srcs: set[str]) -> dict[str, Any] | None:
        """Best newly mounted ready ``<video>`` on the page, or None.

        Prefers highest ``readyState`` (>= 1), then unnested ``parentTid == ""``
        over panel videos, then the latest element in DOM order.
        """
        best: dict[str, Any] | None = None
        best_key: tuple[int, int, int] = (-1, -1, -1)
        for idx, item in enumerate(page_videos):
            if not isinstance(item, dict):
                continue
            d = cast(dict[str, Any], item)
            src = str(d.get("src") or "")
            if not src or src in base_srcs:
                continue
            ready_state = int(d.get("readyState") or 0)
            if ready_state < 1:
                continue
            parent_tid = str(d.get("parentTid") or "")
            key = (ready_state, 1 if not parent_tid else 0, idx)
            if key > best_key:
                best_key = key
                best = {
                    "src": src,
                    "kind": "video",
                    "w": int(d.get("w") or 0),
                    "h": int(d.get("h") or 0),
                    "readyState": ready_state,
                    "parentTid": parent_tid,
                }
        return best

    async def _step_media(self, tab: Tab, st: dict[str, Any], kind: str,
                          ctx: dict[str, Any]) -> tuple[str, dict[str, Any] | None]:
        """Advance one media-wait iteration; returns (action, payload)."""
        new_atts = st.get("attachments", [])[ctx["base_atts"]:]
        fresh = self._fresh_attachment(new_atts, kind)
        if fresh is not None:
            return "fresh", fresh
        has_pending = self._has_pending_attachment(new_atts, kind)
        generating = bool(st.get("generating"))
        if kind == "video":
            is_new_reply = self._is_new_reply(
                st, ctx["base_count"], ctx.get("base_id", ""),
            )
            if has_pending or (not generating and is_new_reply):
                page_video = self._fresh_page_video(
                    st.get("pageVideos") or [],
                    ctx.get("base_video_srcs") or set(),
                )
                if page_video is not None:
                    log.info(
                        "video captured from page <video> fallback "
                        "(readyState=%s, parentTid=%r)",
                        page_video["readyState"],
                        page_video["parentTid"],
                    )
                    return "fresh", page_video
        if has_pending:
            ctx["text_done_at"] = None
            if generating:
                ctx["pending_idle_since"] = None
                ctx["busy"] = True
                return "continue", None
            now = time.monotonic()
            if ctx.get("pending_idle_since") is None:
                ctx["pending_idle_since"] = now
            idle_for = now - ctx["pending_idle_since"]
            if (
                kind == "video"
                and not ctx.get("video_card_clicked")
                and idle_for >= self._VIDEO_CLICK_DELAY
            ):
                ctx["video_card_clicked"] = True
                clicked = bool(
                    await tab.session.evaluate(dom.CLICK_LAST_VIDEO_ATTACHMENT),
                )
                log.info(
                    "video card pending %.1fs after generation stopped; "
                    "clicked attachment card=%s",
                    idle_for,
                    clicked,
                )
                ctx["busy"] = idle_for <= ctx["grace"]
                return "continue", None
            if idle_for > ctx["grace"]:
                ctx["busy"] = False
                log.warning(
                    "%s attachment stayed pending for %.1fs after generation "
                    "stopped; attachments=%s pageVideos=%s",
                    kind,
                    idle_for,
                    new_atts,
                    st.get("pageVideos") or [],
                )
                message = f"{kind} attachment remained pending without ready media"
                raise UpstreamError(message)
            ctx["busy"] = True
            return "continue", None
        ctx["pending_idle_since"] = None
        ctx["busy"] = generating
        return await self._settle_text_only(tab, st, kind, ctx)

    def _wait_expired(self, elapsed: float, timeout: float, ctx: dict[str, Any]) -> bool:
        """The wait has run out and media is not visibly still finishing."""
        return elapsed >= timeout and not (ctx["busy"] and elapsed < timeout * self._OVERRUN_FACTOR)

    async def _wait_media(self, tab: Tab, base: dict[str, Any], kind: str, timeout: float,
                          *, on_progress: ProgressCallback | None,
                          cancel: asyncio.Event | None) -> dict[str, Any]:
        ctx: dict[str, Any] = {
            "base_atts": len(base.get("attachments", [])),
            "base_video_srcs": self._video_srcs(base),
            "base_count": base.get("agentCount", 0),
            "base_id": str(base.get("lastMessageId") or ""),
            "grace": self._MEDIA_GRACE.get(kind, 8.0),
            "denied": False,
            "asked": False,
            "text_done_at": None,
            "pending_idle_since": None,
            "video_card_clicked": False,
            "busy": False,
        }
        started = time.monotonic()
        while True:
            elapsed = time.monotonic() - started
            if self._wait_expired(elapsed, timeout, ctx):
                break
            if cancel and cancel.is_set():
                raise asyncio.CancelledError
            await asyncio.sleep(0.6)
            st = await self._state(tab)
            if st.get("approval"):
                await self._deny_approvals(tab)
                ctx["denied"], ctx["text_done_at"], ctx["pending_idle_since"] = True, None, None
                continue
            if on_progress:
                on_progress(min(95, int(elapsed / timeout * 100)))
            outcome, payload = await self._step_media(tab, st, kind, ctx)
            if outcome in ("fresh", "link"):
                return payload  # type: ignore[return-value]  # payload non-None for these outcomes
        if ctx["busy"]:
            log.warning("%s still generating after %.0fs; giving up", kind, elapsed)
        message = f"{kind} generation timed out"
        raise UpstreamTimeout(message)

    _VIDEO_EXT = (".mp4", ".webm", ".mov", ".m4v")
    _IMAGE_EXT = (".png", ".jpg", ".jpeg", ".webp", ".gif", ".avif")
    _MEDIA_HOSTS = ("videodelivery.net", "cloudflarestream.com", "cloudflarestorage.com",
                    "amazonaws.com", "storage.googleapis.com", "blob.core.windows.net",
                    "musecdn", "cdn.muse", "muse-cdn")
    _MEDIA_PATHS = ("/media/", "/download", "/dl/", "/video", "/attachment", "/files/")

    @classmethod
    def _pick_media_url(cls, links: list[str], kind: str) -> str | None:
        """Best media URL from a reply bubble, or None if nothing looks like one."""
        exts = cls._VIDEO_EXT if kind == "video" else cls._IMAGE_EXT

        def score(u: str) -> int:
            low = u.lower()
            path = low.split("?", 1)[0].split("#", 1)[0]
            if u.startswith("blob:") or path.endswith(exts):
                return 3
            if any(h in low for h in cls._MEDIA_HOSTS):
                return 2
            if any(seg in low for seg in cls._MEDIA_PATHS):
                return 1
            return 0

        cands = [u for u in links if u and not u.startswith(("mailto:", "javascript:"))]
        cands.sort(key=score, reverse=True)
        return cands[0] if cands and score(cands[0]) > 0 else None

    async def _download(self, tab: Tab, att: dict[str, Any], kind: str) -> MediaResult:
        res: dict[str, Any] = await tab.session.evaluate(dom.fetch_as_base64(att["src"]),
                                                         await_promise=True, timeout=300)
        if not (res or {}).get("ok"):
            message = f"failed to download generated {kind}: {(res or {}).get('err')}"
            raise UpstreamError(message)
        raw_mime = str(res.get("mime") or "").strip()
        mime = raw_mime or ("video/mp4" if kind == "video" else "image/png")
        if kind == "video" and mime.lower().startswith("image/"):
            message = f"expected video media but downloaded {mime}"
            raise UpstreamError(message)
        media_kind = cast(Literal["image", "video"], kind)
        return MediaResult(data=base64.b64decode(res["b64"]), mime=mime, kind=media_kind,
                           width=att.get("w") or None, height=att.get("h") or None)

    async def _generate(self, account: Account, prompt: str, images: list[InputImage],
                        kind: str, timeout: float, *,
                        on_progress: ProgressCallback | None,
                        cancel: asyncio.Event | None) -> MediaResult:
        # Media always starts a fresh thread, so keep tabs holding a chat (or a warm
        # thread) for chats.
        tab = await self._checkout(account, prefer=lambda t: not t.has_state and not t.warm)
        try:
            base = await self._prepare(tab, prompt, images)
            att = await self._wait_media(
                tab, base, kind, timeout, on_progress=on_progress, cancel=cancel,
            )
            return await self._download(tab, att, kind)
        except CDPError as exc:
            await self._close_tab(tab)
            message = f"browser error: {exc}"
            raise UpstreamError(message) from exc
        finally:
            await self._checkin(tab)

    async def generate_image(self, account: Account, req: ImageRequest) -> list[MediaResult]:
        prompt = self._media_prompt(req.prompt, "image", req.size)
        results: list[MediaResult] = []
        for _ in range(max(1, req.n)):
            r = await self._generate(
                account, prompt, req.reference_images, "image", req.timeout,
                on_progress=req.on_progress, cancel=req.cancel,
            )
            r.revised_prompt = req.prompt
            results.append(r)
        return results

    async def generate_video(self, account: Account, req: VideoRequest) -> MediaResult:
        prompt = self._media_prompt(req.prompt, "video", req.size, req.duration)
        images = [req.first_frame] if req.first_frame else []
        return await self._generate(
            account, prompt, images, "video", req.timeout,
            on_progress=req.on_progress, cancel=req.cancel,
        )

    # ------------------------------------------------------------ session
    def _live_tabs(self, account: Account) -> list[Tab]:
        """Tabs of ``account`` that are still open and not stale."""
        return [t for t in self._tabs.get(account.id, [])
                if not (t.closed or t.stale or t.session.closed)]

    def _retire_tabs(self, account: Account) -> list[Tab]:
        """Mark every tab stale and return the idle ones for immediate close."""
        tabs = self._tabs.get(account.id, [])
        idle: list[Tab] = []
        for tab in tabs:
            tab.stale = True
            if not tab.busy:
                idle.append(tab)
        return idle

    async def release_account(self, account_id: str) -> None:
        """Close every tab of ``account_id`` and stop warming it.

        Called when the account is removed, disabled or given new cookies. Idle tabs
        close now; a tab serving a request is marked stale and closes at check-in. The
        last tab to close disposes of the account's browser context."""
        task = self._warming.pop(account_id, None)
        if task and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self._quota_cache.pop(account_id, None)
        self._quota_locks.pop(account_id, None)
        async with self._tab_cond:
            self._generations[account_id] = self._generations.get(account_id, 0) + 1
            tabs = list(self._tabs.get(account_id, []))
            idle: list[Tab] = []
            for tab in tabs:
                tab.stale = True
                if not tab.busy:
                    idle.append(tab)
            orphan_ctx = (
                self._contexts.pop(account_id, None)
                if not tabs and not self._opening.get(account_id)
                else None
            )
        for tab in idle:
            await self._close_tab(tab)
        if orphan_ctx and self._browser and not self._browser.closed:
            with contextlib.suppress(Exception):
                await self._browser.send(
                    "Target.disposeBrowserContext", {"browserContextId": orphan_ctx},
                )
        if tabs:
            log.info("released account %s: closed %d idle tab(s), %d closing after use",
                     account_id, len(idle), len(tabs) - len(idle))

    async def renew_session(self, account: Account) -> SessionInfo:
        async with self._tab_cond:
            gen = self._generations.get(account.id, 0)
            live = self._live_tabs(account)
        jar, expires = dict(account.cookies), dict(account.cookie_expires)
        tracked = set(muse.SESSION_COOKIES) | set(muse.OPTIONAL_SESSION_COOKIES) | set(account.cookies)
        if live:
            # The session endpoint only rotates the short hatch_vml (48h). muse.ai also
            # re-issues hatch_sess to its own page now and then, so the current value
            # exists only in the browser context: start from it, so the saved account
            # holds the jar the page is actually using.
            with contextlib.suppress(CDPError, TimeoutError):
                seen, seen_exp = await self._read_cookies(live[0].session)
                for name in tracked:
                    if name not in seen:
                        continue
                    jar[name] = seen[name]
                    # Preserve original sign-in expiry for core login cookies.
                    if name in muse.SESSION_COOKIES:
                        if name not in expires and name in seen_exp:
                            expires[name] = seen_exp[name]
                    elif name in seen_exp:
                        expires[name] = seen_exp[name]
        info = await muse.renew_session(jar)
        merged_cookies = {**jar, **info.cookies}
        merged_expires = dict(expires)
        for name, exp in info.cookie_expires.items():
            if name in muse.SESSION_COOKIES and name in merged_expires:
                continue
            merged_expires[name] = exp
        result = SessionInfo(
            ok=info.ok,
            cookies=merged_cookies,
            cookie_expires=merged_expires,
            meta=info.meta,
        )
        rotated_names = (
            {k for k, v in merged_cookies.items() if jar.get(k) != v}
            | {k for k, v in merged_expires.items() if expires.get(k) != v}
        )
        # Cookies live in the account's browser context, so writing the rotated ones
        # through any open tab updates every tab and keeps hot and warm pages alive.
        if self._generations.get(account.id, 0) != gen:
            return result
        if live:
            if not rotated_names:
                return result
            rotated = account.model_copy(update={
                "cookies": merged_cookies,
                "cookie_expires": merged_expires,
            })
            with contextlib.suppress(CDPError, TimeoutError):
                await self._set_cookies(live[0].session, rotated, only=rotated_names)
                return result
        # Otherwise retire the account's tabs so new ones load the rotated cookies; a
        # tab in the middle of a request is closed when it is checked back in.
        async with self._tab_cond:
            idle = self._retire_tabs(account)
        for tab in idle:
            await self._close_tab(tab)
        return result

    # ------------------------------------------------------------ quota
    _QUOTA_CLICK_TIMEOUT = 8.0
    _QUOTA_READ_TIMEOUT = 12.0
    _ESCAPE_PAUSE = 0.1
    """Lets the UI finish closing before the next key or click."""

    def forget_quota(self, account_id: str) -> None:
        """Drop the cached snapshot so the next ``quota`` call reads the page again."""
        self._quota_cache.pop(account_id, None)

    def _cached_quota(self, account_id: str) -> dict[str, Any] | None:
        hit = self._quota_cache.get(account_id)
        if hit and time.time() - hit["fetched_at"] < quota_cache_seconds():
            return dict(hit)
        return None

    async def quota(self, account: Account) -> dict[str, Any]:
        """Read Settings -> Usage on an idle tab of ``account``.

        Returns ``plan``, ``weekly_used_pct``, ``resets_at``, ``extra_left``, ``found``,
        ``source`` ("browser") and ``fetched_at``. Cached per account for
        ``MUSE2API_QUOTA_CACHE_S`` (30 min) so the dashboard cannot hammer muse.ai;
        ``forget_quota`` bypasses it. Raises ``AccountBusy`` rather than touch a tab
        that is serving a request."""
        if hit := self._cached_quota(account.id):
            return hit
        async with self._quota_locks.setdefault(account.id, asyncio.Lock()):
            if hit := self._cached_quota(account.id):
                return hit
            tab = await self._checkout_idle(account)
            try:
                parsed = await self._read_quota(tab)
            except CDPError as exc:
                await self._close_tab(tab)
                message = f"browser error: {exc}"
                raise UpstreamError(message) from exc
            finally:
                await self._checkin(tab)
            snapshot = {**parsed, "source": "browser", "fetched_at": time.time()}
            self._quota_cache[account.id] = snapshot
            return dict(snapshot)

    def _idle_tabs(self, tabs: list[Tab]) -> list[Tab]:
        """Tabs that are free for checkout."""
        return [t for t in tabs if not (t.busy or t.stale or t.session.closed)]

    @staticmethod
    def _first_free_idle(idle: list[Tab]) -> Tab:
        """Prefer a tab without a conversation; the dialog does not navigate anyway."""
        return next((t for t in idle if not t.has_state), idle[0])

    def _all_busy(self, tabs: list[Tab], account: Account) -> bool:
        """Every tab is serving or opening; a quota read must not take one over."""
        return any(t.busy for t in tabs) or bool(self._opening.get(account.id))

    async def _checkout_idle(self, account: Account) -> Tab:
        """An idle tab of ``account`` without waiting; a fresh tab only when the account
        has none open or opening. Raises ``AccountBusy`` when every tab is in use."""
        async with self._tab_cond:
            tabs = [t for t in self._tabs.get(account.id, []) if not t.closed]
            idle = self._idle_tabs(tabs)
            if idle:
                tab = self._first_free_idle(idle)
                tab.busy = True
                return tab
            if self._all_busy(tabs, account):
                message = (
                    f"account '{account.id}' is serving a request; "
                    "try the quota again when it is idle"
                )
                raise AccountBusy(message)
        return await self._checkout(account, prefer=lambda t: not t.has_state)

    async def _click_js(self, tab: Tab, expr: str) -> bool:
        """Click the centre of the element ``expr`` locates, waiting for it to appear."""
        deadline = time.monotonic() + self._QUOTA_CLICK_TIMEOUT
        while True:
            pt = await tab.session.evaluate(expr)
            if isinstance(pt, dict) and "x" in pt and "y" in pt:
                for kind in ("mousePressed", "mouseReleased"):
                    await tab.session.send("Input.dispatchMouseEvent", {
                        "type": kind, "x": pt["x"], "y": pt["y"], "button": "left",
                        "clickCount": 1})
                return True
            if time.monotonic() >= deadline:
                return False
            await asyncio.sleep(0.15)

    async def _escape(self, tab: Tab) -> None:
        for _ in range(2):
            for kind in ("keyDown", "keyUp"):
                await tab.session.send("Input.dispatchKeyEvent", {
                    "type": kind, "key": "Escape", "code": "Escape",
                    "windowsVirtualKeyCode": 27, "nativeVirtualKeyCode": 27})
            await asyncio.sleep(self._ESCAPE_PAUSE)

    async def _poll_quota_dialog(self, tab: Tab) -> dict[str, Any]:
        """Poll the open settings dialog until it shows a usage percentage or times out."""
        deadline = time.monotonic() + self._QUOTA_READ_TIMEOUT
        while True:
            parsed = dom.parse_usage_text(await tab.session.evaluate(dom.QUOTA_DIALOG_TEXT))
            if parsed["found"] or time.monotonic() >= deadline:
                return parsed
            await asyncio.sleep(0.2)

    async def _close_settings_dialog(self, tab: Tab) -> None:
        """Close the settings dialog; retire the tab if it will not close."""
        try:
            await self._escape(tab)
            if await tab.session.evaluate(dom.QUOTA_DIALOG_TEXT):
                tab.stale = True
        except Exception:  # noqa: BLE001 - retiring the tab is the safe fallback
            tab.stale = True
        if tab.stale:
            log.warning("settings dialog stayed open on a tab of %s; retiring it",
                        tab.account_id)

    async def _read_quota(self, tab: Tab) -> dict[str, Any]:
        page: dict[str, Any] = await tab.session.evaluate(dom.PAGE_STATE) or {}
        if not page.get("hasInput"):  # a fresh tab is still on about:blank
            await self._new_thread(tab)
        await self._escape(tab)  # a menu left open would swallow the first click
        try:
            if not await self._click_js(tab, dom.QUOTA_SETTINGS_ENTRY):
                return {**dom.parse_usage_text(""), "error": "settings entry not found"}
            if not await self._click_js(tab, dom.QUOTA_MENU_ITEM):
                return {**dom.parse_usage_text(""), "error": "settings menu item not found"}
            return await self._poll_quota_dialog(tab)
        finally:
            # Never hand a tab back with the dialog open: close it, and retire the
            # tab when that did not work.
            await self._close_settings_dialog(tab)
