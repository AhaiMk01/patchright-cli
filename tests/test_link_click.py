"""How LinkClick reads Chrome's events. tests/test_e2e.py::TestLinkClicks checks the same against a real Chrome."""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from patchright_cli import link_click
from patchright_cli.link_click import LinkClick, LinkClicks, PlainClick
from tests.ref_helpers import use_link

MAIN = "main-frame"


class Click:
    """A click on a link in the main frame. `emit` sends Chrome's events."""

    def __init__(self, clicks=None, page=None, **options):
        self.clicks = clicks or LinkClicks()
        self.page = page or MagicMock()
        self.cdp = use_link(self.page, MagicMock(), "http://a.test/")
        self.link = LinkClick(self.page, self.clicks, **{"named": False, "new_tab": True, **options})
        self.emit = self.cdp.emit

    def run(self, click=None, timeout=5):
        # Clicks on one page each get their own CDP session.
        self.page.context.new_cdp_session = AsyncMock(return_value=self.cdp)
        return self.link.run(MagicMock(parent_frame=None), click or AsyncMock(), timeout)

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


async def start(click, disposition, timeout=5, settles=True):
    """Run the click, with Chrome announcing `disposition` while the mouse button goes down."""
    if not settles:
        click.cdp.send.side_effect = never_evaluates
    task = asyncio.create_task(click.run(AsyncMock(side_effect=lambda: click.goes(disposition)), timeout))
    await click.settle()
    assert not task.done()
    return task


async def never_evaluates(method, *_):
    if method == "Runtime.evaluate":
        await asyncio.Event().wait()
    return {"targetInfo": {"targetId": "opener"}}


async def test_a_click_the_page_cancelled_ends_at_once(click):
    assert await click.run() is None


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
    assert click.clicks.tabs == {"links": click.link}
    page = MagicMock(wait_for_load_state=AsyncMock())
    click.link.tab_ready(page)
    assert await task is page


async def test_modifier_clicks_get_their_tabs_one_after_the_other():
    clicks = LinkClicks()
    first, second = Click(clicks), Click(clicks)
    tasks = [await start(first, "newTab"), await start(second, "newTab")]
    for tab in ("one", "two"):
        for click in (first, second):
            click.target(tab)
        await first.settle()
    assert clicks.tabs == {"one": first.link, "two": second.link}
    for task in tasks:
        task.cancel()


async def test_a_waiting_click_does_not_hear_the_one_before_it():
    clicks, page = LinkClicks(), MagicMock()
    first, second = Click(clicks, page), Click(clicks, page)
    held = await start(first, "currentTab", settles=False)
    waiting = asyncio.create_task(second.run())
    await second.settle()
    second.goes("newTab")
    second.goes("currentTab")
    held.cancel()
    assert await asyncio.wait_for(waiting, 1) is None


async def test_a_click_that_never_ends_holds_up_the_next_one_only_for_a_while(monkeypatch):
    monkeypatch.setattr(link_click, "TURN_SECONDS", 0.05)
    clicks, page = LinkClicks(), MagicMock()
    forever = asyncio.Event()
    first, second = Click(clicks, page), Click(clicks, page)
    held = asyncio.create_task(first.run(forever.wait))
    await first.settle()
    assert await asyncio.wait_for(second.run(), 1) is None
    held.cancel()


async def test_a_click_that_had_to_wait_still_gets_its_tab(monkeypatch):
    monkeypatch.setattr(link_click, "TURN_SECONDS", 0.05)
    clicks, page = LinkClicks(), MagicMock()
    uncovered = asyncio.Event()
    first, second = Click(clicks, page), Click(clicks, page)
    waiting = asyncio.create_task(first.run(uncovered.wait))
    await first.settle()
    await second.run()
    first.goes("newTab")
    first.target("links")
    uncovered.set()
    await first.settle()
    assert clicks.tabs == {"links": first.link}
    waiting.cancel()


