"""Long-running browser server process using Patchright.

Launches a persistent Chrome context with anti-detect settings and listens
on TCP port 9321 for JSON commands from the CLI client.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import functools
import hmac
import ipaddress
import itertools
import json
import logging
import os
import re
import secrets
import shlex
import signal
import socket
import struct
import sys
import time
import traceback
import weakref
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote, urlparse

from patchright_cli import __version__, daemon_pid, protocol, snapshot_text, values
from patchright_cli.background import browser_context_id, launch_background, new_background_page
from patchright_cli.capture import drawn
from patchright_cli.cli import COMMAND_SPECS, GLOBAL_FLAGS, RENAMED_FLAGS
from patchright_cli.debugger import SessionDebugger
from patchright_cli.link_click import LinkClick, LinkClicks, PlainClick, detach_soon, target_info
from patchright_cli.output_files import output_file
from patchright_cli.protocol import (
    DEFAULT_CDP_TIMEOUT,
    DEFAULT_PICK_WAIT,
    DEFAULT_PORT,
    SESSION_START_WAIT_SECONDS,
    read_daemon_token,
    token_path,
)
from patchright_cli.snapshot import EMPTY_SNAPSHOT, ai_snapshot, is_target_closed, probe_ref, save_snapshot
from patchright_cli.snapshot_text import SnapshotIndex, has_ref, normalize_ref, render_hits

logger = logging.getLogger("patchright-cli.daemon")

PROFILES_ROOT = Path.home() / ".patchright-cli" / "profiles"
# Profile names become directory names under PROFILES_ROOT, so keep them to
# characters every filesystem accepts and nothing that can climb out of it.
_PROFILE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

_dashboard_runners: dict[int, tuple] = {}
_dashboard_lock = asyncio.Lock()

# ---------------------------------------------------------------------------
# Command handler registry
# ---------------------------------------------------------------------------

COMMAND_HANDLERS: dict[str, ...] = {}


def register(name: str):
    """Decorator that registers a command handler."""

    def decorator(fn):
        COMMAND_HANDLERS[name] = fn
        return fn

    return decorator


# ---------------------------------------------------------------------------
# Session management — multiple named sessions each with their own context
# ---------------------------------------------------------------------------


DEFAULT_TAB = "default"

MAX_LOG_ENTRIES = 1000
# How many closed pages a session remembers, for popups of theirs that have not loaded yet.
MAX_CLOSED_OPENERS = 100
# How long a command waits for the lookup of a page or of its owner.
PLACING_SECONDS = 2.0

DOWNLOAD_WAIT_SECONDS = 5.0
# How long a click that follows no link waits for the page of a window it opened.
POPUP_WAIT_SECONDS = 5.0
# How long after a document is complete its `load` event may still be on its way.
LOAD_EVENT_SECONDS = 0.5
_REDIRECTS = frozenset({301, 302, 303, 307, 308})
# `attach --context=`: "new" creates an Isolated Context inside the Host's
# Chrome; "host" uses the Host Context (see GLOSSARY.md).
CDP_CONTEXT_MODES = ("new", "host")

# Which (session, tab) the current task is working in. A ContextVar rather than
# a field on Session because the daemon serves each CLI connection as its own
# asyncio Task, and a Task inherits a private copy of the context.
_ACTIVE_TAB: contextvars.ContextVar = contextvars.ContextVar("patchright_active_tab", default=None)


class TargetClosedError(Exception):
    """Same name as Patchright's, which is how `is_target_closed` tells one."""


class Tab:
    """One caller's view of a session: a page, its refs, and its own history.

    Everything here is per-caller. Two agents sharing a session must not see
    each other's refs or push each other's history, which is the whole point of
    `--tab`. Everything else -- the browser, its fingerprint, cookies, console
    and network logs -- stays on the Session, shared on purpose.

    `page is None` means "follow the session's current_tab", which is how the
    default tab keeps working with the index-based tab-select commands.
    """

    def __init__(self, name: str, page=None):
        self.name = name
        self.page = page
        # The raw text of this tab's latest full AI snapshot: what its refs were
        # read from, and the source of every printed view (snapshot.py).
        self.last_raw: str | None = None
        # Held while a snapshot or an element-to-ref probe is replacing the
        # page's ref map, so a concurrent command never sees a partial map.
        self.snapshot_lock = asyncio.Lock()
        self.history: list[str] = []
        self.history_index: int = -1
        self.codegen: list[str] | None = None
        # Its page closed or crashed outside the daemon. The tab stays until the
        # next command reports it as not open, so a command still running on it
        # never falls back to the default tab's page.
        self.gone = False


@dataclass(frozen=True, eq=False)
class _HostDownload:
    """A file's URL opened in a Host Context: that Chrome saves the file and reports no download."""

    page: object


class Session:
    """A single browser session (one persistent context, multiple pages/tabs)."""

    def __init__(
        self,
        name: str,
        context,
        pages: list | None = None,
        browser=None,
        is_attached: bool = False,
        uses_host_context: bool = False,
        cdp_endpoint: str | None = None,
        host_key: str | None = None,
        browser_context_id: str | None = None,
    ):
        self.name = name
        self.context = context
        # Set when Chrome closes the context: a person, a crash, a dropped connection, or this daemon.
        self._context_closed = asyncio.Event()
        self.browser = browser  # Browser handle for CDP-connected sessions (None for launch_persistent_context)
        self.is_attached = is_attached  # True if created via `attach --cdp=...`
        self.cdp_endpoint = cdp_endpoint
        # Identifies the Host's Chrome process, so two endpoint spellings of the
        # same browser count as one Host (see `_resolve_host_key`).
        self.host_key = host_key
        # True after `attach --context=host`. The Host Context's Pages, cookies
        # and storage belong to the Host, so this Session may only Detach from
        # it, never Close it.
        self.uses_host_context = uses_host_context
        self.browser_context_id = browser_context_id
        self.pages: list = pages or []
        # Pages this Session opened itself (plus popups they spawned). In a Host
        # Context these are the only Pages we may close; every other Page could
        # be the Host's, or a person's working in the same browser.
        self.own_pages: weakref.WeakSet = weakref.WeakSet()
        # What `attach` should tell the caller beyond the page info, e.g. that a
        # stale Session was replaced. Consumed by the attach handler.
        self.attach_notices: list[str] = []
        # Set by `--block-networks`; keeps frames off the address ranges it names.
        self.network_guard: NetworkGuard | None = None
        # True when `open --webmcp` launched Chrome with the WebMCP feature on.
        self.webmcp = False
        self.background = False
        self.headless = False
        self.current_tab: int = 0
        # The default tab's page closed or crashed outside the daemon, or
        # `tab-close` closed it and only named tabs were left. Its index would
        # otherwise slide onto a neighbour, and the next command would run on
        # someone else's tab. Cleared only by select_page.
        self._current_gone = False
        # By page, the one the default tab was on before it followed a new tab there.
        self._followed_from: weakref.WeakKeyDictionary[object, object | None] = weakref.WeakKeyDictionary()
        # The tabs that commands are opening right now, by name (DEFAULT_TAB for
        # `tab-new`), and the pages that arrived meanwhile and may be theirs.
        # Such a page is in `pages`, but no command holds it yet.
        self._opening: list[str] = []
        self._arriving_pages: weakref.WeakSet = weakref.WeakSet()
        # Tabs that commands are about to open (DEFAULT_TAB for `open <url>` and `tab-new`), in use
        # before any has a page. Commands that want the same new name take its lock in turn, so it gets one page.
        self._wanted_tabs: list[str] = []
        # A `close --tab` kept the session only for those, so it ends if the last of them fails.
        self.close_waits_for_opens = False
        self._tab_locks: weakref.WeakValueDictionary[str, asyncio.Lock] = weakref.WeakValueDictionary()
        # The pages that a `tab-new` still loads, and the popups of those, by the
        # page that `tab-new` opened. The default tab goes to none of them on its own.
        self._loading_pages: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
        # Moves of the default tab are numbered when they are asked for, so that a
        # slow `tab-new` does not undo one asked for after it.
        self._move_numbers = itertools.count(1)
        self._last_move = 0
        # Named tabs' pages, and the popups that came from them. The default
        # tab never moves to one of these on its own.
        self._named_callers_pages: weakref.WeakSet = weakref.WeakSet()
        self._had_named_tabs = False
        # New pages whose owner is still being looked up. A popup waits here for
        # its opener's, since it inherits it.
        self._placing: dict[object, asyncio.Event] = {}
        # Pages by the id of their main frame. A popup still names its opener's
        # frame when the opener has closed and Patchright no longer knows it.
        self._pages_by_frame: dict[str, object] = {}
        # The page of each command running in the default tab right now. The
        # default tab can move on to a popup before the command ends.
        self._default_command_pages: list = []
        self.link_clicks = LinkClicks()
        # A renderer crash leaves page.is_closed() False, so crashes are remembered here.
        self._crashed: weakref.WeakSet = weakref.WeakSet()
        self.tabs: dict[str, Tab] = {DEFAULT_TAB: Tab(DEFAULT_TAB)}
        # Whether anyone actually works in the implicit default tab. A session
        # opened only through `--tab` never touches it, and an untouched default
        # must not keep the browser alive after the last named tab closes.
        self.default_in_use: bool = True
        self.console_messages: list[dict] = []
        self.network_log: list[dict] = []
        self._request_ids = itertools.count()
        # Host Context only. A new page's first requests arrive before it is
        # known whether the Host or this Session opened it. They wait here, out
        # of every command's reach, until _claim_requests.
        self._unclaimed_requests: list[dict] = []
        # By frame, the navigation that no server has answered yet.
        self._unanswered: weakref.WeakKeyDictionary[object, object] = weakref.WeakKeyDictionary()
        self._known_pages: weakref.WeakSet = weakref.WeakSet()
        self.unreported_downloads: list = []
        # Pages of `open --no-downloads` and their popups.
        self._no_download_pages: weakref.WeakSet = weakref.WeakSet()
        # The downloads to refuse, and per download the task that settles it.
        self._refused: weakref.WeakSet = weakref.WeakSet()
        self._settling: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
        self._pending_dialog_action: tuple | None = None
        # Media features set by `set-color-scheme` and friends, as emulate_media
        # keyword arguments. emulate_media is per Page, so every Page this
        # Session sees gets them, including ones opened later.
        self.emulation: dict[str, str] = {}
        # Held while emulation changes and while it is applied to pages, so two
        # clients setting media at once can't leave pages disagreeing with it.
        self.emulation_lock = asyncio.Lock()
        # The Profile a Launched Session runs on (None for Attached Sessions).
        self.profile: Profile | None = None
        # Console capture is a session-wide opt-in, shared like its buffer.
        self._console_capture_enabled = False
        self._console_lock = asyncio.Lock()
        self._console_sessions: dict[int, object] = {}
        # Virtual WebAuthn authenticator, installed by the first passkey-* command.
        self._passkeys_installed = False
        self._passkey_lock = asyncio.Lock()
        self._video_cdp = None
        self._video_page = None
        self._video_frames: list[bytes] = []
        # Each frame's capture time, to pace the output at `_video_fps`.
        self._video_times: list[float] = []
        self._video_fps: int | None = None
        self._video_recording: bool = False
        self._video_chapters: list[tuple[int, str]] = []
        self._video_show_actions: dict | None = None
        self._tracing: bool = False
        # Active `route` interceptions: pattern -> (handler, fulfilled status).
        self._routes: dict[str, tuple] = {}
        # Refs shown by `highlight`, per page (by id): the native overlay can't
        # be queried, so this is what `highlight --hide` reports against.
        self.highlights: dict[int, set[str]] = {}
        # BrowserContext.debugger, wrapped by the first debugger-* command.
        self.debugger: SessionDebugger | None = None

    # -- internal helpers ---------------------------------------------------

    def get_debugger(self) -> tuple[SessionDebugger, bool]:
        """This Session's debugger, and whether this call created it."""
        if self.debugger is not None:
            return self.debugger, False
        self.debugger = SessionDebugger(self.context.debugger)
        return self.debugger, True

    async def _unattended(self, coro):
        """Await a teardown call, resuming any debugger pause it meets so it cannot hang."""
        if self.debugger is None:
            return await coro
        return await self.debugger.unattended(coro)

    async def setup_listeners(self):
        """Attach the context's close, network, dialog and page listeners."""
        self.context.on("close", lambda *_: self._context_closed.set())
        # Dialogs are handled on the context, not per page: a new page can show
        # one before its page listeners are attached, and with no listener at
        # all Playwright closes the dialog itself (a Host Page's included).
        self.context.on("dialog", lambda dialog: self._handle_dialog(dialog, dialog.page))
        # So are requests: a new page's first ones come before its page event.
        self.context.on("request", self._on_request)
        self.context.on("response", self._on_response)
        self.context.on("request", self._on_navigating)
        self.context.on("response", lambda response: self._on_answered(response.request))
        self.context.on("requestfailed", self._on_answered)
        for page in self.pages:
            self._watch_page(page)
            self._known_pages.add(page)
        self.context.on("page", lambda page: asyncio.ensure_future(self._on_new_page(page)))

    def _watch_page(self, page) -> None:
        # Chrome reports pages a person, the page or the Host closed. A crashed
        # page is gone too: Patchright fails every later call on it, reload
        # included, so it is closed when the session may close it.
        page.on("close", lambda *_: self._forget_page(page, outside=True))
        page.on("crash", lambda *_: self._on_crash(page))
        page.on("download", self._on_download)

    def _is_dead(self, page) -> bool:
        return page.is_closed() or page in self._crashed

    def _on_crash(self, page) -> None:
        self._crashed.add(page)
        self._forget_page(page, outside=True)
        if self.may_close_page(page):
            asyncio.ensure_future(self._close_quietly(page))

    async def _close_quietly(self, page) -> None:
        with contextlib.suppress(Exception):
            await self._unattended(page.close())

    async def _on_new_page(self, page):
        # Before any await: a popup can close (or crash) while this runs.
        self._watch_page(page)
        if self._is_dead(page):
            return
        self._placing[page] = asyncio.Event()
        link = None
        try:
            opener, link, named = await self._origin_of(page)
            await self._take_in_page(page, opener, link, named)
        finally:
            self._placed(page)
            if link is not None:
                link.tab_ready(page)

    def _placed(self, page) -> None:
        """The owner of `page` is settled: let the popups it opened go on."""
        if (placing := self._placing.pop(page, None)) is not None:
            placing.set()

    async def _origin_of(self, page) -> tuple[object | None, LinkClick | None, bool | None]:
        """The page that opened `page`, and the link click that did (see LinkClicks.take_tab)."""
        info, link, named = await self._identify(page)
        try:
            opener = await page.opener()
        except Exception:
            opener = None
        if opener is None:
            # An iframe's frame is not among these, so its popup stays unknown.
            opener = self._pages_by_frame.get(info.get("openerFrameId"))
        return opener, link, named

    async def _identify(self, page) -> tuple[dict, LinkClick | None, bool | None]:
        """Remember `page` by its main frame. Returns its CDP target info, and the click that waits for it.

        Does nothing in a session where every page is the default caller's: no CDP session without a use for it.
        """
        shared = self.uses_host_context or self._had_named_tabs or self._named_tab_opening
        # A popup inherits `--no-downloads`, also from an opener that has closed meanwhile.
        if not (shared or self.link_clicks.expects_tabs or self._no_download_pages):
            return {}, None, None
        with contextlib.suppress(Exception):
            cdp = await self.context.new_cdp_session(page)
            try:
                info = await target_info(cdp)
                link, named = self.link_clicks.take_tab(info["targetId"])
                # A Ctrl+click's tab has no opener, so only the click says where it came from.
                self._inherit_refusal(page, self.link_clicks.opened_from.pop(info["targetId"], None))
                with contextlib.suppress(Exception):
                    await self.link_clicks.forget_closed(cdp)
            finally:
                detach_soon(cdp)
            # A page's target has the id of its main frame, also after it went to another site.
            self._pages_by_frame[info["targetId"]] = page
            self._drop_old_openers()
            return info, link, named
        return {}, None, None

    async def _take_in_page(self, page, opener, link: LinkClick | None, named: bool | None) -> None:
        if (placing := self._placing.get(opener)) is not None:
            await placing.wait()
        if self.uses_host_context and opener is not None and opener in self.own_pages:
            self.own_pages.add(page)
        self._inherit_refusal(page, opener)
        tracked = page in self.pages
        if not tracked:
            # A link click already knows its tab, which has no opener after a Ctrl+click.
            arriving = opener is None and named is None and bool(self._opening)
            if arriving:
                self._arriving_pages.add(page)
            if named is None:
                # A page without an opener: one that a command or a person
                # opened, or a popup of an iframe whose page has closed. The last
                # may be a named tab's, so it is not taken for the default's.
                if opener is None:
                    named = self._had_named_tabs or self._named_tab_opening
                else:
                    named = opener in self._named_callers_pages
            if named:
                self._named_callers_pages.add(page)
            if opener is not None and (root := self._loading_pages.get(opener)) is not None:
                self._loading_pages[page] = root
        self._placed(page)
        self._claim_requests(page)
        if self._is_dead(page):
            if page in self._crashed and self.may_close_page(page):
                # Ownership is only known now, after the crash handler ran.
                asyncio.ensure_future(self._close_quietly(page))
            return
        if not tracked:
            # A named tab's page belongs to that tab. While the default tab's
            # page is gone, a new page came from some other tab. Taking either
            # would put the default caller on someone else's tab.
            # A tab the Host opened is not the default caller's either. One that a
            # command is opening is that command's to select, once it is ready, and
            # a popup of one that still loads would take the default tab there early.
            waits = arriving or page in self._loading_pages
            if self._current_gone or named or waits or self._is_host_page(page):
                self.pages.append(page)
            else:
                self._followed_from[page] = self._default_page
                self.select_page(page)
                if link is not None:
                    link.followed = True
        # Emulate before the listener setup awaits, so a popup's own scripts
        # see the session's media features as early as possible.
        await self.apply_emulation(page)
        # Console requires the session's explicit opt-in because enabling CDP
        # Runtime makes it detectable.
        if self._console_capture_enabled:
            await self._start_page_console_capture(page, include_startup=True)

    async def apply_emulation(self, page) -> None:
        """Give `page` this Session's emulated media features, if any are set."""
        async with self.emulation_lock:
            if self.emulation and not page.is_closed() and not self._is_host_page(page):
                await page.emulate_media(**self.emulation)

    async def start_console_capture(self) -> bool:
        """Opt this session into console capture, including future pages.

        Patchright suppresses page.on('console'), so this goes through CDP. But
        an enabled Runtime domain is itself a detected signal: it makes Chrome
        serialise logged Errors, which fingerprinting scripts probe with
        Error.prepareStackTrace. Attach-time enabling therefore marks every
        page as automated, so the domain is enabled on the first `console`
        command instead. Earlier messages are unavailable. Closing and reopening
        the session resets the opt-in.
        """
        self._console_capture_enabled = True
        capturing = True
        for page in list(self.pages):
            if not page.is_closed() and not await self._start_page_console_capture(page):
                capturing = False
        return capturing

    async def _start_page_console_capture(self, page, *, include_startup: bool = False) -> bool:
        # The Host's own tabs are not captured: Runtime.enable would mark them
        # as automated and record the person's own console output.
        if self._is_host_page(page):
            return True
        # Commands and the context's page event can race to attach to one page.
        async with self._console_lock:
            if page.is_closed():
                self._console_sessions.pop(id(page), None)
                return False
            if id(page) in self._console_sessions:
                return True

            def on_close():
                self._console_sessions.pop(id(page), None)

            page.on("close", on_close)
            try:
                for _ in range(2):
                    cdp = None
                    active = False
                    try:
                        cdp = await page.context.new_cdp_session(page)
                        # Ignore backlog from before the opt-in. On later pages,
                        # keep startup messages that raced the context's page event.
                        cdp.on(
                            "Runtime.consoleAPICalled",
                            lambda event, capture=cdp: (
                                self._on_console_event(event, page)
                                if self._console_sessions.get(id(page)) is capture
                                else None
                            ),
                        )
                        if include_startup:
                            self._console_sessions[id(page)] = cdp
                        await cdp.send("Runtime.enable")
                        if page.is_closed():
                            return False
                        self._console_sessions[id(page)] = cdp
                        active = True
                        return True
                    except Exception:
                        if page.is_closed():
                            return False
                    finally:
                        if cdp is not None and not active:
                            if self._console_sessions.get(id(page)) is cdp:
                                self._console_sessions.pop(id(page), None)
                            with contextlib.suppress(Exception):
                                await cdp.detach()
                return False
            finally:
                if id(page) not in self._console_sessions:
                    page.remove_listener("close", on_close)

    def _on_console_event(self, event, page):
        try:
            url = page.url
        except Exception:
            url = ""
        self.console_messages.append(
            {
                "type": event["type"],
                "text": " ".join(str(a.get("value", a.get("description", ""))) for a in event.get("args", [])),
                "url": url,
                "ts": time.time(),
                # CDP's Runtime.Timestamp: when the page logged it, in ms since the
                # epoch -- what ConsoleMessage.timestamp reports.
                "timestamp": event.get("timestamp", time.time() * 1000),
            }
        )
        del self.console_messages[:-MAX_LOG_ENTRIES]

    def _is_host_page(self, page) -> bool:
        """A Page of the Host's own browsing: in a Host Context, one this Session did not open."""
        return self.uses_host_context and page not in self.own_pages

    def _on_download(self, download) -> None:
        if not self._is_host_page(download.page):
            self.unreported_downloads.append(download)
            # Refused now where that is known, so that a later `--no-downloads` leaves this download alone. A page
            # that is still being placed may be a popup that has not inherited it yet.
            placing = self._placing.get(download.page)
            if placing is None:
                self._refuse_if_marked(download)
            self._settling[download] = asyncio.ensure_future(self._settle_download(download, placing))

    async def refuse_downloads(self, page) -> None:
        """Save no download of `page`, or of the popups it opens from now on."""
        self._no_download_pages.add(page)
        # Records its frame, by which a popup still knows it after it has closed. A busy page may not answer.
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(PLACING_SECONDS):
                await self._identify(page)

    def _inherit_refusal(self, page, source) -> None:
        """A popup takes no download if `source`, the page that opened it, takes none."""
        if source in self._no_download_pages:
            self._no_download_pages.add(page)

    def _refuse_if_marked(self, download) -> None:
        if download.page in self._no_download_pages:
            self._refused.add(download)

    async def _settle_download(self, download, placing: asyncio.Event | None) -> dict | None:
        """Refuse `download` if asked to, else wait for its end. Returns its entry, or None for one to save."""
        if placing is not None:
            await placing.wait()
            self._refuse_if_marked(download)
        if download not in self._refused:
            with contextlib.suppress(Exception):
                await download.failure()
            return None
        name = download.suggested_filename
        try:
            await _discard(download)
        except Exception as exc:
            return {"state": "failed", "suggested_filename": name, "error": str(exc).partition("\n")[0]}
        return {"state": "refused", "suggested_filename": name}

    def settling(self, download) -> asyncio.Future | None:
        return self._settling.get(download)

    def file_left_to_host(self, page) -> Callable[[], None] | None:
        """For `_load`: in a Host Context, list a file's URL for the next reply, since Chrome reports no download."""
        if not self.uses_host_context:
            return None
        return lambda: self.unreported_downloads.append(_HostDownload(page))

    def take_downloads(self) -> list:
        tab = self.active_tab
        if tab.page is not None:
            taken = [d for d in self.unreported_downloads if d.page is tab.page]
        else:
            named = [t.page for t in self.tabs.values() if t.page is not None]
            taken = [d for d in self.unreported_downloads if d.page not in named]
        self.unreported_downloads = [d for d in self.unreported_downloads if d not in taken]
        return taken

    @staticmethod
    def _page_of(req):
        """The page a request came from, or None while Patchright does not know it yet."""
        try:
            return req.frame.page
        except Exception:
            return None

    def _claim_requests(self, page) -> None:
        """Log the requests `page` made before it was known whose it is, or drop them if it is the Host's."""
        self._known_pages.add(page)
        if not self._unclaimed_requests:
            return
        waiting = self._unclaimed_requests
        self._unclaimed_requests = [e for e in waiting if self._page_of(e["_request"]) is not page]
        if not self._is_host_page(page):
            self.network_log += [e for e in waiting if self._page_of(e["_request"]) is page]
            self.network_log.sort(key=lambda e: e["id"])
            del self.network_log[:-MAX_LOG_ENTRIES]

    def clear_requests(self) -> None:
        """Empty the request log, including requests whose page is not known yet."""
        self.network_log.clear()
        self._unclaimed_requests.clear()

    def _on_request(self, req):
        if req.service_worker:
            return
        log = self.network_log
        if self.uses_host_context:
            # The Host's own browsing is not ours to record: its requests carry
            # their cookies, auth headers and form posts.
            page = self._page_of(req)
            if page is None or (page not in self.own_pages and page not in self._known_pages):
                log = self._unclaimed_requests
            elif self._is_host_page(page):
                return
        request_id = next(self._request_ids)
        try:
            entry = {
                "id": request_id,
                "method": req.method,
                "url": req.url,
                "resource": req.resource_type,
                "ts": time.time(),
                "request_headers": dict(req.headers or {}),
                "post_data": req.post_data,
                "_request": req,
            }
        except Exception:
            entry = {
                "id": request_id,
                "method": getattr(req, "method", "?"),
                "url": getattr(req, "url", "?"),
                "resource": getattr(req, "resource_type", "?"),
                "ts": time.time(),
                "request_headers": {},
                "post_data": None,
                "_request": req,
            }
        log.append(entry)
        del log[:-MAX_LOG_ENTRIES]

    def _on_navigating(self, request) -> None:
        with contextlib.suppress(Exception):  # a new tab's request may not know its frame yet
            if request.is_navigation_request():
                self._unanswered[request.frame] = request

    def _on_answered(self, request) -> None:
        for frame in [frame for frame, waiting in self._unanswered.items() if waiting is request]:
            del self._unanswered[frame]

    def is_leaving(self, frame) -> bool:
        """Whether `frame` waits for its next page to answer. Chrome may run no script in it until then."""
        return frame in self._unanswered

    def _on_response(self, resp):
        try:
            req = resp.request
        except Exception:
            return
        for entry in itertools.chain(reversed(self._unclaimed_requests), reversed(self.network_log)):
            if entry.get("_request") is req:
                try:
                    entry["status"] = resp.status
                    entry["status_text"] = resp.status_text
                    entry["response_headers"] = dict(resp.headers or {})
                except Exception:
                    pass
                entry["_response"] = resp
                return

    def _handle_dialog(self, dialog, page=None):
        """Auto-handle dialogs based on pending action or auto-dismiss.

        A dialog on the Host's own Page is left open for the person to answer.
        """
        import asyncio

        if page is not None and self._is_host_page(page):
            return
        action = self._pending_dialog_action
        self._pending_dialog_action = None

        async def _do():
            if action and action[0] == "accept":
                await dialog.accept(action[1] or "")
            elif action and action[0] == "dismiss":
                await dialog.dismiss()
            else:
                await dialog.dismiss()  # default: dismiss

        asyncio.ensure_future(_do())

    # -- page access --------------------------------------------------------

    @property
    def page(self):
        pinned = self.active_tab.page
        return pinned if pinned is not None else self._default_page

    @property
    def _default_page(self):
        if self._current_gone or not self.pages:
            return None
        idx = max(0, min(self.current_tab, len(self.pages) - 1))
        return self.pages[idx]

    # -- per-tab state, proxied to the active tab ---------------------------
    #
    # Handlers read `session.last_raw` and friends without knowing which
    # caller they are serving. Routing lives in one place (activate_tab) rather
    # than in every handler.

    @property
    def last_raw(self) -> str | None:
        return self.active_tab.last_raw

    @last_raw.setter
    def last_raw(self, value: str | None) -> None:
        self.active_tab.last_raw = value

    @property
    def _history(self) -> list[str]:
        return self.active_tab.history

    @_history.setter
    def _history(self, value: list[str]) -> None:
        self.active_tab.history = value

    @property
    def _history_index(self) -> int:
        return self.active_tab.history_index

    @_history_index.setter
    def _history_index(self, value: int) -> None:
        self.active_tab.history_index = value

    @property
    def _codegen(self) -> list[str] | None:
        return self.active_tab.codegen

    @_codegen.setter
    def _codegen(self, value: list[str] | None) -> None:
        self.active_tab.codegen = value

    # -- tab lifecycle ------------------------------------------------------

    @property
    def active_tab(self) -> Tab:
        """The tab this task is working in.

        Read from a ContextVar rather than an instance field. The daemon serves
        each CLI connection as its own asyncio Task, and a Task gets a private
        copy of the context, so two agents can be mid-command at once without
        seeing each other's binding. As a plain field this was a shared pointer:
        whoever activated last owned every post-await write, so a command that
        suspended came back storing its refs and history on someone else's tab.

        The binding carries the Session itself, so a tab cannot be honoured
        against another session, a reopened one of the same name included. It holds
        the Tab itself, not its name: when the tab is dropped or its name reused
        mid-command, the command keeps working on the tab it started on.
        """
        bound = _ACTIVE_TAB.get()
        if bound is not None and bound[0] is self:
            return bound[1]
        return self._ensure_default_tab()

    def _ensure_default_tab(self) -> Tab:
        """The default tab, recreated if it was closed. Never raises."""
        tab = self.tabs.get(DEFAULT_TAB)
        if tab is None:
            tab = Tab(DEFAULT_TAB)
            self.tabs[DEFAULT_TAB] = tab
        return tab

    def activate_tab(self, name: str) -> Tab:
        """Route this task's state access to `name`. Raises KeyError if unknown."""
        tab = self.tabs[name]
        _ACTIVE_TAB.set((self, tab))
        return tab

    async def open_tab(self, name: str, *, background: bool | None = None) -> Tab:
        """Return the named tab, giving it a fresh page on first use."""
        lock = self._tab_locks.setdefault(name, asyncio.Lock())
        with self.wanting_tab(name):
            async with lock:
                existing = self.tabs.get(name)
                if existing is not None and not existing.gone:
                    return existing
                # Leaves the default tab's page alone: whatever it does meanwhile (a
                # close outside, a tab-select) stands.
                async with self._opening_page(name, background=background) as page:
                    self._had_named_tabs = True
                    tab = Tab(name, page)
                    if self._is_dead(page):
                        tab.gone = True
                    elif page not in self.pages:
                        self.pages.append(page)
                    self.tabs[name] = tab
                    self._named_callers_pages.add(page)
        return tab

    @property
    def has_pending_opens(self) -> bool:
        return bool(self._wanted_tabs)

    @contextlib.contextmanager
    def wanting_tab(self, name: str):
        """Count the tab `name` as in use while a command is about to open it."""
        self._wanted_tabs.append(name)
        try:
            yield
        finally:
            self._wanted_tabs.remove(name)

    @contextlib.asynccontextmanager
    async def opening_default_page(self):
        """Open a page that becomes the default tab's when the block ends, also when it fails.

        Until then commands stay on the page the default tab has, however long the new one loads.
        """
        move = next(self._move_numbers)
        async with self._opening_page(DEFAULT_TAB) as page:
            if page not in self.pages and not self._is_dead(page):
                self.pages.append(page)
            self._loading_pages[page] = page
        with self.default_tab_command(page):
            try:
                yield page
            finally:
                for loaded in [p for p, root in self._loading_pages.items() if root is page]:
                    del self._loading_pages[loaded]
                if move > self._last_move or self._current_gone:
                    self.select_page(page, move)

    @contextlib.asynccontextmanager
    async def _opening_page(self, name: str, *, background: bool | None = None):
        """Open a page for the tab `name`, and keep it from other commands until the block has given it to that tab."""
        self._opening.append(name)
        try:
            page = await self.new_page(background=background)
            self._arriving_pages.discard(page)
            yield page
        finally:
            self._opening.remove(name)
            if not self._opening:
                self._arriving_pages.clear()
            if not self._had_named_tabs and not self._named_tab_opening:
                # Every named tab failed to open, so what arrived meanwhile was not one's.
                self._named_callers_pages.clear()

    @property
    def _named_tab_opening(self) -> bool:
        return any(name != DEFAULT_TAB for name in self._opening)

    def named_owner(self, page) -> str | None:
        """The name of the named tab that `page` belongs to, if any."""
        return next((name for name, tab in self.tabs.items() if tab.page is page), None)

    def is_opening(self, name: str) -> bool:
        return name in self._wanted_tabs

    def may_be_opening(self, page) -> bool:
        """Whether `page` may belong to a tab that a command is still opening."""
        return page in self._arriving_pages

    def adopt_page(self, name: str, page) -> None:
        """Make `page`, which no named tab owns, the named tab `name`."""
        self._had_named_tabs = True
        was_default = page is self._default_page
        self.tabs[name] = Tab(name, page)
        self._named_callers_pages.add(page)
        if was_default:
            self._move_default_near(self.pages.index(page))

    async def close_tab(self, name: str) -> bool:
        """Close one named tab's page. Returns whether any tab is still in use.

        False means the caller closed the last tab in use and the session itself
        should go, which is how concurrent agents clean up without having to
        coordinate: each closes its own, and the last one out ends the browser.

        The pages no named tab owns (the default tab's) count as in use only
        when someone actually works in the default tab -- otherwise a
        `--tab`-only workflow could close every tab it opened and still leave a
        browser running forever on the blank page it launched with.

        The default tab cannot be closed here: it pins no page of its own, so
        there is nothing to close short of the session.
        """
        if name == DEFAULT_TAB:
            raise ValueError("the default tab closes with its session")
        tab = self.tabs.pop(name)
        page = tab.page
        if page is not None:
            self._forget_page(page)
            try:
                await self._unattended(page.close())
            except Exception:
                pass

        in_use, _unused = self.tab_counts()
        return in_use > 0

    def tab_counts(self) -> tuple[int, int]:
        """How many tabs are in use, and how many open pages are not.

        A named tab is in use. The pages no named tab owns are the default
        tab's: in use once someone works in the default tab, otherwise unused
        (the page Chrome launched with, in a session opened only through
        `--tab`). A tab that a command is still opening is in use too.
        """
        named = {id(tab.page) for name, tab in self.tabs.items() if name != DEFAULT_TAB and not tab.gone}
        wanted = set(self._wanted_tabs)
        opening = {name for name in wanted - {DEFAULT_TAB} if name not in self.tabs or self.tabs[name].gone}
        # The default tab counts once, and `_opening` already has it while `tab-new` gets its page.
        wants_default = int(DEFAULT_TAB in wanted and DEFAULT_TAB not in self._opening)
        in_use = len(named) + len(opening) + self._opening.count(DEFAULT_TAB)
        # A page that arrived while a tab opens is probably that tab's, counted above.
        others = sum(1 for page in self.pages if id(page) not in named and page not in self._arriving_pages)
        # `_loading_pages`: a `tab-new` whose page is still loading.
        if self.default_in_use or self._loading_pages:
            # The pages in `others` are the default tab's, and already count for it.
            return in_use + others or wants_default, 0
        return in_use + wants_default, others

    @contextlib.contextmanager
    def default_tab_command(self, page):
        """Hold `page` for a command that works on it in the default tab, until the command ends."""
        self._default_command_pages.append(page)
        try:
            yield
        finally:
            self._default_command_pages.remove(page)

    def default_tab_needs(self, page) -> bool:
        """Whether the default tab's callers work on `page`, or one of their commands still runs there."""
        held = self._default_command_pages
        return page in held or (page is self._default_page and (self.default_in_use or bool(held)))

    def note_default_tab_use(self, succeeded: bool, pageless: bool) -> None:
        """Record that a command just worked in the default tab, if it really did.

        Called from the task that ran it, while that task is still routed to the
        default tab. A command that was refused for want of a page never gets
        here; one whose page closed under it leaves no live page and does not
        count. A command that needs no page to start (`tab-new`, `tab-select`)
        counts only when it succeeded, since only then did it give the tab one.
        """
        page = self.page
        if page is None or self._is_dead(page):
            return
        if succeeded or not pageless:
            self.default_in_use = True

    def select_page(self, page, move: int | None = None) -> None:
        """Make `page` the default tab's page, tracking it first if it is new. `move` is its number if it has one."""
        if self._is_dead(page):
            return
        self._last_move = max(self._last_move, move or next(self._move_numbers))
        if page not in self.pages:
            self.pages.append(page)
        self.current_tab = self.pages.index(page)
        self._current_gone = False
        if self.named_owner(page) is None:
            self._named_callers_pages.discard(page)

    def _forget_page(self, page, *, outside: bool = False) -> None:
        """Stop tracking `page`. Every removal goes through here; idempotent.

        When a command closed the default tab's page, the default tab moves on
        (see _move_default_near). `outside` means Chrome reported it closed or
        crashed instead: then the default tab only moves back from a tab that never
        had a page (see _page_before), and a named tab on it is marked gone.
        """
        self._console_sessions.pop(id(page), None)
        for frame in [frame for frame, known in self._pages_by_frame.items() if known is page]:
            # Last in line to be dropped: those that closed first go first.
            self._pages_by_frame[frame] = self._pages_by_frame.pop(frame)
        self._drop_old_openers(page)
        if outside:
            for tab in self.tabs.values():
                if tab.page is page:
                    tab.gone = True
        if page not in self.pages:
            return
        removed_index = self.pages.index(page)
        self.pages.remove(page)
        if removed_index == self.current_tab and not self._current_gone:
            if not outside:
                self._move_default_near(removed_index)
            elif (before := self._page_before(page)) is not None:
                self.current_tab = self.pages.index(before)
            else:
                self._current_gone = True
        # Follow the page current_tab pointed at. Clamping alone silently
        # reassigns the default caller to its neighbour when an earlier page
        # is the one that went.
        elif removed_index < self.current_tab:
            self.current_tab -= 1
        self.current_tab = max(0, min(self.current_tab, len(self.pages) - 1))

    def _page_before(self, page):
        """The page the default tab followed `page` from, if `page` closed without ever having an address.

        Chrome opens a tab for a link or `window.open`, and closes it when the address turns out to be a file. On a
        busy computer the default tab gets there first. A tab opened from such a tab leads back through it.
        """
        while page is not None and page not in self.pages and not page.url:
            page = self._followed_from.get(page)
        return page if page in self.pages and page not in self._named_callers_pages else None

    def _drop_old_openers(self, closing=None) -> None:
        """Forget all but the latest closed pages. `closing` is a page that is about to close."""
        closed = [frame for frame, page in self._pages_by_frame.items() if page is closing or self._is_dead(page)]
        for frame in closed[:-MAX_CLOSED_OPENERS]:
            del self._pages_by_frame[frame]

    def _move_default_near(self, index: int) -> None:
        """Move the default tab to the first eligible page from `index` on, else the last before it.

        Eligible is a page this session opened that did not come from a named
        tab and that no `tab-new` still loads. Without one the default tab has no page, and the caller picks.
        """
        candidates = itertools.chain(range(index, len(self.pages)), range(index - 1, -1, -1))
        successor = next(
            (
                i
                for i in candidates
                if self.pages[i] not in self._named_callers_pages
                and self.pages[i] not in self._loading_pages
                and not self._is_host_page(self.pages[i])
            ),
            None,
        )
        if successor is None:
            self._current_gone = True
        else:
            self.current_tab = successor

    @property
    def is_isolated_attached(self) -> bool:
        return self.is_attached and not self.uses_host_context

    async def ensure_background_context_id(self) -> str | None:
        if not self.is_isolated_attached:
            return None
        lookup_error = None
        if self.browser_context_id is None:
            try:
                self.browser_context_id = await browser_context_id(self.context)
            except Exception as exc:
                lookup_error = exc
        if self.browser_context_id is None:
            raise RuntimeError(
                "Cannot open a background tab in an isolated attached context: "
                "could not determine its browserContextId. Drop --background to open in the foreground."
            ) from lookup_error
        return self.browser_context_id

    @property
    def browser_ended(self) -> bool:
        """Whether Chrome closed the context. Pages say nothing about this: a live browser can have none."""
        return self._context_closed.is_set()

    async def _unless_closed(self, opening: Awaitable):
        """Await `opening` a page. Patchright can leave that unanswered when the context closes under it."""
        opening = asyncio.ensure_future(opening)
        closed = asyncio.ensure_future(self._context_closed.wait())
        try:
            await asyncio.wait({opening, closed}, return_when=asyncio.FIRST_COMPLETED)
            if not opening.done():
                # Its own error usually follows at once.
                await asyncio.wait({opening}, timeout=1)
            page = opening.result() if opening.done() else None
            # A page that arrives after the context has closed is no use to anyone.
            if page is None or self._context_closed.is_set():
                raise TargetClosedError("Target page, context or browser has been closed")
            return page
        finally:
            closed.cancel()
            opening.cancel()

    async def new_page(self, *, background: bool | None = None):
        """Open a Page in this Session's context and record it as ours."""
        use_background = self.background if background is None else background
        if use_background:
            bc_id = await self.ensure_background_context_id()
            if bc_id is not None:
                opening = new_background_page(self.context, browser_context_id=bc_id)
            else:
                opening = new_background_page(self.context)
        else:
            opening = self.context.new_page()
        page = await self._unless_closed(opening)
        self.own_pages.add(page)
        if page in self._crashed:
            # It crashed before it was ours, so the crash handler could not close it.
            await self._close_quietly(page)
            return page
        # The context's "page" handler applies this too, but runs as a task;
        # applying here means the caller never navigates an unemulated page.
        await self.apply_emulation(page)
        if self._console_capture_enabled:
            await self._start_page_console_capture(page, include_startup=True)
        return page

    def may_close_page(self, page) -> bool:
        """Whether this Session may close `page` -- in a Host Context, only its own."""
        return not self.uses_host_context or page in self.own_pages

    async def detach(self) -> None:
        """Detach: let go of the browser, leaving everything the Host owns untouched.

        In a Host Context, the Pages this Session opened are closed first so it
        leaves no stray tabs behind. `browser.close()` on a CDP-connected browser
        only drops the connection (and any context we created over it); it never
        closes the Host Context.
        """
        if self.uses_host_context:
            # A popup of ours that has just arrived may still wait to be known as ours.
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(PLACING_SECONDS):
                    while self._placing:
                        await next(iter(self._placing.values())).wait()
            for page in list(self.pages):
                if page in self.own_pages:
                    try:
                        await self._unattended(page.close())
                    except Exception:
                        pass
        if self.browser is not None:
            await self._unattended(_disconnect_quietly(self.browser))

    async def end(self) -> None:
        """End the Session the strongest way it is allowed to.

        Close what it owns; Detach from a Host Context, which it never owns.
        Used by bulk teardown (`close-all`, `kill-all`, daemon shutdown).
        """
        if self.uses_host_context:
            await self.detach()
            return
        try:
            await self._unattended(self.context.close())
        except Exception:
            pass
        if self.browser is not None:
            await self._unattended(_disconnect_quietly(self.browser))

    def debugging(self) -> bool:
        """Whether the debugger is armed or holds a call."""
        return self.debugger is not None and (self.debugger.armed or self.debugger.paused)

    async def check_navigation(self, url: str, web_only: bool = False) -> None:
        """Raise when this Session's guard, or a request's `--web-only`, refuses navigating to `url`."""
        await _check_navigation(self.network_guard, url, web_only)

    async def goto(self, page, url: str, web_only: bool = False, timeout: float | None = None) -> None:
        """Navigate `page` to `url`. Every navigation the daemon starts goes through here.

        `web_only` comes from the request (the MCP server sends `--web-only` on every
        call), so it holds for this navigation without changing the session's guard.
        `timeout` (ms) likewise: the page's default, which other commands share, stays.
        """
        await _guarded_goto(
            self.network_guard, page, url, web_only, self.debugging, timeout, self.file_left_to_host(page)
        )

    def push_history(self, url: str) -> None:
        """Record a URL in our navigation history. Chrome's error page is not one: there is nothing to go back to."""
        if url.startswith("chrome-error:") or (self._history and self._history[self._history_index] == url):
            return
        self._history = self._history[: self._history_index + 1]
        history = self._history
        history.append(url)
        self._history_index = len(history) - 1

    async def go_back(self, web_only: bool = False) -> str | None:
        if self._history_index <= 0:
            return None
        url = self._history[self._history_index - 1]
        await self.goto(self.page, url, web_only)
        self._history_index -= 1
        return url

    async def go_forward(self, web_only: bool = False) -> str | None:
        if self._history_index >= len(self._history) - 1:
            return None
        url = self._history[self._history_index + 1]
        await self.goto(self.page, url, web_only)
        self._history_index += 1
        return url


