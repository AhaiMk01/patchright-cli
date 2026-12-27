"""Click and wait for what the click started: a link's next page, or a window that the click opened.

Chrome says over CDP what a click does before any server answers: `frameRequestedNavigation` when a frame or
a new tab goes somewhere, `targetCreated` when a tab opens, and nothing when the page cancelled the click.
Its events do not name the click, so `LinkClicks` keeps track of whose they are.
"""

from __future__ import annotations

import asyncio
import contextlib
import weakref

# How long a click waits in all for those before it. That one may have to wait itself: for its link to be uncovered,
# in the debugger, or for a page that hangs.
TURN_SECONDS = 1

# How long to wait for Chrome's error page once a navigation has failed. It takes some 20 ms.
ERROR_PAGE_SECONDS = 1

_detaching: set[asyncio.Future] = set()


class _Turn:
    """Lets clicks through one at a time. `owner` stays the last one let through until it ends."""

    def __init__(self) -> None:
        self.owner: object | None = None
        self._free = asyncio.Event()
        self._free.set()

    async def take(self, click: object, deadline: float) -> None:
        """Take the turn once it is free, or at `deadline` (event loop time) whoever has it."""
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout_at(deadline):
                while not self._free.is_set():
                    await self._free.wait()
        self._free.clear()
        self.owner = click

    def pass_on(self, click: LinkClick) -> None:
        if self.owner is click:
            self._free.set()

    def leave(self, click: object) -> None:
        if self.owner is click:
            self._free.set()
            self.owner = None


class LinkClicks:
    """A Session's clicks on links, and the tabs they opened whose pages have not arrived yet."""

    def __init__(self) -> None:
        self._pages: weakref.WeakKeyDictionary[object, _Turn] = weakref.WeakKeyDictionary()
        # For clicks with a modifier key or the middle button: their tabs do not even name the page.
        self.new_tab_turn = _Turn()
        # By CDP target id. `late` holds the tabs of named tabs whose click gave up on them.
        self.tabs: dict[str, LinkClick] = {}
        self.late: set[str] = set()
        # Also by target id, the page whose click opened the tab, kept after the click gave up.
        self.opened_from: weakref.WeakValueDictionary[str, object] = weakref.WeakValueDictionary()
        # The task that sets up each page's discovery session. It stays once it has succeeded.
        self._discovering: weakref.WeakKeyDictionary[object, asyncio.Task] = weakref.WeakKeyDictionary()

    async def discovery(self, page) -> tuple:
        """A CDP session that reports the tabs that open, and the target id of `page`.

        It is made once and stays as long as the page, so that a click that opens nothing costs nothing.
        """
        setting_up = self._discovering.get(page)
        if setting_up is None:
            setting_up = self._discovering[page] = asyncio.create_task(self._discover(page))
        # Shielded: other clicks may wait for the same one.
        return await asyncio.shield(setting_up)

    async def _discover(self, page) -> tuple:
        this = asyncio.current_task()

        def forget(*_) -> None:
            if self._discovering.get(page) is this:
                del self._discovering[page]

        cdp = None
        try:
            cdp = await page.context.new_cdp_session(page)
            cdp.on("close", forget)
            opener = await target_id(cdp)
            await cdp.send("Target.setDiscoverTargets", {"discover": True})
        except BaseException:
            forget()
            if cdp is not None:
                detach_soon(cdp)
            raise
        return cdp, opener

    def turn_on(self, page) -> _Turn:
        return self._pages.setdefault(page, _Turn())

    @contextlib.asynccontextmanager
    async def unwatched(self, page):
        """For keys that nothing waits after: what they start is not taken for an earlier click's."""
        turn, this = self.turn_on(page), object()
        await turn.take(this, asyncio.get_running_loop().time() + TURN_SECONDS)
        try:
            yield
        finally:
            turn.leave(this)

    @property
    def expects_tabs(self) -> bool:
        return bool(self.tabs or self.late or self.opened_from)

    def take_tab(self, target_id: str) -> tuple[LinkClick | None, bool | None]:
        """The click that waits for this tab, and whether a named tab opened it. None when no link did."""
        click = self.tabs.pop(target_id, None)
        if click is not None:
            return click, click.named
        if target_id in self.late:
            self.late.discard(target_id)
            return None, True
        return None, None

    async def forget_closed(self, cdp) -> None:
        """Drop what is kept for tabs that closed before their page arrived, after their click stopped listening."""
        if kept := self.late | set(self.opened_from):
            targets = (await cdp.send("Target.getTargets"))["targetInfos"]
            gone = kept - {target["targetId"] for target in targets}
            self.late -= gone
            for target_id in gone:
                self.opened_from.pop(target_id, None)


