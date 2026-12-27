"""Click, press keys or move the mouse, and wait for what that starts: another page, here or in another window.

Chrome says over CDP what a click does before any server answers: `frameRequestedNavigation` when a frame or
a new tab goes somewhere, `targetCreated` when a tab opens, and nothing when the page cancelled the click.
A `FrameLoad` follows such a frame. A window that shows a page already is on none of those events when it goes to
another one. Its request says so (`Trip`). Both are a `Navigation`, which has one `End`.
None of this names the click, so `Interactions` keeps track of whose it is.
"""

from __future__ import annotations

import asyncio
import contextlib
import enum
import functools
import weakref
from dataclasses import dataclass, field

# How long a click waits in all for those before it. That one may have to wait itself: for its link to be uncovered,
# in the debugger, or for a page that hangs.
TURN_SECONDS = 1

# How long to wait for Chrome's error page once a navigation has failed. It takes some 20 ms.
ERROR_PAGE_SECONDS = 1

# How long an input waits for the frames that it did not act in, such as an advertisement's. Its script may have sent
# them elsewhere, or that may be a coincidence.
OTHER_FRAMES_SECONDS = 5

ERROR_PAGE = "chrome-error:"

_REDIRECTS = frozenset({301, 302, 303, 307, 308})

_detaching: set[asyncio.Future] = set()


def is_redirect(response) -> bool:
    """Whether Chrome asks for another address now. It shows a redirect that names none like any other page."""
    return response.status in _REDIRECTS and bool(response.headers.get("location"))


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

    def pass_on(self, click: object) -> None:
        if self.owner is click:
            self._free.set()

    def leave(self, click: object) -> None:
        if self.owner is click:
            self._free.set()
            self.owner = None


class End(enum.Enum):
    """How a navigation ended."""

    PAGE = enum.auto()
    ERROR_PAGE = enum.auto()
    # It turned into a file, the server sent no page, or somebody told the page to stay.
    NO_PAGE = enum.auto()
    # The frame set off for another page first.
    OVERTAKEN = enum.auto()
    # The frame was removed, its page closed, or its next page came in another process.
    GONE = enum.auto()


class Navigation:
    """A frame's way to another document. It ends once, and what Chrome says later is about another one.

    The page can change its own address on the way, with `history.pushState`. That brings no document and ends nothing.
    """

    def __init__(self) -> None:
        self.end: End | None = None
        self.over = asyncio.Event()

    def finish(self, end: End) -> None:
        if self.end is None:
            self.end = end
            self.over.set()


class FrameLoad(Navigation):
    """A navigation as Chrome's own events tell of it: from when a page asks for it until its frame stops loading."""

    def __init__(self, loader_id: str | None = None) -> None:
        super().__init__()
        # Chrome's id for the document to come. Without `frameStartedNavigating` it is known only once that is there.
        self.loader_id = loader_id
        # Until then a "stopped loading" event is about the page before it.
        self.started = loader_id is not None
        # The document that is there, while it still loads.
        self.shows: End | None = None