async def test_a_click_that_had_to_wait_is_then_the_last_one(monkeypatch):
    monkeypatch.setattr(link_click, "TURN_SECONDS", 0.05)
    clicks, page = LinkClicks(), MagicMock()
    uncovered = asyncio.Event()
    first, second = Click(clicks, page), Click(clicks, page)
    waiting = asyncio.create_task(first.run(uncovered.wait))
    await first.settle()
    await second.run()
    first.goes("currentTab")
    uncovered.set()
    await first.settle()
    first.target("scripts", openerId="opener")
    assert clicks.tabs == {"scripts": first.link}
    waiting.cancel()


async def test_two_turns_held_by_one_click_cost_the_next_one_no_more_than_one(monkeypatch):
    monkeypatch.setattr(link_click, "TURN_SECONDS", 0.3)
    clicks, page = LinkClicks(), MagicMock()
    first, second = Click(clicks, page), Click(clicks, page)
    held = asyncio.create_task(first.run(asyncio.Event().wait))
    await first.settle()
    assert await asyncio.wait_for(second.run(), 0.5) is None
    held.cancel()


async def test_a_popup_after_the_later_click_ended_is_not_the_earlier_ones():
    clicks, page = LinkClicks(), MagicMock()
    first, second = Click(clicks, page), Click(clicks, page)
    waiting = await start(first, "currentTab")
    await second.run()
    first.target("seconds", openerId="opener")
    assert clicks.tabs == {}
    waiting.cancel()


async def test_a_tab_that_closes_before_its_page_arrives_ends_the_wait(click):
    task = await start(click, "newTab")
    click.target("links")
    click.emit("Target.targetDestroyed", targetId="links")
    assert await task is None
    assert click.link.tab_closed
    assert click.clicks.tabs == {}
    assert not click.clicks.opened_from


async def test_a_tab_that_closes_after_its_page_arrived_did_not_close_at_once(click):
    task = await start(click, "newTab")
    click.target("links")
    loading = asyncio.Event()
    click.link.tab_ready(MagicMock(wait_for_load_state=loading.wait))
    click.emit("Target.targetDestroyed", targetId="links")
    loading.set()
    await task
    assert not click.link.tab_closed


@pytest.mark.parametrize("disposition", ["currentTab", "newTab"])
async def test_no_answer_in_time_is_an_error(click, disposition):
    with pytest.raises(TimeoutError):
        await click.run(AsyncMock(side_effect=lambda: click.goes(disposition)), 0.01)
    click.page.remove_listener.assert_called()


async def test_a_page_that_answered_but_still_loads_is_no_error(click):
    def leave():
        click.goes("currentTab")
        click.emit("Page.frameNavigated", frame={"id": MAIN})

    assert await click.run(AsyncMock(side_effect=leave), 0.01) is None


async def test_another_frames_page_is_no_answer(click):
    def leave():
        click.goes("currentTab")
        click.emit("Page.frameNavigated", frame={"id": "ad"})

    with pytest.raises(TimeoutError):
        await click.run(AsyncMock(side_effect=leave), 0.01)


async def test_a_popup_belongs_to_the_last_click_on_its_page():
    clicks, page = LinkClicks(), MagicMock()
    first, second = Click(clicks, page), Click(clicks, page)
    tasks = [await start(first, "currentTab")]
    first.target("early", openerId="opener")
    tasks.append(await start(second, "currentTab"))
    for click in (first, second):
        click.target("later", openerId="opener")
    assert clicks.tabs == {"early": first.link, "later": second.link}
    for task in tasks:
        task.cancel()


