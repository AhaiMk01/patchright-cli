"""Click, press keys or move the mouse, and wait for what that starts: another page, here or in another window.

Chrome says over CDP what a click does before any server answers: `frameRequestedNavigation` when a frame or
a new tab goes somewhere, `targetCreated` when a tab opens, and nothing when the page cancelled the click.
A window that shows a page already is on none of those events when it goes to another one. Its request says so (`Trip`).
None of this names the click, so `Interactions` keeps track of whose it is.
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

ERROR_PAGE = "chrome-error:"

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

    def pass_on(self, click: Interaction) -> None:
        if self.owner is click:
            self._free.set()

    def leave(self, click: object) -> None:
        if self.owner is click:
            self._free.set()
            self.owner = None


class Trip:
    """A frame's way to another page: from the request until that page, or Chrome's error page, is there."""

    def __init__(self, frame, request, during: tuple[Interaction, ...]) -> None:
        self.frame = frame
        self.request = request
        # The interactions that may have caused it, the last one to start last.
        self.during = during
        # Whether a server answered, or the request failed. Until then Chrome may run no script in the frame.
        self.answered = False
        self.failed = False
        # Whether it ended with a page. It does not when the page turns into a file, or when Chrome tries the
        # address of an error page again by itself and that fails too.
        self.arrived = False
        self.over = asyncio.Event()

    @property
    def window(self):
        """The page whose main frame this is, or None for an iframe's trip."""
        return self.frame.page if self.frame == self.frame.page.main_frame else None


class Trips:
    """The trips of a Session's frames that are not over yet. The Session passes on its context's events."""

    def __init__(self) -> None:
        self._going: dict[object, Trip] = {}

    def of(self, frame) -> Trip | None:
        return self._going.get(frame)

    def begin(self, request, during: tuple[Interaction, ...]) -> Trip | None:
        """The trip that `request` begins, if any."""
        with contextlib.suppress(Exception):  # a new tab's request may not know its frame yet
            if request.is_navigation_request():
                last = self._going.get(request.frame)
                if last is not None and request.redirected_from is last.request:
                    last.request, last.answered = request, False
                    return None
                if last is not None:
                    self._end(last)
                trip = self._going[request.frame] = Trip(request.frame, request, during)
                return trip
        return None

    def on_response(self, response) -> None:
        if (trip := self._with(response.request)) is not None:
            trip.answered = True

    def on_failed(self, request) -> None:
        if (trip := self._with(request)) is None:
            return
        trip.answered = True
        if request.failure == "net::ERR_ABORTED":  # it turned into a file, or the server sent no page
            self._end(trip)
        else:
            trip.failed = True
            asyncio.get_running_loop().call_later(ERROR_PAGE_SECONDS, self._end, trip)

    def on_navigated(self, frame) -> None:
        # Until the answer is there, it is the page before this one that changes its own address.
        trip = self._going.get(frame)
        if trip is not None and trip.answered:
            trip.arrived = True
            self._end(trip)

    def drop(self, page) -> None:
        """`page` is gone, and all its frames with it."""
        for trip in [trip for frame, trip in self._going.items() if frame.page == page]:
            self._end(trip)

    def _with(self, request) -> Trip | None:
        return next((trip for trip in self._going.values() if trip.request is request), None)

    def _end(self, trip: Trip) -> None:
        if self._going.get(trip.frame) is trip:
            del self._going[trip.frame]
        trip.over.set()


async def _first_opener(page):
    while (opener := await page.opener()) is not None:
        page = opener
    return page


