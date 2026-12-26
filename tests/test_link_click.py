"""How LinkClick reads Chrome's events. tests/test_e2e.py::TestLinkClicks checks the same against a real Chrome."""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from patchright_cli import link_click
from patchright_cli.link_click import LinkClick
from tests.ref_helpers import use_link

MAIN = "main-frame"


class Click:
    """A click on a link in the main frame. `emit` sends Chrome's events."""

    def __init__(self, claims=None):
        self.page = MagicMock()
        self.cdp = use_link(self.page, MagicMock(), "http://a.test/")
        self.link = LinkClick(self.page, {} if claims is None else claims, named=False)
        self.emit = self.cdp.emit

    async def settle(self):
        for _ in range(10):
            await asyncio.sleep(0)

    def goes(self, disposition):
        self.emit("Page.frameRequestedNavigation", frameId=MAIN, disposition=disposition)

    def target(self, target_id, url="", **info):
        self.emit("Target.targetCreated", targetInfo={"targetId": target_id, "type": "page", "url": url, **info})


@pytest.fixture
def click():
    return Click()


async def start(click, disposition, timeout=5):
    """Run the click, with Chrome announcing `disposition` while the mouse button goes down."""
    task = asyncio.create_task(
        click.link.run(MagicMock(parent_frame=None), AsyncMock(side_effect=lambda: click.goes(disposition)), timeout)
    )
    await click.settle()
    assert not task.done()
    return task


async def test_a_click_the_page_cancelled_ends_at_once(click):
    assert await click.link.run(MagicMock(parent_frame=None), AsyncMock(), 5) is None


async def test_the_old_pages_end_of_loading_does_not_end_the_wait(click):
    task = await start(click, "currentTab")
    click.emit("Page.frameStoppedLoading", frameId=MAIN)
    await click.settle()
    assert not task.done()
    click.emit("Page.frameStartedLoading", frameId=MAIN)
    click.emit("Page.frameStoppedLoading", frameId=MAIN)
    assert await task is None


async def test_another_frames_loading_does_not_end_the_wait(click):
    task = await start(click, "currentTab")
    click.emit("Page.frameStartedLoading", frameId="ad")
    click.emit("Page.frameStoppedLoading", frameId="ad")
    await click.settle()
    assert not task.done()
    task.cancel()


async def test_staying_on_a_page_that_asks_ends_the_wait(click):
    task = await start(click, "currentTab")
    click.emit("Page.javascriptDialogClosed", result=False)
    assert await task is None


async def test_a_tab_someone_else_opens_is_not_the_links(click):
    task = await start(click, "newTab")
    click.target("daemons", url="about:blank")
    click.target("popup", openerId="another page")
    click.target("links")
    assert click.link._claims == {"links": click.link}
    page = MagicMock(wait_for_load_state=AsyncMock())
    click.link.tab_ready(page)
    assert await task is page


async def test_a_modifier_click_waits_until_the_one_before_it_has_its_tab():
    claims, turn = {}, asyncio.Lock()
    clicks = [Click(claims), Click(claims)]
    tasks = [
        asyncio.create_task(
            click.link.run(
                MagicMock(parent_frame=None), AsyncMock(side_effect=lambda c=click: c.goes("newTab")), 5, [turn]
            )
        )
        for click in clicks
    ]
    for target_id in ("one", "two"):
        await clicks[0].settle()
        for click in clicks:
            click.target(target_id)
    assert claims == {"one": clicks[0].link, "two": clicks[1].link}
    for task in tasks:
        task.cancel()


async def test_a_tab_that_closes_before_its_page_arrives_ends_the_wait(click):
    task = await start(click, "newTab")
    click.target("links")
    click.emit("Target.targetDestroyed", targetId="links")
    assert await task is None
    assert click.link._claims == {}


@pytest.mark.parametrize("disposition", ["currentTab", "newTab"])
async def test_no_answer_in_time_is_an_error(click, disposition):
    with pytest.raises(TimeoutError):
        await click.link.run(MagicMock(parent_frame=None), AsyncMock(side_effect=lambda: click.goes(disposition)), 0.01)
    click.page.remove_listener.assert_called()


async def test_a_page_that_answered_but_still_loads_is_no_error(click):
    def leave():
        click.goes("currentTab")
        click.emit("Page.frameNavigated", frame={"id": MAIN})

    assert await click.link.run(MagicMock(parent_frame=None), AsyncMock(side_effect=leave), 0.01) is None


async def test_another_frames_page_is_no_answer(click):
    def leave():
        click.goes("currentTab")
        click.emit("Page.frameNavigated", frame={"id": "ad"})

    with pytest.raises(TimeoutError):
        await click.link.run(MagicMock(parent_frame=None), AsyncMock(side_effect=leave), 0.01)


async def test_a_popup_opened_after_the_click_settled_belongs_to_another_click(click):
    task = await start(click, "newTab")
    click.target("links")
    click.target("later", openerId="opener")
    assert click.link._claims == {"links": click.link}
    task.cancel()


@pytest.mark.parametrize("ends", ["timeout", "cancel", "download"])
async def test_a_tab_that_never_becomes_a_page_is_forgotten(click, monkeypatch, ends):
    monkeypatch.setattr(link_click, "LATE_TAB_SECONDS", 0.05)
    task = await start(click, "newTab", timeout=0.02 if ends == "timeout" else 5)
    click.target("links")
    if ends == "cancel":
        task.cancel()
    elif ends == "download":
        click.link._on_download(MagicMock())
    await asyncio.wait([task])
    assert click.link._claims == {"links": click.link}
    await asyncio.sleep(0.1)
    assert click.link._claims == {}