class FrameLoads:
    """The navigations that one input started in the frames of its page, by Chrome's frame id, until each ends.

    Chrome sends `frameRequestedNavigation` first, and then `frameStartedNavigating` with the loader id. That one also
    comes for navigations that no page asked for, such as another try of an error page's address, so it adds none.
    It is experimental, and a Chrome that does not send it still sends `frameStartedLoading`.
    """

    def __init__(self) -> None:
        self.going: dict[str, FrameLoad] = {}

    def ask(self, frame_id: str) -> None:
        self._begin(frame_id, FrameLoad())

    def on_started_navigating(self, event: dict) -> None:
        load = self.going.get(event["frameId"])
        if load is None or event["navigationType"] in ("sameDocument", "historySameDocument"):
            return
        if load.loader_id is None:
            load.loader_id, load.started = event["loaderId"], True
        elif load.loader_id != event["loaderId"]:  # a step in the history, or a command such as `goto`
            self._begin(event["frameId"], FrameLoad(event["loaderId"]))

    def on_started_loading(self, frame_id: str) -> None:
        if frame_id in self.going:
            self.going[frame_id].started = True

    def on_navigated(self, frame: dict, *, main: bool) -> bool:
        """Returns False for the page of an earlier navigation, when its frame has set off again since."""
        load = self.going.get(frame["id"])
        expected = load is None or load.loader_id in (None, frame["loaderId"])
        if load is not None and expected:
            load.loader_id = frame["loaderId"]
            load.shows = End.ERROR_PAGE if frame.get("unreachableUrl") else End.PAGE
        if main:
            # The frames of the page before it are gone, and Chrome may not say so of each.
            for other in self.going.keys() - {frame["id"]}:
                self.finish(other, End.GONE)
        return expected

    def on_stopped_loading(self, frame_id: str) -> None:
        load = self.going.get(frame_id)
        # A frame that comes from another process started loading there, and that event does not come here.
        if load is not None and (load.started or load.shows):
            self.finish(frame_id, load.shows or End.NO_PAGE)

    def on_file(self, frame_id: str) -> None:
        # "Started loading" can come before the request, from another process, and "stopped loading" then says nothing.
        # Once it has come in order, the frame's "stopped loading" ends the wait: this file may be one that the page
        # saves while it goes elsewhere.
        if frame_id in self.going and not self.going[frame_id].started:
            self.finish(frame_id, End.NO_PAGE)

    def on_stay(self) -> None:
        for frame_id in [frame_id for frame_id, load in self.going.items() if not load.started]:
            self.finish(frame_id, End.NO_PAGE)

    def on_gone(self) -> None:
        for frame_id in list(self.going):
            self.finish(frame_id, End.GONE)

    def finish(self, frame_id: str, end: End) -> None:
        if (load := self.going.pop(frame_id, None)) is not None:
            load.finish(end)

    def _begin(self, frame_id: str, load: FrameLoad) -> None:
        self.finish(frame_id, End.OVERTAKEN)
        self.going[frame_id] = load


class Trip(Navigation):
    """A navigation as Playwright's events tell of it: from its request until its page or an error page is there.

    Playwright gives neither the frame id nor the loader id, so nothing ties this to a `FrameLoad`. It does tell of the
    frames and windows in every process, and says when the document in them is another one.
    """

    def __init__(self, frame, request) -> None:
        super().__init__()
        self.frame = frame
        self.request = request
        # For a window's trip, the command on that window that sent it, if any.
        self.own: Interaction | Unwatched | None = None
        # The interactions that may have caused it otherwise, the last one to start last.
        self.during: list[Interaction] = []
        # Whether a server answered, or the request failed. Until then Chrome may run no script in the frame.
        self.answered = False
        self.failed = False
        # Its listener on the frame.
        self.heard = None

    @property
    def arrived(self) -> bool:
        return self.end in (End.PAGE, End.ERROR_PAGE)

    @property
    def window(self):
        """The page whose main frame this is, or None for an iframe's trip."""
        return self.frame.page if self.frame == self.frame.page.main_frame else None


def _addresses(frame):
    """Playwright's own emitter for `frame`. The public `framenavigated` does not tell a new page from `pushState`."""
    return frame._impl_obj._event_emitter