class Interactions:
    """A Session's clicks and key presses, and the tabs they opened whose pages have not arrived yet."""

    def __init__(self) -> None:
        self.trips = Trips()
        # In the order they started, until they return.
        self._running: list[Interaction] = []
        self._pages: weakref.WeakKeyDictionary[object, _Turn] = weakref.WeakKeyDictionary()
        # For clicks with a modifier key or the middle button: their tabs do not even name the page.
        self.new_tab_turn = _Turn()
        # By CDP target id. `late` holds the tabs of named tabs whose click gave up on them.
        self.tabs: dict[str, Interaction] = {}
        self.late: set[str] = set()
        # Also by target id, the page whose click opened the tab, kept after the click gave up.
        self.opened_from: weakref.WeakValueDictionary[str, object] = weakref.WeakValueDictionary()
        # The target ids of the open windows, which are those of their main frames. Known once a page is watched.
        self._windows: set[str] = set()
        # The task that sets up the CDP session of each page, or frame with a process of its own. It stays once it
        # has succeeded.
        self._watching: weakref.WeakKeyDictionary[object, asyncio.Task] = weakref.WeakKeyDictionary()

    async def watch(self, page, frame=None) -> tuple:
        """A CDP session that reports what `page` starts, or `frame` if it has a process of its own. Also its target id.

        It is made once and stays as long as the page, so that a click that starts nothing costs one round trip.
        """
        target = frame or page
        setting_up = self._watching.get(target)
        if setting_up is None:
            setting_up = self._watching[target] = asyncio.create_task(self._start_watch(page, target))
        # Shielded: other clicks may wait for the same one.
        return await asyncio.shield(setting_up)

    async def _start_watch(self, page, target) -> tuple:
        this = asyncio.current_task()

        def forget(*_) -> None:
            if self._watching.get(target) is this:
                del self._watching[target]

        cdp = None
        try:
            cdp = await page.context.new_cdp_session(target)
            cdp.on("close", forget)
            target_is = await target_id(cdp)
            await cdp.send("Page.enable")
            if target is page:
                cdp.on("Target.targetCreated", self._on_target_created)
                cdp.on("Target.targetDestroyed", lambda event: self._windows.discard(event["targetId"]))
                # This reports the open tabs first, before any click listens.
                await cdp.send("Target.setDiscoverTargets", {"discover": True})
        except BaseException:
            forget()
            if cdp is not None:
                detach_soon(cdp)
            raise
        return cdp, target_is

    def _on_target_created(self, event: dict) -> None:
        if event["targetInfo"]["type"] == "page":
            self._windows.add(event["targetInfo"]["targetId"])

    def is_window(self, frame_id: str) -> bool:
        return frame_id in self._windows

    def on_request(self, request) -> None:
        trip = self.trips.begin(request, tuple(one for one in self._running if not one.settled))
        if trip is not None:
            for one in self._running:
                one.on_trip(trip)

    def started(self, one: Interaction) -> None:
        self._running.append(one)

    def ended(self, one: Interaction) -> None:
        if one in self._running:
            self._running.remove(one)

    async def sender(self, trip: Trip) -> Interaction | None:
        """The interaction that sent a window on `trip`, if any: the last to start whose page can reach that window.

        A page reaches the windows it opened, those that opened it, and any other they opened, by name or by script.
        """
        family = await _first_opener(trip.window)
        for one in reversed(trip.during):
            if one.page == trip.window or await _first_opener(one.page) == family:
                return one
        return None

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

    def take_tab(self, target_id: str) -> tuple[Interaction | None, bool | None]:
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