DEFAULT_MOBILE_DEVICE = "Pixel 7"

# `show --annotate` waits on a human, so the window is minutes rather than the
# seconds a browser action gets. The CLI stretches its socket timeout to match.
DEFAULT_ANNOTATE_WAIT = 300.0

# The daemon owns a live browser and its login state, so it should outlive an
# agent that pauses to think. 30 minutes matches camoufox-cli.
DEFAULT_IDLE_TIMEOUT = 1800.0
IDLE_TIMEOUT_ENV = "PATCHRIGHT_CLI_IDLE_TIMEOUT"

# Patchright starts Chrome with --no-sandbox unless told otherwise. Read from the
# daemon's own environment, which the CLI passes on when it spawns the daemon.
CHROME_SANDBOX_ENV = "PATCHRIGHT_CLI_CHROME_SANDBOX"


def _parse_idle_timeout(value) -> float:
    """Seconds of idleness before the daemon exits. Raises ValueError if unusable.

    `bool` is rejected explicitly: it subclasses `int`, so a bare `--timeout`
    flag would otherwise parse as 1 second and kill the daemon immediately.
    """
    if isinstance(value, bool):
        raise ValueError("Give --timeout a value in seconds, e.g. --timeout=1800.")
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"Invalid --timeout value: {value!r}. Expected seconds.") from None
    if seconds <= 0:
        raise ValueError(f"Invalid --timeout value: {seconds}. Expected a positive number of seconds.")
    return seconds


def resolve_idle_timeout(env_value: str | None) -> float:
    """Idle timeout from the environment, falling back to the default.

    An unusable value falls back rather than raising: the daemon runs detached
    with no stderr anyone reads, so refusing to start would look like a hang.
    """
    if env_value is None:
        return DEFAULT_IDLE_TIMEOUT
    try:
        return _parse_idle_timeout(env_value)
    except ValueError:
        return DEFAULT_IDLE_TIMEOUT


def resolve_device_options(devices, device: str | None, mobile: bool) -> dict:
    """Turn a device name (or `--mobile`) into browser context options.

    `default_browser_type` is descriptor metadata rather than a context option;
    passing it through raises TypeError in `launch_persistent_context`.

    `--mobile` picks a Chromium-typed device on purpose. The iPhone descriptors
    carry a Safari user agent, which on a Chrome binary is a mismatch bot
    detection looks for -- the exact thing this project exists to avoid.
    """
    name = device or (DEFAULT_MOBILE_DEVICE if mobile else None)
    if not name:
        return {}
    descriptor = devices.get(name)
    if descriptor is None:
        raise ValueError(f"Unknown device {name!r}. Use a Playwright device name, e.g. 'Pixel 7' or 'iPhone 15'.")
    return {k: v for k, v in descriptor.items() if k != "default_browser_type"}


@dataclass(frozen=True)
class Profile:
    """The persistent browser state a Launched Session runs on (see GLOSSARY.md)."""

    directory: Path
    name: str | None = None  # None when the caller gave a directory path

    @property
    def label(self) -> str:
        return self.name or str(self.directory)

    @property
    def key(self) -> str:
        """Compare Profiles the way the filesystem compares their directories."""
        return os.path.normcase(str(self.directory.resolve()))

    @classmethod
    def named(cls, name: str) -> Profile:
        if not _PROFILE_NAME.match(name):
            raise ValueError(
                f"Invalid profile name {name!r}: use letters, digits, '.', '_' or '-' (max 64, "
                "not starting with '.', '_' or '-'), or pass a path containing a '/'."
            )
        return cls(PROFILES_ROOT / name, name)

    @classmethod
    def parse(cls, spec: str, base: str | None = None) -> Profile:
        """A `--profile` value: a path if it contains `/` or `\\`, else a Profile name.

        Relative paths resolve against `base` -- the caller's cwd, not the
        daemon's, which is wherever the daemon happened to be spawned.
        """
        if "/" in spec or "\\" in spec:
            directory = Path(spec).expanduser()
            if not directory.is_absolute():
                directory = Path(base or os.getcwd()) / directory
            return cls(directory.resolve())
        return cls.named(spec)

    @classmethod
    def for_session(cls, session_name: str) -> Profile:
        """The Profile a Session uses when no `--profile` is given: one named after it."""
        try:
            return cls.named(session_name)
        except ValueError:
            raise ValueError(
                f"Session name {session_name!r} cannot double as a profile name. "
                "Pass --profile=<name>, or pick a session name made of letters, digits, '.', '_' or '-'."
            ) from None


def _profile_in_use(profile: Profile, holder: str) -> str:
    return f"Profile '{profile.label}' is in use by session '{holder}'."


def _lockfile_in_use(lockfile: Path) -> bool:
    """Chrome on Windows holds `lockfile` open unshared; one left by a crash opens fine."""
    try:
        with open(lockfile, "a"):
            return False
    except PermissionError:
        return True
    except OSError:
        return False


def _singleton_lock_live(link: Path) -> bool:
    """Chrome on macOS/Linux points `SingletonLock` at `<host>-<pid>`; a crash leaves it dangling."""
    try:
        host, _, pid = os.readlink(link).rpartition("-")
    except OSError:
        return False
    if os.name == "nt" or host != socket.gethostname() or not pid.isdigit():
        # Another machine's Chrome (shared drive) cannot be checked: assume live.
        return host != socket.gethostname()
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def chrome_holds_profile(directory: Path) -> bool:
    """Whether a running Chrome (outside this daemon) has the Profile open.

    Lock files alone are not proof: Chrome leaves them behind when it crashes,
    and trusting them would block the Profile forever.
    """
    lockfile = directory / "lockfile"
    singleton = directory / "SingletonLock"
    if lockfile.exists() and _lockfile_in_use(lockfile):
        return True
    return os.path.islink(singleton) and _singleton_lock_live(singleton)


def _is_stale(session: Session) -> bool:
    """A Session whose browser is gone: Chrome ended, or an Attached Session's CDP connection dropped.

    Never judged by its pages: a live browser with none left is still open.
    """
    if session.browser_ended:
        return True
    browser = session.browser
    if browser is None:
        return False
    try:
        return not browser.is_connected()
    except Exception:
        return True


class AttachedBrowserEnded(Exception):
    """An `open` met an Attached Session whose browser is gone. A launched one would lack the Host's logins (#103)."""

    def __init__(self, session: Session):
        super().__init__(_ended_message(session))


@contextlib.contextmanager
def _while_attached(session: Session):
    """Fail with AttachedBrowserEnded, whatever else came of it, when the browser of an attached `session` has ended."""
    try:
        yield
    except Exception as exc:
        if session.is_attached and _is_stale(session):
            raise AttachedBrowserEnded(session) from exc
        raise
    if session.is_attached and _is_stale(session):
        raise AttachedBrowserEnded(session)


# `--background` only means "do not take desktop focus", which a browser with no window already honours.
BACKGROUND_IGNORED_NOTE = "--background ignored: the browser is headless, so it has no window to take focus."
NO_DOWNLOADS_IGNORED_NOTE = "--no-downloads ignored: with --context=host, that Chrome saves downloads itself."


def _with_notices(session: Session, result: dict) -> dict:
    """Prefix `result` with the notices the Session collected while opening, once."""
    notices, session.attach_notices = session.attach_notices, []
    if notices:
        result["output"] = "\n".join(f"Note: {n}" for n in notices) + "\n" + result.get("output", "")
    return result


def _check_reattach(session: Session, cdp_endpoint: str, use_host: bool) -> None:
    """Refuse an `attach` that the already-open Session under that name cannot honour."""
    if not session.is_attached:
        raise ValueError(
            f"Session '{session.name}' was started with `open`, not attached. "
            "Pick another -s name for the attach, or `close` this session first."
        )
    if session.cdp_endpoint != cdp_endpoint or session.uses_host_context != use_host:
        mode = "host" if session.uses_host_context else "new"
        raise ValueError(
            f"Session '{session.name}' is already attached to {session.cdp_endpoint} with --context={mode}. "
            "Run `detach` first to attach it differently."
        )


BLOCK_NETWORK_MODES = ("none", "link-local", "private")
# How long a resolved host keeps its verdict; glibc does not cache lookups.
_GUARD_TTL = 60.0
_NAT64 = ipaddress.ip_network("64:ff9b::/96")
# Schemes whose URLs Chrome parses with the WHATWG "special" rules.
_SPECIAL_SCHEMES = frozenset({"http", "https", "ws", "wss", "ftp", "file"})
# Where a `--web-only` session may land. The pre-navigation check is stricter
# (http, https, about:blank); these also cover what a page loads in a frame
# (data:, blob:, about:srcdoc) and Chrome's own error page.
_WEB_LANDING_SCHEMES = frozenset({"http", "https", "about", "data", "blob", "chrome-error"})
_IPV4_PART = {16: re.compile(r"[0-9a-f]*"), 8: re.compile(r"[0-7]*"), 10: re.compile(r"[0-9]+")}


def _whatwg_ipv4(host: str) -> str | None:
    """Dotted form of `host` when Chrome reads it as IPv4: 0xA9FEA9FE, 2852039166, 0251.0376.43518."""
    parts = host.split(".")
    if parts[-1] == "" and len(parts) > 1:
        parts.pop()
    if not 1 <= len(parts) <= 4:
        return None
    numbers = []
    for part in parts:
        if part.startswith("0x"):
            base, digits = 16, part[2:]
        elif len(part) > 1 and part.startswith("0"):
            base, digits = 8, part[1:]
        else:
            base, digits = 10, part
        if not _IPV4_PART[base].fullmatch(digits):
            return None
        numbers.append(int(digits or "0", base))
    if any(n > 255 for n in numbers[:-1]) or numbers[-1] >= 256 ** (5 - len(numbers)):
        return None
    value = numbers[-1]
    for i, n in enumerate(numbers[:-1]):
        value += n << (8 * (3 - i))
    return str(ipaddress.IPv4Address(value))


def _browser_host(url: str) -> str | None:
    """The host Chrome will connect to for `url`.

    `urlparse` disagrees with Chrome's WHATWG parser on exactly the spellings
    that matter here: `http://169.254.169.254\\@example.com/` (Chrome reads the
    backslash as a slash), `http:169.254.169.254` (no slashes needed),
    percent-escaped and full-width hosts, and numeric IPv4 forms.
    """
    url = re.sub(r"[\t\n\r]", "", url.strip("".join(map(chr, range(33)))))
    match = re.match(r"([A-Za-z][A-Za-z0-9+.-]*):(.*)", url, re.DOTALL)
    if not match:
        return None
    scheme, rest = match.group(1).lower(), match.group(2)
    if scheme in _SPECIAL_SCHEMES:
        rest = rest.replace("\\", "/").lstrip("/")
    elif rest.startswith("//"):
        rest = rest[2:]
    else:
        return None
    host = re.split(r"[/?#]", rest, maxsplit=1)[0].rpartition("@")[2]
    if host.startswith("["):
        return host[1 : host.find("]")].lower() if "]" in host else None
    host = unquote(host.partition(":")[0])
    try:
        host = host.encode("idna").decode("ascii")
    except UnicodeError:
        pass
    host = host.lower()
    return _whatwg_ipv4(host) or host or None


def _url_scheme(url: str) -> str | None:
    """The scheme Chrome reads from `url`, lowercased, or None when it has none."""
    url = re.sub(r"[\t\n\r]", "", url.strip("".join(map(chr, range(33)))))
    match = re.match(r"([A-Za-z][A-Za-z0-9+.-]*):", url)
    return match.group(1).lower() if match else None


def _blocked_address(ip: ipaddress.IPv4Address | ipaddress.IPv6Address, mode: str) -> bool:
    """Whether `--block-networks=<mode>` forbids connecting to `ip`.

    `link-local` refuses 169.254.0.0/16 and fe80::/10, where cloud metadata
    services hand out credentials. `private` refuses every address that is not
    globally routable: loopback, RFC 1918, CGNAT, unique local and the rest.
    """
    # The same host spelled as IPv6: ::ffff:a.b.c.d, or the NAT64 prefix 64:ff9b::/96.
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        elif ip in _NAT64:
            ip = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    if mode == "link-local":
        return ip.is_link_local
    if mode == "private":
        return not ip.is_global
    return False


class NetworkGuard:
    """Keeps a session's frames off the address ranges a `--block-networks` mode
    names and, with `--web-only`, off every scheme but http, https and about:blank.

    It checks URLs before the browser goes there and sends any frame that still
    lands somewhere refused (a redirect, a script) back to about:blank. It never
    intercepts requests: Playwright turns the HTTP cache off while any route is
    active. So subresources, fetch() and WebSockets are not checked (CORS still
    hides their responses), and a DNS server that answers differently each time
    can slip past. Egress rules on the host or container network are the hard
    boundary.
    """

    def __init__(self, mode: str, web_only: bool = False) -> None:
        if mode not in BLOCK_NETWORK_MODES:
            raise ValueError(f"Invalid --block-networks={mode!r}; expected one of: {', '.join(BLOCK_NETWORK_MODES)}.")
        self.mode = mode
        # Set by `--web-only`. A goto the daemon makes itself is browser-initiated,
        # so unlike a page's own navigation Chrome lets it open file:// URLs.
        self.web_only = web_only
        self._verdicts: dict[str, tuple[float, bool]] = {}

    async def blocks(self, host: str | None) -> bool:
        if self.mode == "none" or not host:
            return False
        try:
            return _blocked_address(ipaddress.ip_address(host), self.mode)
        except ValueError:
            pass
        now = time.monotonic()
        cached = self._verdicts.get(host)
        if cached is not None and cached[0] > now:
            return cached[1]
        try:
            infos = await asyncio.get_running_loop().getaddrinfo(host, None)
        except OSError:
            infos = []  # Chrome's own lookup fails the same way
        blocked = any(_blocked_address(ipaddress.ip_address(info[4][0]), self.mode) for info in infos)
        self._verdicts[host] = (now + _GUARD_TTL, blocked)
        return blocked

    async def check_url(self, url: str, what: str) -> None:
        """Raise before connecting anywhere when `url` points into a refused range."""
        if await self.blocks(_browser_host(url)):
            raise ValueError(f"{what} {url} is in a network refused by --block-networks={self.mode}.")

    @property
    def flags(self) -> str:
        """The options this guard was made from, for messages."""
        parts = [f"--block-networks={self.mode}"] if self.mode != "none" else []
        return " ".join(parts + (["--web-only"] if self.web_only else []))

    async def check_navigation(self, url: str, web_only: bool = False) -> None:
        """Raise before navigating a page to `url` when this guard refuses it.

        `web_only` adds the scheme check for one request on top of the guard's own.
        """
        if self.web_only or web_only:
            _check_web_scheme(url)
        await self.check_url(url, "URL")

    def install(self, context) -> None:
        def watch(page) -> None:
            page.on("framenavigated", self._enforce)

        for page in context.pages:
            watch(page)
        context.on("page", watch)

    async def _enforce(self, frame) -> None:
        url = frame.url
        scheme = _url_scheme(url)
        off_web = self.web_only and scheme is not None and scheme not in _WEB_LANDING_SCHEMES
        if off_web or await self.blocks(_browser_host(url)):
            try:
                await frame.goto("about:blank")
            except Exception as exc:
                logger.warning("Could not leave %s, refused by %s: %s", url, self.flags, exc)


def _check_web_scheme(url: str) -> None:
    """Raise unless `url` is one a `--web-only` navigation may go to."""
    if url != "about:blank" and _url_scheme(url) not in ("http", "https"):
        raise ValueError(f"URL {url} is refused by --web-only: only http, https and about:blank are allowed.")


async def _check_navigation(guard: NetworkGuard | None, url: str, web_only: bool = False) -> None:
    """Raise when `guard` (if any), or `web_only` for this request, refuses navigating to `url`."""
    if guard is not None:
        await guard.check_navigation(url, web_only)
    elif web_only:
        _check_web_scheme(url)