@pytest.mark.parametrize(("named", "late"), [(True, {"links"}), (False, set())])
@pytest.mark.parametrize("ends", ["timeout", "cancel", "download"])
async def test_a_click_that_gives_up_on_a_tab_leaves_only_a_named_tabs_id(monkeypatch, named, late, ends):
    click = Click(named=named)
    task = await start(click, "newTab", timeout=3600)
    click.target("links")
    if ends == "timeout":
        # Move the loop's clock past the limit, so the machine's speed does not decide when time is up.
        loop = asyncio.get_running_loop()
        clock = loop.time
        monkeypatch.setattr(loop, "time", lambda: clock() + 3601)
    elif ends == "cancel":
        task.cancel()
    elif ends == "download":
        click.link._on_download(MagicMock())
    await asyncio.wait([task])
    if ends == "timeout":
        assert isinstance(task.exception(), TimeoutError)
    assert click.clicks.tabs == {}
    assert click.clicks.late == late
    assert click.clicks.take_tab("links") == (None, True if named else None)
    # Where it came from is kept until the tab arrives, or the next new page shows that it is gone.
    assert click.clicks.opened_from.pop("links") is click.link.page
    assert not click.clicks.expects_tabs


class Plain(Click):
    """A click that follows no link."""

    def __init__(self, clicks=None, page=None):
        super().__init__(clicks, page)
        self.link = PlainClick(self.page, self.clicks)

    def window(self, target_id="window", opener="opener"):
        self.target(target_id, openerId=opener)


async def pressed(click, *windows, timeout=5):
    """Run the click, with `windows` opening while the mouse button goes down."""

    def press():
        for window in windows:
            click.window(window)

    task = asyncio.create_task(click.run(AsyncMock(side_effect=press), timeout))
    await click.settle()
    return task


async def test_a_plain_click_that_opens_nothing_waits_for_nothing_and_listens_on_one_session():
    clicks, page = LinkClicks(), MagicMock()
    first, second = Plain(clicks, page), Plain(clicks, page)
    assert await first.run() is None
    sent = first.cdp.send.await_count
    assert await second.link.run(None, AsyncMock(), 5) is None
    assert first.cdp.send.await_count == sent
    assert list(first.cdp.handlers) == ["close"]  # no click listens any more
    first.cdp.detach.assert_not_awaited()


async def pressed_and_failed(click, *requests):
    """Run the click, with `requests` failing meanwhile: (frame, reason, whether it is a navigation)."""
    heard = {}
    click.page.on = heard.__setitem__

    def press():
        for frame, reason, navigation in requests:
            heard["requestfailed"](
                MagicMock(frame=frame, failure=reason, **{"is_navigation_request.return_value": navigation})
            )

    task = asyncio.create_task(click.run(AsyncMock(side_effect=press)))
    await click.settle()
    return task, heard


@pytest.mark.parametrize("ends", ["the error page", "the page closes"])
async def test_a_plain_click_whose_navigation_failed_waits_for_the_error_page(monkeypatch, ends):
    monkeypatch.setattr(link_click, "ERROR_PAGE_SECONDS", 3600)
    click = Plain()
    main, iframe = click.page.main_frame, MagicMock()
    task, heard = await pressed_and_failed(click, (main, "net::ERR_FAILED", True), (iframe, "net::ERR_FAILED", True))
    heard["framenavigated"](iframe)
    await click.settle()
    assert not task.done()
    heard["close"](click.page) if ends == "the page closes" else heard["framenavigated"](main)
    assert await asyncio.wait_for(task, 1) is None


async def test_a_plain_click_waits_for_no_error_page_that_will_not_come(monkeypatch):
    monkeypatch.setattr(link_click, "ERROR_PAGE_SECONDS", 3600)
    click = Plain()
    main = click.page.main_frame
    task, _ = await pressed_and_failed(
        click,
        (main, "net::ERR_ABORTED", True),
        (main, "net::ERR_FAILED", False),
        (MagicMock(), "net::ERR_FAILED", True),
    )
    assert await asyncio.wait_for(task, 1) is None


async def test_a_plain_click_gives_up_on_an_error_page_that_does_not_come(monkeypatch):
    monkeypatch.setattr(link_click, "ERROR_PAGE_SECONDS", 0.01)
    click = Plain()
    task, _ = await pressed_and_failed(click, (click.page.main_frame, "net::ERR_FAILED", True))
    assert await asyncio.wait_for(task, 1) is None