class Trips:
    """The trips of a Session's frames that are not over yet. The Session passes on its context's events."""

    def __init__(self) -> None:
        self._going: dict[object, Trip] = {}

    def of(self, frame) -> Trip | None:
        return self._going.get(frame)

    def begin(self, request) -> Trip | None:
        """The trip that `request` begins, if any."""
        with contextlib.suppress(Exception):  # a new tab's request may not know its frame yet
            if request.is_navigation_request():
                last = self._going.get(request.frame)
                if last is not None and request.redirected_from is last.request:
                    last.request, last.answered = request, False
                    return None
                if last is not None:
                    self._finish(last, End.OVERTAKEN)
                trip = Trip(request.frame, request)
                trip.heard = functools.partial(self._on_navigated, trip)
                _addresses(trip.frame).on("navigated", trip.heard)
                self._going[trip.frame] = trip
                return trip
        return None

    def on_response(self, response) -> None:
        if (trip := self._with(response.request)) is not None and not is_redirect(response):
            trip.answered = True
            if response.status == 204:  # Chrome stays on the page, and Playwright does not call the request failed
                self._finish(trip, End.NO_PAGE)

    def on_failed(self, request) -> None:
        if (trip := self._with(request)) is None:
            return
        trip.answered = True
        if request.failure == "net::ERR_ABORTED":  # it turned into a file, or the server sent no page
            self._finish(trip, End.NO_PAGE)
        else:
            trip.failed = True
            # When Chrome tries the address of an error page again by itself and that fails too, no page comes.
            asyncio.get_running_loop().call_later(ERROR_PAGE_SECONDS, self._finish, trip, End.NO_PAGE)

    def _on_navigated(self, trip: Trip, event: dict) -> None:
        # The frame has another address, and `newDocument` says that another document came with it. Until the answer is
        # there, that is the one before this trip's. With `error` it is the document that will not come, and `on_failed`
        # hears of that next.
        if trip.answered and "newDocument" in event and "error" not in event:
            self._finish(trip, End.ERROR_PAGE if event["url"].startswith(ERROR_PAGE) else End.PAGE)

    def drop(self, page) -> None:
        """`page` is gone, and all its frames with it."""
        for trip in [trip for frame, trip in self._going.items() if frame.page == page]:
            self._finish(trip, End.GONE)

    def drop_frame(self, frame) -> None:
        """`frame` was removed from its page."""
        if (trip := self._going.get(frame)) is not None:
            self._finish(trip, End.GONE)

    def _with(self, request) -> Trip | None:
        return next((trip for trip in self._going.values() if trip.request is request), None)

    def _finish(self, trip: Trip, end: End) -> None:
        if self._going.get(trip.frame) is trip:
            del self._going[trip.frame]
            _addresses(trip.frame).remove_listener("navigated", trip.heard)
            trip.heard = None  # it refers to the trip
        trip.finish(end)


async def _first_opener(page):
    while (opener := await page.opener()) is not None:
        page = opener
    return page


class Unwatched:
    """A command on `page` that is no Interaction: a load, which has its own wait, or keys that nothing waits after.

    It counts for the page's next trip, and for those of the page that comes then, so that no Interaction is blamed.
    """

    settled = True  # it sends no other window anywhere

    def __init__(self, page, turn: _Turn) -> None:
        self.page = page
        self._turn = turn
        self._trip: Trip | None = None

    def sends(self, window) -> bool:
        return window == self.page and (self._trip is None or self._trip.arrived)

    def on_trip(self, trip: Trip) -> None:
        if trip.own is self:
            self._trip = trip
            self._turn.pass_on(self)


@dataclass(eq=False)
class Claim:
    """A new tab that a click on `page` took for the one it opened.

    Chrome names no opener for a tab from a modifier key or the middle button, and it has no address yet when the click
    takes it. In a Host Context it may as well be one that the person opened at that moment.
    """

    page: object
    # The address that the click asked for. None when Chrome said that `page` is the opener, which needs no proof.
    asked: str | None = None
    # The first address of every tab that the click heard of.
    addresses: dict[str, str] = field(default_factory=dict)
    # Every tab without an opener that came since the click asked for one, and the address that the click which took it
    # had asked for. None when no click did.
    unnamed: dict[str, str | None] = field(default_factory=dict)

    def is_certain(self, target_id: str, entry: dict) -> bool:
        """Whether the tab is the click's beyond doubt. `entry` is the first one in its history, {} if unknown.

        That entry keeps the address that was asked for, also after the server redirected it. A script that goes on at
        once replaces the entry, and then only the tab's first address is left.
        """
        shown = entry.get("url")
        if not self.asked or not shown:
            return False
        first = self.addresses.get(target_id)
        asked = {entry.get("userTypedURL") or shown}  # an error page has only the latter
        if asked == {shown}:
            asked.add(first)
        if self.asked not in asked:
            return False
        # Another tab may be the click's, and this one the person's, unless both show where they went. A redirect hides
        # that: it may send each of them elsewhere. That a click took the other one says nothing, since it had no address
        # yet, but clicks that asked for the same address may have each other's.
        others = {
            self.addresses.get(other)
            for other, taken_for in self.unnamed.items()
            if other != target_id and taken_for != self.asked
        }
        return not others or (first == self.asked and others.isdisjoint({None, self.asked}))