def _requested_guard(block_networks: str | None, web_only: bool) -> NetworkGuard | None:
    """The guard that an `open` or `attach` with these options asks for, if any."""
    mode = block_networks or "none"
    return NetworkGuard(mode, web_only) if mode != "none" or web_only else None


async def _guarded_goto(
    guard: NetworkGuard | None,
    page,
    url: str,
    web_only: bool = False,
    debugging: Callable[[], bool] = lambda: False,
    timeout: float | None = None,
    host_file: Callable[[], None] | None = None,
) -> None:
    """Navigate `page` to `url` once `guard` (if any) and the request's `web_only` allow it."""
    await _check_navigation(guard, url, web_only)
    limit = {} if timeout is None else {"timeout": timeout}
    await _load(page, lambda: page.goto(url, **limit), debugging, host_file)


@contextlib.contextmanager
def _error_page_watch(source):
    """Yields `check(page)`, which raises when a navigation left `page` on Chrome's error page.

    It hears the navigations that fail meanwhile on `source`: a page, or a context, which also hears the tabs that open.
    """
    failed: list = []

    def on_request_failed(request) -> None:
        # ERR_ABORTED: another navigation took its place, or it turned into a file.
        if request.is_navigation_request() and request.failure != "net::ERR_ABORTED":
            # A new tab's request cannot name its frame yet, so `check` reads that.
            failed.append(request)

    def check(page) -> None:
        if not page.url.startswith("chrome-error:"):
            return
        for request in reversed(failed):
            frame = None
            with contextlib.suppress(Exception):
                frame = request.frame
            if frame == page.main_frame:
                raise RuntimeError(f"{request.failure} at {request.url}")

    source.on("requestfailed", on_request_failed)
    try:
        yield check
    finally:
        source.remove_listener("requestfailed", on_request_failed)


async def _load(
    page,
    navigate: Callable[[], Awaitable],
    debugging: Callable[[], bool],
    host_file: Callable[[], None] | None = None,
) -> None:
    """Run `navigate`, a navigation of `page`, until the page has loaded or turned out to be a file.

    Chrome stops loading a page that goes to a file meanwhile: the document is complete, but its `load` event, which
    `navigate` waits for, never comes. This notices that. It stays out of the way while `debugging`, when `navigate`
    may not even have been sent and a check would be the next call to pause.

    Raises also when the page ends on Chrome's error page. A script can lead there from a page that did arrive, and
    the error page loads like any other.
    """
    downloading = asyncio.Event()
    answered = False
    arrived = asyncio.Event()

    def on_download(_download) -> None:
        downloading.set()

    def on_response(response) -> None:
        nonlocal answered
        with contextlib.suppress(Exception):
            if response.request.is_navigation_request() and response.frame == page.main_frame and not debugging():
                answered = response.status not in _REDIRECTS

    def on_navigated(frame) -> None:
        # The page before this one can change its own address, but not once the answer for the new one is here.
        if answered and frame == page.main_frame:
            arrived.set()

    async def cut_short() -> None:
        await arrived.wait()
        # The event comes right after the document is complete, so seeing that twice means it is not coming.
        seen = 0
        while seen < 2:
            await asyncio.sleep(LOAD_EVENT_SECONDS)
            complete = False
            if not debugging():
                with contextlib.suppress(Exception):
                    complete = await page.evaluate("document.readyState") == "complete"
            seen = seen + 1 if complete else 0

    listeners = {
        "download": on_download,
        "response": on_response,
        "framenavigated": on_navigated,
    }
    for event, listener in listeners.items():
        page.on(event, listener)
    with _error_page_watch(page) as check_error_page:
        navigation = asyncio.ensure_future(navigate())
        stopped = asyncio.create_task(cut_short())
        try:
            await asyncio.wait({navigation, stopped}, return_when=asyncio.FIRST_COMPLETED)
            if navigation.done():
                await navigation
        except Exception as exc:
            # The URL was a file: the page stays where it was and the reply names the file.
            # The first line only: the call log quotes the URL.
            if "Download is starting" not in str(exc).partition("\n")[0]:
                raise
            # A Host Context never reports the download (`host_file` is given there). Elsewhere goto can fail before
            # Chrome reports it.
            if host_file is not None:
                host_file()
                return
            try:
                await asyncio.wait_for(downloading.wait(), DOWNLOAD_WAIT_SECONDS)
            except TimeoutError:
                raise exc from None
        else:
            check_error_page(page)
        finally:
            navigation.cancel()
            stopped.cancel()
            for event, listener in listeners.items():
                page.remove_listener(event, listener)


async def _fetch_cdp_version(cdp_endpoint: str, headers: dict | None, timeout: float = 5) -> dict:
    """GET `<endpoint>/json/version` without following redirects.

    A redirect could point at a host `--block-networks` refuses, and Chrome's
    /json/version never redirects.
    """
    import urllib.request

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            return None

    def fetch() -> dict:
        request = urllib.request.Request(cdp_endpoint.rstrip("/") + "/json/version", headers=headers or {})
        # 0 is no limit, as for Playwright; to urlopen it would be a non-blocking socket.
        with urllib.request.build_opener(_NoRedirect).open(request, timeout=timeout or None) as response:
            return json.loads(response.read().decode("utf-8"))

    return await asyncio.to_thread(fetch)


async def _resolve_host_key(cdp_endpoint: str, headers: dict | None) -> str:
    """Identify the Chrome process behind a CDP endpoint.

    Chrome mints a fresh browser id at every launch and exposes it as the last
    segment of its `/devtools/browser/<id>` websocket URL. Keying on it makes
    `localhost:9222`, `127.0.0.1:9222/` and the raw `ws://` URL one Host, and a
    restarted Chrome a new one. Falls back to the endpoint text when the id
    cannot be read.
    """
    parsed = urlparse(cdp_endpoint)
    ws_path = parsed.path
    if parsed.scheme not in ("ws", "wss"):
        try:
            ws_path = urlparse((await _fetch_cdp_version(cdp_endpoint, headers))["webSocketDebuggerUrl"]).path
        except Exception:
            ws_path = ""
    if "/devtools/browser/" in ws_path:
        return ws_path.rsplit("/", 1)[-1]
    return cdp_endpoint.rstrip("/")


async def _disconnect_quietly(browser) -> None:
    try:
        await browser.close()
    except Exception:
        pass


# Chrome only exposes `document.modelContext` behind this feature, and
# Playwright refuses WebMCP calls on a browser it launched without it. Off unless
# `open --webmcp`: stock Chrome has no `document.modelContext`, so a page could
# tell the browser apart by it.
WEBMCP_FEATURE = "WebMCP"


def _enable_chrome_feature(args: list[str], feature: str) -> list[str]:
    """`args` with `feature` in Chrome's --enable-features, merged into an existing one.

    Chrome reads only the last --enable-features switch, so a second one would
    silently drop the features of the first.
    """
    prefix = "--enable-features="
    for i, arg in enumerate(args):
        if arg.startswith(prefix):
            features = [f for f in arg[len(prefix) :].split(",") if f]
            if feature in features:
                return list(args)
            return [*args[:i], prefix + ",".join([*features, feature]), *args[i + 1 :]]
    return [*args, prefix + feature]


class DaemonState:
    """Global daemon state holding all sessions."""

    def __init__(self):
        self.sessions: dict[str, Session] = {}
        # Profile.key -> Session name. Reserved synchronously before
        # Chrome launches, so two concurrent `open`s cannot both claim one
        # Profile and race for Chrome's lock on it.
        self.profile_owners: dict[str, str] = {}
        self.playwright = None
        self.default_headless: bool = False
        self.idle_timeout: float = resolve_idle_timeout(os.environ.get(IDLE_TIMEOUT_ENV))
        self.last_activity: float = time.monotonic()
        # Commands currently executing. `last_activity` is stamped when a client
        # connects, so a command that legitimately blocks for minutes -- a
        # `show --annotate` waiting on a person -- read as idleness and the
        # watchdog tore the browser down underneath it.
        self.commands_in_flight: int = 0
        self.shutdown_event: asyncio.Event | None = None
        # The Daemon Token clients must send; None rejects every message.
        self.auth_token: str | None = None
        # Serialises Host Context attaches: the one-Session-per-Host-Context
        # check and the registration it guards straddle awaits.
        self._host_attach_lock = asyncio.Lock()
        # One per session name, kept only while a command holds or awaits it.
        self._session_locks: weakref.WeakValueDictionary[str, asyncio.Lock] = weakref.WeakValueDictionary()
        # Commands inside `get_or_create_session`, for `kill-all` to give up.
        self._starts: set[asyncio.Task] = set()
        self.stopping = False

    @contextlib.contextmanager
    def command_running(self):
        """Mark a command as in flight and restamp activity when it finishes."""
        self.commands_in_flight += 1
        try:
            yield
        finally:
            self.commands_in_flight -= 1
            self.last_activity = time.monotonic()

    def is_idle(self) -> bool:
        """Whether the daemon has been doing nothing for longer than allowed."""
        if self.commands_in_flight:
            return False
        return time.monotonic() - self.last_activity > self.idle_timeout

    @contextlib.asynccontextmanager
    async def _starting_session(self, name: str, host: bool):
        """Hold the session `name` while it is looked up or started: others that need it wait, then share it.

        Not for long: a command that ran after its client had given up would surprise everyone.
        """
        locks = [self._session_locks.setdefault(name, asyncio.Lock())]
        if host:
            # First, so that an attach waiting for it does not hold up this session's other callers.
            locks.insert(0, self._host_attach_lock)
        async with contextlib.AsyncExitStack() as held:
            try:
                async with asyncio.timeout(SESSION_START_WAIT_SECONDS):
                    for lock in locks:
                        await held.enter_async_context(lock)
            except TimeoutError:
                raise RuntimeError(
                    f"Session '{name}' is still waiting for another `open` or `attach` to finish. Try again."
                ) from None
            yield

    async def get_or_create_session(
        self, name: str = "default", *, promote_background: bool = True, **kwargs
    ) -> Session:
        cdp_endpoint, proxy = kwargs.get("cdp_endpoint"), kwargs.get("proxy")
        host = bool(cdp_endpoint) and kwargs.get("context_mode") == "host"
        stopped = f"Session '{name}' was not started: the daemon is stopping (`kill-all`)."
        task = asyncio.current_task()
        self._starts.add(task)
        try:
            if self.stopping:
                raise RuntimeError(stopped)
            # Before the lock: a lookup can take long, and others would wait for it.
            guard = _requested_guard(kwargs.get("block_networks"), kwargs.get("web_only", False))
            if guard is not None:
                if cdp_endpoint:
                    await guard.check_url(cdp_endpoint, "CDP endpoint")
                if proxy:
                    await guard.check_url(proxy if "://" in proxy else f"http://{proxy}", "Proxy")
            async with self._starting_session(name, host):
                session = await self._get_or_create_session(name, **kwargs)
            # Outside the lock: it asks the browser. A headless one has no window to keep out of focus.
            if kwargs.get("background") and promote_background and not session.headless:
                with _while_attached(session):
                    await session.ensure_background_context_id()
                session.background = True
            return session
        except asyncio.CancelledError:
            if not self.stopping:
                raise
            task.uncancel()
            raise RuntimeError(stopped) from None
        except Exception as exc:
            # A session that never got registered was never open, so there is no target to recover.
            # A failed attach can leave the ended one that it was to replace.
            if is_target_closed(exc) and (cdp_endpoint or name not in self.sessions):
                raise RuntimeError(f"Chrome closed while opening session '{name}': {exc}") from exc
            raise
        finally:
            self._starts.discard(task)

    def stop_starting(self) -> None:
        """For `kill-all`: no session starts from here on, and a start that is under way is given up."""
        self.stopping = True
        for task in self._starts:
            task.cancel()

    async def _get_or_create_session(
        self,
        name: str,
        *,
        headless: bool | None = None,
        persistent: bool = True,
        profile: str | None = None,
        proxy: str | None = None,
        device: str | None = None,
        mobile: bool = False,
        viewport: dict | None = None,
        locale: str | None = None,
        timezone: str | None = None,
        geolocation: dict | None = None,
        user_agent: str | None = None,
        grant_permissions: str | None = None,
        cdp_endpoint: str | None = None,
        cdp_headers: dict | None = None,
        cdp_timeout: int = DEFAULT_CDP_TIMEOUT,
        context_mode: str = "new",
        profile_base: str | None = None,
        block_networks: str | None = None,
        web_only: bool = False,
        webmcp: bool = False,
        background: bool = False,
        first_load: Callable[..., Awaitable[None]] | None = None,
    ) -> Session:
        """The Session `name`, started if it is not open.

        `first_load` gets a Session this call starts and its page, before anyone else can use them. When it fails, the
        Session closes again: its flags, a proxy say, may be why, and a retry can then bring others.
        """
        if background and cdp_endpoint:
            raise ValueError("Background launch cannot use --cdp; attach first, then run open --background.")
        if context_mode not in CDP_CONTEXT_MODES:
            raise ValueError(f"Invalid --context={context_mode!r}; expected one of: {', '.join(CDP_CONTEXT_MODES)}.")
        use_host = bool(cdp_endpoint) and context_mode == "host"
        guard = _requested_guard(block_networks, web_only)

        notices: list[str] = []
        existing = self.sessions.get(name)
        ended = None
        if existing is not None:
            if _is_stale(existing) and existing.is_attached:
                if not cdp_endpoint:
                    raise AttachedBrowserEnded(existing)
                # Replaced only once attached: after an attach that fails, an `open` must still find it.
                ended = existing
            elif _is_stale(existing):
                await self._drop_stale(name, existing, notices)
            else:
                if cdp_endpoint:
                    _check_reattach(existing, cdp_endpoint, use_host)
                elif (
                    profile
                    and existing.profile is not None
                    and Profile.parse(profile, profile_base).key != existing.profile.key
                ):
                    raise ValueError(
                        f"Session '{name}' is already open on profile '{existing.profile.label}'. "
                        f"`close` it first, or use another -s for profile '{profile}'."
                    )
                if webmcp and not existing.webmcp and not existing.is_attached:
                    raise ValueError(
                        f"Session '{name}' is already open without WebMCP. `close` it first, then `open --webmcp`."
                    )
                if guard is not None:
                    current = existing.network_guard
                    if current is None:
                        if not existing.uses_host_context:
                            guard.install(existing.context)
                        existing.network_guard = guard
                    elif current.flags != guard.flags:
                        raise ValueError(
                            f"Session '{name}' runs with {current.flags}. `close` it first to use {guard.flags}."
                        )
                return existing

        if self.playwright is None:
            from patchright.async_api import async_playwright

            self.playwright = await async_playwright().start()

        use_headless = headless if headless is not None else self.default_headless
        if background and use_headless:
            background = False
        # An Attached Session's browser state lives wherever the Host keeps it;
        # it has no Profile of ours. Unless told otherwise, a Launched Session's
        # Profile is named after it.
        chosen: Profile | None = None
        if not cdp_endpoint:
            chosen = Profile.parse(profile, profile_base) if profile else Profile.for_session(name)

        context_options: dict = {}
        if (device or mobile) and self.playwright is not None:
            context_options.update(resolve_device_options(self.playwright.devices, device, mobile))
        if viewport:
            context_options["viewport"] = {"width": int(viewport["width"]), "height": int(viewport["height"])}
        if locale:
            context_options["locale"] = locale
        if timezone:
            context_options["timezone_id"] = timezone
        if geolocation:
            context_options["geolocation"] = {
                "latitude": float(geolocation["lat"]),
                "longitude": float(geolocation["lon"]),
            }
            context_options["permissions"] = context_options.get("permissions", []) + ["geolocation"]
        if user_agent:
            context_options["user_agent"] = user_agent
        if grant_permissions:
            perms = [p.strip() for p in grant_permissions.split(",") if p.strip()]
            context_options["permissions"] = list(set(context_options.get("permissions", []) + perms))

        if use_host and context_options:
            # An existing context's emulation was fixed when it was created.
            raise ValueError(
                "--context=host uses the Host's own context, whose settings are fixed, so it cannot apply "
                f"{', '.join(sorted(context_options))}. Drop those options or use --context=new."
            )

        host_key = None
        if use_host:
            host_key = await _resolve_host_key(cdp_endpoint, cdp_headers)
            for other_name, other in list(self.sessions.items()):
                if not (other.uses_host_context and other.host_key == host_key):
                    continue
                if _is_stale(other):
                    continue
                raise ValueError(
                    f"Session '{other_name}' already uses this Host Context ({other.cdp_endpoint}). "
                    "Run more callers as --tab on that session, or attach with --context=new."
                )

        if chosen is not None:
            holder = self.sessions.get(self.profile_owners.get(chosen.key))
            if holder is not None and _is_stale(holder):
                await self._drop_stale(holder.name, holder, notices)
            # Claimed only now, with every option validated, so a bad one cannot strand the claim.
            self._claim_profile(chosen, name)
        attached_browser = None
        context = None
        created_pages: list = []
        try:
            if cdp_endpoint:
                connect_to = cdp_endpoint
                if guard is not None and urlparse(cdp_endpoint).scheme in ("http", "https"):
                    # Playwright would connect wherever /json/version points; check that first.
                    version = await _fetch_cdp_version(cdp_endpoint, cdp_headers, timeout=cdp_timeout / 1000)
                    connect_to = version["webSocketDebuggerUrl"]
                    await guard.check_url(connect_to, "CDP WebSocket")
                # no_defaults: Playwright would otherwise take over the Host
                # Context's downloads (into a temp dir it deletes on disconnect)
                # and emulate media on the Host's own Pages. Focus emulation
                # stays on: connect_over_cdp has no option for it.
                attached_browser = await self.playwright.chromium.connect_over_cdp(
                    connect_to, headers=cdp_headers, timeout=cdp_timeout, no_defaults=use_host
                )
                if use_host:
                    if not attached_browser.contexts:
                        raise RuntimeError(
                            f"The browser at {cdp_endpoint} exposes no Host Context to use. "
                            "Attach with --context=new instead."
                        )
                    context = attached_browser.contexts[0]
                else:
                    # Match _launch(): Playwright's default 1280x720 viewport restores a
                    # minimized isolated-context window even when Target.createTarget passes background=True.
                    iso_options = (
                        {**context_options, "no_viewport": True}
                        if "viewport" not in context_options
                        else context_options
                    )
                    context = await attached_browser.new_context(**iso_options)
            else:
                context = await self._launch(
                    chosen, use_headless, proxy, context_options, webmcp=webmcp, background=background
                )
            # Never in a Host Context: its other Pages are someone else's browsing.
            if guard is not None and not use_host:
                guard.install(context)
            pages = context.pages or []
            if not pages:
                page = await new_background_page(context) if background else await context.new_page()
                created_pages.append(page)
                pages = [page]
            bc_id = None
            if cdp_endpoint and not use_host:
                with contextlib.suppress(Exception):
                    bc_id = await browser_context_id(context, pages[0])
            session = Session(
                name,
                context,
                list(pages),
                browser=attached_browser,
                is_attached=cdp_endpoint is not None,
                uses_host_context=use_host,
                cdp_endpoint=cdp_endpoint,
                host_key=host_key,
                browser_context_id=bc_id,
            )
            for created in created_pages:
                session.own_pages.add(created)
            session.attach_notices = notices
            session.network_guard = guard
            session.webmcp = webmcp and not cdp_endpoint
            session.profile = chosen
            session.background = background and not cdp_endpoint
            session.headless = use_headless and not cdp_endpoint
            await session.setup_listeners()
            if first_load is not None:
                await first_load(session, pages[0])
        except BaseException:
            if attached_browser is not None:
                await _disconnect_quietly(attached_browser)
            elif context is not None:
                with contextlib.suppress(Exception):
                    await context.close()
            if chosen is not None:
                self._release_profile(chosen)
            raise
        self.sessions[name] = session
        if ended is not None:
            await self._drop_stale(name, ended, notices)
        return session

    def opens_headless(self, name: str, headless: bool | None) -> bool:
        """Whether an `open` of `name` lands on a headless browser: the live Session's, else the one it would launch."""
        existing = self.sessions.get(name)
        if existing is not None and not _is_stale(existing):
            return bool(existing.headless)
        return bool(headless if headless is not None else self.default_headless)

    async def _launch(
        self,
        profile: Profile,
        headless: bool,
        proxy: str | None,
        context_options: dict,
        *,
        webmcp: bool = False,
        background: bool = False,
    ):
        """Start real Chrome on a Profile."""
        args = ["--disable-blink-features=AutomationControlled"]
        if webmcp:
            args = _enable_chrome_feature(args, WEBMCP_FEATURE)
        launch_kwargs = {
            "channel": "chrome",
            "headless": headless,
            "args": args,
        }
        if os.environ.get(CHROME_SANDBOX_ENV) == "1":
            launch_kwargs["chromium_sandbox"] = True
        # Chrome sizes the page to the window unless a viewport is asked for.
        # `no_viewport` and `viewport` are mutually exclusive in Playwright.
        if "viewport" not in context_options:
            launch_kwargs["no_viewport"] = True
        if proxy:
            parsed = urlparse(proxy)
            if parsed.username or parsed.password:
                import base64

                creds = base64.b64encode(f"{parsed.username or ''}:{parsed.password or ''}".encode()).decode()
                launch_kwargs["extra_http_headers"] = {"Proxy-Authorization": f"Basic {creds}"}
                # Rebuild proxy URL without credentials
                netloc = parsed.hostname or ""
                if parsed.port:
                    netloc += f":{parsed.port}"
                cleaned = parsed._replace(netloc=netloc).geturl()
                launch_kwargs["proxy"] = {"server": cleaned}
            else:
                launch_kwargs["proxy"] = {"server": proxy}
        launch_kwargs.update(context_options)
        profile.directory.mkdir(parents=True, exist_ok=True)
        try:
            if background and not headless:
                return await launch_background(self.playwright.chromium, str(profile.directory), launch_kwargs)
            return await self.playwright.chromium.launch_persistent_context(str(profile.directory), **launch_kwargs)
        except Exception as exc:
            if chrome_holds_profile(profile.directory):
                raise RuntimeError(
                    f"Profile '{profile.label}' is open in another Chrome outside this daemon "
                    f"({profile.directory}). Close that Chrome, or pick another profile."
                ) from exc
            raise

    def _claim_profile(self, profile: Profile, session_name: str) -> None:
        holder = self.profile_owners.get(profile.key)
        if holder is not None and holder != session_name:
            raise ValueError(
                _profile_in_use(profile, holder)
                + f" Run more callers as --tab on that session (-s={holder} --tab=<name>), or pick another profile."
            )
        self.profile_owners[profile.key] = session_name

    def _release_profile(self, profile: Profile) -> None:
        self.profile_owners.pop(profile.key, None)

    def profile_holder(self, profile: Profile) -> str | None:
        """The Session currently running on `profile`, if any."""
        return self.profile_owners.get(profile.key)

    async def _drop_stale(self, name: str, session: Session, notices: list[str]) -> None:
        """Forget a Session whose browser is gone and free its Profile, so it can be replaced."""
        if self.sessions.get(name) is session:
            del self.sessions[name]
        # Before any await: whoever claims the Profile next must not lose it to this release.
        if session.profile is not None:
            self._release_profile(session.profile)
        await session.detach()
        why = (
            f"its connection to {session.cdp_endpoint} had dropped (the browser was probably restarted)"
            if session.is_attached
            else "its browser had ended (closed or crashed)"
        )
        notices.append(f"Replaced stale session '{name}': {why}.")

    async def close_session(self, session: Session, *, if_unused: bool = False) -> bool:
        """End `session` if it is still open. With `if_unused`, only while no tab of it is in use.

        It takes the Session because its name can go to another one meanwhile, when an `attach` replaces it.
        """

        def may_end() -> bool:
            return self.sessions.get(session.name) is session and not (if_unused and session.tab_counts()[0])

        if session.is_attached and _is_stale(session):
            # No Chrome or Profile to wait for. An `attach` that is to replace it may hold the lock for long.
            if not may_end():
                return False
            del self.sessions[session.name]
            await session.end()
            return True
        # Held until the old Chrome is gone, so an `open` of this name starts after it,
        # and the release below cannot drop the new Session's claim on the Profile.
        lock = self._session_locks.setdefault(session.name, asyncio.Lock())
        async with lock:
            if not may_end():
                return False
            del self.sessions[session.name]
            await session.end()
            if session.profile is not None:
                self._release_profile(session.profile)
        return True

    async def shutdown(self):
        while self.sessions:
            await self.close_session(next(iter(self.sessions.values())))
        if self.playwright:
            await self.playwright.stop()
            self.playwright = None


@contextlib.asynccontextmanager
async def _opening_tab(state: DaemonState, session: Session, name: str):
    """A command is about to give `session` the tab `name`, which is in use from here until it has it or fails.

    A `close --tab` that finds only such commands using the session leaves the ending to them.
    """
    try:
        with session.wanting_tab(name):
            yield
    except BaseException:
        if session.close_waits_for_opens:
            session.close_waits_for_opens = session.has_pending_opens
            await state.close_session(session, if_unused=True)
        raise
    if name == DEFAULT_TAB:
        # Only now: an open that failed leaves the default tab as unused as it was.
        session.default_in_use = True
    session.close_waits_for_opens = False


def _dir_size(directory: Path) -> int:
    total = 0
    for root, _dirs, files in os.walk(directory):
        for f in files:
            with contextlib.suppress(OSError):
                total += os.path.getsize(os.path.join(root, f))
    return total


async def _profile_list(state: DaemonState) -> dict:
    """Named Profiles under PROFILES_ROOT, plus any directory Profile a Session is running on."""
    profiles: dict[str, Profile] = {}
    try:
        children = sorted(PROFILES_ROOT.iterdir()) if PROFILES_ROOT.is_dir() else []
    except OSError as exc:
        return {"success": False, "output": f"Cannot read {PROFILES_ROOT}: {exc}"}
    for child in children:
        if child.is_dir() and _PROFILE_NAME.match(child.name):
            named = Profile(child, child.name)
            profiles[named.key] = named
    for session in state.sessions.values():
        if session.profile is not None:
            profiles.setdefault(session.profile.key, session.profile)
    if not profiles:
        return {
            "success": True,
            "output": "### Profiles\n  0 profiles (none yet -- `open --profile=<name>` creates one)",
            "data": [],
        }
    sizes = await asyncio.gather(*(asyncio.to_thread(_dir_size, pr.directory) for pr in profiles.values()))
    lines = ["### Profiles"]
    data = []
    for profile, size in zip(profiles.values(), sizes, strict=False):
        holder = state.profile_holder(profile)
        in_use = f" -- in use by session '{holder}'" if holder else ""
        lines.append(f"  - {profile.label} ({size / 1_000_000:.1f} MB){in_use}")
        data.append({"name": profile.label, "size": size, "session": holder})
    return {"success": True, "output": "\n".join(lines), "data": data}


async def _profile_delete(state: DaemonState, args: list) -> dict:
    """Delete a named Profile. Directory paths are refused: only Profiles we store are ours to delete."""
    import shutil

    if len(args) != 1:
        return {"success": False, "output": "Usage: profile-delete <name>"}
    if "/" in args[0] or "\\" in args[0]:
        return {"success": False, "output": "profile-delete takes a Profile name, not a path."}
    try:
        profile = Profile.named(args[0])
    except ValueError as exc:
        return {"success": False, "output": str(exc)}
    holder = state.profile_holder(profile)
    if holder is not None:
        return {"success": False, "output": _profile_in_use(profile, holder) + f" `-s={holder} close` it first."}
    if not profile.directory.is_dir():
        return {"success": True, "output": f"No profile named '{profile.name}' (no-op)"}
    if chrome_holds_profile(profile.directory):
        return {"success": False, "output": f"Profile '{profile.name}' is open in another Chrome. Close it first."}
    await asyncio.to_thread(shutil.rmtree, profile.directory)
    return {"success": True, "output": f"Profile '{profile.name}' deleted."}


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


class RefFormatError(ValueError):
    """An argument that should be a ref is not shaped like one. The CLI exits 2."""


async def _has_no_body(session: Session, page) -> bool:
    """Whether `page` is a complete document with nothing to snapshot, as when a script left before the body began.

    aria_snapshot waits for a body as long as it may, which a document still being parsed does need. Not asked under
    the debugger, where it would be one more call to pause.
    """
    if session.debugging():
        return False
    with contextlib.suppress(Exception):
        # Bounded, because a page held by a dialog or a long script does not answer.
        async with asyncio.timeout(1):
            state, has_body = await page.evaluate("[document.readyState, !!document.body]")
            if has_body or state != "complete":
                return False
            # aria_snapshot also finds a body moved elsewhere, such as into a shadow root. Its selector is ten times
            # slower, so it is asked only here.
            return not await page.locator("body,frameset").count()
    return False


async def _take_snapshot(session: Session, page, boxes: bool = False) -> str:
    """One full-page AI snapshot into the active tab's `last_raw`. The caller holds its `snapshot_lock`."""
    raw = "" if await _has_no_body(session, page) else await ai_snapshot(page, boxes=boxes)
    if boxes and raw:
        raw = await _page_coordinate_boxes(page, raw)
    session.last_raw = raw
    return raw


async def _ai_snapshot(session: Session, page, boxes: bool = False) -> str:
    """Refresh the active tab's ref map with a full-page AI snapshot; return its raw text."""
    async with session.active_tab.snapshot_lock:
        return await _take_snapshot(session, page, boxes)


async def _page_coordinate_boxes(page, raw: str) -> str:
    """Native boxes inside an iframe are relative to that iframe; shift them to page coordinates.

    One bounding_box() per child frame: the gap between it and the native box of
    the frame's first ref is that frame's offset, nested frames included.
    """
    offsets: dict[str, tuple[int, int]] = {}
    for prefix, (ref, (x, y)) in snapshot_text.frame_box_anchors(raw).items():
        try:
            box = await page.get_by_ref(ref).bounding_box(timeout=1000)
        except Exception:
            box = None
        if box:
            offsets[prefix] = (round(box["x"]) - x, round(box["y"]) - y)
    return snapshot_text.shift_frame_boxes(raw, offsets)


def _printed(raw: str | None) -> str:
    """The snapshot text a caller reads: the trimmed native YAML, or the empty-page note."""
    if not raw or not raw.strip():
        return EMPTY_SNAPSHOT
    return snapshot_text.trim(raw) + "\n"


