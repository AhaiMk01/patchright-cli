"""Take screenshots of tabs that Chrome has stopped drawing.

Chrome stops drawing a tab that is not in front after about a second, and a screenshot then waits for a frame that
does not come. A screencast makes Chrome draw the tab again and leaves it where it is: the tab does not come to the
front, and its page gets no event.
"""

from __future__ import annotations

import asyncio
import contextlib
import weakref

# A tab that Chrome still draws is usually done by then, and gets no screencast.
STALLED_SECONDS = 0.3


class _Cast:
    """A page's screencast, on while any screenshot of the page is stalled.

    It keeps its CDP session until the page closes: detaching one waits for the page, and a busy page does not answer.
    """

    def __init__(self) -> None:
        self._stalled = 0
        self._on = False
        self._cdp = None
        # At most one per page, however many screenshots of a busy page fail.
        self._switching: asyncio.Task | None = None

    def count(self, page, change: int) -> None:
        self._stalled += change
        if self._switching is None or self._switching.done():
            self._switching = asyncio.create_task(self._switch(page))

    async def _switch(self, page) -> None:
        try:
            while self._on != (wanted := self._stalled > 0):
                if self._cdp is None:
                    self._cdp = await page.context.new_cdp_session(page)
                    continue
                if wanted:
                    # Nobody looks at these frames, so they are as small as they can be.
                    small = {"format": "jpeg", "quality": 1, "maxWidth": 16, "maxHeight": 16}
                    await self._cdp.send("Page.startScreencast", small)
                else:
                    await self._cdp.send("Page.stopScreencast")
                self._on = wanted
        except Exception:
            # The tab closed, which the screenshot reports itself.
            self._cdp, self._on = None, False


_casts: weakref.WeakKeyDictionary[object, _Cast] = weakref.WeakKeyDictionary()


@contextlib.asynccontextmanager
async def drawn(page):
    """Have Chrome draw `page` if the screenshot taken inside stalls."""
    cast: _Cast | None = None

    def stall() -> None:
        nonlocal cast
        cast = _casts.setdefault(page, _Cast())
        cast.count(page, 1)

    timer = asyncio.get_running_loop().call_later(STALLED_SECONDS, stall)
    try:
        yield
    finally:
        timer.cancel()
        if cast is not None:
            cast.count(page, -1)