class Interactions:
    """A Session's clicks and key presses, and the tabs they opened whose pages have not arrived yet."""

    def __init__(self) -> None:
        self.trips = Trips()
        # In the order they started, until they return.
        self._running: list[Interaction | Unwatched] = []
        self._pages: weakref.WeakKeyDictionary[object, _Turn] = weakref.WeakKeyDictionary()
        # For clicks with a modifier key or the middle button: their tabs do not even name the page.
        self.new_tab_turn = _Turn()
        # By CDP target id. `late` holds the tabs of named tabs whose click gave up on them.
        self.tabs: dict[str, Interaction] = {}
        self.late: set[str] = set()
        # Also by target id, where the tab came from, kept after the click gave up.
        self.opened_from: dict[str, Claim] = {}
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
        if (trip := self.trips.begin(request)) is None:
            return
        trip.own = next((one for one in reversed(self._running) if one.sends(trip.window)), None)
        trip.during = [one for one in self._running if not one.settled]
        for one in self._running:
            one.on_trip(trip)

    def started(self, one: Interaction | Unwatched) -> None:
        self._running.append(one)

    def ended(self, one: Interaction | Unwatched) -> None:
        if one in self._running:
            self._running.remove(one)

    async def sender(self, trip: Trip) -> Interaction | Unwatched | None:
        """The command that sent a window on `trip`: one on that window, or else the last interaction that can reach it.

        A page reaches the windows it opened, those that opened it, and any other they opened, by name or by script.
        """
        if trip.own is not None:
            return trip.own
        family = await _first_opener(trip.window)
        for one in reversed(trip.during):
            if await _first_opener(one.page) == family:
                return one
        return None

    def turn_on(self, page) -> _Turn:
        return self._pages.setdefault(page, _Turn())

    @contextlib.asynccontextmanager
    async def unwatched(self, page):
        """For a load, or keys that nothing waits after: what they start is not taken for an interaction's."""
        turn = self.turn_on(page)
        this = Unwatched(page, turn)
        await turn.take(this, asyncio.get_running_loop().time() + TURN_SECONDS)
        self.started(this)
        try:
            yield
        finally:
            self.ended(this)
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

    def claim(self, target_id: str, click: Interaction, claim: Claim) -> None:
        """`click` takes the tab for its own."""
        self.tabs[target_id] = click
        self.opened_from[target_id] = claim
        if claim.asked is not None:
            for one in self._running:
                if isinstance(one, Interaction):
                    one.note_unnamed(target_id, claim.asked)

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
        # Whether another command sent that tab elsewhere since. A failure there is not this one's.
        self.tab_overtaken = False
        # The windows, open already before it, that it sent to a page that has come.
        self.windows: list = []
        # Whether a tab it opened closed without ever having a page, as one does whose address is a file.
        self.tab_was_file = False
        # Whether a tab it took for its own may be the person's.
        self.tab_was_rejected = False
        # Whether another command sent the page somewhere meanwhile. A failure there is not this one's.
        self.overtaken = False
        # Whether another page, or the error page, has come in this one's place. Chrome also tries an error page's
        # address again by itself, and then none does.
        self.page_moved = False
        # When Chrome's error page has come in its place, the address that it stands for.
        self.unreachable: str | None = None
        # Whether a page has arrived since the page last set off. What starts then can be that page's own script.
        self._arrived = False
        self._all = every
        self._turn = every.turn_on(page)
        self._turns = [self._turn, every.new_tab_turn] if new_tab else [self._turn]
        self._started = False
        self._page_target = self._root = ""
        self._changed = asyncio.Event()
        self._loads = FrameLoads()
        self._answered: set[str] = set()
        # Whether Chrome has said where the click went. A frame that sets off later does so on its own.
        self.settled = False
        self._trips: list[Trip] = []
        self._already_open: list = []
        # Whether the tab it opened is blank, and Chrome has not said yet whether it stays so.
        self._tab_undecided = False
        self._downloading = False
        self._moved = None
        # The frame that this acted in.
        self._acted_in = None
        # Frames whose next page came in another process, and that may still load.
        self._swapped: list = []
        # The addresses of the new tabs that it asked for, and that Chrome has not reported yet.
        self._tabs_requested: list[str] = []
        self._tabs_opening: set[str] = set()
        # See Claim.
        self._addresses: dict[str, str] = {}
        self._unnamed: dict[str, str | None] = {}
        self._listening: list = []

    async def run(self, frame, act, timeout: float | None, *, looks_again: bool = False):
        """Do `act`, which clicks or presses keys in `frame`, and return the page of the tab it opened, if any.

        Raises TimeoutError when nothing answered within `timeout` seconds. A page that answered but still
        loads by then is no failure, and neither is a frame other than `frame` that did not answer.
        `looks_again`: `act` checks its element once more after the click, and fails if that has led to another page.
        """
        listeners = [
            ("framenavigated", self._on_moved),
            ("download", self._on_download),
            ("close", self._on_gone),
            ("crash", self._on_gone),
        ]
        for event, handler in listeners:
            self.page.on(event, handler)
        self._acted_in = frame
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
                    await self._see_pages_arrive()
            except TimeoutError:
                own = (self._own_ids & self._loads.going.keys()) - self._answered
                trip = self._trip_of_iframe()
                iframe_unanswered = trip is not None and not trip.answered and not trip.over.is_set()
                if self._tab_expected() or own or iframe_unanswered or await self._window_unanswered():
                    raise
            # Also when the time was up: a window can have come before that.
            self.windows = [window for window, trips in (await self._sent()).items() if any(t.arrived for t in trips)]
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
        return not self._answered.isdisjoint(self._own_ids)

    @property
    def _own_ids(self) -> set[str]:
        """The page's main frame, and the frame that this acted in if that has a process of its own."""
        return {self._page_target, self._root}

    def _trip_of_iframe(self) -> Trip | None:
        """The last trip of the iframe that this acted in, while Chrome still says that some iframe is on its way.

        Its id is not known when it shares its parent's process, so `_loads` cannot tell it from another one.
        """
        if not self._loads.going.keys() - self._own_ids:
            return None
        trips = (trip for trip in reversed(self._trips) if trip.frame == self._acted_in and trip.window is None)
        return next(trips, None)

    def _own_pending(self) -> bool:
        """Whether the page, the frame that this acted in, or a tab that it opened is on its way."""
        trip = self._trip_of_iframe()
        iframe = trip is not None and not trip.over.is_set()
        return iframe or self._tab_expected() or not self._own_ids.isdisjoint(self._loads.going)

    async def _see_pages_arrive(self) -> None:
        """Wait for the pages that this led to, and then for the other frames, but for those only a while."""
        clock = asyncio.get_running_loop().time
        until = clock() + OTHER_FRAMES_SECONDS
        await self._see_own_pages_arrive()
        while (self._loads.going or self._swapped) and clock() < until:
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout_at(until):
                    await self._until(lambda: not self._loads.going or self._own_pending())
                    while self._swapped and not self._own_pending():
                        with contextlib.suppress(Exception):
                            await self._swapped[0].wait_for_load_state()
                        self._swapped.pop(0)
            # A script of the page may have opened a tab meanwhile, and the request of the frame acted in can come late.
            await self._see_own_pages_arrive()

    async def _see_own_pages_arrive(self) -> None:
        await self._until(lambda: self._own_ids.isdisjoint(self._loads.going) and not self._tab_expected())
        own_iframe = self._acted_in if self._acted_in in self._swapped else None
        while (trip := self._trip_of_iframe()) is not None:
            own_iframe = self._acted_in
            if trip.over.is_set():
                break
            await trip.over.wait()
        for loading in (own_iframe, self.tab):
            if loading is not None:
                with contextlib.suppress(Exception):
                    await loading.wait_for_load_state()
        await self._see_windows_arrive()

    async def _see_windows_arrive(self) -> None:
        """Wait for the windows that already show a page and are on their way to another one.

        Those are a tab that this opened blank and then gave an address, and windows that were open before.
        """
        if self.tab is not None and self.tab.url == "about:blank":
            # Chrome has heard of the address by the time it answers for that tab. One that stays blank answers at once.
            self._tab_undecided = True
            asking = self._all.watch(self.tab)
            await self._chrome_to_answer(asking, lambda: self._all.trips.of(self.tab.main_frame))
            self._tab_undecided = False
        for window in await self._windows():
            leaving = functools.partial(self._all.trips.of, window.main_frame)
            while (trip := leaving()) is not None and window in await self._windows():
                await trip.over.wait()
                # Playwright misses the `load` event of an error page that comes after another one.
                if not window.url.startswith(ERROR_PAGE):
                    await self._chrome_to_answer(window.wait_for_load_state(), leaving)

    async def _windows(self) -> list:
        """The tab this opened, and the windows it sent elsewhere, unless another command sent them on since."""
        tab = [] if self.tab is None or self.tab_overtaken else [self.tab]
        return [*tab, *await self._sent()]

    async def _sent(self) -> dict[object, list[Trip]]:
        """The windows open before that this sent elsewhere, unless another command sent them on since.

        With their trips from then on: a page that goes on by itself stays this one's.
        """
        sent: dict[object, list[Trip]] = {}
        for trip in self._trips:
            if trip.window not in self._already_open:
                continue
            sender = await self._all.sender(trip)
            if sender is self:
                sent.setdefault(trip.window, []).append(trip)
            elif sender is not None:
                sent.pop(trip.window, None)
            elif trip.window in sent:
                sent[trip.window].append(trip)
        return sent

    async def _window_unanswered(self) -> bool:
        trips = [self._all.trips.of(window.main_frame) for window in await self._windows()]
        return self._tab_undecided or any(trip is not None and not trip.answered for trip in trips)

    def sends(self, window) -> bool:
        """Whether this counts for a trip of `window` that begins now, as the command on that window."""
        # Chrome may have said that the page leaves before the request for the next one is there.
        return window == self.page and (not self.settled or self._page_target in self._loads.going)

    def on_trip(self, trip: Trip) -> None:
        self._trips.append(trip)
        if trip.window == self.page and isinstance(trip.own, Unwatched):
            self.overtaken, self._arrived = True, False
        if self.tab is not None and trip.window == self.tab and trip.own is not None:
            self.tab_overtaken = True
        self._changed.set()

    def tab_ready(self, page) -> None:
        """The Session has taken in `page`, a tab this click opened."""
        self.tab = self.tab or page
        self._changed.set()

    def tab_rejected(self, target_id: str) -> None:
        """The Session has taken in a tab that this click took for its own, but that may be the person's."""
        self.tab_was_rejected = True
        self._tabs_opening.discard(target_id)
        self._changed.set()

    def note_unnamed(self, target_id: str, taken_for: str | None) -> None:
        """A tab without an opener came, and a click that asked for `taken_for` took it, or none did yet."""
        if self._tabs_requested or self._tabs_opening:
            self._unnamed[target_id] = taken_for or self._unnamed.get(target_id)

    async def _settle(self, clicked) -> None:
        """Wait until Chrome has said what the click started."""
        # The page's events so far arrive before this reply.
        asking = clicked.send("Runtime.evaluate", {"expression": "0"})
        await self._chrome_to_answer(asking, lambda: self._root in self._loads.going)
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
            "Page.frameStartedNavigating": self._loads.on_started_navigating,
            "Page.frameStartedLoading": lambda event: self._loads.on_started_loading(event["frameId"]),
            "Page.frameNavigated": self._on_navigated,
            "Page.frameStoppedLoading": self._on_stopped,
            "Page.frameDetached": self._on_detached,
            "Page.downloadWillBegin": self._on_file,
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
        if frame_id not in self._loads.going and (self.settled or not self._owns_events()):
            return
        if disposition == "currentTab":
            # The next page's own frames load as part of it.
            if self._page_target not in self._loads.going or frame_id == self._page_target:
                self._loads.ask(frame_id)
        elif disposition in ("newTab", "newWindow"):
            self._tabs_requested.append(event["url"])
        self._changed.set()

    def _on_navigated(self, event: dict) -> None:
        if not self._started:
            return
        frame = event["frame"]
        main = frame["id"] == self._page_target
        if self._loads.on_navigated(frame, main=main):
            self._answered.add(frame["id"])
            if main:
                self._arrived = True
                self.unreachable = frame.get("unreachableUrl")
        self._changed.set()

    def _on_stopped(self, event: dict) -> None:
        self._loads.on_stopped_loading(event["frameId"])
        self._changed.set()

    def _on_file(self, event: dict) -> None:
        self._loads.on_file(event["frameId"])
        self._changed.set()

    def _on_detached(self, event: dict) -> None:
        # "swap": the frame's next page runs in another process, whose events do not come here.
        if event["frameId"] in self._loads.going and event.get("reason") == "swap":
            self._swapped.append(self._moved)
        self._loads.finish(event["frameId"], End.GONE)
        self._changed.set()

    def _on_dialog_closed(self, event: dict) -> None:
        # A `beforeunload` dialog answered with "stay".
        if not event["result"]:
            self._loads.on_stay()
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
            claim = Claim(self.page)
        # A tab from a modifier key or the middle button has no opener. Its URL is still empty here, while a tab
        # the daemon opens says about:blank.
        elif target["url"]:
            return
        elif self._tabs_requested:
            claim = Claim(self.page, self._tabs_requested.pop(0), self._addresses, self._unnamed)
        else:
            self.note_unnamed(target["targetId"], None)
            return
        self._on_target_changed(event)
        self._tabs_opening.add(target["targetId"])
        self._all.claim(target["targetId"], self, claim)
        self._changed.set()

    def _on_target_changed(self, event: dict) -> None:
        # A file's tab never gets an address, and a page's has one before it can close itself.
        if event["targetInfo"]["url"]:
            self._addresses.setdefault(event["targetInfo"]["targetId"], event["targetInfo"]["url"])

    def _on_target_destroyed(self, event: dict) -> None:
        if event["targetId"] in self._tabs_opening:
            self._all.tabs.pop(event["targetId"], None)
            self._all.opened_from.pop(event["targetId"], None)
            self._tabs_opening.discard(event["targetId"])
            self.tab_was_file = self.tab_was_file or event["targetId"] not in self._addresses
            self._changed.set()

    def _on_download(self, _download) -> None:
        if self._tab_expected():
            self._downloading = True
            self._tabs_requested.clear()
            self._changed.set()

    def _on_gone(self, _page) -> None:
        self._loads.on_gone()
        self._tabs_requested.clear()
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
        if last is not None and last.failed and not isinstance(last.own, Unwatched):
            await last.over.wait()
            if last.end is End.ERROR_PAGE:
                raise RuntimeError(f"{last.request.failure} at {last.request.url}")

    async def _watch(self, _frame):
        # Without a watch the click still goes ahead, and only its window is not listed.
        with contextlib.suppress(Exception):
            cdp, self._page_target = await self._all.watch(self.page)
            self._listen(cdp, {**self._target_events, "Page.frameNavigated": self._on_navigated})
            return cdp
        return None

    def _on_navigated(self, event: dict) -> None:
        if self._owns_events():
            super()._on_navigated(event)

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