def _claim_file(directory: Path, name: str) -> Path:
    name = Path(name.replace("\\", "/")).name
    if name in ("", ".."):
        name = "download"
    directory.mkdir(parents=True, exist_ok=True)
    for n in itertools.count():
        path = directory / (f"{Path(name).stem}-{n}{Path(name).suffix}" if n else name)
        with contextlib.suppress(FileExistsError):
            path.touch(exist_ok=False)
            return path


async def _save_download(download, directory: Path) -> dict:
    """Save a finished download, and return its `downloads` entry."""
    name = download.suggested_filename
    path = None
    try:
        error = await download.failure()
        if error is None:
            path = _claim_file(directory, name)
            await download.save_as(path)
            await download.delete()
            return {"state": "saved", "path": str(path), "suggested_filename": name}
    except Exception as exc:
        if path is not None:
            path.unlink(missing_ok=True)
        error = str(exc).splitlines()[0]
    return {"state": "failed", "suggested_filename": name, "error": error}


async def _discard(download) -> None:
    """Leave no file of `download`. Raises when that is not sure."""
    with contextlib.suppress(Exception):
        await download.cancel()
    # Waits for its end: after a cancel that failed it is still running, and one that came too late left the file.
    if await download.failure() is None:
        path = Path(await download.path())
        await download.delete()
        # Playwright says nothing when it cannot delete the file.
        if path.exists():
            raise OSError(f"could not delete {path}")


def _download_line(entry: dict) -> str:
    """The text of one `downloads` entry."""
    name = entry.get("suggested_filename")
    match entry["state"]:
        case "saved":
            return f"- Saved to {entry['path']}"
        case "failed":
            return f"- {name} failed: {entry['error']}"
        case "downloading":
            return f"- {name} is still downloading; run `wait 5000` to check again"
        case "refused":
            return f"- {name} was refused (--no-downloads)"
        case "left_to_host":
            return "- The URL is a file: that Chrome saves it in its own download folder (--context=host)"


async def _with_downloads(session: Session, cwd: str | None, reply: dict) -> dict:
    downloads = session.take_downloads()
    if not downloads:
        return reply
    directory = Path(cwd or Path.cwd()) / ".patchright-cli"
    # One wait for all, which leaves the tasks running: what is not settled by then is in a later reply.
    if settling := [task for d in downloads if (task := session.settling(d)) is not None]:
        await asyncio.wait(settling, timeout=DOWNLOAD_WAIT_SECONDS)
    entries = []
    for download in downloads:
        if isinstance(download, _HostDownload):
            entries.append({"state": "left_to_host"})
        elif (task := session.settling(download)).done():
            entries.append(task.result() or await _save_download(download, directory))
        else:
            session.unreported_downloads.append(download)
            entries.append({"state": "downloading", "suggested_filename": download.suggested_filename})
    lines = ["### Downloads", *map(_download_line, entries)]
    return {**reply, "output": "\n".join([reply["output"], *lines]), "downloads": entries}


async def _page_info(session: Session, cwd: str | None = None, *, snapshot: bool = True) -> dict:
    """Return standard page info after a state-changing command, and save a snapshot unless told not to."""
    return await _with_downloads(session, cwd, await _page_state(session, cwd, snapshot))


async def _page_state(session: Session, cwd: str | None, snapshot: bool) -> dict:
    page = session.page
    if page is None:
        if session.pages:
            return {"success": True, "output": "### Page\n- The page closed after the command."}
        return {"success": True, "output": "No page open."}

    url = page.url
    try:
        title = await page.title()
    except Exception:
        title = ""

    # The command's own action closed the page (a popup's "Done" button). It ran, so this is no failure.
    closed = {"success": True, "output": f"### Page\n- Page URL: {url}\n- The page closed after the command."}
    if not snapshot:
        if page.is_closed():
            return closed
        return {"success": True, "output": f"### Page\n- Page URL: {url}\n- Page Title: {title}"}
    try:
        snap = await _ai_snapshot(session, page)
    except Exception as exc:
        if not is_target_closed(exc):
            raise
        return closed
    snap_path = save_snapshot(_printed(snap), cwd)

    output_lines = [
        "### Page",
        f"- Page URL: {url}",
        f"- Page Title: {title}",
        "### Snapshot",
        f"[Snapshot]({snap_path})",
    ]
    return {"success": True, "output": "\n".join(output_lines), "snapshot_path": snap_path}


def _parse_ref(value) -> str:
    """A ref argument (`e5`, `@e5`, `ref=e5`, `[ref=e5]`) as `e5`, or RefFormatError."""
    ref = normalize_ref(value)
    if ref is None:
        raise RefFormatError(f'"{value}" is not a ref (refs look like e5 or f3e5, from snapshot)')
    return ref


def _not_in_snapshot(ref: str) -> str:
    return (
        f"{ref} is not from a snapshot of this tab; run snapshot (refs are per tab, "
        "and a ref goes away when its element is removed or its role or name changes)"
    )


async def _resolve_ref(session: Session, page, value):
    """The locator for a ref from this tab's latest snapshot.

    The ref must appear in the tab's last snapshot (refs are per tab), and it
    must still match an element: a ref that matches nothing is
    healed once with a fresh snapshot (a ref number belongs to one element per
    document and is never reused), then reported as stale -- in milliseconds,
    where an action on it would wait out its whole timeout. Never falls back to
    matching by role and name, which picked the wrong element.
    """
    ref = _parse_ref(value)
    if not has_ref(session.last_raw, ref):
        raise ValueError(_not_in_snapshot(ref))
    locator = page.get_by_ref(ref)
    for attempt in range(2):
        try:
            count = await locator.count()
        except Exception as exc:
            if "Invalid frame" in str(exc):
                raise ValueError(f"Ref {ref} is from a page this tab has left. Run snapshot.") from None
            raise
        if count:
            return locator
        if attempt == 0:
            await _ai_snapshot(session, page)
    raise ValueError(f"Ref {ref} no longer matches an element (removed or changed since the snapshot). Run snapshot.")


async def _element_of_ref(session: Session, page, value):
    """The element handle a ref from this tab's latest snapshot matches, or None when it matches nothing.

    For waits on an element going away: the handle keeps pointing at the element
    whatever later happens to the ref map, which find/pick-locator probes swap
    for a moment (under the snapshot lock, which is held here while resolving).
    A ref that matches nothing is healed once with a fresh snapshot first.
    """
    ref = _parse_ref(value)
    if not has_ref(session.last_raw, ref):
        raise ValueError(_not_in_snapshot(ref))
    locator = page.get_by_ref(ref)
    for attempt in range(2):
        async with session.active_tab.snapshot_lock:
            try:
                handles = await locator.element_handles()
            except Exception as exc:
                if "Invalid frame" in str(exc):
                    raise ValueError(f"Ref {ref} is from a page this tab has left. Run snapshot.") from None
                raise
        if handles:
            return handles[0]
        if attempt == 0:
            await _ai_snapshot(session, page)
    return None


async def _refs_of(session: Session, page, locators: list) -> list[str | None]:
    """The snapshot ref of each one-element locator, or None where there is none.

    Each element is probed with a depth-0 AI snapshot of its own, which replaces
    its frame's ref map; one full snapshot afterwards restores it, under the
    tab's snapshot lock throughout. A ref that is not in that full snapshot, or
    does not resolve to exactly one element, gives None.
    """
    async with session.active_tab.snapshot_lock:
        probed: list[str | None] = []
        try:
            for locator in locators:
                probed.append(await probe_ref(locator))
        finally:
            raw = await _take_snapshot(session, page)
    refs: list[str | None] = []
    for ref in probed:
        ok = False
        if ref and has_ref(raw, ref):
            with contextlib.suppress(Exception):
                ok = await page.get_by_ref(ref).count() == 1
        refs.append(ref if ok else None)
    return refs


async def _apply_timeouts(page, options: dict) -> None:
    """Apply per-command timeout overrides from CLI options."""
    # `is not None`: a config file or a client can send the number 0, which means no limit.
    if options.get("timeout-action") is not None:
        try:
            page.set_default_timeout(float(options["timeout-action"]))
        except Exception:
            pass
    if options.get("timeout-navigation") is not None:
        try:
            page.set_default_navigation_timeout(float(options["timeout-navigation"]))
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Command handlers
# ---------------------------------------------------------------------------

# -- Navigation --------------------------------------------------------------


def _web_only(options: dict) -> bool:
    """Whether this request carries `--web-only`. Commands that never navigate ignore it."""
    return bool(options.get("web-only", False))


async def _load_url(session: Session, page, url: str, options: dict) -> None:
    """Load `url` in `page`, under this request's own `--web-only` and `--timeout-navigation`."""
    timeout = options.get("timeout-navigation")
    await session.goto(page, url, _web_only(options), None if timeout is None else float(timeout))


async def _open_in_default_tab(session: Session, url: str, options: dict):
    """Load `url` in the default tab of a Session that is already running, and return the page it is in."""
    page = session.page
    # The Host's own page is someone else's browsing, which nobody asked to replace.
    if page is None or not session.may_close_page(page):
        async with session.opening_default_page() as page:
            await _open_in(session, page, url, options)
    else:
        with session.default_tab_command(page):
            await _open_in(session, page, url, options)
    return page


async def _open_in(session: Session, page, url: str | None, options: dict) -> None:
    """What `open` does to the page of its tab."""
    # Before the load: the URL may be the file.
    if options.get("no-downloads"):
        await session.refuse_downloads(page)
    if url:
        await _load_url(session, page, url, options)


# Left out of a script: where it runs is chosen at replay, and the last seven steer the CLI, not the command.
_NOT_REPLAYED = frozenset(
    {
        "session",
        "headless",
        "persistent",
        "profile",
        "proxy",
        "port",
        "config",
        "raw",
        "json",
        "toon",
        "help",
        "version",
    }
)


def _script_line(cmd: str, args: list, options: dict) -> str:
    """The bash line that runs this request again, every word quoted as it needs."""
    words = ["patchright-cli"]
    takes = {*COMMAND_SPECS[cmd].get("flags", {}), *GLOBAL_FLAGS} - _NOT_REPLAYED
    for key, value in options.items():
        # The CLI sends these two parsed, so write them back as their flags take them.
        if key == "viewport" and isinstance(value, dict):
            width, height = (int(float(value[side])) for side in ("width", "height"))
            key, value = "viewport-size", f"{width}x{height}"
        elif key == "geolocation" and isinstance(value, dict):
            value = f"{value['lat']},{value['lon']}"
        # A config file's keys arrive here too, and the CLI refuses a flag the command does not take.
        if key not in takes or value is False or value is None:
            continue
        if value is True:
            words.append(f"--{key}")
        else:
            words += [f"--{key}={item}" for item in (value if isinstance(value, list) else [value])]
    words.append(cmd)
    args = [str(a) for a in args]
    # `--` keeps the CLI from reading a positional like `--force` as a flag.
    if any(a.startswith("-") for a in args):
        words.append("--")
    return shlex.join(words + args)


def _record_codegen(session: Session, cmd: str, args: list, options: dict) -> None:
    """Add a command that just succeeded to the tab's `codegen` recording, if one runs."""
    if session._codegen is not None:
        session._codegen.append(_script_line(cmd, args, options))


@register("goto")
async def cmd_goto(session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState) -> dict:
    await _load_url(session, page, args[0], options)
    session.push_history(page.url)
    return await _page_info(session, cwd)


@register("go-back")
async def cmd_go_back(session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState) -> dict:
    url = await session.go_back(_web_only(options))
    if url is None:
        return {
            "success": False,
            "output": "No previous page in history: this tab is at its oldest entry. Use `goto <url>` to navigate.",
        }
    return await _page_info(session, cwd)


@register("go-forward")
async def cmd_go_forward(
    session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState
) -> dict:
    url = await session.go_forward(_web_only(options))
    if url is None:
        return {
            "success": False,
            "output": "No next page in history: this tab is at its newest entry. Use `goto <url>` to navigate.",
        }
    return await _page_info(session, cwd)


@register("reload")
async def cmd_reload(session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState) -> dict:
    await _load(page, page.reload, session.debugging, session.file_left_to_host(page))
    return await _page_info(session, cwd)


@register("url")
async def cmd_url(session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState) -> dict:
    return {"success": True, "output": page.url, "data": {"url": page.url}}


@register("title")
async def cmd_title(session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState) -> dict:
    title = await page.title()
    return {"success": True, "output": title, "data": {"title": title}}


# -- Core interactions -------------------------------------------------------

SCROLL_VALUES = ("auto", "none")


def _scroll_option(options: dict) -> str | None:
    """The `--scroll` value for an action: auto (the default) or none.

    `none` makes the action fail instead of scrolling the element into view.
    """
    value = options.get("scroll")
    if value is None:
        return None
    if value not in SCROLL_VALUES:
        raise ValueError(f"Invalid --scroll value: {value!r}. Expected one of: {', '.join(SCROLL_VALUES)}.")
    return value


SCROLL_NONE_HINT = "help: the element is off-screen; drop --scroll=none or scroll first"

# `Locator.hover: `, `WebStorage.items: `, `Page.goto: ` -- Playwright's method name.
_API_PREFIX = re.compile(r"^(?:[A-Z][A-Za-z]*\.[a-z_]\w*: )+")
_TIMEOUT_MS = re.compile(r"\bTimeout (\d+(?:\.\d+)?)ms exceeded")
# The reason Playwright kept retrying, from its call log: the last one is the cause.
_TIMEOUT_REASON = re.compile(
    r"^\s*- (.+? intercepts pointer events|element is not (?:visible|enabled|stable|editable|attached)"
    r"(?: and \w+)?|did not find some options)\s*$",
    re.M,
)
_NAVIGATION_COMMANDS = frozenset({"open", "goto", "reload", "go-back", "go-forward", "tab-new", "wait"})


def _error_message(cmd: str, args: list, options: dict, exc: Exception) -> tuple[str, list[str]]:
    """An exception from a handler as (one actionable line, help lines), without Playwright internals.

    Playwright errors carry the API method (`Locator.drop: `) and a `Call log:`
    of its retries; neither tells the caller what to do. The full text stays in
    the daemon log.
    """
    raw = str(exc).strip() or type(exc).__name__
    head = raw.split("Call log:", 1)[0].strip() or raw
    first = head.splitlines()[0].strip()
    message = _API_PREFIX.sub("", first) if _API_PREFIX.match(first) else head
    ref = str(args[0]) if args and normalize_ref(str(args[0])) else None
    on_ref = f" on {ref}" if ref else ""

    if "Drop target did not accept" in message:
        return (
            f"{ref or 'the target'} did not accept the drop (its dragover handler does not call preventDefault)",
            ["help: drop onto the element that handles drops"],
        )
    if "SecurityError" in message and cmd.startswith(("localstorage-", "sessionstorage-")):
        store = "localStorage" if cmd.startswith("local") else "sessionStorage"
        return f"{store} is not available on this page (opaque origin)", ["help: goto an http(s) page first"]
    timeout = _TIMEOUT_MS.search(message)
    if timeout:
        after = f"{float(timeout.group(1)) / 1000:g}s"
        if options.get("scroll") == "none" and "outside of the viewport" in raw:
            return f"{cmd}{on_ref} timed out after {after}: the element is outside of the viewport", [SCROLL_NONE_HINT]
        reasons = _TIMEOUT_REASON.findall(raw)
        reason = reasons[-1].strip() if reasons else ""
        if "intercepts pointer events" in reason:
            blocker = reason.replace(" intercepts pointer events", "")
            blocker = blocker if len(blocker) <= 100 else blocker[:97] + "..."
            return f"{cmd}{on_ref} timed out after {after}: {blocker} covers it", [
                "help: close what covers it first (a dialog or overlay: press Escape, or click its close button)"
            ]
        if reason == "did not find some options":
            return f"{cmd}{on_ref} timed out after {after}: no option with that label", []
        if reason:
            return f"{cmd}{on_ref} timed out after {after}: {reason}", [
                f"help: run `snapshot` to check {ref or 'the element'}, or raise --timeout-action=<ms>"
            ]
        if cmd == "wait-for" and ref:
            hint = (
                f"help: {ref} is not {options.get('state', 'visible')} yet; raise --timeout-action=<ms> to wait longer"
            )
        elif cmd in _NAVIGATION_COMMANDS:
            hint = "help: the page did not finish loading; check the URL, or raise --timeout-navigation=<ms>"
        elif cmd == "attach":
            hint = "help: check that the browser answers at that endpoint, or raise --cdp-timeout=<ms>"
        elif ref:
            hint = f"help: run `snapshot` to check {ref} is visible and enabled, or raise --timeout-action=<ms>"
        else:
            hint = "help: raise --timeout-action=<ms>"
        return f"{cmd}{on_ref} timed out after {after}", [hint]
    return message, []


# Stable `code` values on failed replies (docs/daemon-protocol.md). Clients branch
# on these instead of on `output`, whose wording can change in any release.
SESSION_NOT_OPEN = "session_not_open"
TAB_NOT_OPEN = "tab_not_open"
TARGET_CLOSED = "target_closed"
NO_PAGE = "no_page"
AUTH_REJECTED = "auth_rejected"
UNKNOWN_COMMAND = "unknown_command"


def _error_reply(cmd: str, args: list, options: dict, exc: Exception, *extra: str) -> dict:
    message, helps = _error_message(cmd, args, options, exc)
    reply = {"success": False, "output": "\n".join([f"Error: {message}", *extra, *helps])}
    if is_target_closed(exc):
        reply["code"] = TARGET_CLOSED
    return reply


_LINK_HREF_JS = """el => {
  // Up through shadow roots, as the click event travels.
  const XLINK = 'http://www.w3.org/1999/xlink';
  let link = el;
  while (link && !(/^(a|area)$/.test(link.localName) && (link.hasAttribute('href') || link.hasAttributeNS(XLINK, 'href'))))
    link = link.assignedSlot || link.parentNode || link.host;
  if (!link) return null;
  return typeof link.href === 'string' ? link.href : new URL(link.href.baseVal, link.baseURI).href;
}"""


def _new_tab_lines(session: Session, opener, opened) -> list[str]:
    if opened not in session.pages:
        return []
    lines = ["### New tab", f"- [{session.pages.index(opened)}] {opened.url}"]
    if session.page is opened and opener in session.pages:
        lines.append(f"- You are now on it; run `tab-select {session.pages.index(opener)}` to go back")
    else:
        adopt = f", or `--tab=<new-name> adopt {session.pages.index(opened)}` to work in the new tab"
        lines.append(
            "- This tab stays on its page; run `goto <url>` to open that address here"
            + ("" if session._is_host_page(opened) else adopt)
        )
    return lines


def _file_tab_lines(session: Session, page) -> list[str]:
    """For a tab that a modifier key or the middle button opened, and that closed without ever having a page.

    Chrome does that when the link is a file, and Patchright reports no download then.
    """
    line = "- It closed without a page, as it does when the link is a file."
    if session.uses_host_context:
        line += " Look in the browser's download folder"
    elif page in session._no_download_pages:
        line += " No file was saved"
    else:
        line += " No file was saved; to save it, click with the left button and no `--modifiers`"
    return ["### New tab", line]


def _navigation_seconds(options: dict) -> float | None:
    # As in Playwright, 0 is no limit.
    return float(options.get("timeout-navigation", 30_000)) / 1000 or None


async def _follow(session: Session, page, frame, act, options: dict, check_error_page, *, new_tab: bool, silent: str):
    """Do `act` in `frame`, a click on a link or key presses, and wait for the page it leads to, if any.

    Returns the LinkClick, the tab it opened, and the lines that explain a tab that is already gone. `silent` says
    in the error that no page answered.
    """
    link = LinkClick(page, session.link_clicks, named=session.active_tab.name != DEFAULT_TAB, new_tab=new_tab)
    timeout = _navigation_seconds(options)
    try:
        opened = await link.run(frame, act, timeout)
    except TimeoutError:
        raise ValueError(
            f"{silent} within {timeout:g}s\n"
            "help: run `snapshot` to see where the page is, or raise --timeout-navigation=<ms>"
        ) from None
    if link.page_moved and not link.overtaken:
        check_error_page(page)
    if new_tab and (link.tab_was_file if opened is None else opened.is_closed() and not opened.url):
        return link, None, _file_tab_lines(session, page)
    return link, opened, []


def _check_new_tab(check_error_page, opened, action: str) -> None:
    if opened is not None:
        try:
            check_error_page(opened)
        except RuntimeError as exc:
            raise RuntimeError(f"{exc}\nhelp: the {action} opened a new tab; run `tab-list`") from None


async def _page_and_tab(session: Session, page, opened, unlisted: list[str], cwd: str | None) -> dict:
    reply = await _page_info(session, cwd)
    new_tab = unlisted if opened is None else _new_tab_lines(session, page, opened)
    if new_tab:
        reply["output"] = "\n".join([reply["output"], *new_tab])
    return reply


@register("click")
async def cmd_click(session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState) -> dict:
    scroll = _scroll_option(options)
    elem = await _resolve_ref(session, page, args[0])
    button = args[1] if len(args) > 1 else "left"
    modifiers = [m.strip() for m in (options.get("modifiers") or "").split(",") if m.strip()]
    click = functools.partial(elem.click, button=button, modifiers=modifiers or None, scroll=scroll)

    link = opened = None
    unlisted = []
    href = await elem.evaluate(_LINK_HREF_JS)
    # The context, because the click may open a tab.
    with _error_page_watch(page.context) as check_error_page:
        if href is None or button == "right":
            watch = PlainClick(page, session.link_clicks)
            timeout = _navigation_seconds(options)
            try:
                # A window may never arrive (a 204), and the click itself is done: do not wait long for it.
                opened = await watch.run(None, click, min(timeout or POPUP_WAIT_SECONDS, POPUP_WAIT_SECONDS))
            except TimeoutError:
                unlisted = ["### New tab", "- A new window has not loaded yet; run `tab-list`"]
        else:
            if _url_scheme(href) != "javascript":
                await session.check_navigation(href, _web_only(options))
            frame = await (await elem.element_handle()).owner_frame()
            link, opened, unlisted = await _follow(
                session,
                page,
                frame,
                # Playwright's own wait ignores the navigation timeout and never ends when the server sends no page.
                functools.partial(click, no_wait_after=True),
                options,
                check_error_page,
                new_tab=bool(modifiers) or button == "middle",
                silent=f"clicked {args[0]}, but {href} sent no page",
            )
        _check_new_tab(check_error_page, opened, "click")
    if link is not None:
        session.push_history((opened if opened is not None and link.followed else page).url)
    return await _page_and_tab(session, page, opened, unlisted, cwd)


@register("dblclick")
async def cmd_dblclick(session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState) -> dict:
    elem = await _resolve_ref(session, page, args[0])
    button = args[1] if len(args) > 1 else "left"
    modifiers = options.get("modifiers", "").split(",") if options.get("modifiers") else []
    await elem.dblclick(button=button, modifiers=[m.strip() for m in modifiers if m.strip()] or None)
    return await _page_info(session, cwd)


_FOCUSED_JS = """() => {
  let el = document.activeElement;
  while (el && el.shadowRoot && el.shadowRoot.activeElement) el = el.shadowRoot.activeElement;
  return el;
}"""


async def _focused_frame(session: Session, page):
    """The frame that gets the keys. It stops at one that is leaving, which cannot say what has the focus."""
    frame = page.main_frame
    with contextlib.suppress(Exception):  # it left meanwhile
        while frame.child_frames and not session.is_leaving(frame):
            focused = (await frame.evaluate_handle(_FOCUSED_JS)).as_element()
            inner = await focused.content_frame() if focused else None
            if inner is None:
                break
            frame = inner
    return frame


async def _press_keys(session: Session, page, press, options: dict, cwd: str | None, *, new_tab: bool = False) -> dict:
    """Run `press` and wait for the page it leads to, if any: Enter sends a form, and any key can run a script.

    Playwright waits for that after a click, but not after a key press. `new_tab`: a modifier key is held, so
    Enter on a link opens a tab.
    """
    frame = await _focused_frame(session, page)
    if session.is_leaving(frame):
        # Setting up the wait would hold the keys back until the next page is there, and they are not meant for that.
        async with session.link_clicks.unwatched(page):
            await press()
        return await _page_info(session, cwd)
    with _error_page_watch(page.context) as check_error_page:
        _, opened, unlisted = await _follow(
            session,
            page,
            frame,
            press,
            options,
            check_error_page,
            new_tab=new_tab,
            silent="pressed the keys, but the page they lead to did not answer",
        )
        _check_new_tab(check_error_page, opened, "key press")
    return await _page_and_tab(session, page, opened, unlisted, cwd)


@register("fill")
async def cmd_fill(session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState) -> dict:
    elem = await _resolve_ref(session, page, args[0])
    await elem.fill(args[1])
    if options.get("submit"):
        return await _press_keys(session, page, functools.partial(page.keyboard.press, "Enter"), options, cwd)
    return await _page_info(session, cwd)


@register("type")
async def cmd_type(session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState) -> dict:
    async def press() -> None:
        await page.keyboard.type(args[0] if args else "")
        if options.get("submit"):
            await page.keyboard.press("Enter")

    return await _press_keys(session, page, press, options, cwd)


@register("hover")
async def cmd_hover(session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState) -> dict:
    scroll = _scroll_option(options)
    elem = await _resolve_ref(session, page, args[0])
    await elem.hover(scroll=scroll)
    return await _page_info(session, cwd)


@register("select")
async def cmd_select(session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState) -> dict:
    elem = await _resolve_ref(session, page, args[0])
    try:
        await elem.select_option(args[1])
    except Exception as exc:
        if "Timeout" not in str(exc):
            raise
        block = snapshot_text.subtree(session.last_raw or "", _parse_ref(args[0])) or ""
        options_shown = [line.strip() for line in block.splitlines() if line.strip().startswith("- option ")]
        listed = ["Options:", *options_shown] if options_shown else []
        if normalize_ref(args[1]):
            # Options carry no refs; a ref that matched no option was meant as one.
            listed.append(
                f"help: select takes the option label shown under the combobox, e.g. select {_parse_ref(args[0])} Green"
            )
        return _error_reply("select", args, options, exc, *listed)
    return await _page_info(session, cwd)


@register("check")
async def cmd_check(session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState) -> dict:
    scroll = _scroll_option(options)
    elem = await _resolve_ref(session, page, args[0])
    await elem.check(scroll=scroll)
    return await _page_info(session, cwd)


@register("uncheck")
async def cmd_uncheck(session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState) -> dict:
    elem = await _resolve_ref(session, page, args[0])
    await elem.uncheck()
    return await _page_info(session, cwd)


@register("drag")
async def cmd_drag(session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState) -> dict:
    scroll = _scroll_option(options)
    src = await _resolve_ref(session, page, args[0])
    dst = await _resolve_ref(session, page, args[1])
    await src.drag_to(dst, scroll=scroll)
    return await _page_info(session, cwd)


@register("drop")
async def cmd_drop(session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState) -> dict:
    """Drop files or data onto an element (simulates HTML5 drop from outside)."""
    if not args:
        return {"success": False, "output": "Usage: drop <ref> --path=F | --data=mime=value"}
    elem = await _resolve_ref(session, page, args[0])

    path_opt = options.get("path")
    data_opt = options.get("data")
    if not path_opt and not data_opt:
        return {"success": False, "output": "drop requires --path=<file> or --data=<mime=value>"}

    files: list[dict] = []
    if path_opt:
        import mimetypes

        paths = [path_opt] if isinstance(path_opt, str) else list(path_opt)
        for p in paths:
            fp = Path(p)
            if not fp.exists():
                return {"success": False, "output": f"File not found: {p}"}
            # In-memory buffers rather than paths, so the MIME type stays the one
            # Python's mimetypes guesses (Playwright's own table differs for some extensions).
            mime = mimetypes.guess_type(fp.name)[0] or "application/octet-stream"
            files.append({"name": fp.name, "mimeType": mime, "buffer": fp.read_bytes()})

    data: dict[str, str] = {}
    if data_opt:
        raw_list = [data_opt] if isinstance(data_opt, str) else list(data_opt)
        for raw in raw_list:
            if "=" not in raw:
                return {"success": False, "output": f"Invalid --data (need mime=value): {raw}"}
            mime, value = raw.split("=", 1)
            data[mime] = value

    payload: dict = {}
    if files:
        payload["files"] = files
    if data:
        payload["data"] = data
    await elem.drop(payload)
    return await _page_info(session, cwd)


# -- Snapshot ----------------------------------------------------------------


@register("snapshot")
async def cmd_snapshot(session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState) -> dict:
    element_ref = args[0] if args else None
    max_depth = int(options["depth"]) if options.get("depth") is not None else None
    interactive_only = bool(options.get("interactive", False))
    boxes = bool(options.get("boxes"))

    selector = options.get("selector")
    if selector is not None:
        if not isinstance(selector, str):
            return {"success": False, "output": 'Give --selector a CSS selector, e.g. --selector="#main".'}
        if element_ref:
            return {"success": False, "output": "snapshot takes either a ref or --selector=<css>, not both."}

    # Every view is cut from one full-page snapshot, so scoping, --depth and -i
    # never replace the page's ref map: refs outside the printed part keep working.
    scope_ref = None
    if selector:
        scoped = page.locator(selector)
        try:
            matches = await scoped.count()
        except Exception as exc:
            if is_target_closed(exc):
                raise
            return {"success": False, "output": f"Invalid selector {selector!r}: {exc}"}
        if not matches:
            return {"success": False, "output": f"No element matches {selector!r} on this page."}
        if matches > 1:
            return {
                "success": False,
                "output": (
                    f"{selector!r} matches {matches} elements; snapshot needs exactly one. "
                    f"Narrow the selector, e.g. {selector!r} with :first-child or an id."
                ),
            }
        (scope_ref,) = await _refs_of(session, page, [scoped])
        if scope_ref is None:
            return {"success": False, "output": f"{selector} is not in the accessibility tree."}
        raw = await _ai_snapshot(session, page, boxes=True) if boxes else session.last_raw or ""
    elif element_ref:
        scope_ref = _parse_ref(element_ref)
        if not has_ref(session.last_raw, scope_ref):
            raise ValueError(_not_in_snapshot(scope_ref))
        raw = await _ai_snapshot(session, page, boxes=boxes)
        if not has_ref(raw, scope_ref):
            raise ValueError(
                f"Ref {scope_ref} no longer matches an element (removed or changed since the snapshot). Run snapshot."
            )
    else:
        raw = await _ai_snapshot(session, page, boxes=boxes)

    if scope_ref is not None:
        raw = snapshot_text.subtree(raw, scope_ref) or ""
    snapshot_out = _printed(raw)
    if raw.strip():
        if interactive_only:
            snapshot_out = snapshot_text.interactive_only(snapshot_out) + "\n"
        if max_depth is not None:
            snapshot_out = snapshot_text.limit_depth(snapshot_out, max_depth) + "\n"

    fn = options.get("filename")
    if fn:
        Path(fn).parent.mkdir(parents=True, exist_ok=True)
        Path(fn).write_text(snapshot_out, encoding="utf-8")
        snap_path = fn
    else:
        snap_path = save_snapshot(snapshot_out, cwd)
    url = page.url
    try:
        title = await page.title()
    except Exception:
        title = ""
    output_lines = [
        "### Page",
        f"- Page URL: {url}",
        f"- Page Title: {title}",
        "### Snapshot",
        f"[Snapshot]({snap_path})",
    ]
    reply = {"success": True, "output": "\n".join(output_lines), "snapshot_path": snap_path}
    return await _with_downloads(session, cwd, reply)


