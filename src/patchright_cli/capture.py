"""Take screenshots of tabs that Chrome has stopped drawing.

Chrome stops drawing a tab that is not in front after about a second, and a screenshot then waits for a frame that
does not come. A screencast makes Chrome draw the tab again and leaves it where it is: the tab does not come to the
front, and its page gets no event.
"""

from __future__ import annotations

import asyncio
import contextlib

# A tab that Chrome still draws is usually done by then, and gets no screencast.
STALLED_SECONDS = 0.3

_casts: set[asyncio.Task] = set()


@contextlib.asynccontextmanager
async def drawn(page):
    """Have Chrome draw `page` if the screenshot taken inside stalls."""
    done = asyncio.Event()
    # On its own task: a busy page answers none of these calls, and the screenshot's own timeout has to hold.
    cast = asyncio.create_task(_cast_if_stalled(page, done))
    _casts.add(cast)
    cast.add_done_callback(_casts.discard)
    try:
        yield
    finally:
        done.set()


async def _cast_if_stalled(page, done: asyncio.Event) -> None:
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(done.wait(), STALLED_SECONDS)
    if done.is_set():
        return
    # The tab may close at any point, and the screenshot reports that itself.
    with contextlib.suppress(Exception):
        cdp = await page.context.new_cdp_session(page)
        try:
            if not done.is_set():
                # Nobody looks at these frames, so they are as small as they can be.
                small = {"format": "jpeg", "quality": 1, "maxWidth": 16, "maxHeight": 16}
                await cdp.send("Page.startScreencast", small)
                await done.wait()
                await cdp.send("Page.stopScreencast")
        finally:
            await cdp.detach()
