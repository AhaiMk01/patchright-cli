"""Click a link and wait for what the click started.

Chrome says over CDP what a click does before any server answers: `frameRequestedNavigation` when a frame or
a new tab goes somewhere, `targetCreated` when a tab opens, and nothing when the page cancelled the click.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Sequence

# How long a tab that missed its click's timeout is still known as that click's.
LATE_TAB_SECONDS = 300

_detaching: set[asyncio.Future] = set()


class LinkClick:
    """One click on a link in `page`.

    `claims` is the Session's map from a new tab's CDP target id to the click that opened it. The Session
    looks its new pages up there, and hands each one back through `tab_ready`.
    """

    def __init__(self, page, claims: dict[str, LinkClick], *, named: bool) -> None:
        self.page = page
        # Whether a named tab clicked. The default tab does not follow such a click.
        self.named = named
        self.tab = None
        self._claims = claims
        self._page_target = ""
        self._changed = asyncio.Event()
        # Frames on their way to another page, and whether Chrome has started loading that page. Until then
        # a "stopped loading" event is about the page before it.
        self._frames: dict[str, bool] = {}
        self._answered: set[str] = set()
        # Whether Chrome has said everything the click started. Later events belong to other clicks.
        self._settled = False
        self._downloading = False
        self._moved = None
        self._swapped = []
        self._tabs_requested = 0
        self._tabs_opening: set[str] = set()
        self._cdp: list = []

    async def run(self, frame, click, timeout: float | None, turns: Sequence[asyncio.Lock] = ()):
        """Do `click` on a link in `frame` and return the page of the tab it opened, if any.

        `turns` are held from the click until Chrome has said what it started, because nothing in its events
        names the click.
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
            deadline = None
            try:
                async with contextlib.AsyncExitStack() as held:
                    for turn in turns:
                        await held.enter_async_context(turn)
                    await click()
                    deadline = timeout and asyncio.get_running_loop().time() + timeout
                    async with asyncio.timeout_at(deadline):
                        # The page's events so far arrive before this reply.
                        with contextlib.suppress(Exception):
                            await clicked.send("Runtime.evaluate", {"expression": "0"})
                        self._settled = True
                        await self._until(lambda: not self._tabs_requested)
                async with asyncio.timeout_at(deadline):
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
            for event, handler in listeners:
                self.page.remove_listener(event, handler)
            for target_id in self._tabs_opening:
                asyncio.get_running_loop().call_later(LATE_TAB_SECONDS, self._claims.pop, target_id, None)
            # Chrome answers a detach only once the page answers, so a silent server would hold the reply.
            detaching = asyncio.gather(*(cdp.detach() for cdp in self._cdp), return_exceptions=True)
            _detaching.add(detaching)
            detaching.add_done_callback(_detaching.discard)

    def tab_ready(self, page) -> None:
        """The Session has taken in `page`, a tab this click opened."""
        self.tab = self.tab or page
        self._changed.set()

    async def _until(self, condition) -> None:
        while not condition():
            self._changed.clear()
            await self._changed.wait()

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
        self._page_target = (await page_cdp.send("Target.getTargetInfo"))["targetInfo"]["targetId"]
        # This reports the open tabs first, so listen only afterwards.
        await page_cdp.send("Target.setDiscoverTargets", {"discover": True})
        page_cdp.on("Target.targetCreated", self._on_target_created)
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
        if self._settled and event["frameId"] not in self._frames:
            return
        if event["disposition"] == "currentTab":
            # The next page's own frames load as part of it.
            if self._page_target not in self._frames or event["frameId"] == self._page_target:
                self._frames[event["frameId"]] = False
        elif event["disposition"] in ("newTab", "newWindow"):
            self._tabs_requested += 1

    def _on_started(self, event: dict) -> None:
        if event["frameId"] in self._frames:
            self._frames[event["frameId"]] = True

    def _on_navigated(self, event: dict) -> None:
        self._answered.add(event["frame"]["id"])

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

    def _on_target_created(self, event: dict) -> None:
        target = event["targetInfo"]
        if target["type"] != "page" or target["targetId"] in self._claims:
            return
        if "openerId" in target:
            if self._settled or target["openerId"] != self._page_target:
                return
        # A tab from a modifier key or the middle button has no opener. Its URL is still empty here, while a tab
        # the daemon opens says about:blank.
        elif self._tabs_requested and not target["url"]:
            self._tabs_requested -= 1
        else:
            return
        self._claims[target["targetId"]] = self
        self._tabs_opening.add(target["targetId"])
        self._changed.set()

    def _on_target_destroyed(self, event: dict) -> None:
        if event["targetId"] in self._tabs_opening:
            self._claims.pop(event["targetId"], None)
            self._tabs_opening.discard(event["targetId"])
            self._changed.set()

    def _on_download(self, _download) -> None:
        self._downloading = True
        self._tabs_requested = 0
        self._changed.set()

    def _on_gone(self, _page) -> None:
        self._frames.clear()
        self._tabs_requested = 0
        self._changed.set()