# `find --role` filters. --name and --description are what get_by_role takes;
# --exact makes both whole-string and case-sensitive.
_ROLE_FILTERS = ("name", "description", "exact")
_SLASH_TEXT_RE = re.compile(r"^/(.*)/([ims]*)$", re.S)


def _role_text(value: str):
    """A --name/--description value: `/pattern/flags` is a regex, anything else plain text."""
    m = _SLASH_TEXT_RE.match(value)
    if not m:
        return value
    flags = 0
    for f in m.group(2):
        flags |= {"i": re.IGNORECASE, "m": re.MULTILINE, "s": re.DOTALL}[f]
    return re.compile(m.group(1), flags)


async def _find_by_role(session: Session, page, role: str, options: dict, limit: int) -> dict:
    """`find --role=<role>`: elements get_by_role matches, mapped to snapshot refs."""
    kwargs: dict = {}
    shown = [f"role={role}"]
    for key in ("name", "description"):
        value = options.get(key)
        if value is None:
            continue
        if not isinstance(value, str) or not value:
            return {"success": False, "output": f'Give --{key} a value, e.g. --{key}="Delete".'}
        try:
            kwargs[key] = _role_text(value)
        except re.error as exc:
            return {"success": False, "output": f"Invalid --{key} regex {value!r}: {exc}"}
        shown.append(f"{key}={json.dumps(value)}")
    if options.get("exact"):
        kwargs["exact"] = True
        shown.append("exact")
    query = " ".join(shown)

    locator = page.get_by_role(role, **kwargs)
    try:
        total = await locator.count()
    except Exception as exc:
        if is_target_closed(exc):
            raise
        return {"success": False, "output": f"find {query} failed: {exc}"}
    if not total:
        return {
            "success": True,
            "output": f"0 matches for {query}.\nDrop a filter, or use /pattern/i for a looser --name/--description.",
            "data": [],
        }

    shown_count = min(total, limit)
    refs = await _refs_of(session, page, [locator.nth(i) for i in range(shown_count)])
    index = SnapshotIndex(session.last_raw or "")
    data = []
    lines = []
    for i, ref in enumerate(refs):
        node = index.node(ref) if ref else None
        name = node.name if node else ""
        data.append({"ref": ref or "", "role": role, "name": name})
        label = f'- {role} "{name}"' if name else f"- {role}"
        lines.append(f"{label} [ref={ref}]" if ref else f"{label} (no ref: not in the snapshot; nth={i})")
    if total > len(data):
        header = f"Found {len(data)} of {total} matches for {query}. Narrow the filters to reduce ambiguity."
    else:
        header = f"Found {total} match{'' if total == 1 else 'es'} for {query}."
    result = {"success": True, "output": "\n".join([header, "", *lines]) + "\n", "data": data}
    if total > len(data):
        result["total"] = total
    return result


@register("find")
async def cmd_find(session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState) -> dict:
    raw_limit = options.get("limit", 20)
    try:
        if isinstance(raw_limit, bool):
            raise TypeError
        limit = int(raw_limit)
    except (TypeError, ValueError):
        return {"success": False, "output": f"Invalid --limit value: {raw_limit!r}. Expected a positive integer."}
    if limit < 1:
        return {"success": False, "output": f"Invalid --limit value: {limit}. Expected a positive integer."}

    role = options.get("role")
    if role is None:
        stray = [f"--{k}" for k in _ROLE_FILTERS if k in options]
        if stray:
            return {"success": False, "output": f"{', '.join(stray)} only works with --role=<role>."}
    else:
        if not isinstance(role, str) or not role:
            return {"success": False, "output": "Give --role an ARIA role, e.g. --role=button."}
        if args or "regex" in options or "all" in options:
            return {
                "success": False,
                "output": "find --role filters by role, --name and --description; "
                "it takes no <text>, --regex or --all. Run them as two finds.",
            }
        return await _find_by_role(session, page, role, options, limit)
    regex_option = options.get("regex", False)
    if isinstance(regex_option, str):
        if args:
            return {
                "success": False,
                "output": "Give the pattern as --regex=<pattern> or as a positional argument, not both.",
            }
        query, use_regex = regex_option, True
    else:
        query, use_regex = (args[0] if args else None), bool(regex_option)

    if not query:
        return {
            "success": False,
            "output": "find requires a search term. Usage: find <text> [--regex] [--all] [--limit=N]",
        }

    # The same full snapshot `snapshot` prints, so its refs and these agree.
    raw = await _ai_snapshot(session, page)
    if not raw.strip():
        return {"success": True, "output": "# Empty page - 0 accessible elements found", "data": []}
    index = SnapshotIndex(_printed(raw))

    try:
        hits, total = index.search(query, regex=use_regex, all_roles=bool(options.get("all", False)), limit=limit)
    except re.error as exc:
        return {"success": False, "output": f"Invalid regex {query!r}: {exc}"}

    if not hits:
        output = (
            f'0 matches for "{query}".\n'
            "Try --all to search non-interactive nodes (text, paragraphs), or --regex for a pattern."
        )
        return {"success": True, "output": output, "data": []}

    data = []
    for hit in hits:
        item = {"ref": hit.ref or "", "role": hit.node.role, "name": hit.node.name}
        if hit.ref is None and hit.node.within:
            item["in"] = hit.node.within
        data.append(item)
    result = {"success": True, "output": render_hits(hits, total, query), "data": data}
    if total > len(hits):
        result["total"] = total
    return result


@register("generate-locator")
async def cmd_generate_locator(
    session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState
) -> dict:
    """Emit a Playwright locator expression for a ref: getByRole, with .nth(i) when the role and name repeat."""
    if not args:
        return {"success": False, "output": "Usage: generate-locator <ref>"}
    locator = await _resolve_ref(session, page, args[0])
    ref = _parse_ref(args[0])
    line = snapshot_text.line_of(session.last_raw or "", ref) or ""
    role, name = snapshot_text.parse_node(line) or ("generic", "")

    # A ref inside an iframe is reached through frameLocator()s, read from the
    # frame part of Playwright's own selector for the element.
    scope = page
    prefix = ""
    if snapshot_text.frame_prefix(ref) != snapshot_text.main_frame_prefix(session.last_raw or ""):
        normalized = await locator.normalize()
        selector = getattr(normalized, "_impl_obj", normalized)._selector
        for frame_selector in selector.split(_ENTER_FRAME)[:-1]:
            scope = scope.frame_locator(frame_selector)
            prefix += f"frameLocator({_js_string(frame_selector)})."

    if name:
        expr = f"getByRole('{role}', {{ name: {_js_string(name)}, exact: true }})"
        matches = scope.get_by_role(role, name=name, exact=True)
    else:
        expr = f"getByRole('{role}')"
        matches = scope.get_by_role(role)
    try:
        count = await matches.count()
    except Exception:
        count = 0
    if count > GENERATE_LOCATOR_MAX_MATCHES:
        return {"success": True, "output": f"{prefix}{expr}  # ambiguous: {count} matches"}
    if count > 1:
        handle = await locator.element_handle(timeout=2000)
        try:
            for i in range(count):
                with contextlib.suppress(Exception):
                    if await matches.nth(i).evaluate("(el, target) => el === target", handle, timeout=1000):
                        expr += f".nth({i})"
                        break
        finally:
            with contextlib.suppress(Exception):
                await handle.dispose()
    return {"success": True, "output": prefix + expr}


# generate-locator finds its .nth() index with one identity check per match.
GENERATE_LOCATOR_MAX_MATCHES = 20
_ENTER_FRAME = " >> internal:control=enter-frame >> "


def _js_string(value: str) -> str:
    """A single-quoted JavaScript string literal."""
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


# Pages with a pick in progress. `pick-locator --cancel` reports whether there
# was one; Patchright's cancel is a silent no-op either way.
_active_picks: weakref.WeakSet = weakref.WeakSet()


async def _cancel_pick(page, task: asyncio.Future) -> None:
    """Leave pick mode in the page and let the pending pick finish."""
    with contextlib.suppress(Exception):
        await page.cancel_pick_locator()
    with contextlib.suppress(BaseException):
        await asyncio.wait_for(task, 5)


@register("pick-locator")
async def cmd_pick_locator(
    session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState
) -> dict:
    """Wait for a person to click an element in the page, and print its locator."""
    if options.get("cancel"):
        if page not in _active_picks:
            return {"success": True, "output": "No pick-locator in progress on this tab (no-op)"}
        await page.cancel_pick_locator()
        return {"success": True, "output": "Cancelled the pick-locator in progress."}

    raw_wait = options.get("wait", DEFAULT_PICK_WAIT)
    # A valueless `--wait` arrives as True, which float() reads as 1 second.
    if isinstance(raw_wait, bool):
        return {"success": False, "output": "Give --wait a value in seconds, e.g. --wait=120."}
    try:
        wait_seconds = float(raw_wait)
    except (TypeError, ValueError):
        return {"success": False, "output": f"Invalid --wait value: {raw_wait!r}. Expected seconds."}
    if not wait_seconds > 0 or wait_seconds == float("inf"):
        return {"success": False, "output": f"Invalid --wait value: {raw_wait!r}. Expected seconds above 0."}
    if page in _active_picks:
        return {
            "success": False,
            "output": "A pick-locator is already waiting on this tab. Finish it, or run `pick-locator --cancel`.",
        }

    _active_picks.add(page)
    try:
        reply = await _wait_for_pick(session, page, wait_seconds)
    finally:
        _active_picks.discard(page)
        await _clean_after_pick(session, page)
    reply["output"] = "\n".join([reply["output"], PICK_TRACES_NOTE, PICK_TRACES_HELP])
    return reply


# What pick-locator leaves behind that the isolated world cannot remove: the
# recorder runs in the page's own world, re-adds its overlay every 500ms, and is
# installed into every later document of the browser context (reloads, new tabs).
PICK_TRACES_NOTE = (
    "note: every page of this session now carries window.playwright, __pw_* globals and an <x-pw-glass> "
    "element, until the session closes"
)
PICK_TRACES_HELP = "help: run `patchright-cli close`, then `open` again, to drop them"

# The recorder's own traces that do stay gone once removed: the cursor attribute
# on <body> and its adopted stylesheet. Run in the isolated world.
_PICK_CLEANUP = """(removeGlass) => {
  if (document.body) document.body.removeAttribute('data-pw-cursor');
  const isRecorderSheet = (sheet) => {
    try { return [...sheet.cssRules].some((rule) => rule.cssText.includes('data-pw-cursor')); }
    catch { return false; }
  };
  const sheets = document.adoptedStyleSheets;
  if (sheets.some(isRecorderSheet)) document.adoptedStyleSheets = sheets.filter((s) => !isRecorderSheet(s));
  if (removeGlass) for (const el of document.querySelectorAll('x-pw-glass')) el.remove();
}"""


async def _clean_after_pick(session: Session, page) -> None:
    """Undo what pick mode left in the DOM, from the isolated world; keep the glass while highlights show."""
    remove_glass = not (getattr(session, "highlights", None) or {}).get(id(page))
    for frame in list(getattr(page, "frames", None) or [page.main_frame]):
        with contextlib.suppress(Exception):
            await frame.evaluate(_PICK_CLEANUP, remove_glass, isolated_context=True)


async def _wait_for_pick(session: Session, page, wait_seconds: float) -> dict:
    task = asyncio.ensure_future(page.pick_locator())
    try:
        done, _ = await asyncio.wait({task}, timeout=wait_seconds)
        if not done:
            await _cancel_pick(page, task)
            return {
                "success": False,
                "output": (
                    f"No element was picked within {wait_seconds:g}s; pick mode was cancelled.\n"
                    "Wait longer with `pick-locator --wait=<seconds>`."
                ),
            }
        try:
            picked = task.result()
        except Exception as exc:
            if "cancelled" in str(exc).lower():
                return {"success": False, "output": "The pick was cancelled before an element was clicked."}
            raise
    except asyncio.CancelledError:
        await _cancel_pick(page, task)
        raise

    selector = getattr(picked, "_impl_obj", picked)._selector
    (ref,) = await _refs_of(session, page, [picked])
    lines = [selector]
    if ref:
        lines += ["### Ref", f"- {ref} (in the last snapshot; use it with click, fill, ...)"]
    return {"success": True, "output": "\n".join(lines), "data": {"locator": selector, "ref": ref}}


# Playwright's highlight overlay lives in an <x-pw-glass> element under <html>,
# and hide_highlight() only empties it: the element stays where any page script
# can find it. Removed from the isolated world, so no page-visible script runs;
# Playwright re-inserts it on the next highlight.
_REMOVE_GLASS = "() => { for (const el of document.querySelectorAll('x-pw-glass')) el.remove(); }"


async def _remove_glass(page) -> None:
    """Take Playwright's overlay element out of every frame of `page`, unless a pick is using it."""
    if page in _active_picks:
        return
    for frame in list(getattr(page, "frames", None) or [page.main_frame]):
        with contextlib.suppress(Exception):
            await frame.evaluate(_REMOVE_GLASS, isolated_context=True)


@register("highlight")
async def cmd_highlight(session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState) -> dict:
    """Show or hide Playwright's native highlight overlay on an element.

    `highlight <ref>` shows it (`--style` adds inline CSS to the overlay);
    `highlight <ref> --hide` hides it; `highlight --hide` clears every
    highlight on the page.
    """
    hide = bool(options.get("hide"))
    style = options.get("style")
    if style is not None and not isinstance(style, str):
        return {"success": False, "output": 'Give --style some CSS, e.g. --style="outline: 2px dashed red".'}
    shown = session.highlights.setdefault(id(page), set())

    if hide and not args:
        had = bool(shown)
        shown.clear()
        await page.hide_highlight()
        await _remove_glass(page)
        if not had:
            return {"success": True, "output": "No highlights on the page (no-op)"}
        return {"success": True, "output": "All highlights cleared."}

    if not args:
        return {"success": False, "output": "Usage: highlight <ref> [--style=...] [--hide]"}
    ref = _parse_ref(args[0])
    elem = await _resolve_ref(session, page, ref)

    if hide:
        if ref not in shown:
            return {"success": True, "output": f"{ref} is not highlighted (no-op)"}
        await elem.hide_highlight()
        shown.discard(ref)
        if not shown:
            await _remove_glass(page)
        return {"success": True, "output": f"Hid highlight on {ref}."}

    await elem.highlight(style=style or None)
    shown.add(ref)
    return {"success": True, "output": f"Highlighted {ref}."}


# -- Eval / Screenshot -------------------------------------------------------


@register("eval")
async def cmd_eval(session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState) -> dict:
    if len(args) > 2 or (len(args) == 2 and not normalize_ref(args[1])):
        # values.check_args rejects a non-ref second argument first; a third argument lands here.
        return {
            "success": False,
            "output": f"eval takes <expr> [ref]; `{args[-1]}` is not a ref. Quote the expression as one argument.",
            "exit_code": 2,
        }
    if len(args) == 2:
        expr, ref = args
        elem = await _resolve_ref(session, page, ref)
        result = await elem.evaluate(expr)
    else:
        expr = args[0] if args else ""
        result = await page.evaluate(expr)
    return {"success": True, "output": json.dumps(result, indent=2, default=str)}


@register("text")
async def cmd_text(session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState) -> dict:
    target = args[0] if args else ""
    if not target:
        return {"success": False, "output": "Usage: text <ref|selector>"}
    if normalize_ref(target):
        elem = await _resolve_ref(session, page, target)
    else:
        elem = page.locator(target)
    text = (await elem.text_content()) or ""
    return {"success": True, "output": text}


# `html` prints at most this many characters unless --max-chars says otherwise;
# the same cut as `request --body`. --filename always gets the whole document.
DEFAULT_HTML_MAX_CHARS = 8000

# An element's outerHTML; with `shadow`, its open shadow roots (its own and
# nested ones) as declarative `<template shadowrootmode="open">`, the way
# Page.content(include_shadow=True) writes them for the whole page.
_ELEMENT_HTML_JS = """(el, shadow) => {
  if (!shadow) return el.outerHTML;
  const roots = [];
  const walk = (node) => {
    for (const child of node.querySelectorAll('*')) {
      if (child.shadowRoot) { roots.push(child.shadowRoot); walk(child.shadowRoot); }
    }
  };
  if (el.shadowRoot) { roots.push(el.shadowRoot); walk(el.shadowRoot); }
  walk(el);
  const inner = el.getHTML({ serializableShadowRoots: true, shadowRoots: roots });
  const shell = el.cloneNode(false).outerHTML;
  const close = `</${el.localName}>`;
  if (!shell.endsWith(close)) return shell;  // a void element has no content
  return shell.slice(0, shell.length - close.length) + inner + close;
}"""


@register("html")
async def cmd_html(session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState) -> dict:
    """Print the page's HTML, or one element's, with open shadow roots on --include-shadow."""
    ref = args[0] if args else None
    selector = options.get("selector")
    if selector is not None:
        if not isinstance(selector, str) or not selector:
            return {"success": False, "output": 'Give --selector a CSS selector, e.g. --selector="#main".'}
        if ref:
            return {"success": False, "output": "html takes either a ref or --selector=<css>, not both."}

    raw_max = options.get("max-chars", DEFAULT_HTML_MAX_CHARS)
    try:
        if isinstance(raw_max, bool):
            raise TypeError
        max_chars = int(raw_max)
    except (TypeError, ValueError):
        max_chars = -1
    if max_chars < 0:
        return {
            "success": False,
            "output": f"Invalid --max-chars value: {raw_max!r}. Expected a whole number; 0 means no limit.",
        }

    fn = options.get("filename")
    if fn is not None and (not isinstance(fn, str) or not fn):
        return {"success": False, "output": "Give --filename a name, e.g. --filename=page.html."}

    include_shadow = bool(options.get("include-shadow", False))
    if selector:
        scoped = page.locator(selector)
        try:
            matches = await scoped.count()
        except Exception as exc:
            if is_target_closed(exc):
                raise
            return {"success": False, "output": f"Invalid selector {selector!r}: {exc}"}
        if matches != 1:
            if not matches:
                return {"success": False, "output": f"No element matches {selector!r} on this page."}
            return {
                "success": False,
                "output": f"{selector!r} matches {matches} elements; html needs exactly one. Narrow the selector.",
            }
        html = await scoped.evaluate(_ELEMENT_HTML_JS, include_shadow)
    elif ref:
        elem = await _resolve_ref(session, page, ref)
        html = await elem.evaluate(_ELEMENT_HTML_JS, include_shadow)
    else:
        html = await page.content(include_shadow=include_shadow)

    if fn:
        base = Path(cwd) if cwd else Path.cwd()
        filepath = base / ".patchright-cli" / fn
        filepath.parent.mkdir(parents=True, exist_ok=True)
        filepath.write_text(html, encoding="utf-8")
        return {"success": True, "output": f"HTML saved to {filepath} ({len(html)} chars)"}

    if max_chars and len(html) > max_chars:
        html = (
            html[:max_chars] + f"\n... (truncated: {max_chars} of {len(html)} chars; "
            "--filename=<name> saves it all, --max-chars=0 prints it all)"
        )
    return {"success": True, "output": html}


@register("screenshot")
async def cmd_screenshot(
    session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState
) -> dict:
    base = Path(cwd) if cwd else Path.cwd()
    snap_dir = base / ".patchright-cli"
    snap_dir.mkdir(parents=True, exist_ok=True)
    fn = options.get("filename")
    named = snap_dir / fn if fn else None
    # One image pixel per CSS pixel by default; --hires captures at the device
    # pixel ratio instead. They only differ under --mobile / --device, where a
    # dpr of 2-3 makes the default capture several times larger.
    scale = "device" if options.get("hires") else "css"
    if args and normalize_ref(args[0]):
        elem = await _resolve_ref(session, page, args[0])
        with output_file(snap_dir, "element", ".png", named) as filepath:
            async with drawn(page):
                await elem.screenshot(path=str(filepath), scale=scale)
    else:
        full_page = bool(options.get("full-page"))
        with output_file(snap_dir, "page", ".png", named) as filepath:
            async with drawn(page):
                await page.screenshot(path=str(filepath), full_page=full_page, scale=scale)
    return {"success": True, "output": f"Screenshot saved to {filepath}"}


# -- Keyboard ----------------------------------------------------------------


@register("press")
async def cmd_press(session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState) -> dict:
    return await _press_keys(
        session, page, functools.partial(page.keyboard.press, args[0]), options, cwd, new_tab="+" in args[0][1:]
    )


@register("keydown")
async def cmd_keydown(session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState) -> dict:
    await page.keyboard.down(args[0])
    return {"success": True, "output": f"Key down: {args[0]}"}


@register("keyup")
async def cmd_keyup(session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState) -> dict:
    await page.keyboard.up(args[0])
    return {"success": True, "output": f"Key up: {args[0]}"}


# -- Mouse -------------------------------------------------------------------


@register("mousemove")
async def cmd_mousemove(session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState) -> dict:
    await page.mouse.move(float(args[0]), float(args[1]))
    return {"success": True, "output": f"Mouse moved to ({args[0]}, {args[1]})"}


@register("mousedown")
async def cmd_mousedown(session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState) -> dict:
    button = args[0] if args else "left"
    await page.mouse.down(button=button)
    return {"success": True, "output": f"Mouse down: {button}"}


@register("mouseup")
async def cmd_mouseup(session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState) -> dict:
    button = args[0] if args else "left"
    await page.mouse.up(button=button)
    return {"success": True, "output": f"Mouse up: {button}"}


@register("mousewheel")
async def cmd_mousewheel(
    session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState
) -> dict:
    await page.mouse.wheel(float(args[0]), float(args[1]))
    return {"success": True, "output": f"Mouse wheel: dx={args[0]}, dy={args[1]}"}


# -- Tabs --------------------------------------------------------------------


@register("tab-list")
async def cmd_tab_list(session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState) -> dict:
    owners = {id(tab.page): name for name, tab in session.tabs.items() if tab.page is not None}
    lines = ["### Tabs"]
    data = []
    for i, p in enumerate(session.pages):
        active = p is session.page
        marker = " *" if active else ""
        owner = owners.get(id(p))
        label = f" ({owner})" if owner else ""
        try:
            t = await p.title()
        except Exception:
            t = ""
        lines.append(f"  [{i}]{marker}{label} {p.url} — {t}")
        data.append({"index": i, "title": t, "url": p.url, "active": active})
    ended = _is_stale(session)
    if not data:
        step = f"`{_restart_step(session)}` starts the browser again" if ended else "`open <url>` opens one"
        lines.append(f"  0 tabs in this session ({step})")
    return {"success": True, "output": "\n".join(lines), "data": data, "browser_ended": ended}


@register("tab-new")
async def cmd_tab_new(session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState) -> dict:
    url = args[0] if args else "about:blank"
    async with _opening_tab(state, session, DEFAULT_TAB):
        await session.check_navigation(url, _web_only(options))
        async with session.opening_default_page() as new_page:
            if url and url != "about:blank":
                await _load_url(session, new_page, url, options)
    with session.default_tab_command(new_page):
        return await _page_info(session, cwd)


def _still_opening_reply(idx: int) -> dict:
    return {
        "success": False,
        "output": f"Tab {idx} may belong to a tab that is still opening.\nhelp: run `tab-list`, then try again",
    }


@register("tab-close")
async def cmd_tab_close(session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState) -> dict:
    name = session.active_tab.name
    if not args and name != DEFAULT_TAB:
        # current_tab is the default tab's index, not this caller's page, so
        # closing it would close the page another caller is working in.
        return {
            "success": False,
            "output": (
                f"tab-close without an index does not apply to tab '{name}', which is pinned to its own page. "
                f"Use `close --tab {name}` to close it, or give an index."
            ),
        }
    if not session.pages:
        return _no_page_reply()
    if not args and session.page is None:
        # current_tab already points at a neighbour; closing it would close someone else's tab.
        return _gone_reply()
    idx = int(args[0]) if args else session.current_tab
    if not (0 <= idx < len(session.pages)):
        return {"success": False, "output": f"Invalid tab index: {idx}"}

    page = session.pages[idx]
    if not session.may_close_page(page):
        return {
            "success": False,
            "output": f"Tab {idx} belongs to the Host; this session uses the Host Context and only closes its own.",
        }
    if session.may_be_opening(page):
        return _still_opening_reply(idx)
    owner = session.named_owner(page)
    if owner is not None and owner != name:
        # Indexes shift when any caller opens or closes a tab, so this one may
        # have meant another page when the caller read it.
        return {
            "success": False,
            "output": (
                f"Tab {idx} is the named tab '{owner}', and tab-close by index only closes unnamed tabs "
                f"or the caller's own.\nhelp: run `close --tab {owner}` to close it"
            ),
        }
    if owner is not None:
        # Closing the page out from under its tab would leave the tab pointing
        # at a dead page, so route through close_tab.
        await session.close_tab(owner)
        return {"success": True, "output": f"Tab {idx} closed (was tab '{owner}')."}

    session._forget_page(page)
    await page.close()
    return {"success": True, "output": f"Tab {idx} closed."}


@register("tab-select")
async def cmd_tab_select(
    session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState
) -> dict:
    if session.active_tab.name != DEFAULT_TAB:
        # A named tab is pinned to its own page, so moving the index pointer
        # would not move this caller -- it would only reassign the default one.
        return {
            "success": False,
            "output": (
                f"tab-select does not apply to tab '{session.active_tab.name}', which is pinned to its own page. "
                f"Drop --tab to drive the index-based tabs, or run `--tab=<new-name> adopt <index>` "
                f"to work in an unnamed tab."
            ),
        }
    idx = int(args[0])
    if not (0 <= idx < len(session.pages)):
        return {"success": False, "output": f"Invalid tab index: {idx}"}
    target = session.pages[idx]
    if session.may_be_opening(target):
        return _still_opening_reply(idx)
    owner = session.named_owner(target)
    if owner is not None:
        return {
            "success": False,
            "output": (
                f"Tab {idx} is the named tab '{owner}', and the default tab only moves to unnamed tabs.\n"
                f"help: run `--tab={owner} <command>` to work in it"
            ),
        }
    session.select_page(target)
    with session.default_tab_command(target):
        await target.bring_to_front()
        return await _page_info(session, cwd)


# -- Cookies -----------------------------------------------------------------


def _domain_covers(wanted: str, domain: str) -> bool:
    """Whether `domain` is `wanted` or one of its subdomains."""
    wanted, domain = wanted.lower().lstrip("."), domain.lower().lstrip(".")
    return domain == wanted or domain.endswith(f".{wanted}")


def _path_covers(wanted: str, path: str) -> bool:
    """Whether `path` is `wanted` or lies under it."""
    wanted = wanted.rstrip("/")
    return path.rstrip("/") == wanted or path.startswith(f"{wanted}/")


@register("cookie-list")
async def cmd_cookie_list(
    session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState
) -> dict:
    cookies = await session.context.cookies()
    domain = options.get("domain")
    if domain:
        cookies = [c for c in cookies if _domain_covers(domain, c.get("domain", ""))]
    path_filter = options.get("path")
    if path_filter:
        cookies = [c for c in cookies if _path_covers(path_filter, c.get("path", ""))]
    data = [{"name": c.get("name"), "domain": c.get("domain"), "expires": c.get("expires")} for c in cookies]
    if not cookies:
        filters = "".join(f" --{k}={v}" for k, v in (("domain", domain), ("path", path_filter)) if v)
        output = "0 cookies in this session" + (f" matching{filters}" if filters else "")
        return {"success": True, "output": output, "data": data}
    return {"success": True, "output": json.dumps(cookies, indent=2, default=str), "data": data}


@register("cookie-get")
async def cmd_cookie_get(
    session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState
) -> dict:
    name = args[0]
    cookies = await session.context.cookies()
    found = [c for c in cookies if c.get("name") == name]
    return {"success": True, "output": json.dumps(found, indent=2, default=str)}


@register("cookie-set")
async def cmd_cookie_set(
    session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState
) -> dict:
    cookie_name = args[0]
    cookie_value = args[1]
    cookie = {"name": cookie_name, "value": cookie_value}
    if options.get("domain"):
        cookie["domain"] = options["domain"]
        cookie["path"] = options.get("path", "/")
    else:
        cookie["url"] = page.url
    if options.get("httpOnly"):
        cookie["httpOnly"] = True
    if options.get("secure"):
        cookie["secure"] = True
    if options.get("sameSite"):
        cookie["sameSite"] = options["sameSite"]
    if options.get("expires"):
        cookie["expires"] = int(options["expires"])
    if options.get("path"):
        cookie["path"] = options["path"]
    await session.context.add_cookies([cookie])
    return {"success": True, "output": f"Cookie '{cookie_name}' set."}


def _cookie_domain(options: dict):
    """--domain of cookie-delete/cookie-clear, as clear_cookies takes it.

    A plain value is the cookie's exact domain and `/pattern/flags` a regex,
    which is how Playwright matches. None when the flag is absent.
    """
    value = options.get("domain")
    if value is None:
        return None
    try:
        return _role_text(value)  # a bare or empty --domain never gets here: FLAG_KINDS rejects it
    except re.error as exc:
        raise ValueError(f"Invalid --domain regex {value!r}: {exc}") from None