class Interaction:
    """One click, key press or other input on `page`, and what it starts."""

    def __init__(self, page, every: Interactions, *, named: bool | None, new_tab: bool = False) -> None:
        self.page = page
        # Whether a named tab clicked. The default tab does not follow such a click. None leaves that to the opener.
        self.named = named
        # The page of the tab it opened.
        self.tab = None
        # The windows, open already before it, that it sent to a page that has come.
        self.windows: list = []
        # Whether a tab it opened closed without ever having a page, as one does whose address is a file.
        self.tab_was_file = False
        # Whether another click or key press sent the page somewhere meanwhile. A failure there is not this one's.
        self.overtaken = False
        # Whether another page, or the error page, has come in this one's place. Chrome also tries an error page's
        # address again by itself, and then none does.
        self.page_moved = False
        # Whether a page has arrived since the page last set off. What starts then can be that page's own script.
        self._arrived = False
        self._all = every
        self._turn = every.turn_on(page)
        self._turns = [self._turn, every.new_tab_turn] if new_tab else [self._turn]
        self._started = False
        self._page_target = self._root = ""
        self._changed = asyncio.Event()
        # Frames on their way to another page, and whether Chrome has started loading that page. Until then
        # a "stopped loading" event is about the page before it.
        self._frames: dict[str, bool] = {}
        self._answered: set[str] = set()
        # Whether Chrome has said where the click went. A frame that sets off later does so on its own.
        self.settled = False
        self._trips: list[Trip] = []
        self._already_open: list = []
        self._waits_for: list = []
        self._downloading = False
        self._moved = None
        self._swapped = []
        self._tabs_requested = 0
        self._tabs_opening: set[str] = set()
        self._tabs_with_page: set[str] = set()
        self._listening: list = []

    async def run(self, frame, act, timeout: float | None, *, looks_again: bool = False):
        """Do `act`, which clicks or presses keys in `frame`, and return the page of the tab it opened, if any.

        Raises TimeoutError when nothing answered within `timeout` seconds. A page that answered but still
        loads by then is no failure. `looks_again`: `act` checks its element once more after the click, and fails
        if that has led to another page.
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
            self._already_open = [window for window in self.page.context.pages if window != self.page]
            self._started = True
            self._all.started(self)
            if looks_again:
                await self._until_page_leaves(act)
            else:
                await act()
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
                    await self._see_windows_arrive()
            except TimeoutError:
                if self._tab_expected() or self._frames.keys() - self._answered or self._window_unanswered():
                    raise
            return self.tab
        finally:
            self._all.ended(self)
            for turn in self._turns:
                turn.leave(self)
            for event, handler in listeners:
                self.page.remove_listener(event, handler)
            for target_id in self._tabs_opening:
                if self._all.tabs.pop(target_id, None) is not None and self.named:
                    self._all.late.add(target_id)
            for cdp, event, handler in self._listening:
                cdp.remove_listener(event, handler)

    async def _until_page_leaves(self, act) -> None:
        """Do `act` until it is done or its page has gone. Playwright would look for the element until it times out."""
        acting = asyncio.ensure_future(act())
        acting.add_done_callback(lambda _: self._changed.set())
        try:
            await self._until(lambda: acting.done() or self._left())
            if not self._left():
                acting.result()
        finally:
            acting.cancel()

    def _left(self) -> bool:
        """Whether another page has come in the place of the one, or of the frame, that this acted on."""
        return not self._answered.isdisjoint((self._page_target, self._root))

    async def _see_windows_arrive(self) -> None:
        """Wait for the windows that already show a page and are on their way to another one.

        Those are a tab that this opened blank and then gave an address, and windows that were open before.
        """
        if self.tab is not None and self.tab.url == "about:blank":
            # Chrome has heard of the address by the time it answers for that tab. One that stays blank answers at once.
            asking = self._all.watch(self.tab)
            await self._chrome_to_answer(asking, lambda: self._all.trips.of(self.tab.main_frame))
        self._waits_for = [window for window in (self.tab, *await self._sent_windows()) if window is not None]
        for window in self._waits_for:
            while (trip := self._all.trips.of(window.main_frame)) is not None:
                await trip.over.wait()
                # Playwright misses the `load` event of an error page that comes after another one.
                if not window.url.startswith(ERROR_PAGE):
                    with contextlib.suppress(Exception):
                        await window.wait_for_load_state()
        self.windows = [
            window
            for window in await self._sent_windows()
            if any(trip.arrived and trip.window == window for trip in self._trips)
        ]

    async def _sent_windows(self) -> list:
        """The windows open before that this sent elsewhere, unless another click sent them on since."""
        senders = {}
        for trip in self._trips:
            if trip.window in self._already_open and (sender := await self._all.sender(trip)) is not None:
                senders[trip.window] = sender
        return [window for window, sender in senders.items() if sender is self]

    def _window_unanswered(self) -> bool:
        trips = [self._all.trips.of(window.main_frame) for window in self._waits_for]
        return any(trip is not None and not trip.answered for trip in trips)

    def on_trip(self, trip: Trip) -> None:
        self._trips.append(trip)
        self._changed.set()

    def tab_ready(self, page) -> None:
        """The Session has taken in `page`, a tab this click opened."""
        self.tab = self.tab or page
        self._changed.set()

    async def _settle(self, clicked) -> None:
        """Wait until Chrome has said what the click started."""
        # The page's events so far arrive before this reply.
        asking = clicked.send("Runtime.evaluate", {"expression": "0"})
        await self._chrome_to_answer(asking, lambda: self._root in self._frames)
        self.settled = True
        await self._until(lambda: not self._tabs_requested)

    async def _chrome_to_answer(self, asking, leaving) -> None:
        """Wait for the reply to `asking`, or until `leaving()`: a page on its way replies only once the next is there."""

        def on_reply(reply) -> None:
            if not reply.cancelled():
                reply.exception()
            self._changed.set()

        reply = asyncio.ensure_future(asking)
        reply.add_done_callback(on_reply)
        await self._until(lambda: reply.done() or leaving())

    async def _until(self, condition) -> None:
        while not condition():
            self._changed.clear()
            await self._changed.wait()

    def _owns_events(self) -> bool:
        """Whether what the page starts now counts as this click's: no other click on it has started since.

        Without an owner, a later click came and ended. What the page starts then is this click's only if it
        had to wait, for example for its link to be uncovered.
        """
        return self._started and (self._turn.owner is self or (self._turn.owner is None and not self.settled))

    def _tab_expected(self) -> bool:
        return self.tab is None and not self._downloading and bool(self._tabs_requested or self._tabs_opening)

    async def _watch(self, frame):
        """Listen to the page, and to the frame's own process if it has one. Returns the link's CDP session."""
        clicked, self._page_target = await self._all.watch(self.page)
        self._root = self._page_target  # a process's top frame has the id of its target
        self._listen(clicked, self._frame_events)
        self._listen(clicked, self._target_events)
        while frame.parent_frame is not None:
            try:
                clicked, self._root = await self._all.watch(self.page, frame)
                self._listen(clicked, self._frame_events)
                break
            except Exception:  # it shares its parent's process
                frame = frame.parent_frame
        return clicked

    def _listen(self, cdp, events: dict) -> None:
        for event, handler in events.items():
            cdp.on(event, handler)
            self._listening.append((cdp, event, handler))

    @property
    def _frame_events(self) -> dict:
        return {
            "Page.frameRequestedNavigation": self._on_requested,
            "Page.frameStartedLoading": self._on_started,
            "Page.frameNavigated": self._on_navigated,
            "Page.frameStoppedLoading": self._on_stopped,
            "Page.frameDetached": self._on_detached,
            "Page.javascriptDialogClosed": self._on_dialog_closed,
        }

    @property
    def _target_events(self) -> dict:
        return {
            "Target.targetCreated": self._on_target_created,
            "Target.targetInfoChanged": self._on_target_changed,
            "Target.targetDestroyed": self._on_target_destroyed,
        }

    def _on_requested(self, event: dict) -> None:
        frame_id, disposition = event["frameId"], event["disposition"]
        if frame_id != self._page_target and self._all.is_window(frame_id):
            return  # Chrome names another window here if that is in another process. `Trip` covers them all.
        if frame_id == self._page_target and disposition == "currentTab" and self._started:
            if self._owns_events():
                self.overtaken = False
            elif self._turn.owner is not None or not self._arrived:
                self.overtaken = True
            # Else the others have ended, and the page that arrived goes on by itself: it stays whose it was.
            self._arrived = False
        if frame_id not in self._frames and (self.settled or not self._owns_events()):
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
        if not self._started:
            return
        self._answered.add(event["frame"]["id"])
        self._arrived = self._arrived or event["frame"]["id"] == self._page_target
        self._changed.set()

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
        if target["type"] != "page" or target["targetId"] in self._all.tabs:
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
        self._all.tabs[target["targetId"]] = self
        self._all.opened_from[target["targetId"]] = self.page
        self._tabs_opening.add(target["targetId"])
        self._changed.set()

    def _on_target_changed(self, event: dict) -> None:
        # A file's tab never gets an address, and a page's has one before it can close itself.
        if event["targetInfo"]["url"]:
            self._tabs_with_page.add(event["targetInfo"]["targetId"])

    def _on_target_destroyed(self, event: dict) -> None:
        if event["targetId"] in self._tabs_opening:
            self._all.tabs.pop(event["targetId"], None)
            self._all.opened_from.pop(event["targetId"], None)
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


class PlainClick(Interaction):
    """One click that follows no link. It waits for a window opened during it, such as with `window.open`.

    Navigations of the page are left to Playwright's own wait, and whose tab the window is stays with its opener. That
    wait ends when a navigation fails, just before Chrome shows its error page, so the click waits for that page itself.
    `run` raises when it comes. What the page does while the click waits for its window is no longer the click's.
    """

    def __init__(self, page, every: Interactions) -> None:
        super().__init__(page, every, named=None)

    async def run(self, frame, act, timeout: float | None):
        async def act_and_check() -> None:
            await act()
            await self._check_error_page()

        return await super().run(frame, act_and_check, timeout)

    async def _check_error_page(self) -> None:
        last = next((trip for trip in reversed(self._trips) if trip.window == self.page), None)
        if last is not None and last.failed:
            await last.over.wait()
            if last.arrived and self.page.url.startswith(ERROR_PAGE):
                raise RuntimeError(f"{last.request.failure} at {last.request.url}")

    async def _watch(self, _frame):
        # Without a watch the click still goes ahead, and only its window is not listed.
        with contextlib.suppress(Exception):
            cdp, self._page_target = await self._all.watch(self.page)
            self._listen(cdp, self._target_events)
            return cdp
        return None

    async def _settle(self, clicked) -> None:
        if clicked is not None:
            asking = clicked.send("Runtime.evaluate", {"expression": "0"})
            await self._chrome_to_answer(asking, lambda: any(trip.window == self.page for trip in self._trips))
        self.settled = True

    def _owns_events(self) -> bool:
        return not self.settled and super()._owns_events()


def detach_soon(*sessions) -> None:
    """Detach CDP sessions without waiting: Chrome answers only once the page does, and a busy one may take long."""
    detaching = asyncio.gather(*(cdp.detach() for cdp in sessions), return_exceptions=True)
    _detaching.add(detaching)
    detaching.add_done_callback(_detaching.discard)


async def target_info(cdp) -> dict:
    return (await cdp.send("Target.getTargetInfo"))["targetInfo"]


async def target_id(cdp) -> str:
    return (await target_info(cdp))["targetId"]