class LinkClick:
    """One click on a link in `page`, or a key press there, which may lead to another page as well."""

    def __init__(self, page, clicks: LinkClicks, *, named: bool | None, new_tab: bool = False) -> None:
        self.page = page
        # Whether a named tab clicked. The default tab does not follow such a click. None leaves that to the opener.
        self.named = named
        # The page of the tab it opened, and whether the default tab moved to it.
        self.tab = None
        self.followed = False
        # Whether a tab it opened closed without ever having a page, as one does whose address is a file.
        self.tab_was_file = False
        # Whether another click or key press sent the page somewhere meanwhile. A failure there is not this one's.
        self.overtaken = False
        # Whether another page, or the error page, has come in this one's place. Chrome also tries an error page's
        # address again by itself, and then none does.
        self.page_moved = False
        # Whether a page has arrived since the page last set off. What starts then can be that page's own script.
        self._arrived = False
        self._clicks = clicks
        self._turn = clicks.turn_on(page)
        self._turns = [self._turn, clicks.new_tab_turn] if new_tab else [self._turn]
        self._started = False
        self._page_target = self._root = ""
        self._changed = asyncio.Event()
        # Frames on their way to another page, and whether Chrome has started loading that page. Until then
        # a "stopped loading" event is about the page before it.
        self._frames: dict[str, bool] = {}
        self._answered: set[str] = set()
        # Whether Chrome has said where the click went. A frame that sets off later does so on its own.
        self._settled = False
        self._downloading = False
        self._moved = None
        self._swapped = []
        self._tabs_requested = 0
        self._tabs_opening: set[str] = set()
        self._tabs_with_page: set[str] = set()
        self._cdp: list = []

    async def run(self, frame, click, timeout: float | None):
        """Do `click` on a link in `frame`, or press keys, and return the page of the tab it opened, if any.

        Raises TimeoutError when nothing answered within `timeout` seconds. A page that answered but still
        loads by then is no failure.
        """
        listeners = [
            ("framenavigated", self._on_moved),
            ("download", self._on_download),
            ("close", self._on_gone),
            ("crash", self._on_gone),
        ]
        for event, handler in listeners:
            self.page.on(event, handler)
        try:
            clicked = await self._watch(frame)
            deadline = asyncio.get_running_loop().time() + TURN_SECONDS
            for turn in self._turns:
                await turn.take(self, deadline)
            self._started = True
            await click()
            if self._turn.owner is None:  # others came and ended while it waited, so now it is the last one
                self._turn.owner = self
            try:
                async with asyncio.timeout(timeout):
                    await self._settle(clicked)
                    for turn in self._turns:
                        turn.pass_on(self)
                    await self._until(lambda: not self._frames and not self._tab_expected())
                    for loading in (*self._swapped, self.tab):
                        if loading is not None:
                            with contextlib.suppress(Exception):
                                await loading.wait_for_load_state()
            except TimeoutError:
                if self._tab_expected() or self._frames.keys() - self._answered:
                    raise
            return self.tab
        finally:
            for turn in self._turns:
                turn.leave(self)
            for event, handler in listeners:
                self.page.remove_listener(event, handler)
            for target_id in self._tabs_opening:
                if self._clicks.tabs.pop(target_id, None) is not None and self.named:
                    self._clicks.late.add(target_id)
            self._unwatch()

    def _unwatch(self) -> None:
        detach_soon(*self._cdp)

    def tab_ready(self, page) -> None:
        """The Session has taken in `page`, a tab this click opened."""
        self.tab = self.tab or page
        self._changed.set()

    async def _settle(self, clicked) -> None:
        """Wait until Chrome has said what the click started."""

        def on_reply(reply) -> None:
            if not reply.cancelled():
                reply.exception()
            self._changed.set()

        # The page's events so far arrive before this reply. A page that is leaving replies only once the
        # next one is there, but then nothing else can come of the click.
        reply = asyncio.ensure_future(clicked.send("Runtime.evaluate", {"expression": "0"}))
        reply.add_done_callback(on_reply)
        await self._until(lambda: reply.done() or self._root in self._frames)
        self._settled = True
        await self._until(lambda: not self._tabs_requested)

    async def _until(self, condition) -> None:
        while not condition():
            self._changed.clear()
            await self._changed.wait()

    def _owns_events(self) -> bool:
        """Whether what the page starts now counts as this click's: no other click on it has started since.

        Without an owner, a later click came and ended. What the page starts then is this click's only if it
        had to wait, for example for its link to be uncovered.
        """
        return self._started and (self._turn.owner is self or (self._turn.owner is None and not self._settled))

    def _tab_expected(self) -> bool:
        return self.tab is None and not self._downloading and bool(self._tabs_requested or self._tabs_opening)

    async def _watch(self, frame):
        """Listen to the page, and to the frame's own process if it has one. Returns the link's CDP session."""
        page_cdp = clicked = await self._session(self.page)
        while frame.parent_frame is not None:
            try:
                clicked = await self._session(frame)
                break
            except Exception:  # it shares its parent's process
                frame = frame.parent_frame
        # A process's top frame has the id of its target.
        self._page_target = await target_id(page_cdp)
        self._root = await target_id(clicked)
        # This reports the open tabs first, so listen only afterwards.
        await page_cdp.send("Target.setDiscoverTargets", {"discover": True})
        page_cdp.on("Target.targetCreated", self._on_target_created)
        page_cdp.on("Target.targetInfoChanged", self._on_target_changed)
        page_cdp.on("Target.targetDestroyed", self._on_target_destroyed)
        return clicked

    async def _session(self, target):
        cdp = await self.page.context.new_cdp_session(target)
        self._cdp.append(cdp)
        cdp.on("Page.frameRequestedNavigation", self._on_requested)
        cdp.on("Page.frameStartedLoading", self._on_started)
        cdp.on("Page.frameNavigated", self._on_navigated)
        cdp.on("Page.frameStoppedLoading", self._on_stopped)
        cdp.on("Page.frameDetached", self._on_detached)
        cdp.on("Page.javascriptDialogClosed", self._on_dialog_closed)
        await cdp.send("Page.enable")
        return cdp

    def _on_requested(self, event: dict) -> None:
        frame_id, disposition = event["frameId"], event["disposition"]
        if frame_id == self._page_target and disposition == "currentTab" and self._started:
            if self._owns_events():
                self.overtaken = False
            elif self._turn.owner is not None or not self._arrived:
                self.overtaken = True
            # Else the others have ended, and the page that arrived goes on by itself: it stays whose it was.
            self._arrived = False
        if frame_id not in self._frames and (self._settled or not self._owns_events()):
            return
        if disposition == "currentTab":
            # The next page's own frames load as part of it.
            if self._page_target not in self._frames or frame_id == self._page_target:
                self._frames[frame_id] = False
        elif disposition in ("newTab", "newWindow"):
            self._tabs_requested += 1
        self._changed.set()

    def _on_started(self, event: dict) -> None:
        if event["frameId"] in self._frames:
            self._frames[event["frameId"]] = True

    def _on_navigated(self, event: dict) -> None:
        self._answered.add(event["frame"]["id"])
        if event["frame"]["id"] == self._page_target and self._started:
            self._arrived = True

    def _on_stopped(self, event: dict) -> None:
        if self._frames.get(event["frameId"]):
            self._leave(event["frameId"])

    def _on_detached(self, event: dict) -> None:
        # "swap": the frame's next page runs in another process, whose events do not come here.
        if event["frameId"] in self._frames:
            if event.get("reason") == "swap":
                self._swapped.append(self._moved)
            self._leave(event["frameId"])

    def _on_dialog_closed(self, event: dict) -> None:
        # A `beforeunload` dialog answered with "stay".
        if not event["result"]:
            for frame_id in [f for f, started in self._frames.items() if not started]:
                self._leave(frame_id)

    def _leave(self, frame_id: str) -> None:
        del self._frames[frame_id]
        self._changed.set()

    def _on_moved(self, frame) -> None:
        self._moved = frame
        self.page_moved = self.page_moved or frame == self.page.main_frame

    def _on_target_created(self, event: dict) -> None:
        target = event["targetInfo"]
        if target["type"] != "page" or target["targetId"] in self._clicks.tabs:
            return
        if "openerId" in target:
            # Also one that a script of the page opens while this click still waits.
            if target["openerId"] != self._page_target or not self._owns_events():
                return
        # A tab from a modifier key or the middle button has no opener. Its URL is still empty here, while a tab
        # the daemon opens says about:blank.
        elif self._tabs_requested and not target["url"]:
            self._tabs_requested -= 1
        else:
            return
        self._on_target_changed(event)
        self._clicks.tabs[target["targetId"]] = self
        self._clicks.opened_from[target["targetId"]] = self.page
        self._tabs_opening.add(target["targetId"])
        self._changed.set()

    def _on_target_changed(self, event: dict) -> None:
        # A file's tab never gets an address, and a page's has one before it can close itself.
        if event["targetInfo"]["url"]:
            self._tabs_with_page.add(event["targetInfo"]["targetId"])

    def _on_target_destroyed(self, event: dict) -> None:
        if event["targetId"] in self._tabs_opening:
            self._clicks.tabs.pop(event["targetId"], None)
            self._clicks.opened_from.pop(event["targetId"], None)
            self._tabs_opening.discard(event["targetId"])
            self.tab_was_file = self.tab_was_file or event["targetId"] not in self._tabs_with_page
            self._changed.set()

    def _on_download(self, _download) -> None:
        if self._tab_expected():
            self._downloading = True
            self._tabs_requested = 0
            self._changed.set()

    def _on_gone(self, _page) -> None:
        self._frames.clear()
        self._tabs_requested = 0
        self._changed.set()