async def _clear_domain_cookies(session: Session, what: str, options: dict, **filters) -> int | dict:
    """Clear the cookies `filters` select; the count removed, or the no-op reply when there were none.

    The browser decides what matches (a regex runs as a JavaScript one there),
    so the count is the jar's size before and after, not a guess made here.
    """
    before = await session.context.cookies()
    await session.context.clear_cookies(**filters)
    removed = len(before) - len(await session.context.cookies())
    if removed > 0:
        return removed
    value = options["domain"]
    name = filters.get("name")
    near = sorted(
        {
            c.get("domain", "")
            for c in before
            if (name is None or c.get("name") == name) and value.strip(".") in c.get("domain", "")
        }
    )
    hint = f"; this session has {', '.join(near)} (a plain --domain is exact, /pattern/ is a regex)" if near else ""
    return {"success": True, "output": f"No {what} with domain '{value}'{hint} (no-op)"}


@register("cookie-delete")
async def cmd_cookie_delete(
    session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState
) -> dict:
    cookie_name = args[0]
    try:
        domain = _cookie_domain(options)
    except ValueError as exc:
        return {"success": False, "output": str(exc)}
    # Only the matching cookies go: the rest are never cleared and re-added.
    if domain is not None:
        removed = await _clear_domain_cookies(
            session, f"cookie named '{cookie_name}'", options, name=cookie_name, domain=domain
        )
        if isinstance(removed, dict):
            return removed
        return {"success": True, "output": f"Cookie '{cookie_name}' deleted for domain '{options['domain']}'."}
    cookies = await session.context.cookies()
    if not any(c.get("name") == cookie_name for c in cookies):
        return {"success": True, "output": f"No cookie named '{cookie_name}' (no-op)"}
    await session.context.clear_cookies(name=cookie_name)
    return {"success": True, "output": f"Cookie '{cookie_name}' deleted."}


@register("cookie-clear")
async def cmd_cookie_clear(
    session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState
) -> dict:
    try:
        domain = _cookie_domain(options)
    except ValueError as exc:
        return {"success": False, "output": str(exc)}
    if domain is None:
        await session.context.clear_cookies()
        return {"success": True, "output": "All cookies cleared."}
    removed = await _clear_domain_cookies(session, "cookies", options, domain=domain)
    if isinstance(removed, dict):
        return removed
    return {
        "success": True,
        "output": f"Cleared {removed} cookie{'s' if removed != 1 else ''} for domain '{options['domain']}'.",
    }


@register("cookie-import")
async def cmd_cookie_import(
    session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState
) -> dict:
    filepath = args[0] if args else ""
    if not filepath or not Path(filepath).exists():
        return {"success": False, "output": f"File not found: {filepath}"}
    data = json.loads(Path(filepath).read_text(encoding="utf-8"))
    cookies = data.get("cookies") if isinstance(data, dict) else data
    if not isinstance(cookies, list):
        return {"success": False, "output": "Invalid cookie file format: expected a list or {'cookies': [...]}"}
    if cookies:
        await session.context.add_cookies(cookies)
    return {"success": True, "output": f"Imported {len(cookies)} cookie(s) from {filepath}"}


@register("cookie-export")
async def cmd_cookie_export(
    session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState
) -> dict:
    base = Path(cwd) if cwd else Path.cwd()
    snap_dir = base / ".patchright-cli"
    snap_dir.mkdir(parents=True, exist_ok=True)
    cookies = await session.context.cookies()
    with output_file(snap_dir, "cookies", ".json", args[0] if args else None) as filepath:
        Path(filepath).parent.mkdir(parents=True, exist_ok=True)
        Path(filepath).write_text(json.dumps(cookies, indent=2, default=str), encoding="utf-8")
    return {"success": True, "output": f"Exported {len(cookies)} cookie(s) to {filepath}"}


# -- LocalStorage ------------------------------------------------------------


def _storage_list(store: str, items: list[dict]) -> dict:
    """Reply for `localstorage-list` / `sessionstorage-list` from `WebStorage.items()` name/value pairs.

    The text output stays the compact JSON object `JSON.stringify(localStorage)` used to print.
    """
    data = [{"key": item["name"], "value": item["value"]} for item in items]
    if not data:
        return {"success": True, "output": f"0 {store} keys on this page", "data": data}
    raw = json.dumps({d["key"]: d["value"] for d in data}, separators=(",", ":"), ensure_ascii=False)
    return {"success": True, "output": raw, "data": data}


def _web_storage(page, store: str):
    """The page's native `WebStorage` for `localStorage` or `sessionStorage`."""
    return page.local_storage if store == "localStorage" else page.session_storage


async def _storage_list_cmd(page, store: str) -> dict:
    return _storage_list(store, await _web_storage(page, store).items())


async def _storage_get(page, store: str, key: str) -> dict:
    result = await _web_storage(page, store).get_item(key)
    return {"success": True, "output": json.dumps(result, default=str)}


async def _storage_set(page, store: str, key: str, value: str) -> dict:
    await _web_storage(page, store).set_item(key, value)
    return {"success": True, "output": f"{store}['{key}'] set."}


async def _storage_delete(page, store: str, key: str) -> dict:
    storage = _web_storage(page, store)
    if await storage.get_item(key) is None:
        return {"success": True, "output": f"{store} has no key '{key}' (no-op)"}
    await storage.remove_item(key)
    return {"success": True, "output": f"{store}['{key}'] deleted."}


async def _storage_clear(page, store: str) -> dict:
    await _web_storage(page, store).clear()
    return {"success": True, "output": f"{store} cleared."}


@register("localstorage-list")
async def cmd_localstorage_list(
    session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState
) -> dict:
    return await _storage_list_cmd(page, "localStorage")


@register("localstorage-get")
async def cmd_localstorage_get(
    session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState
) -> dict:
    return await _storage_get(page, "localStorage", args[0])


@register("localstorage-set")
async def cmd_localstorage_set(
    session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState
) -> dict:
    return await _storage_set(page, "localStorage", args[0], args[1])


@register("localstorage-delete")
async def cmd_localstorage_delete(
    session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState
) -> dict:
    return await _storage_delete(page, "localStorage", args[0])


@register("localstorage-clear")
async def cmd_localstorage_clear(
    session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState
) -> dict:
    return await _storage_clear(page, "localStorage")


# -- DevTools / Network ------------------------------------------------------


@register("console")
async def cmd_console(session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState) -> dict:
    first_call = not session._console_capture_enabled
    capturing = await session.start_console_capture()
    level_filter = args[0] if args else None
    filter_aliases = {"warn": "warning"}
    if level_filter:
        level_filter = filter_aliases.get(level_filter, level_filter)
    matching = [m for m in session.console_messages if not level_filter or m["type"] == level_filter]
    shown = [m for m in session.console_messages[-50:] if not level_filter or m["type"] == level_filter]
    lines = [f"[{m['type']}] {m['text']}" for m in shown]
    if options.get("clear"):
        session.console_messages.clear()
    result = {
        "success": True,
        "data": [{"level": m["type"], "text": m["text"], "timestamp": m["timestamp"]} for m in shown],
    }
    if len(matching) > len(shown):
        result["total"] = len(matching)
    if not lines:
        lines = ["0 console messages captured" + (f" at level '{level_filter}'" if level_filter else "")]
    if first_call:
        lines.append(
            "Console capture is session-wide and includes future pages; earlier messages are unavailable. "
            "Capture uses CDP Runtime and can make automation detectable until the session is closed."
        )
    if not capturing:
        result["success"] = False
        lines.append("Console capture could not start on one or more pages; run `console` again to retry.")
    result["output"] = "\n".join(lines)
    return result


@register("network")
async def cmd_network(session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState) -> dict:
    include_static = bool(options.get("static"))
    static_types = {"image", "font", "stylesheet", "script", "media"}

    def wanted(r: dict) -> bool:
        return include_static or r["resource"] not in static_types

    matching = sum(1 for r in session.network_log if wanted(r))
    lines = []
    data = []
    for r in session.network_log[-50:]:
        if not wanted(r):
            continue
        status = r.get("status")
        status_part = f" {status}" if status is not None else ""
        lines.append(f"#{r['id']} {r['method']}{status_part} {r['url']} [{r['resource']}]")
        data.append({"id": r["id"], "method": r["method"], "status": status, "url": r["url"]})
    if options.get("clear"):
        session.clear_requests()
    if not lines:
        hint = "" if include_static else " (static resources hidden; add --static to include them)"
        lines = [f"0 network requests in this session{hint}"]
    result = {"success": True, "output": "\n".join(lines), "data": data}
    if matching > len(data):
        result["total"] = matching
    return result


@register("request")
async def cmd_request(session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState) -> dict:
    if not args:
        return {"success": False, "output": "Usage: request <id>"}
    try:
        req_id = int(args[0])
    except ValueError:
        return {"success": False, "output": f"Invalid request id: {args[0]}"}

    entry = next((e for e in session.network_log if e["id"] == req_id), None)
    if entry is None:
        return {"success": False, "output": f"No request with id {req_id}. Use `network` to list."}

    lines = [
        f"### Request #{entry['id']}",
        f"- {entry['method']} {entry['url']}",
        f"- Resource: {entry['resource']}",
    ]
    status = entry.get("status")
    if status is not None:
        status_text = entry.get("status_text") or ""
        lines.append(f"- Status: {status} {status_text}".rstrip())
    resp = entry.get("_response")
    if resp is not None:
        # Asked on demand: it is a protocol round trip, too costly for every response.
        try:
            lines.append(f"- HTTP version: {await resp.http_version()}")
        except Exception:
            pass

    req_headers = entry.get("request_headers") or {}
    if req_headers:
        lines.append("### Request Headers")
        for k, v in req_headers.items():
            lines.append(f"- {k}: {v}")

    post_data = entry.get("post_data")
    if post_data:
        lines.append("### Request Body")
        lines.append(post_data if len(post_data) < 4000 else post_data[:4000] + "\n... (truncated)")

    resp_headers = entry.get("response_headers") or {}
    if resp_headers:
        lines.append("### Response Headers")
        for k, v in resp_headers.items():
            lines.append(f"- {k}: {v}")

    if options.get("body") and resp is not None:
        try:
            body = await resp.text()
            lines.append("### Response Body")
            lines.append(body if len(body) < 8000 else body[:8000] + "\n... (truncated)")
        except Exception as e:
            lines.append(f"### Response Body\n(could not read: {e})")

    return {"success": True, "output": "\n".join(lines)}


@register("network-state-set")
async def cmd_network_state_set(
    session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState
) -> dict:
    state_val = args[0] if args else ""
    if state_val not in ("online", "offline"):
        return {"success": False, "output": "Usage: network-state-set <online|offline>"}
    cdp = await page.context.new_cdp_session(page)
    if state_val == "offline":
        await cdp.send(
            "Network.emulateNetworkConditions",
            {"offline": True, "latency": 0, "downloadThroughput": -1, "uploadThroughput": -1},
        )
    else:
        await cdp.send(
            "Network.emulateNetworkConditions",
            {"offline": False, "latency": 0, "downloadThroughput": -1, "uploadThroughput": -1},
        )
    return {"success": True, "output": f"Network state set to {state_val}."}


# -- Dialog handling ---------------------------------------------------------


@register("dialog-accept")
async def cmd_dialog_accept(
    session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState
) -> dict:
    text = args[0] if args else None
    session._pending_dialog_action = ("accept", text)
    return {"success": True, "output": "Will accept next dialog" + (f" with '{text}'" if text else "")}


@register("dialog-dismiss")
async def cmd_dialog_dismiss(
    session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState
) -> dict:
    session._pending_dialog_action = ("dismiss", None)
    return {"success": True, "output": "Will dismiss next dialog"}


# -- Upload / Resize ---------------------------------------------------------


@register("upload")
async def cmd_upload(session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState) -> dict:
    filepath = args[0] if args else ""
    elem = await _resolve_ref(session, page, args[1]) if len(args) > 1 else page.locator('input[type="file"]').first
    await elem.set_input_files(filepath)
    return await _page_info(session, cwd)


@register("resize")
async def cmd_resize(session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState) -> dict:
    w, h = int(args[0]), int(args[1])
    await page.set_viewport_size({"width": w, "height": h})
    return {"success": True, "output": f"Viewport resized to {w}x{h}"}


# -- Emulation ---------------------------------------------------------------

# Command suffix -> (emulate_media keyword, allowed values, value clear-* restores).
# The values match playwright-cli's. emulate_media's "null" would drop the
# override and expose the OS setting, but a page starts out with Playwright's
# context defaults (light, no-preference, none, ...), so clearing restores those.
_EMULATED_MEDIA = {
    "color-scheme": ("color_scheme", ("dark", "light", "no-preference"), "light"),
    "reduced-motion": ("reduced_motion", ("reduce", "no-preference"), "no-preference"),
    "forced-colors": ("forced_colors", ("active", "none"), "none"),
    "contrast": ("contrast", ("more", "no-preference"), "no-preference"),
    "media": ("media", ("screen", "print"), "null"),
}


async def _emulate_on_all_pages(session: Session, **features: str) -> None:
    for p in list(session.pages):
        if p.is_closed() or session._is_host_page(p):
            continue
        try:
            await p.emulate_media(**features)
        except Exception:
            # A page closing mid-loop must not stop the rest; a live page's error still counts.
            if not p.is_closed():
                raise


def _register_emulation(feature: str, kwarg: str, allowed: tuple[str, ...], default: str) -> None:
    async def cmd_set(session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState) -> dict:
        value = args[0] if args else ""
        if value not in allowed:
            return {
                "success": False,
                "output": f"Usage: set-{feature} <{'|'.join(allowed)}> (got {value!r})",
            }
        async with session.emulation_lock:
            session.emulation[kwarg] = value
            await _emulate_on_all_pages(session, **{kwarg: value})
        return {"success": True, "output": f"Emulating {feature}: {value}"}

    async def cmd_clear(session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState) -> dict:
        async with session.emulation_lock:
            session.emulation.pop(kwarg, None)
            await _emulate_on_all_pages(session, **{kwarg: default})
        return {"success": True, "output": f"Cleared {feature} emulation"}

    register(f"set-{feature}")(cmd_set)
    register(f"clear-{feature}")(cmd_clear)


for _feature, (_kwarg, _allowed, _default) in _EMULATED_MEDIA.items():
    _register_emulation(_feature, _kwarg, _allowed, _default)


# -- Permissions -------------------------------------------------------------


@register("grant-permissions")
async def cmd_grant_permissions(
    session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState
) -> dict:
    perms_str = args[0] if args else ""
    perms = [p.strip() for p in perms_str.split(",") if p.strip()]
    if not perms:
        return {"success": False, "output": "Usage: grant-permissions <perm1,perm2> [--origin=url]"}
    origin = options.get("origin")
    kwargs = {"permissions": perms}
    if origin:
        kwargs["origin"] = origin
    await session.context.grant_permissions(**kwargs)
    return {"success": True, "output": f"Granted permissions: {', '.join(perms)}"}


# -- State save/load ---------------------------------------------------------


@register("state-save")
async def cmd_state_save(
    session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState
) -> dict:
    base = Path(cwd) if cwd else Path.cwd()
    filepath = args[0] if args else str(base / ".patchright-cli" / "state.json")
    Path(filepath).parent.mkdir(parents=True, exist_ok=True)
    state_data = await session.context.storage_state()
    Path(filepath).write_text(json.dumps(state_data, indent=2), encoding="utf-8")
    return {"success": True, "output": f"State saved to {filepath}"}


@register("state-load")
async def cmd_state_load(
    session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState
) -> dict:
    filepath = args[0] if args else ""
    if not filepath or not Path(filepath).exists():
        return {"success": False, "output": f"File not found: {filepath}"}
    # One native call: clears the context's cookies, storage, IndexedDB, OPFS and virtual
    # WebAuthn credentials, then applies the file's state to every origin it lists.
    # With no credentials in the file it also uninstalls the virtual authenticator,
    # so the next passkey-* command installs it again (a no-op if it is still there).
    async with session._passkey_lock:
        await session.context.set_storage_state(filepath)
        session._passkeys_installed = False
    return {"success": True, "output": f"State loaded from {filepath}"}


# -- Session storage ---------------------------------------------------------


@register("sessionstorage-list")
async def cmd_sessionstorage_list(
    session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState
) -> dict:
    return await _storage_list_cmd(page, "sessionStorage")


@register("sessionstorage-get")
async def cmd_sessionstorage_get(
    session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState
) -> dict:
    return await _storage_get(page, "sessionStorage", args[0])


@register("sessionstorage-set")
async def cmd_sessionstorage_set(
    session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState
) -> dict:
    return await _storage_set(page, "sessionStorage", args[0], args[1])


@register("sessionstorage-delete")
async def cmd_sessionstorage_delete(
    session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState
) -> dict:
    return await _storage_delete(page, "sessionStorage", args[0])


@register("sessionstorage-clear")
async def cmd_sessionstorage_clear(
    session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState
) -> dict:
    return await _storage_clear(page, "sessionStorage")


# -- Passkeys (virtual WebAuthn authenticator) -------------------------------

# Fields of a VirtualCredential that passkey-list shows; the keys stay out of it
# and only leave the daemon through passkey-export.
_PASSKEY_LIST_FIELDS = ("id", "rpId", "userHandle", "signCount")
# passkey-add flag -> Credentials.create() keyword.
_PASSKEY_ADD_FLAGS = {
    "id": "id",
    "user-handle": "user_handle",
    "private-key": "private_key",
    "public-key": "public_key",
}


async def _ensure_passkeys(session: Session) -> bool:
    """Install the session's virtual authenticator once. Returns True when this call installed it.

    Installing overrides navigator.credentials in every page of the context, which a
    page could notice, so it only happens once a passkey-* command asks for it.
    """
    async with session._passkey_lock:
        if session._passkeys_installed:
            return False
        await session.context.credentials.install()
        session._passkeys_installed = True
        return True


def _passkey_notice(installed: bool) -> str:
    return "Virtual passkey authenticator installed in this session.\n" if installed else ""


def _user_file(cwd: str | None, filepath: str) -> Path:
    path = Path(filepath)
    return path if path.is_absolute() or not cwd else Path(cwd) / path


@register("passkey-list")
async def cmd_passkey_list(
    session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState
) -> dict:
    installed = await _ensure_passkeys(session)
    creds = await session.context.credentials.get(id=options.get("id"), rp_id=options.get("rp-id"))
    data = [{k: c.get(k) for k in _PASSKEY_LIST_FIELDS} for c in creds]
    if not data:
        filters = "".join(f" --{k}={options[k]}" for k in ("rp-id", "id") if options.get(k))
        output = "0 passkeys in this session" + (f" matching{filters}" if filters else "")
        rp_id = options.get("rp-id") if isinstance(options.get("rp-id"), str) else "example.com"
        output += f"\nhelp: add one with `passkey-add <rp-id>`, e.g. passkey-add {rp_id}"
    else:
        output = json.dumps(data, indent=2)
    return {"success": True, "output": _passkey_notice(installed) + output, "data": data}


@register("passkey-add")
async def cmd_passkey_add(
    session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState
) -> dict:
    kwargs = {kw: str(options[flag]) for flag, kw in _PASSKEY_ADD_FLAGS.items() if options.get(flag) is not None}
    # The API takes a lone private key without complaint, leaving a keypair that may not
    # match; a supplied key is only usable with its public half.
    if ("private_key" in kwargs) != ("public_key" in kwargs):
        return {"success": False, "output": "Pass --private-key and --public-key together (or neither)."}
    if options.get("sign-count") is not None:
        kwargs["sign_count"] = int(options["sign-count"])  # shape checked in values.FLAG_KINDS
    installed = await _ensure_passkeys(session)
    cred = await session.context.credentials.create(args[0], **kwargs)
    data = {k: cred.get(k) for k in _PASSKEY_LIST_FIELDS}
    return {
        "success": True,
        "output": _passkey_notice(installed) + f"Passkey '{cred['id']}' added for {cred['rpId']}.",
        "data": data,
    }


@register("passkey-delete")
async def cmd_passkey_delete(
    session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState
) -> dict:
    installed = await _ensure_passkeys(session)
    cred_id = args[0]
    if not await session.context.credentials.get(id=cred_id):
        return {"success": True, "output": _passkey_notice(installed) + f"No passkey with id '{cred_id}' (no-op)"}
    await session.context.credentials.delete(cred_id)
    return {"success": True, "output": _passkey_notice(installed) + f"Passkey '{cred_id}' deleted."}


@register("passkey-clear")
async def cmd_passkey_clear(
    session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState
) -> dict:
    installed = await _ensure_passkeys(session)
    creds = await session.context.credentials.get(rp_id=options.get("rp-id"))
    for cred in creds:
        await session.context.credentials.delete(cred["id"])
    scope = f" for {options['rp-id']}" if options.get("rp-id") else ""
    return {"success": True, "output": _passkey_notice(installed) + f"Deleted {len(creds)} passkey(s){scope}."}


@register("passkey-export")
async def cmd_passkey_export(
    session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState
) -> dict:
    installed = await _ensure_passkeys(session)
    creds = await session.context.credentials.get(rp_id=options.get("rp-id"))
    snap_dir = (Path(cwd) if cwd else Path.cwd()) / ".patchright-cli"
    with output_file(snap_dir, "passkeys", ".json", _user_file(cwd, args[0]) if args else None) as filepath:
        filepath.parent.mkdir(parents=True, exist_ok=True)
        # The file holds private keys: owner-only, like the daemon token.
        _write_owner_only(filepath, json.dumps([dict(c) for c in creds], indent=2))
    return {
        "success": True,
        "output": _passkey_notice(installed)
        + f"Exported {len(creds)} passkey(s) to {filepath} (contains private keys; keep it out of version control)",
    }


@register("passkey-import")
async def cmd_passkey_import(
    session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState
) -> dict:
    filepath = _user_file(cwd, args[0])
    if not filepath.is_file():
        return {"success": False, "output": f"File not found: {filepath}"}
    try:
        creds = json.loads(filepath.read_text(encoding="utf-8"))
    except ValueError as exc:
        return {"success": False, "output": f"Invalid passkey file {filepath}: {exc}"}
    required = ("id", "rpId", "userHandle", "privateKey", "publicKey")
    if not isinstance(creds, list) or not all(isinstance(c, dict) and all(c.get(k) for k in required) for c in creds):
        return {
            "success": False,
            "output": f"Invalid passkey file {filepath}: expected a passkey-export list, each with {', '.join(required)}",
        }
    installed = await _ensure_passkeys(session)
    for c in creds:
        await session.context.credentials.create(
            c["rpId"],
            id=c["id"],
            user_handle=c["userHandle"],
            private_key=c["privateKey"],
            public_key=c["publicKey"],
            sign_count=int(c.get("signCount") or 0),
        )
    return {"success": True, "output": _passkey_notice(installed) + f"Imported {len(creds)} passkey(s) from {filepath}"}


# -- Route (request interception) --------------------------------------------


def _mock_response_headers(options: dict) -> tuple[str, dict[str, str]]:
    """The Content-Type and the other headers of a `route` mock response.

    Header names are compared without case, as HTTP does. A name given more than once becomes
    one header whose values are joined with ", ". Content-Type is returned apart from the rest
    because `route.fulfill` takes it as its own argument, which wins over a header of that name;
    `values.check_args` has already refused a second one.
    """
    given = options.get("header") or []
    removed = {name.strip().lower() for name in str(options.get("remove-header") or "").split(",")} - {""}
    content_type = options.get("content-type")
    headers: dict[str, tuple[str, str]] = {}
    for item in given if isinstance(given, list) else [given]:
        name, _, value = str(item).partition(":")
        name, value = name.strip(), value.strip()
        key = name.lower()
        if key in removed:
            continue
        if key == "content-type":
            content_type = value
        elif key in headers:
            headers[key] = (headers[key][0], f"{headers[key][1]}, {value}")
        else:
            headers[key] = (name, value)
    return content_type or "text/plain", dict(headers.values())


@register("route")
async def cmd_route(session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState) -> dict:
    pattern = args[0] if args else "**/*"
    status = int(options.get("status", 200))
    body = options.get("body", "")
    content_type, headers = _mock_response_headers(options)

    async def _route_handler(route):
        await route.fulfill(status=status, body=body, content_type=content_type, headers=headers or None)

    previous = session._routes.pop(pattern, None)
    if previous is not None:
        await page.unroute(pattern, previous[0])
    await page.route(pattern, _route_handler)
    session._routes[pattern] = (_route_handler, status)
    return {"success": True, "output": f"Route added: {pattern} → status={status}"}


@register("route-list")
async def cmd_route_list(
    session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState
) -> dict:
    routes = session._routes
    data = [{"pattern": pat, "status": status} for pat, (_handler, status) in routes.items()]
    if not routes:
        return {"success": True, "output": "0 active routes in this session", "data": data}
    lines = ["### Active Routes"]
    for pat in routes:
        lines.append(f"  - {pat}")
    return {"success": True, "output": "\n".join(lines), "data": data}


@register("unroute")
async def cmd_unroute(session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState) -> dict:
    pattern = args[0] if args else None
    routes = session._routes
    if pattern:
        entry = routes.pop(pattern, None)
        if entry is None:
            return {"success": True, "output": f"No route for {pattern} (no-op)"}
        await page.unroute(pattern, entry[0])
        return {"success": True, "output": f"Route removed: {pattern}"}
    if not routes:
        return {"success": True, "output": "No active routes (no-op)"}
    for pat, (handler, _status) in routes.items():
        await page.unroute(pat, handler)
    routes.clear()
    return {"success": True, "output": "All routes removed."}


# -- Run code ----------------------------------------------------------------


@register("run-code")
async def cmd_run_code(session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState) -> dict:
    code = args[0] if args else ""
    result = await page.evaluate(f"async () => {{ {code} }}")
    return {
        "success": True,
        "output": json.dumps(result, indent=2, default=str) if result is not None else "Code executed.",
    }


# -- Tracing -----------------------------------------------------------------


@register("tracing-start")
async def cmd_tracing_start(
    session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState
) -> dict:
    if session._tracing:
        return {"success": True, "output": "Tracing already started (no-op)"}
    await session.context.tracing.start(screenshots=True, snapshots=True, sources=True)
    session._tracing = True
    return {"success": True, "output": "Tracing started."}


@register("tracing-stop")
async def cmd_tracing_stop(
    session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState
) -> dict:
    if not session._tracing:
        return {"success": True, "output": "No tracing in progress (no-op)"}
    base = Path(cwd) if cwd else Path.cwd()
    snap_dir = base / ".patchright-cli"
    session._tracing = False
    with output_file(snap_dir, "trace", ".zip") as filepath:
        await session.context.tracing.stop(path=str(filepath))
    return {"success": True, "output": f"Tracing saved to {filepath}"}


# -- Video recording ---------------------------------------------------------


# Chrome composites at the display refresh rate, so more than 60 fps only
# repeats frames.
MAX_VIDEO_FPS = 60
# playwright-cli's default frame rate.
DEFAULT_VIDEO_FPS = 25


def _parse_video_fps(raw) -> int | None:
    """A `video-start --fps` value as a whole number of frames per second, or None if invalid."""
    if isinstance(raw, bool):
        return None
    try:
        fps = int(str(raw))
    except ValueError:
        return None
    return fps if 1 <= fps <= MAX_VIDEO_FPS else None


def _video_length(times: list[float], stopped_at: float, fps: int) -> float:
    """Seconds from the first captured frame until the recording stopped (at least one frame)."""
    return max(stopped_at, times[-1] + 1 / fps) - times[0]


def _video_concat_list(times: list[float], stopped_at: float, fps: int) -> str:
    """An ffmpeg concat-demuxer script showing frame i from times[i] until times[i+1].

    The last frame lasts until the recording stopped (and at least one output
    frame). It is listed twice: some ffmpeg versions drop the last entry's
    duration, others add it again, so the caller cuts the output at
    _video_length() with -t.
    """
    lines = []
    for i, start in enumerate(times):
        end = times[i + 1] if i + 1 < len(times) else max(stopped_at, start + 1 / fps)
        lines.append(f"file 'frame-{i:06d}.jpg'")
        lines.append(f"duration {max(end - start, 0):.6f}")
    lines.append(f"file 'frame-{len(times) - 1:06d}.jpg'")
    return "\n".join(lines) + "\n"


@register("video-start")
async def cmd_video_start(
    session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState
) -> dict:
    if session._video_recording:
        return {"success": True, "output": "Video recording already in progress (no-op)"}
    fps = DEFAULT_VIDEO_FPS
    if options.get("fps") is not None:
        fps = _parse_video_fps(options["fps"])
        if fps is None:
            return {
                "success": False,
                "output": f"Invalid --fps value: {options['fps']!r}. Expected a whole number from 1 to {MAX_VIDEO_FPS}.",
            }
    cdp = await page.context.new_cdp_session(page)
    session._video_cdp = cdp
    session._video_page = page
    session._video_frames = []
    session._video_times = []
    session._video_fps = fps
    session._video_recording = True

    def _on_frame(event):
        import base64

        session._video_frames.append(base64.b64decode(event["data"]))
        # Arrival time, not metadata.timestamp: the first frame's timestamp is
        # when it was painted, possibly long before video-start, and a remote
        # (attached) Chrome's clock is not this one.
        session._video_times.append(time.time())
        asyncio.ensure_future(cdp.send("Page.screencastFrameAck", {"sessionId": event["sessionId"]}))

    cdp.on("Page.screencastFrame", _on_frame)
    await cdp.send("Page.startScreencast", {"format": "jpeg", "quality": 80, "maxWidth": 1280, "maxHeight": 720})
    return {"success": True, "output": f"Video recording started at {fps} fps."}