async def test_a_plain_click_waits_for_its_window_and_claims_no_ownership():
    click = Plain()
    task = await pressed(click, "window")
    assert not task.done()
    # None: the Session goes by the opener, as for a window nobody waits for.
    assert click.clicks.take_tab("window") == (click.link, None)
    page = MagicMock(wait_for_load_state=AsyncMock())
    click.link.tab_ready(page)
    assert await task is page


async def test_a_plain_click_takes_no_window_that_opens_after_it_or_from_another_page():
    click = Plain()
    pressing = asyncio.Event()
    task = asyncio.create_task(click.run(pressing.wait))
    await click.settle()
    click.window("another pages", opener="another page")
    click.target("the daemons", url="about:blank")
    pressing.set()
    assert await task is None
    assert click.clicks.tabs == {}

    other = Plain()
    task = await pressed(other, "its own")
    other.window("a later one")
    assert list(other.clicks.tabs) == ["its own"]
    task.cancel()


async def test_a_plain_clicks_window_that_never_arrives_leaves_nothing_behind():
    click = Plain()
    task = await pressed(click, "window", timeout=0.01)
    with pytest.raises(TimeoutError):
        await task
    assert click.clicks.tabs == {} and click.clicks.late == set()


async def test_a_waiting_link_click_does_not_take_a_plain_clicks_window():
    clicks, page = LinkClicks(), MagicMock()
    link, plain = Click(clicks, page), Plain(clicks, page)
    waiting = await start(link, "currentTab")
    handlers = dict(link.cdp.handlers)
    task = await pressed(plain, "window")
    handlers["Target.targetCreated"]({"targetInfo": {"targetId": "window", "type": "page", "openerId": "opener"}})
    assert clicks.tabs == {"window": plain.link}
    waiting.cancel()
    task.cancel()


@pytest.mark.parametrize("step", ["attach", "Target.getTargetInfo", "Target.setDiscoverTargets"])
async def test_a_plain_click_goes_ahead_when_its_window_cannot_be_watched(step):
    click = Plain()

    async def send(method, *_):
        if method == step:
            raise RuntimeError("refused")
        return {"targetInfo": {"targetId": "opener"}}

    click.cdp.send.side_effect = send
    pressed_it = AsyncMock()
    opening = click.run(pressed_it)
    if step == "attach":
        click.page.context.new_cdp_session.side_effect = RuntimeError("refused")

    assert await opening is None
    pressed_it.assert_awaited_once()
    await asyncio.sleep(0)
    # The session that was half set up is gone, and the next click tries again.
    assert click.cdp.detach.await_count == (0 if step == "attach" else 1)
    attaches = click.page.context.new_cdp_session.await_count
    assert await click.link.run(None, AsyncMock(), 5) is None
    assert click.page.context.new_cdp_session.await_count == attaches + 1


async def test_two_first_clicks_at_once_make_one_discovery_session():
    clicks, page = LinkClicks(), MagicMock()
    cdp = use_link(page, MagicMock(), "http://a.test/")

    async def attach(_target):
        await asyncio.sleep(0)  # as long as it takes the second click to ask too
        return cdp

    page.context.new_cdp_session.side_effect = attach
    first, second = await asyncio.gather(clicks.discovery(page), clicks.discovery(page))
    assert first == second == (cdp, "opener")
    page.context.new_cdp_session.assert_awaited_once()


async def test_a_discovery_session_that_ended_is_made_again():
    clicks, page = LinkClicks(), MagicMock()
    ended = use_link(page, MagicMock(), "http://a.test/")
    await clicks.discovery(page)
    ended.emit("close")
    fresh = use_link(page, MagicMock(), "http://a.test/")
    assert await clicks.discovery(page) == (fresh, "opener")