class PlainClick(LinkClick):
    """One click that follows no link. It waits only for a window opened during it, such as with `window.open`.

    Navigations are left to Playwright's own wait, and whose tab the window is stays with its opener. That wait ends
    when a navigation fails, just before Chrome shows its error page, so the click waits for that page itself. `run`
    raises when it comes. What the page does while the click waits for its window is no longer the click's.
    """

    def __init__(self, page, clicks: LinkClicks) -> None:
        super().__init__(page, clicks, named=None)
        self._listening: list = []
        self._failed = None  # the page's navigation that failed, until another page than the error page arrives
        self._failed_at = 0.0
        self._on_error_page = False

    async def run(self, frame, click, timeout: float | None):
        async def click_and_check() -> None:
            await click()
            await self._check_error_page()

        self.page.on("requestfailed", self._on_failed)
        try:
            return await super().run(frame, click_and_check, timeout)
        finally:
            self.page.remove_listener("requestfailed", self._on_failed)

    async def _check_error_page(self) -> None:
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout_at(self._failed_at + ERROR_PAGE_SECONDS):
                await self._until(lambda: self._failed is None or self._on_error_page)
        if self._on_error_page:
            raise RuntimeError(f"{self._failed.failure} at {self._failed.url}")

    async def _watch(self, _frame):
        # Without a watch the click still goes ahead, and only its window is not listed.
        with contextlib.suppress(Exception):
            cdp, self._page_target = await self._clicks.discovery(self.page)
            for event, handler in (
                ("Target.targetCreated", self._on_target_created),
                ("Target.targetDestroyed", self._on_target_destroyed),
            ):
                cdp.on(event, handler)
                self._listening.append((cdp, event, handler))

    async def _settle(self, _clicked) -> None:
        # Chrome reports a window before it finishes the click that opened it. A later one is not this click's.
        self._settled = True

    def _on_failed(self, request) -> None:
        # ERR_ABORTED: another navigation took its place, or it turned into a file. The page stays then.
        # Chrome also tries an error page's address again by itself. No page arrives when that fails.
        if self._started and request.is_navigation_request() and request.failure != "net::ERR_ABORTED":
            with contextlib.suppress(Exception):  # a request may not know its frame yet
                if request.frame == self.page.main_frame:
                    self._failed = request
                    self._failed_at = asyncio.get_running_loop().time()

    def _on_moved(self, frame) -> None:
        if frame == self.page.main_frame and self._failed is not None:
            self._on_error_page = frame.url.startswith("chrome-error:")
            if not self._on_error_page:
                self._failed = None
            self._changed.set()

    def _on_gone(self, page) -> None:
        self._failed = None
        self._on_error_page = False
        super()._on_gone(page)

    def _owns_events(self) -> bool:
        return not self._settled and super()._owns_events()

    def _unwatch(self) -> None:
        for cdp, event, handler in self._listening:
            cdp.remove_listener(event, handler)


def detach_soon(*sessions) -> None:
    """Detach CDP sessions without waiting: Chrome answers only once the page does, and a busy one may take long."""
    detaching = asyncio.gather(*(cdp.detach() for cdp in sessions), return_exceptions=True)
    _detaching.add(detaching)
    detaching.add_done_callback(_detaching.discard)


async def target_info(cdp) -> dict:
    return (await cdp.send("Target.getTargetInfo"))["targetInfo"]


async def target_id(cdp) -> str:
    return (await target_info(cdp))["targetId"]
