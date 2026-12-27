"""Screenshots of a tab Chrome has stopped drawing, with a stand-in for the page and its CDP session."""

import asyncio
import gc
import weakref
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from patchright_cli import capture

pytestmark = pytest.mark.asyncio

ON, OFF = "Page.startScreencast", "Page.stopScreencast"


class FakePage:
    """Records the CDP calls. `drawing` is set while a screencast runs, as Chrome draws the tab then."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.drawing = asyncio.Event()
        self.context = SimpleNamespace(new_cdp_session=AsyncMock(return_value=SimpleNamespace(send=self._send)))

    async def _send(self, method, params=None):
        self.calls.append(method)
        self.drawing.set() if method == ON else self.drawing.clear()


async def _settled(page) -> None:
    async with asyncio.timeout(2):
        while (task := capture._casts[page]._switching) and not task.done():
            await asyncio.sleep(0)


@pytest.fixture(autouse=True)
def soon(monkeypatch):
    monkeypatch.setattr(capture, "STALLED_SECONDS", 0.02)


async def test_a_quick_screenshot_opens_no_cdp_session():
    page = FakePage()

    async with capture.drawn(page):
        pass
    await asyncio.sleep(0.05)

    page.context.new_cdp_session.assert_not_awaited()


async def test_each_stalled_screenshot_gets_a_screencast_that_ends_with_it():
    page = FakePage()

    for _ in range(2):
        async with asyncio.timeout(2), capture.drawn(page):
            await page.drawing.wait()
        await _settled(page)

    assert page.calls == [ON, OFF, ON, OFF]
    page.context.new_cdp_session.assert_awaited_once_with(page)


async def test_a_failed_screenshot_ends_the_screencast_and_keeps_its_error():
    page = FakePage()

    with pytest.raises(RuntimeError, match="no picture"):
        async with asyncio.timeout(2), capture.drawn(page):
            await page.drawing.wait()
            raise RuntimeError("no picture")
    await _settled(page)

    assert page.calls == [ON, OFF]


async def test_the_screencast_lasts_until_the_last_of_two_screenshots():
    page = FakePage()

    async with asyncio.timeout(2), capture.drawn(page):
        async with capture.drawn(page):
            await asyncio.sleep(0.05)
        await _settled(page)
        assert page.calls == [ON]
    await _settled(page)

    assert page.calls == [ON, OFF]


async def test_screenshots_of_a_busy_page_do_not_pile_up_tasks_or_sessions():
    """A busy page answered no CDP call, and each failed screenshot left one waiting."""
    page = FakePage()
    answer = asyncio.Event()
    session = page.context.new_cdp_session.return_value

    async def slow(_page):
        await answer.wait()
        return session

    page.context.new_cdp_session.side_effect = slow
    before = len(asyncio.all_tasks())

    async with asyncio.timeout(2):
        for _ in range(4):
            async with capture.drawn(page):
                await asyncio.sleep(0.04)
    assert len(asyncio.all_tasks()) == before + 1
    assert page.context.new_cdp_session.await_count <= 1

    answer.set()
    await _settled(page)
    # No screenshot waits any more, so there is nothing to draw for.
    assert page.calls == []


async def test_a_tab_without_a_cdp_session_still_reports_its_own_screenshot():
    page = FakePage()
    page.context.new_cdp_session.side_effect = RuntimeError("Target closed")

    async with capture.drawn(page):
        await asyncio.sleep(0.05)
    await _settled(page)

    assert page.calls == []


async def test_a_closed_page_is_not_kept():
    page = FakePage()
    page.context.new_cdp_session.return_value = SimpleNamespace(send=AsyncMock())
    async with capture.drawn(page):
        await asyncio.sleep(0.05)
    await _settled(page)

    gone = weakref.ref(page)
    del page
    await asyncio.sleep(0)
    gc.collect()
    assert gone() is None