@register("video-stop")
async def cmd_video_stop(
    session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState
) -> dict:
    if not session._video_recording or not session._video_cdp:
        return {"success": True, "output": "No video recording in progress (no-op)"}
    try:
        await session._video_cdp.send("Page.stopScreencast")
    except Exception:
        pass
    session._video_recording = False
    stopped_at = time.time()
    frames = session._video_frames
    times = list(getattr(session, "_video_times", None) or [])
    fps = getattr(session, "_video_fps", None) or DEFAULT_VIDEO_FPS
    session._video_frames = []
    session._video_times = []
    session._video_fps = None
    session._video_cdp = None
    session._video_page = None
    chapters = list(session._video_chapters)
    session._video_chapters = []

    if not frames:
        return {"success": False, "output": "No video frames were captured."}

    base = Path(cwd) if cwd else Path.cwd()
    snap_dir = base / ".patchright-cli"
    # The chapters and frames are named after `own`, so claiming it claims them too.
    with output_file(snap_dir, "video", ".webm", siblings=("-chapters.json", "-frames")) as own:
        fn = options.get("filename")
        video_path = snap_dir / fn if fn else own
        if chapters:
            own.with_name(f"{own.stem}-chapters.json").write_text(
                json.dumps([{"frame": f, "title": t} for f, t in chapters], indent=2),
                encoding="utf-8",
            )
        return await _save_video(frames, times, stopped_at, fps, video_path, own.with_name(f"{own.stem}-frames"))


async def _save_video(
    frames: list[bytes], times: list[float], stopped_at: float, fps: int, video_path: Path, frames_dir: Path
) -> dict:
    """Encode `frames` into `video_path`, or without a working ffmpeg keep them in `frames_dir`."""
    import shutil
    import tempfile

    if shutil.which("ffmpeg"):
        with tempfile.TemporaryDirectory() as tmpdir:
            for i, frame_data in enumerate(frames):
                Path(tmpdir, f"frame-{i:06d}.jpg").write_bytes(frame_data)
            if len(times) == len(frames):
                # Real time: each frame stays on screen until the next one arrived,
                # resampled to a constant `fps`.
                concat = Path(tmpdir, "frames.txt")
                concat.write_text(_video_concat_list(times, stopped_at, fps), encoding="utf-8")
                length = f"{_video_length(times, stopped_at, fps):.3f}"
                source = ["-f", "concat", "-safe", "0", "-i", str(concat), "-vf", f"fps={fps}", "-t", length]
                if await _encode_video(source, video_path):
                    return {
                        "success": True,
                        "output": f"Video saved to {video_path} ({len(frames)} frames, {fps} fps)",
                    }
                warning = "Warning: real-time resampling failed, so this video plays each frame once at 5 fps"
            else:
                warning = "Warning: frame times are missing, so this video plays each frame once at 5 fps"
            # Each captured frame once at 5 fps: not real time, as Chrome sends a
            # frame only when the page changes, but the recording is kept.
            source = ["-framerate", "5", "-i", str(Path(tmpdir, "frame-%06d.jpg"))]
            if await _encode_video(source, video_path):
                return {
                    "success": True,
                    "output": f"Video saved to {video_path} ({len(frames)} frames)\n{warning} "
                    "(too fast or slow compared with the recording).",
                }

    frames_dir.mkdir(parents=True, exist_ok=True)
    for i, frame_data in enumerate(frames):
        (frames_dir / f"frame-{i:04d}.jpg").write_bytes(frame_data)
    return {
        "success": True,
        "output": f"Saved {len(frames)} frames to {frames_dir}/ (install ffmpeg for video output)",
    }


async def _encode_video(source: list[str], video_path: Path) -> bool:
    """Run ffmpeg on `source` input options into a VP8 webm; whether it succeeded."""
    try:
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg",
            "-y",
            *source,
            "-c:v",
            "libvpx",
            "-b:v",
            "1M",
            str(video_path),
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await proc.wait()
    except OSError:
        return False
    return proc.returncode == 0


@register("video-chapter")
async def cmd_video_chapter(
    session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState
) -> dict:
    if not session._video_recording:
        return {"success": False, "output": "No video recording in progress."}
    title = args[0] if args else "Chapter"
    frame_index = len(session._video_frames)
    session._video_chapters.append((frame_index, title))
    return {"success": True, "output": f"Chapter '{title}' added at frame {frame_index}."}


_VIDEO_ACTION_LABELS = {
    "click": "click",
    "dblclick": "double-click",
    "fill": "fill",
    "type": "type",
    "hover": "hover",
    "select": "select",
    "check": "check",
    "uncheck": "uncheck",
    "press": "press",
    "upload": "upload",
    "drag": "drag",
    "drop": "drop",
}

_CALLOUT_POSITIONS = ("top-left", "top-right", "bottom-left", "bottom-right")

_ACTION_CALLOUT_JS = """
(opts) => {
  const { label, box, duration, position } = opts;
  document.querySelectorAll('[data-patchright-callout]').forEach(el => el.remove());

  const layer = document.createElement('div');
  layer.setAttribute('data-patchright-callout', '1');
  layer.setAttribute('aria-hidden', 'true');
  layer.style.cssText =
    'position: fixed; inset: 0; pointer-events: none; z-index: 2147483647;';

  const badge = document.createElement('div');
  const [vert, horiz] = position.split('-');
  badge.style.cssText =
    'position: fixed; ' + vert + ': 12px; ' + horiz + ': 12px;' +
    'padding: 6px 12px; border-radius: 8px; background: rgba(0,0,0,0.78);' +
    'color: #fff; font: 500 13px/1.4 system-ui, sans-serif; max-width: 60vw;' +
    'overflow: hidden; text-overflow: ellipsis; white-space: nowrap;';
  badge.textContent = label;
  layer.appendChild(badge);

  if (box) {
    const ring = document.createElement('div');
    ring.style.cssText =
      'position: fixed; left: ' + box.x + 'px; top: ' + box.y + 'px;' +
      'width: ' + box.width + 'px; height: ' + box.height + 'px;' +
      'border: 2px solid #ff3366; border-radius: 4px;' +
      'box-shadow: 0 0 0 9999px rgba(0,0,0,0.12);';
    layer.appendChild(ring);
  }

  document.documentElement.appendChild(layer);
  setTimeout(() => layer.remove(), duration);
}
"""


async def _draw_action_callout(session: Session, page, cmd: str, args: list) -> None:
    """Overlay a callout naming the action about to run and ringing its target.

    Drawn before the action, because a click can navigate away or detach the
    element. Only while a recording is running: the overlay mutates the live
    page, and outside a recording nobody asked for that. Never raises -- an
    annotation must not be able to fail the action it is describing.
    """
    config = session._video_show_actions
    if not config or not session._video_recording:
        return
    # The screencast is bound to one page. Drawing on a different tab's page
    # would mutate a page nobody is recording and never appear in the video.
    if getattr(session, "_video_page", None) is not None and page is not session._video_page:
        return
    label = _VIDEO_ACTION_LABELS.get(cmd)
    if label is None:
        return

    box = None
    ref = normalize_ref(args[0]) if args else None
    line = snapshot_text.line_of(session.last_raw or "", ref) if ref else None
    node = snapshot_text.parse_node(line) if line else None
    if node is not None:
        role, name = node
        label = f"{label} {role}" + (f' "{name}"' if name else "")
        try:
            # Short timeout on purpose: this is decoration. Without one an
            # unmatched ref blocked the action it was meant to annotate for
            # the full action timeout.
            box = await page.get_by_ref(ref).bounding_box(timeout=1000)
        except Exception:
            box = None

    try:
        await page.evaluate(
            _ACTION_CALLOUT_JS,
            {"label": label, "box": box, "duration": config["duration"], "position": config["position"]},
        )
    except Exception:
        pass


@register("video-show-actions")
async def cmd_video_show_actions(
    session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState
) -> dict:
    """Annotate every subsequent action with an on-page callout in the recording."""
    position = options.get("position", "top-right")
    if position not in _CALLOUT_POSITIONS:
        return {
            "success": False,
            "output": f"Invalid --position value: {position!r}. Expected one of {', '.join(_CALLOUT_POSITIONS)}.",
        }

    raw_duration = options.get("duration", 600)
    if isinstance(raw_duration, bool):
        return {"success": False, "output": "Give --duration a value in milliseconds, e.g. --duration=600."}
    try:
        duration = int(raw_duration)
    except (TypeError, ValueError):
        return {"success": False, "output": f"Invalid --duration value: {raw_duration!r}. Expected milliseconds."}
    if duration < 1:
        return {"success": False, "output": f"Invalid --duration value: {duration}. Expected milliseconds."}

    session._video_show_actions = {"duration": duration, "position": position}
    return {"success": True, "output": f"Action callouts on ({duration}ms, {position})."}


@register("video-hide-actions")
async def cmd_video_hide_actions(
    session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState
) -> dict:
    """Stop annotating actions and clear any callout still on the page."""
    if session._video_show_actions is None:
        return {"success": True, "output": "Action callouts already off (no-op)"}
    session._video_show_actions = None
    try:
        await page.evaluate("() => document.querySelectorAll('[data-patchright-callout]').forEach(el => el.remove())")
    except Exception:
        pass
    return {"success": True, "output": "Action callouts off."}


# -- PDF ---------------------------------------------------------------------


@register("pdf")
async def cmd_pdf(session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState) -> dict:
    base = Path(cwd) if cwd else Path.cwd()
    snap_dir = base / ".patchright-cli"
    snap_dir.mkdir(parents=True, exist_ok=True)
    fn = options.get("filename")
    with output_file(snap_dir, "page", ".pdf", snap_dir / fn if fn else None) as filepath:
        await page.pdf(path=str(filepath))
    return {"success": True, "output": f"PDF saved to {filepath}"}


# -- Scroll & Wait (new) -----------------------------------------------------


@register("scroll")
async def cmd_scroll(session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState) -> dict:
    dx = float(args[0]) if len(args) > 0 else 0
    dy = float(args[1]) if len(args) > 1 else 0
    await page.mouse.wheel(dx, dy)
    return {"success": True, "output": f"Scrolled by ({dx}, {dy})"}


@register("scroll-to")
async def cmd_scroll_to(session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState) -> dict:
    elem = await _resolve_ref(session, page, args[0])
    await elem.scroll_into_view_if_needed()
    return {"success": True, "output": "Scrolled element into view"}


_URL_SLASH_RE = re.compile(r"^/(.*)/([ims]*)$", re.S)
_URL_REGEX_FLAGS = {"i": re.IGNORECASE, "m": re.MULTILINE, "s": re.DOTALL}


def _url_pattern(value: str):
    """A URL pattern for `wait --url`: a glob, or `/pattern/flags` as a regex.

    Playwright globs do not let `*` cross a `/`, so `*/dashboard` never matches
    a real URL and `**/dashboard` is what people mean. The regex form is the
    escape hatch when that rule gets in the way. Raises ValueError on a broken
    pattern rather than silently falling back to a glob.
    """
    match = _URL_SLASH_RE.match(value)
    if match is None:
        return value
    body, flag_chars = match.group(1), match.group(2)
    flags = 0
    for ch in flag_chars:
        flags |= _URL_REGEX_FLAGS[ch]
    try:
        return re.compile(body, flags)
    except re.error as exc:
        raise ValueError(f"Invalid URL regex {value!r}: {exc}") from None


@register("wait")
async def cmd_wait(session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState) -> dict:
    url_pattern = options.get("url")
    if url_pattern is not None:
        if not isinstance(url_pattern, str):
            return {
                "success": False,
                "output": 'Give --url a pattern, e.g. --url="**/dashboard" (a single * never crosses a /).',
            }
        if args:
            return {
                "success": False,
                "output": "wait takes either a duration in ms or --url=<pattern>, not both.",
            }
        try:
            pattern = _url_pattern(url_pattern)
        except ValueError as exc:
            return {"success": False, "output": str(exc)}
        await page.wait_for_url(pattern)
        return {"success": True, "output": f"URL matched {url_pattern}"}
    ms = int(args[0]) if args else 0
    await asyncio.sleep(ms / 1000)
    return await _with_downloads(session, cwd, {"success": True, "output": f"Waited {ms}ms"})


@register("wait-for")
async def cmd_wait_for(session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState) -> dict:
    state_arg = options.get("state", "visible")
    if state_arg in ("hidden", "detached"):
        # Waiting for an element to go away: a ref that matches nothing is the answer, not an error.
        # Wait on the element itself, not the ref: a find probe swaps the ref map
        # for a moment, and a ref wait read that moment as "gone".
        element = await _element_of_ref(session, page, args[0])
        if element is not None:
            if state_arg == "hidden":
                await element.wait_for_element_state("hidden")
            else:
                await page.wait_for_function("e => !e.isConnected", arg=element)
        return {"success": True, "output": f"Element is {state_arg}"}
    elem = await _resolve_ref(session, page, args[0])
    await elem.wait_for(state=state_arg)
    return {"success": True, "output": f"Element is {state_arg}"}


@register("show")
async def cmd_show(session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState) -> dict:
    from patchright_cli.dashboard import decode_annotation_image, start_dashboard_server

    port = int(options.get("show-port", 9322))
    # Check-then-create across an await: two `show` commands arriving together
    # both missed the cache and both bound the port, leaking a server.
    async with _dashboard_lock:
        if port not in _dashboard_runners:
            runner, url, dashboard_state = await start_dashboard_server(state, port=port)
            _dashboard_runners[port] = (runner, url, dashboard_state)
        else:
            _, url, dashboard_state = _dashboard_runners[port]

    if not options.get("annotate"):
        return {"success": True, "output": f"Dashboard running at {url}"}

    raw_wait = options.get("wait", DEFAULT_ANNOTATE_WAIT)
    # bool subclasses int, so a valueless `--wait` (or the space-separated form,
    # which the generic parser turns into True) became a 1-second window and
    # collapsed a human review into an instant timeout.
    if isinstance(raw_wait, bool):
        return {"success": False, "output": "Give --wait a value in seconds, e.g. --wait=600."}
    try:
        wait_seconds = float(raw_wait)
    except (TypeError, ValueError):
        return {"success": False, "output": f"Invalid --wait value: {raw_wait!r}. Expected seconds."}
    if wait_seconds <= 0:
        return {"success": False, "output": f"Invalid --wait value: {wait_seconds}. Expected seconds."}

    session_name = getattr(session, "name", "default")
    tab_name = session.active_tab.name if getattr(session, "active_tab", None) else DEFAULT_TAB
    token, waiter = dashboard_state.open_annotation(session_name, tab_name, page)
    review_url = f"{url}/annotate?token={token}"

    # The command blocks until the reviewer submits, so it cannot print the link
    # first -- open it for them instead. --no-open is for headless machines.
    # The single-response protocol means the URL cannot be printed before the
    # wait, so write it where the operator can find it either way.
    base = Path(cwd) if cwd else Path.cwd()
    link_path = base / ".patchright-cli" / "annotate-url.txt"
    try:
        link_path.parent.mkdir(parents=True, exist_ok=True)
        link_path.write_text(review_url + "\n", encoding="utf-8")
    except OSError:
        link_path = None
    logger.info("Annotation review page: %s", review_url)

    if not options.get("no-open"):
        try:
            import webbrowser

            webbrowser.open(review_url)
        except Exception:
            pass

    try:
        payload = await asyncio.wait_for(waiter, timeout=wait_seconds)
    except TimeoutError:
        dashboard_state.cancel_annotation(token)
        return {
            "success": False,
            "output": (
                f"No annotation arrived within {wait_seconds:g}s. The review page was {review_url}\n"
                f"Raise the window with `show --annotate --wait=<seconds>`."
            ),
        }
    except asyncio.CancelledError:
        dashboard_state.cancel_annotation(token)
        raise

    lines = [f"### Annotation from {review_url}"]
    notes = (payload.get("notes") or "").strip()
    lines.append(f"- Shapes drawn: {payload.get('shapes', 0)}")

    result: dict = {"success": True}
    try:
        image = decode_annotation_image(payload.get("image"))
    except ValueError as exc:
        image = None
        lines.append(f"- Image discarded: {exc}")
    if image:
        base = Path(cwd) if cwd else Path.cwd()
        snap_dir = base / ".patchright-cli"
        snap_dir.mkdir(parents=True, exist_ok=True)
        with output_file(snap_dir, "annotation", ".png") as image_path:
            image_path.write_bytes(image)
        result["annotation_path"] = str(image_path)
        lines.append(f"- Annotated screenshot: {image_path}")

    lines.append("### Notes")
    lines.append(notes if notes else "(none)")

    snap_path = save_snapshot(_printed(await _ai_snapshot(session, page)), cwd)
    lines.append("### Snapshot")
    lines.append(f"[Snapshot]({snap_path})")

    result["output"] = "\n".join(lines)
    result["snapshot_path"] = snap_path
    return result


_CODEGEN_RECORDABLE = {
    "goto",
    "go-back",
    "go-forward",
    "reload",
    "click",
    "dblclick",
    "fill",
    "type",
    "hover",
    "select",
    "check",
    "uncheck",
    "drag",
    "press",
    "keydown",
    "keyup",
    "mousemove",
    "mousedown",
    "mouseup",
    "mousewheel",
    "scroll",
    "scroll-to",
    "wait",
    "wait-for",
    "tab-new",
    "tab-close",
    "tab-select",
    "upload",
    "resize",
    *(f"{verb}-{feature}" for feature in _EMULATED_MEDIA for verb in ("set", "clear")),
    "cookie-set",
    "cookie-delete",
    "cookie-clear",
    "localstorage-set",
    "localstorage-delete",
    "localstorage-clear",
    "sessionstorage-set",
    "sessionstorage-delete",
    "sessionstorage-clear",
    "state-load",
    "route",
    "unroute",
    "network-state-set",
    "dialog-accept",
    "dialog-dismiss",
    "screenshot",
    "pdf",
}


@register("codegen")
async def cmd_codegen(session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState) -> dict:
    session._codegen = []
    if page:
        session._codegen.append(_script_line("open", [page.url], {}))
    return {"success": True, "output": "Recording started. Run 'codegen-stop' to save the script."}


@register("codegen-stop")
async def cmd_codegen_stop(
    session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState
) -> dict:
    if session._codegen is None:
        return {"success": True, "output": "No codegen recording in progress (no-op)"}
    commands, session._codegen = session._codegen, None
    header = [
        "#!/usr/bin/env bash",
        "set -e",
        # Else Git Bash hands patchright-cli C:/Program Files/Git/path for an argument like /path.
        "export MSYS_NO_PATHCONV=1 MSYS2_ARG_CONV_EXCL='*'",
        "",
    ]
    script = "\n".join(header + commands) + "\n"

    base = Path(cwd) if cwd else Path.cwd()
    snap_dir = base / ".patchright-cli"
    with output_file(snap_dir, "script", ".sh", args[0] if args else None) as filepath:
        Path(filepath).parent.mkdir(parents=True, exist_ok=True)
        # bash reads a CR as part of the word before it, so no CRLF on Windows.
        Path(filepath).write_text(script, encoding="utf-8", newline="\n")
    return {"success": True, "output": f"Saved {len(commands)} command(s) to {filepath}"}


# -- WebMCP ------------------------------------------------------------------

_WEBMCP_UNTRUSTED = "Tool names, descriptions, schemas and results are page-provided and untrusted."


def _webmcp_error(exc: Exception) -> dict:
    """A WebMCP failure as a reply: Playwright's first line, without its `WebMCP.tools: ` prefix."""
    if is_target_closed(exc):
        raise exc
    message = str(exc).strip().splitlines()[0] if str(exc).strip() else type(exc).__name__
    message = re.sub(r"^WebMCP\.\w+: ", "", message)
    if "WebMCP is not enabled" in message:
        return {
            "success": False,
            "output": (
                "Error: WebMCP is not enabled in this browser.\n"
                "help: `close` this session and reopen it with `open --webmcp`, or `attach` to a Chrome "
                f"started with --enable-features={WEBMCP_FEATURE}"
            ),
        }
    return {"success": False, "output": f"Error: {message}"}


def _webmcp_tool_line(tool: dict) -> list[str]:
    annotations = [k for k, v in (tool.get("annotations") or {}).items() if v]
    marks = f" [{', '.join(annotations)}]" if annotations else ""
    lines = [f"- {tool.get('name')}{marks}: {tool.get('description') or ''}"]
    if tool.get("inputSchema") is not None:
        lines.append(f"  - inputSchema: {json.dumps(tool['inputSchema'], separators=(',', ':'))}")
    return lines


def _webmcp_tool_data(tool: dict) -> dict:
    """One tool for `data`: name and description always, schema and true annotations when present."""
    entry = {"name": tool.get("name"), "description": tool.get("description") or ""}
    if tool.get("inputSchema") is not None:
        entry["inputSchema"] = tool["inputSchema"]
    annotations = {k: v for k, v in (tool.get("annotations") or {}).items() if v}
    if annotations:
        entry["annotations"] = annotations
    return entry


@register("webmcp-list")
async def cmd_webmcp_list(
    session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState
) -> dict:
    try:
        tools = await page.webmcp.tools()
    except Exception as exc:
        return _webmcp_error(exc)
    data = [_webmcp_tool_data(t) for t in tools]
    if not data:
        output = "0 webmcp tools on this page"
        with contextlib.suppress(Exception):
            if not await page.evaluate("() => isSecureContext"):
                output += (
                    "\nhelp: WebMCP only works in a secure context (https, localhost or file://); "
                    f"{page.url[:80]} is not one"
                )
        return {"success": True, "output": output, "data": data}
    lines = [f"{len(data)} webmcp tool(s). {_WEBMCP_UNTRUSTED}"]
    for tool in data:
        lines.extend(_webmcp_tool_line(tool))
    return {"success": True, "output": "\n".join(lines), "data": data}


def _webmcp_input(args: list, options: dict) -> dict:
    """The tool input from `[json]` or `--params=<json>`: a JSON object, `{}` when neither is given."""
    flag = options.get("params")
    # `--params '{...}'` (space, not `=`) arrives as a bare flag plus a positional.
    flag = flag if isinstance(flag, str) else None
    positional = args[1:]
    if flag is not None and positional:
        raise ValueError("pass the tool input once: either [json] or --params=<json>, not both")
    if len(positional) > 1:
        raise ValueError(f"expected one JSON argument after the tool name, got {len(positional)}; quote the JSON")
    raw = flag if flag is not None else (positional[0] if positional else None)
    if raw is None or not raw.strip():
        return {}
    try:
        value = json.loads(raw)
    except ValueError as exc:
        raise ValueError(f"tool input is not valid JSON ({exc}): {raw[:80]}") from None
    if not isinstance(value, dict):
        raise ValueError(f"tool input must be a JSON object, got {type(value).__name__}: {raw[:80]}")
    return value


@register("webmcp-call")
async def cmd_webmcp_call(
    session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState
) -> dict:
    name = args[0] if args else ""
    if not name:
        return {"success": False, "output": "Usage: webmcp-call <name> [json]"}
    try:
        tool_input = _webmcp_input(args, options)
    except ValueError as exc:
        return {
            "success": False,
            "output": f'Error: {exc}\nhelp: patchright-cli webmcp-call {name} \'{{"key":"value"}}\'',
        }
    try:
        result = await page.webmcp.call_tool(name, tool_input)
    except Exception as exc:
        reply = _webmcp_error(exc)
        if "No WebMCP tool named" in reply["output"]:
            reply["output"] += "\nhelp: run `patchright-cli webmcp-list` to see the page's tools"
        return reply
    pretty = json.dumps(result, indent=2, default=str)
    # A tool reports its own failure as `isError: true` instead of throwing.
    failed = isinstance(result, dict) and result.get("isError") is True
    header = f'{"WebMCP tool failed" if failed else "Called WebMCP tool"} "{name}". {_WEBMCP_UNTRUSTED}'
    return {"success": not failed, "output": f"{header}\n{pretty}", "data": result}


# ---------------------------------------------------------------------------
# Command dispatch
# ---------------------------------------------------------------------------


# -- Debugger ----------------------------------------------------------------

_DEBUGGER_NOTICE = (
    "Pausing is session-wide and holds patchright-cli's own browser calls inside the Playwright driver; "
    "it sends nothing to Chrome, so pages cannot detect it. A paused command replies at once and finishes "
    "on `debugger-step` or `debugger-resume`."
)


def _debugger_reply(debugger: SessionDebugger, output: str, success: bool = True) -> dict:
    return {"success": success, "output": output, "data": debugger.status_data()}


@register("debugger-pause")
async def cmd_debugger_pause(
    session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState
) -> dict:
    debugger, _ = session.get_debugger()
    first_call = not debugger.announced
    debugger.announced = True
    if debugger.paused:
        return _debugger_reply(
            debugger, f"{debugger.describe()}\nAlready paused; `debugger-step` or `debugger-resume` first.", False
        )
    if not debugger.armed:
        await debugger.request_pause()
    lines = [debugger.describe()]
    if first_call:
        lines.append(_DEBUGGER_NOTICE)
    return _debugger_reply(debugger, "\n".join(lines))


def _nothing_to_step(debugger: SessionDebugger) -> str:
    if debugger.armed:
        return "Armed, nothing paused yet: run a command to pause it, or `debugger-resume` to disarm."
    return "Not paused: run `debugger-pause`, then a command."


@register("debugger-step")
async def cmd_debugger_step(
    session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState
) -> dict:
    debugger, _ = session.get_debugger()
    if not debugger.paused:
        return _debugger_reply(debugger, _nothing_to_step(debugger), False)
    return await debugger.step()


@register("debugger-resume")
async def cmd_debugger_resume(
    session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState
) -> dict:
    debugger, _ = session.get_debugger()
    if debugger.paused:
        return await debugger.resume()
    if debugger.armed:
        # A harmless isolated-world evaluate walks into the armed pause and is resumed at once.
        await debugger.disarm(page.evaluate("0"))
        return _debugger_reply(debugger, "Pause request cancelled. Debugger off.")
    return _debugger_reply(debugger, "Not paused (no-op).")


@register("debugger-status")
async def cmd_debugger_status(
    session: Session, page, args: list, options: dict, cwd: str | None, state: DaemonState
) -> dict:
    debugger, _ = session.get_debugger()
    return _debugger_reply(debugger, debugger.describe())


# Commands that end a Session run its teardown unattended (see SessionDebugger),
# so they must not be held at a pause themselves.
def _no_page_reply() -> dict:
    """The session is open but has no pages left."""
    return {
        "success": False,
        "output": "No page open. Run 'tab-new' or 'open <url>' to create one.",
        "code": NO_PAGE,
    }


async def _adopt(session: Session, name: str, idx: int, cwd: str | None) -> dict:
    """`--tab=<new-name> adopt <index>`: turn an open tab nobody named into a named tab, as it is."""

    def refuse(output: str, **extra) -> dict:
        return {"success": False, "output": output, **extra}

    if name == DEFAULT_TAB:
        return refuse(f"adopt needs a name for the tab.\nhelp: run `--tab=<new-name> adopt {idx}`", exit_code=2)
    taken = session.tabs.get(name)
    if session.is_opening(name) or (taken is not None and not taken.gone):
        return refuse(f"Tab '{name}' is already open.\nhelp: run `--tab=<new-name> adopt {idx}` with a new name")
    if not (0 <= idx < len(session.pages)):
        return refuse(f"Invalid tab index: {idx}")
    page = session.pages[idx]
    if session._is_host_page(page):
        return refuse(f"Tab {idx} belongs to the Host; adopt only takes tabs this session opened.")
    if session.may_be_opening(page):
        return _still_opening_reply(idx)
    owner = session.named_owner(page)
    if owner is not None:
        return refuse(f"Tab {idx} is already the named tab '{owner}'.\nhelp: run `--tab={owner} <command>` to use it")
    if session.default_tab_needs(page):
        return refuse(
            f"Tab {idx} is the default tab's page, which callers without --tab work on.\n"
            "help: move the default tab off it first, with `tab-select <index>` or `tab-new`"
        )
    session.adopt_page(name, page)
    session.activate_tab(name)
    session.push_history(page.url)
    return await _page_info(session, cwd)


_GET_A_PAGE = "help: run `open <url>` or `tab-new [url]`, or `tab-list`, then `tab-select <index>`"


def _gone_reply() -> dict:
    """The default tab's page closed or crashed, and no page took its place."""
    return {
        "success": False,
        "output": f"The default tab has no page: it closed or crashed.\n{_GET_A_PAGE}",
        "code": TARGET_CLOSED,
    }


# Commands that run without a current page: the tab ones get a page back, and
# console reads the session-wide buffer, which outlives the page that closed.
_PAGELESS = frozenset({"tab-new", "tab-select", "tab-list", "tab-close", "console", "cookie-list"})
# Every registered command is in exactly one of the two sets below (a unit test
# checks it). The rule: does the command work on the page of the tab it is
# addressed to -- read it, drive it, attach something to it, or give the tab a
# page? Then it is a page command, and running it without --tab puts the default
# tab in use, which keeps a session opened only through --tab alive after its
# last named tab closes. A session-wide command works on the context, on state
# the Session keeps, or on the list of pages, and leaves the default tab as it was.
_SESSION_WIDE = frozenset(
    {
        # The list of pages. tab-close only ever takes a page away.
        "tab-list",
        "tab-close",
        # The context's cookies, permissions, storage state, passkeys and network.
        "cookie-list",
        "cookie-get",
        "cookie-delete",
        "cookie-clear",
        "cookie-import",
        "cookie-export",
        "grant-permissions",
        "state-save",
        "state-load",
        "passkey-list",
        "passkey-add",
        "passkey-delete",
        "passkey-clear",
        "passkey-export",
        "passkey-import",
        "network-state-set",
        "tracing-start",
        "tracing-stop",
        # Buffers and settings the Session keeps for all its pages.
        "console",
        "network",
        "request",
        "route-list",
        "dialog-accept",
        "dialog-dismiss",
        "codegen-stop",
        # A recording already running, on whichever page it was started.
        "video-stop",
        "video-chapter",
        "video-show-actions",
        "video-hide-actions",  # touches the page only to wipe a leftover callout
        # The Session's debugger.
        "debugger-pause",
        "debugger-step",
        "debugger-resume",  # touches the page only to walk out of an armed pause
        "debugger-status",
    }
    # Media emulation applies to every page of the session at once.
    | {f"{verb}-{feature}" for verb in ("set", "clear") for feature in _EMULATED_MEDIA}
)
_PAGE_COMMANDS = frozenset(
    {
        "goto",
        "go-back",
        "go-forward",
        "reload",
        "url",
        "title",
        "click",
        "dblclick",
        "fill",
        "type",
        "hover",
        "select",
        "check",
        "uncheck",
        "drag",
        "drop",
        "snapshot",
        "find",
        "generate-locator",
        "pick-locator",
        "highlight",
        "eval",
        "text",
        "html",
        "screenshot",
        "press",
        "keydown",
        "keyup",
        "mousemove",
        "mousedown",
        "mouseup",
        "mousewheel",
        "tab-new",
        "tab-select",
        "cookie-set",  # without --domain the cookie is for the page's URL
        "localstorage-list",
        "localstorage-get",
        "localstorage-set",
        "localstorage-delete",
        "localstorage-clear",
        "sessionstorage-list",
        "sessionstorage-get",
        "sessionstorage-set",
        "sessionstorage-delete",
        "sessionstorage-clear",
        "upload",
        "resize",
        "route",  # routes are installed on the page
        "unroute",
        "run-code",
        "video-start",
        "pdf",
        "scroll",
        "scroll-to",
        "wait",
        "wait-for",
        "show",  # reaches a session only as `show --annotate`, which reads the page
        "codegen",  # starts recording the tab, from its page's URL
        "webmcp-list",
        "webmcp-call",
    }
)
_NOT_HELD = {"close", "close-all", "kill-all", "detach", "delete-data", "list", "profile-list"}


