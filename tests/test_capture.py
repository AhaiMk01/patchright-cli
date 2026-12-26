"""Screenshots of a tab Chrome has stopped drawing, with a stand-in for the page and its CDP session."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from patchright_cli import capture

pytestmark = pytest.mark.asyncio


class FakePage:
    """Records the CDP calls. `drawing` is set while a screencast runs, as Chrome draws the tab then."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.drawing = asyncio.Event()
        self.context = SimpleNamespace(new_cdp_session=AsyncMock(side_effect=self._session))

    async def _session(self, page):
        async def detach():
            self.calls.append("detach")

        return SimpleNamespace(send=self._send, detach=detach)

    async def _send(self, method, params=None):
        self.calls.append(method)
        if method == "Page.startScreencast":
            self.drawing.set()


async def _settled() -> None:
    async with asyncio.timeout(2):
        while capture._casts:
            await asyncio.sleep(0)


@pytest.fixture(autouse=True)
def soon(monkeypatch):
    monkeypatch.setattr(capture, "STALLED_SECONDS", 0.02)


async def test_a_quick_screenshot_opens_no_cdp_session():
    page = FakePage()

    async with capture.drawn(page):
        pass
    await _settled()

    page.context.new_cdp_session.assert_not_awaited()


async def test_a_stalled_screenshot_gets_a_screencast_that_ends_with_it():
    page = FakePage()

    async with asyncio.timeout(2), capture.drawn(page):
        await page.drawing.wait()
    await _settled()

    assert page.calls == ["Page.startScreencast", "Page.stopScreencast", "detach"]


async def test_a_failed_screenshot_ends_the_screencast_and_keeps_its_error():
    page = FakePage()

    with pytest.raises(RuntimeError, match="no picture"):
        async with asyncio.timeout(2), capture.drawn(page):
            await page.drawing.wait()
            raise RuntimeError("no picture")
    await _settled()

    assert page.calls == ["Page.startScreencast", "Page.stopScreencast", "detach"]


async def test_a_busy_page_does_not_hold_up_the_screenshot():
    page = FakePage()
    never = asyncio.Event()
    asked = asyncio.Event()

    async def hang(_page):
        asked.set()
        await never.wait()
        raise RuntimeError("page closed")

    page.context.new_cdp_session.side_effect = hang

    async with asyncio.timeout(2):
        async with capture.drawn(page):
            await asked.wait()
        never.set()
    await _settled()


async def test_a_tab_without_a_cdp_session_still_reports_its_own_screenshot():
    page = FakePage()
    page.context.new_cdp_session.side_effect = RuntimeError("Target closed")

    async with capture.drawn(page):
        await asyncio.sleep(0.05)
    await _settled()

    assert page.calls == []