async def handle_command(state: DaemonState, msg: dict) -> dict:
    """Dispatch a single command and return a JSON-serialisable response.

    Once a Session's debugger is armed, its commands run through it: one that
    pauses replies straight away and is held until `debugger-step`/`-resume`.
    """
    cmd = msg.get("command", "")
    options = msg.get("options") or {}
    session = state.sessions.get(options.get("session") or "default") if isinstance(options, dict) else None
    debugger = getattr(session, "debugger", None)
    if not isinstance(debugger, SessionDebugger) or cmd.startswith("debugger-") or cmd in _NOT_HELD:
        return await _dispatch_command(state, msg)
    label = " ".join([cmd, *(str(a) for a in msg.get("args") or [])])
    if len(label) > 80:
        label = label[:77] + "..."
    return await debugger.run(label, _dispatch_command(state, msg))


def _ignored_open_flags(state: DaemonState, msg: dict) -> list[str]:
    """Why flags of this `open` will do nothing, judged before it runs."""
    cmd = msg.get("command", "")
    options = msg.get("options") or {}
    if cmd not in ("open", "background-open") or not isinstance(options, dict):
        return []
    name = options.get("session") or "default"
    if not isinstance(name, str):
        return []
    notes = []
    if cmd == "background-open" or options.get("background"):
        headless = False if options.get("headed") else options.get("headless")
        if state.opens_headless(name, None if headless is None else bool(headless)):
            notes.append(BACKGROUND_IGNORED_NOTE)
    session = state.sessions.get(name)
    if options.get("no-downloads") and session is not None and session.uses_host_context and not _is_stale(session):
        notes.append(NO_DOWNLOADS_IGNORED_NOTE)
    return notes


def _restart_step(session: Session) -> str:
    """The command that starts a Session again whose browser has ended."""
    if not session.is_attached:
        return "open [url]"
    mode = " --context=host" if session.uses_host_context else ""
    return f"attach --cdp={session.cdp_endpoint}{mode}"


def _ended_message(session: Session) -> str:
    step = _restart_step(session)
    return f"The browser of session '{session.name}' has ended.\nhelp: run `{step}` to start the session again"


def _point_at_restart(state: DaemonState, msg: dict, reply: dict) -> None:
    """When the Session's browser has ended, `tab-new` and `tab-select` cannot help: name the step that does."""
    name = (msg.get("options") or {}).get("session") or "default"
    session = state.sessions.get(name)
    if session is None or not _is_stale(session):
        return
    # A launched session's `--tab x open <url>` starts it again, so that hint stands.
    if reply["code"] == TAB_NOT_OPEN and not session.is_attached:
        return
    reply["output"] = _ended_message(session)


async def _dispatch_command(state: DaemonState, msg: dict) -> dict:
    # A note is tied to this reply, success or failure, and is never stored on the Session,
    # where a failed open would leave it for the next command to print.
    ignored = _ignored_open_flags(state, msg)
    reply = await _run_command(state, msg)
    if reply.get("code") in (NO_PAGE, TARGET_CLOSED, TAB_NOT_OPEN):
        _point_at_restart(state, msg, reply)
    if ignored and isinstance(reply.get("output", ""), str):
        note = "\n".join(f"Note: {n}" for n in ignored)
        output = reply.get("output", "")
        if reply.get("success", True):
            reply["output"] = f"{note}\n{output}"
        else:
            # After the error, whose first line the CLI prints as `error: <message>`.
            reply["output"] = f"{output.rstrip()}\n{note}" if output.strip() else note
    return reply


async def _run_command(state: DaemonState, msg: dict) -> dict:
    cmd = msg.get("command", "")
    args = msg.get("args", [])
    options = dict(msg.get("options", {}))
    cwd = msg.get("cwd")

    # A config file or a raw client may spell these two in camel case. From here on they are the flags, which is
    # also how a codegen script has to write them.
    for alias in ("userAgent", "grantPermissions"):
        if alias in options:
            # The flag wins, an empty one too: that is how a caller clears what the config sets.
            options.setdefault(RENAMED_FLAGS[alias], options.pop(alias))

    protected_background = cmd == "background-open"
    if protected_background:
        cmd = "open"
        options["background"] = True

    # `requests` is an alias for `network` (matches playwright-cli naming).
    if cmd == "requests":
        cmd = "network"

    try:
        # The CLI ran these already; clients that skip it, and config-file values, meet them here.
        values.check_command(cmd, args, options)
    except values.ValueProblem as exc:
        output = "\n".join([f"Error: {exc.message}", *exc.help_lines])
        return {"success": False, "output": output, "exit_code": 2}

    session_name = options.pop("session", "default") or "default"

    tab_name = options.pop("tab", DEFAULT_TAB) or DEFAULT_TAB

    raw_idle_timeout = options.pop("timeout", None)
    if raw_idle_timeout is not None:
        try:
            state.idle_timeout = _parse_idle_timeout(raw_idle_timeout)
        except ValueError as exc:
            return {"success": False, "output": str(exc)}

    try:
        # -- Session / lifecycle commands -----------------------------------
        if cmd == "open":
            url = args[0] if args else None
            # Absent means "whatever the daemon was started with" (None), so a
            # daemon started --headless keeps later opens headless.
            headless = options.get("headless")
            if options.get("headed"):
                headless = False
            named_tab = tab_name != DEFAULT_TAB
            want_background = bool(options.get("background"))
            web_only = _web_only(options)
            if url:
                # Before Chrome starts for a URL it may not go to.
                await _check_navigation(_requested_guard(options.get("block-networks"), web_only), url)
            existed = True
            loaded = None  # the default tab's page that loaded the URL; by now a popup of it may be current

            async def first_load(new: Session, page) -> None:
                nonlocal existed, loaded
                existed = False
                if named_tab:
                    # The URL goes to a page of its own. Nobody asked for the default tab, so it
                    # must not keep the session alive once the named tabs are all closed.
                    new.default_in_use = False
                elif url:
                    loaded = await _open_in_default_tab(new, url, options)

            session = await state.get_or_create_session(
                session_name,
                headless=headless,
                persistent=options.get("persistent", True),
                profile=options.get("profile"),
                profile_base=cwd,
                proxy=options.get("proxy"),
                device=options.get("device"),
                mobile=bool(options.get("mobile", False)),
                viewport=options.get("viewport"),
                locale=options.get("locale"),
                timezone=options.get("timezone"),
                geolocation=options.get("geolocation"),
                user_agent=options.get("user-agent"),
                grant_permissions=options.get("grant-permissions"),
                block_networks=options.get("block-networks"),
                web_only=web_only,
                webmcp=bool(options.get("webmcp")),
                background=want_background,
                promote_background=not named_tab,
                first_load=first_load,
            )
            with _while_attached(session):
                if protected_background and session.background and existed and not named_tab and not url:
                    if session.page is not None:
                        await _open_in(session, session.page, None, options)
                    return {
                        "success": True,
                        "output": f"Session '{session_name}' uses background page creation.",
                        "data": {"background": True},
                    }
                # From here a `close --tab` of another tab must not end the session.
                async with _opening_tab(state, session, tab_name):
                    if url:
                        # The session's own guard can be stricter than this request.
                        await session.check_navigation(url, web_only)
                    if named_tab:
                        tab_background = True if (want_background and not session.headless) else None
                        if tab_background:
                            await session.ensure_background_context_id()
                        tab = await session.open_tab(tab_name, background=tab_background)
                    else:
                        session._ensure_default_tab()
                        session.activate_tab(tab_name)
                        # A tab-select or a popup can move the tab while the URL loads, so keep hold of the page that has it.
                        if existed and url:
                            loaded = await _open_in_default_tab(session, url, options)
                        elif not url and session.page is not None:
                            # Without a URL it uses the page as it is.
                            await _open_in(session, session.page, None, options)
                if named_tab:
                    if tab_background:
                        session.background = True
                    await _open_in(session, tab.page, url, options)
                    session.activate_tab(tab_name)
                    page = session.page
                else:
                    page = loaded or session.page
                if session.page is None and session.pages and not url:
                    # Without a URL, `open` asks for a running session, and this is one.
                    running = f"Session '{session_name}' is open. Its default tab has no page.\n{_GET_A_PAGE}"
                    return _with_notices(session, {"success": True, "output": running})
                if page:
                    session.push_history(page.url)
                reply = await _page_info(session, cwd, snapshot=not options.get("no-snapshot"))
                if url:
                    _record_codegen(session, cmd, args, options)
                return _with_notices(session, reply)

        if cmd == "attach":
            cdp = options.get("cdp")
            if not cdp:
                return {"success": False, "output": "Usage: attach --cdp=<url>"}
            headless = options.get("headless")
            session = await state.get_or_create_session(
                session_name,
                headless=headless,
                cdp_endpoint=cdp,
                cdp_headers=options.get("cdp-headers"),
                cdp_timeout=int(options.get("cdp-timeout", DEFAULT_CDP_TIMEOUT)),
                context_mode=options.get("context", "new"),
                device=options.get("device"),
                mobile=bool(options.get("mobile", False)),
                viewport=options.get("viewport"),
                locale=options.get("locale"),
                timezone=options.get("timezone"),
                geolocation=options.get("geolocation"),
                user_agent=options.get("user-agent"),
                grant_permissions=options.get("grant-permissions"),
                block_networks=options.get("block-networks"),
                web_only=_web_only(options),
            )
            if session.page:
                session.push_history(session.page.url)
            reply = await _page_info(session, cwd, snapshot=not options.get("no-snapshot"))
            return _with_notices(session, reply)

        if cmd == "delete-data":
            target = state.sessions.get(session_name)
            if target is not None and target.is_attached:
                return {
                    "success": False,
                    "output": (
                        f"Session '{session_name}' is attached; its browser data belongs to the Host, "
                        "not patchright-cli. Use `detach`."
                    ),
                }
            try:
                own = Profile.for_session(session_name)
            except ValueError as exc:
                return {"success": False, "output": str(exc)}
            if target is not None and target.profile is not None and target.profile.key != own.key:
                if target.profile.name is None:
                    hint = "patchright-cli never deletes a directory passed as --profile=<path>."
                else:
                    hint = f"`close` this session, then `profile-delete {target.profile.name}` if you mean it."
                return {
                    "success": False,
                    "output": (
                        f"Session '{session_name}' runs on profile '{target.profile.label}', "
                        f"which other sessions may share. {hint}"
                    ),
                }
            if target is not None:
                await state.close_session(target)
            return await _profile_delete(state, [session_name])

        if cmd == "profile-list":
            return await _profile_list(state)

        if cmd == "profile-delete":
            return await _profile_delete(state, args)

        # Dashboard command — no session required, unless it is annotating a page
        if cmd == "show" and not options.get("annotate"):
            handler = COMMAND_HANDLERS.get("show")
            return await handler(None, None, args, options, cwd, state)

        if cmd == "list":
            lines = ["### Sessions"]
            data = []
            for sname, s in state.sessions.items():
                marker = " *" if sname == session_name else ""
                tab_count = len(s.pages)
                lines.append(f"  - {sname}{marker}: {tab_count} tab(s)")
                url = s.page.url if s.page is not None else ""
                data.append({"name": sname, "status": "attached" if s.is_attached else "open", "url": url})
            if not data:
                lines.append("  0 sessions open (`open [url]` starts one)")
            return {"success": True, "output": "\n".join(lines), "data": data}

        if cmd == "close-all":
            sessions = list(state.sessions.values())
            for session in sessions:
                await state.close_session(session)
            return {"success": True, "output": f"Closed {len(sessions)} session(s)."}

        if cmd == "kill-all":
            # First: a session that is still starting is not in the list below, and would keep the daemon up.
            state.stop_starting()
            sessions = list(state.sessions.values())
            for session in sessions:
                # close_session ends each Session the way it is allowed to
                # (Detach from a Host Context) and frees its Profile.
                await state.close_session(session)
            if state.shutdown_event:
                state.shutdown_event.set()
            return {"success": True, "output": f"Killed {len(sessions)} session(s) and stopping daemon."}

        if cmd in ("close", "detach") and session_name not in state.sessions:
            return {"success": True, "output": f"Session '{session_name}' is not open (no-op)"}

        # Before the session is looked up: a client has to learn this without opening one.
        if cmd not in COMMAND_HANDLERS and cmd not in ("close", "detach", "adopt"):
            return {"success": False, "output": f"Unknown command: {cmd}", "code": UNKNOWN_COMMAND}

        # All other commands require an existing session
        session = state.sessions.get(session_name)
        if session is None:
            return {
                "success": False,
                "output": f"Session '{session_name}' is not open. Run 'open' first.",
                "code": SESSION_NOT_OPEN,
            }

        page = session.page

        # Commands that don't need a page
        if cmd == "close":
            # Plain `close` ends the session, however many tabs it has.
            # `--tab <name> close` releases that tab only; the session goes with
            # it just when no other tab is in use, so concurrent agents clean up
            # without having to coordinate -- the last one out ends the browser.
            named_tab = tab_name != DEFAULT_TAB
            if named_tab and tab_name not in session.tabs:
                return {"success": True, "output": f"Tab '{tab_name}' is not open in session '{session_name}' (no-op)"}
            if session.uses_host_context:
                # Named Tabs' Pages are ours to Close; the Session itself, and the
                # Page the Default Tab follows, belong to the Host.
                if not named_tab:
                    return {
                        "success": False,
                        "output": (
                            f"Session '{session_name}' uses the Host Context, which it does not own. "
                            "Use `detach` to let go of it."
                        ),
                    }
                await session.close_tab(tab_name)
                return {"success": True, "output": f"Tab '{tab_name}' closed; session stays attached until `detach`."}
            if named_tab:
                in_use_left = await session.close_tab(tab_name)
                # Decided again under the lock: an `open` may have come, or the session may be another one by now.
                if not in_use_left and await state.close_session(session, if_unused=True):
                    return {
                        "success": True,
                        "output": (
                            f"Tab '{tab_name}' closed; it was the last tab in use, so session '{session_name}' closed."
                        ),
                    }
                if state.sessions.get(session_name) is not session:
                    return {
                        "success": True,
                        "output": f"Tab '{tab_name}' closed; its session '{session_name}' had already closed.",
                    }
                session.close_waits_for_opens = session.has_pending_opens
                # Tabs in use, not pages: `tab-list` also shows a launch page
                # nobody uses, and that one will not keep the session open.
                in_use, unused = session.tab_counts()
                spare = (
                    f", plus {unused} unused page(s) (the launch page, which will not keep the session open)"
                    if unused
                    else ""
                )
                return {
                    "success": True,
                    "output": (
                        f"Tab '{tab_name}' closed; {in_use} tab(s) still in use in session '{session_name}'{spare}. "
                        "`close` without --tab closes the session."
                    ),
                }
            if not await state.close_session(session):
                return {"success": True, "output": f"Session '{session_name}' is not open (no-op)"}
            return {"success": True, "output": f"Session '{session_name}' closed."}

        if cmd == "detach":
            target = state.sessions[session_name]
            if not target.is_attached:
                return {
                    "success": False,
                    "output": f"Session '{session_name}' was not attached. Use `close` for sessions created via `open`.",
                }
            state.sessions.pop(session_name, None)
            await target.detach()
            if target.uses_host_context:
                return {"success": True, "output": f"Detached from '{session_name}' (Host Context left untouched)."}
            return {"success": True, "output": f"Detached from '{session_name}' (external browser kept running)."}

        if cmd == "adopt":
            return await _adopt(session, tab_name, int(args[0]), cwd)

        handler = COMMAND_HANDLERS[cmd]

        # Route to the caller's tab last, so it cannot shadow an unknown command
        # or the page-less commands above, and re-read the page afterwards --
        # activation is what decides which page `session.page` resolves to.
        if tab_name in session.tabs and session.tabs[tab_name].gone is True:
            del session.tabs[tab_name]
        if tab_name not in session.tabs:
            return {
                "success": False,
                "output": (
                    f"Tab '{tab_name}' is not open in session '{session_name}'. "
                    f"Run `patchright-cli --tab {tab_name} open <url>` first."
                ),
                "code": TAB_NOT_OPEN,
            }
        session.activate_tab(tab_name)
        page = session.page

        if page is None and session.pages and cmd not in _PAGELESS:
            return _gone_reply()
        if page is None and cmd not in _PAGELESS:
            return _no_page_reply()

        in_default_tab = tab_name == DEFAULT_TAB and cmd in _PAGE_COMMANDS
        with session.default_tab_command(page) if in_default_tab else contextlib.nullcontext():
            if page is not None:
                # A page-less command works on another page, or none: this one keeps its defaults.
                if cmd not in _PAGELESS:
                    await _apply_timeouts(page, options)
                await _draw_action_callout(session, page, cmd, args)
            succeeded = False
            try:
                result = await handler(session, page, args, options, cwd, state)
                succeeded = bool(result.get("success"))
            finally:
                if in_default_tab:
                    # Someone works in the default tab now, even if the session was
                    # opened only through --tab: closing the last named tab must not end it.
                    session.note_default_tab_use(succeeded, cmd in _PAGELESS)
        if result.get("success") and cmd in _CODEGEN_RECORDABLE:
            _record_codegen(session, cmd, args, options)
        return result

    except AttachedBrowserEnded as e:
        return {"success": False, "output": str(e), "code": TARGET_CLOSED}
    except RefFormatError as e:
        # A malformed ref is a usage error, like an unknown flag: exit 2.
        return {"success": False, "output": f"Error: {e}", "exit_code": 2}
    except Exception as e:
        # The full Playwright message, call log included, stays in the daemon log.
        logger.error("Command %s failed: %s", cmd, traceback.format_exc())
        return _error_reply(cmd, args, options, e)


# ---------------------------------------------------------------------------
# TCP server
# ---------------------------------------------------------------------------


def _create_owner_only_file(path: Path) -> int:
    """Create `path`, which must not exist, readable and writable only by this user; return a write fd.

    On POSIX that is mode 0600. On Windows modes do nothing and a new file
    inherits its parent directory's ACL, which may grant other accounts read
    access, so the file is created with a protected DACL (no inherited ACEs)
    holding a single full-access ACE for the current user's SID. The security
    descriptor is passed to CreateFile, so the file never exists with any
    other ACL. SYSTEM and administrators get no ACE: they can read any file
    through their privileges anyway, so an ACE would grant them nothing. The
    user's SID is used rather than OWNER RIGHTS because an elevated process's
    default owner is the Administrators group, not the user.
    """
    if os.name != "nt":
        return os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)

    import msvcrt

    import pywintypes
    import win32api
    import win32con
    import win32file
    import win32security

    try:
        process_token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
        try:
            sid, _ = win32security.GetTokenInformation(process_token, win32security.TokenUser)
        finally:
            process_token.Close()
        sd = win32security.ConvertStringSecurityDescriptorToSecurityDescriptor(
            f"D:P(A;;FA;;;{win32security.ConvertSidToStringSid(sid)})", win32security.SDDL_REVISION_1
        )
        attributes = win32security.SECURITY_ATTRIBUTES()
        attributes.SECURITY_DESCRIPTOR = sd
        handle = win32file.CreateFile(
            str(path), win32con.GENERIC_WRITE, 0, attributes, win32con.CREATE_NEW, win32con.FILE_ATTRIBUTE_NORMAL, None
        )
    except pywintypes.error as e:
        message = f"cannot create {path} with an owner-only ACL ({e.funcname}): {e.strerror}"
        raise OSError(0, message, None, e.winerror) from e
    raw = handle.Detach()
    try:
        return msvcrt.open_osfhandle(raw, os.O_WRONLY)
    except BaseException:
        win32api.CloseHandle(raw)
        raise


def write_daemon_token(port: int) -> str:
    """Generate a fresh token and write it to the port's token file, replacing a stale one.

    The file is created owner-only (see _create_owner_only_file) through a temp
    file and os.replace, so no other account can read it, not even briefly; a
    rename keeps the temp file's own permissions. If the file cannot be created
    that way this raises and the daemon does not start.
    """
    token = secrets.token_urlsafe(32)
    path = token_path(port)
    path.parent.mkdir(parents=True, exist_ok=True)
    _write_owner_only(path, token)
    return token


def _write_owner_only(path: Path, text: str) -> None:
    """Write `text` to `path`, replacing it, as a file only this user can read.

    Goes through an owner-only temp file (see _create_owner_only_file) and
    os.replace, so the content is never readable by others, not even briefly.
    """
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    with contextlib.suppress(FileNotFoundError):
        tmp.unlink()
    fd = _create_owner_only_file(tmp)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise


def remove_daemon_token(port: int, token: str) -> None:
    """Delete the port's token file if it still holds `token`."""
    if read_daemon_token(port) == token:
        with contextlib.suppress(OSError):
            token_path(port).unlink()


class DaemonAlreadyRunning(RuntimeError):
    """Another daemon holds this port's lock."""


def lock_path(port: int) -> Path:
    """The lock file a daemon on `port` holds for its whole lifetime."""
    return protocol.daemon_dir() / f"daemon-{port}.lock"


def acquire_daemon_lock(port: int) -> int:
    """Take the port's exclusive daemon lock without waiting; return the fd that holds it.

    Only the holder may write or remove the port's token file, so two daemons
    started at once cannot overwrite or delete each other's token. The OS drops
    the lock when the holder exits, even on a crash, so a leftover lock file is
    harmless. The file is never deleted: a daemon that opened it just before the
    unlink could then lock the orphaned inode while another locks a new file.
    """
    path = lock_path(port)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as e:
        os.close(fd)
        raise DaemonAlreadyRunning(
            f"another patchright-cli daemon holds {path}, so one is already running or starting on port {port}"
        ) from e
    return fd


def release_daemon_lock(fd: int) -> None:
    """Release a lock taken by acquire_daemon_lock."""
    if os.name == "nt":
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        with contextlib.suppress(OSError):
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    os.close(fd)


def check_auth(msg: object, expected: str | None, port: int) -> str | None:
    """Return why `msg` is not authorised, or None when its token matches."""
    if not isinstance(msg, dict):
        return "Daemon error: malformed message."
    sent = msg.get("token")
    if sent is None:
        return (
            "Error: the patchright-cli daemon requires an auth token and this request had none. "
            "The client is probably older than the daemon: upgrade patchright-cli, or stop the "
            f"daemon on port {port} (`patchright-cli kill-all` from the newer install, or end the "
            "daemon process) and rerun so this client starts its own. If the client is current, "
            f"its token file {token_path(port)} is missing: stop the daemon process and rerun."
        )
    if (
        expected is None
        or not isinstance(sent, str)
        or not hmac.compare_digest(sent.encode("utf-8"), expected.encode("utf-8"))
    ):
        return (
            f"Error: the patchright-cli daemon on port {port} rejected the auth token. "
            f"Run the client as the same user (same home directory) as the daemon; if {token_path(port)} "
            "was replaced, stop the daemon process and rerun."
        )
    return None


# A request is read before its token is checked, so any local process can
# send one. Bound how long the whole request may take to arrive and how long
# it may claim to be, so a client cannot hold a connection open forever or
# make the daemon buffer a 4 GB body. Commands and responses are not bounded.
REQUEST_READ_TIMEOUT = 30.0
# The largest real request is an eval/run-code script read from --file or
# stdin (a bundled library is a few MB); other args come from argv, which the
# OS caps at about 2 MB. 64 MiB leaves an order of magnitude of headroom.
MAX_REQUEST_BYTES = 64 * 1024 * 1024


class RequestTooLarge(Exception):
    """A client announced a request longer than MAX_REQUEST_BYTES."""


async def _read_message(reader: asyncio.StreamReader, max_bytes: int = MAX_REQUEST_BYTES) -> dict | None:
    """Read a length-prefixed JSON message from the stream.

    Raises RequestTooLarge, without reading the body, when the announced
    length exceeds `max_bytes`.
    """
    header = await reader.readexactly(4)
    length = struct.unpack("!I", header)[0]
    if length > max_bytes:
        raise RequestTooLarge(f"Daemon error: request of {length} bytes exceeds the {max_bytes}-byte limit.")
    data = await reader.readexactly(length)
    return json.loads(data.decode("utf-8"))


async def _write_message(writer: asyncio.StreamWriter, obj: dict):
    """Write a length-prefixed JSON message to the stream."""
    data = json.dumps(obj, default=str).encode("utf-8")
    writer.write(struct.pack("!I", len(data)) + data)
    await writer.drain()


async def _handle_client(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    state: DaemonState,
):
    """Handle a single client connection: read one command, respond, close."""

    async def reply(response: dict) -> None:
        # The version this process started with: an upgrade replaces the package, not a running daemon.
        await _write_message(writer, {**response, "daemon_version": __version__})

    addr = writer.get_extra_info("peername")
    logger.debug("Client connected: %s", addr)
    try:
        try:
            msg = await asyncio.wait_for(_read_message(reader), REQUEST_READ_TIMEOUT)
        except TimeoutError:
            logger.warning("Closed connection from %s: request not received within %ss", addr, REQUEST_READ_TIMEOUT)
            return
        except RequestTooLarge as e:
            logger.warning("Rejected oversized request from %s: %s", addr, e)
            await reply({"success": False, "output": str(e)})
            return
        if msg is None:
            return
        port = writer.get_extra_info("sockname")[1]
        denied = check_auth(msg, state.auth_token, port)
        if denied:
            logger.warning("Rejected unauthenticated command from %s", addr)
            refused = {"success": False, "output": denied}
            await reply({**refused, "code": AUTH_REJECTED} if isinstance(msg, dict) else refused)
            return
        state.last_activity = time.monotonic()
        with state.command_running():
            response = await handle_command(state, msg)
        await reply(response)
    except asyncio.IncompleteReadError:
        logger.debug("Client disconnected prematurely")
    except Exception as e:
        logger.error("Error handling client: %s", e)
        try:
            await reply({"success": False, "output": f"Daemon error: {e}"})
        except Exception:
            pass
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            pass


async def idle_watchdog(state: DaemonState):
    """Shut down the daemon after idle_timeout seconds of inactivity."""
    while True:
        await asyncio.sleep(30)
        if state.is_idle():
            logger.info("Idle timeout reached; shutting down daemon.")
            if state.shutdown_event:
                state.shutdown_event.set()
            break


async def run_daemon(port: int = DEFAULT_PORT, headless: bool = False):
    """Start the daemon TCP server, holding the port's daemon lock until it stops.

    Raises DaemonAlreadyRunning, without touching the token file, when another
    daemon holds the lock.
    """
    lock_fd = acquire_daemon_lock(port)
    try:
        await _serve(port, headless)
    finally:
        release_daemon_lock(lock_fd)


async def _serve(port: int, headless: bool):
    state = DaemonState()
    state.default_headless = headless
    state.shutdown_event = asyncio.Event()

    async def client_handler(reader, writer):
        await _handle_client(reader, writer, state)

    # The caller holds the port's lock, so no other new daemon is writing the
    # token file. Bind before writing it so a failed bind (an older daemon,
    # which takes no lock, or another program on the port) leaves the file
    # alone, and write it before listen() so the readiness probe in
    # ensure_daemon_running cannot connect before the token exists.
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        if os.name == "posix":
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", port))
        port = sock.getsockname()[1]
        state.auth_token = write_daemon_token(port)
        # `kill-all` falls back to killing this PID when the daemon stops answering.
        daemon_pid.write_pid_file(protocol.daemon_dir(), port)
    except BaseException:
        sock.close()
        raise
    try:
        server = await asyncio.start_server(client_handler, sock=sock)
    except BaseException:
        remove_daemon_token(port, state.auth_token)
        daemon_pid.remove_pid_file(protocol.daemon_dir(), port)
        raise
    addr = server.sockets[0].getsockname()
    logger.info("Daemon listening on %s:%s", addr[0], addr[1])
    print(f"patchright-cli daemon listening on {addr[0]}:{addr[1]}", flush=True)

    shutdown_event = state.shutdown_event

    def _signal_handler():
        logger.info("Shutdown signal received")
        shutdown_event.set()

    loop = asyncio.get_running_loop()
    if sys.platform != "win32":
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, _signal_handler)

    watchdog_task = asyncio.create_task(idle_watchdog(state))

    try:
        async with server:
            await shutdown_event.wait()
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    finally:
        watchdog_task.cancel()
        try:
            await watchdog_task
        except asyncio.CancelledError:
            pass
        logger.info("Shutting down daemon...")
        await state.shutdown()
        server.close()
        await server.wait_closed()
        remove_daemon_token(port, state.auth_token)
        daemon_pid.remove_pid_file(protocol.daemon_dir(), port)
        logger.info("Daemon stopped.")


def start_daemon(port: int = DEFAULT_PORT, headless: bool = False):
    """Entry point to start the daemon (blocking)."""
    logging.basicConfig(
        level=logging.DEBUG if os.environ.get("PATCHRIGHT_DEBUG") else logging.INFO,
        format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
    )
    try:
        asyncio.run(run_daemon(port, headless))
    except DaemonAlreadyRunning as e:
        logger.error("Not starting: %s.", e)
        sys.exit(1)


# Allow running daemon directly: python -m patchright_cli.daemon
if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="patchright-cli daemon")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--headless", action="store_true")
    parsed = parser.parse_args()
    start_daemon(parsed.port, parsed.headless)
