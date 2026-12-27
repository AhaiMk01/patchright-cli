"""How Interaction reads Chrome's events. tests/test_e2e.py::TestLinkClicks checks the same against a real Chrome."""

import asyncio
import time
from unittest.mock import AsyncMock, MagicMock

import pytest

from patchright_cli import interaction
from patchright_cli.interaction import Interaction, Interactions, PlainClick
from tests.ref_helpers import use_link

MAIN = "main-frame"


class Click:
    """A click on a link in the main frame. `emit` sends Chrome's events."""

    def __init__(self, clicks=None, page=None, **options):
        self.clicks = clicks or Interactions()
        self.page = page or MagicMock()
        self.cdp = use_link(self.page, MagicMock(), "http://a.test/")
        self.link = Interaction(self.page, self.clicks, **{"named": False, "new_tab": True, **options})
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


@pytest.mark.parametrize("other", [None, "a click", "keys nothing waits after"])
async def test_a_click_knows_whether_another_one_sent_the_page_elsewhere(other):
    clicks, page = Interactions(), MagicMock()
    first = Click(clicks, page)
    task = await start(first, "newTab")
    leaves = {"frameId": "opener", "disposition": "currentTab"}
    if other == "a click":
        second = Click(clicks, page)
        await second.run(AsyncMock(side_effect=lambda: first.emit("Page.frameRequestedNavigation", **leaves)))
    elif other:
        async with clicks.unwatched(page):
            first.emit("Page.frameRequestedNavigation", **leaves)
    else:
        # Also without any event: Chrome does not announce a step in the history.
        assert first.link.overtaken is False
        first.emit("Page.frameRequestedNavigation", **leaves)
    assert first.link.overtaken is bool(other)
    task.cancel()


@pytest.mark.parametrize("arrived", [True, False])
async def test_a_page_that_goes_on_by_itself_stays_the_clicks_that_led_there(arrived):
    clicks, page = Interactions(), MagicMock()
    first = Click(clicks, page)
    leaves = {"frameId": "opener", "disposition": "currentTab"}
    leave = AsyncMock(side_effect=lambda: first.emit("Page.frameRequestedNavigation", **leaves))
    task = asyncio.create_task(first.run(leave))
    await first.settle()
    async with clicks.unwatched(page):
        pass  # keys that lead nowhere
    if arrived:
        first.emit("Page.frameNavigated", frame={"id": "opener"})
    # Before that, it is the old page that goes elsewhere, because of those keys.
    first.emit("Page.frameRequestedNavigation", **leaves)
    assert first.link.overtaken is not arrived
    task.cancel()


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
    clicks = Interactions()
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
    clicks, page = Interactions(), MagicMock()
    first, second = Click(clicks, page), Click(clicks, page)
    held = await start(first, "currentTab", settles=False)
    waiting = asyncio.create_task(second.run())
    await second.settle()
    second.goes("newTab")
    second.goes("currentTab")
    held.cancel()
    assert await asyncio.wait_for(waiting, 1) is None


async def test_a_click_that_never_ends_holds_up_the_next_one_only_for_a_while(monkeypatch):
    monkeypatch.setattr(interaction, "TURN_SECONDS", 0.05)
    clicks, page = Interactions(), MagicMock()
    forever = asyncio.Event()
    first, second = Click(clicks, page), Click(clicks, page)
    held = asyncio.create_task(first.run(forever.wait))
    await first.settle()
    assert await asyncio.wait_for(second.run(), 1) is None
    held.cancel()


async def test_a_click_that_had_to_wait_still_gets_its_tab(monkeypatch):
    monkeypatch.setattr(interaction, "TURN_SECONDS", 0.05)
    clicks, page = Interactions(), MagicMock()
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
    monkeypatch.setattr(interaction, "TURN_SECONDS", 0.05)
    clicks, page = Interactions(), MagicMock()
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
    monkeypatch.setattr(interaction, "TURN_SECONDS", 0.3)
    clicks, page = Interactions(), MagicMock()
    first, second = Click(clicks, page), Click(clicks, page)
    held = asyncio.create_task(first.run(asyncio.Event().wait))
    await first.settle()
    assert await asyncio.wait_for(second.run(), 0.5) is None
    held.cancel()


async def test_a_popup_after_the_later_click_ended_is_not_the_earlier_ones():
    clicks, page = Interactions(), MagicMock()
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
    assert click.link.tab_was_file
    assert click.clicks.tabs == {}
    assert not click.clicks.opened_from


async def test_a_tab_whose_page_closes_itself_was_no_file(click):
    task = await start(click, "newTab")
    click.target("links")
    click.emit("Target.targetInfoChanged", targetInfo={"targetId": "links", "type": "page", "url": "http://a.test/x"})
    click.emit("Target.targetDestroyed", targetId="links")
    assert await task is None
    assert not click.link.tab_was_file


async def test_a_window_that_had_its_address_from_the_start_was_no_file(click):
    def opens_and_closes():
        click.target("window", url="http://a.test/x", openerId="opener")
        click.emit("Target.targetDestroyed", targetId="window")

    assert await click.run(AsyncMock(side_effect=opens_and_closes)) is None
    assert not click.link.tab_was_file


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
    clicks, page = Interactions(), MagicMock()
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
    clicks, page = Interactions(), MagicMock()
    first, second = Plain(clicks, page), Plain(clicks, page)
    assert await first.run() is None
    sent = first.cdp.send.await_count
    assert await second.link.run(None, AsyncMock(), 5) is None
    assert first.cdp.send.await_count == sent
    assert list(first.cdp.handlers) == ["close"]  # no click listens any more
    first.cdp.detach.assert_not_awaited()


ERROR_PAGE = "chrome-error://chromewebdata/"


class Failing(Plain):
    """A plain click during which requests fail. `heard` holds what it listens to on the page."""

    def __init__(self, page_url="http://a.test/"):
        super().__init__()
        self.heard = {}
        self.page.on = self.heard.__setitem__
        self.page.url = page_url

    def fails(self, frame=None, reason="net::ERR_FAILED", navigation=True):
        request = MagicMock(frame=frame or self.page.main_frame, failure=reason, url="http://dead.test/")
        request.is_navigation_request.return_value = navigation
        self.heard["requestfailed"](request)

    def moves(self, url, frame=None):
        frame = frame or self.page.main_frame
        frame.url = url
        self.heard["framenavigated"](frame)

    async def press(self, *windows, timeout=5, **failure):
        def press():
            self.fails(**failure)
            for window in windows:
                self.window(window)

        task = asyncio.create_task(self.run(AsyncMock(side_effect=press), timeout))
        await self.settle()
        return task


@pytest.fixture
def no_hurry(monkeypatch):
    """A wait for the error page that ends only because something came."""
    monkeypatch.setattr(interaction, "ERROR_PAGE_SECONDS", 3600)


# The limit for a window does not cut the wait short.
@pytest.mark.parametrize("timeout", [5, 0.001])
async def test_a_plain_click_fails_once_the_error_page_is_there(no_hurry, timeout):
    click = Failing()
    task = await click.press(timeout=timeout)
    click.fails(MagicMock())
    click.moves(ERROR_PAGE, MagicMock())
    await asyncio.sleep(0.02)
    assert not task.done()
    click.moves(ERROR_PAGE)
    with pytest.raises(RuntimeError, match="^net::ERR_FAILED at http://dead.test/$"):
        await asyncio.wait_for(task, 1)


@pytest.mark.parametrize("ends", ["another page", "the page closes"])
async def test_a_plain_click_whose_error_page_was_overtaken_succeeds(no_hurry, ends):
    click = Failing()
    task = await click.press()
    click.moves("http://a.test/ok") if ends == "another page" else click.heard["close"](click.page)
    assert await asyncio.wait_for(task, 1) is None


@pytest.mark.parametrize(
    "failure", [{"reason": "net::ERR_ABORTED"}, {"navigation": False}, {"frame": MagicMock()}], ids=str
)
async def test_a_plain_click_waits_for_no_error_page_that_will_not_come(no_hurry, failure):
    assert await asyncio.wait_for(await Failing().press(**failure), 1) is None


async def test_a_plain_click_on_the_error_page_that_fails_again_fails(no_hurry):
    click = Failing(page_url=ERROR_PAGE)
    task = await click.press()
    click.moves(ERROR_PAGE)
    with pytest.raises(RuntimeError, match="ERR_FAILED"):
        await asyncio.wait_for(task, 1)


async def test_a_failure_long_before_the_click_ends_costs_no_wait(monkeypatch):
    """Chrome tried the error page's address again while the click waited for its button."""
    monkeypatch.setattr(interaction, "ERROR_PAGE_SECONDS", 0.2)
    click = Failing(page_url=ERROR_PAGE)

    async def press_late():
        click.fails()
        await asyncio.sleep(0.25)

    started = time.monotonic()
    assert await click.run(press_late) is None
    assert time.monotonic() - started < 0.4


async def test_a_plain_click_that_waits_for_its_window_is_not_blamed_for_what_the_page_does_then():
    click = Failing()
    task = await click.press("window", navigation=False)
    click.fails()
    click.moves(ERROR_PAGE)
    page = MagicMock(wait_for_load_state=AsyncMock())
    click.link.tab_ready(page)
    assert await asyncio.wait_for(task, 1) is page


async def test_a_plain_click_gives_up_on_an_error_page_that_does_not_come(monkeypatch):
    monkeypatch.setattr(interaction, "ERROR_PAGE_SECONDS", 0.01)
    assert await asyncio.wait_for(await Failing().press(), 1) is None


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
    clicks, page = Interactions(), MagicMock()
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
    clicks, page = Interactions(), MagicMock()
    cdp = use_link(page, MagicMock(), "http://a.test/")

    async def attach(_target):
        await asyncio.sleep(0)  # as long as it takes the second click to ask too
        return cdp

    page.context.new_cdp_session.side_effect = attach
    first, second = await asyncio.gather(clicks.discovery(page), clicks.discovery(page))
    assert first == second == (cdp, "opener")
    page.context.new_cdp_session.assert_awaited_once()


async def test_a_discovery_session_that_ended_is_made_again():
    clicks, page = Interactions(), MagicMock()
    ended = use_link(page, MagicMock(), "http://a.test/")
    await clicks.discovery(page)
    ended.emit("close")
    fresh = use_link(page, MagicMock(), "http://a.test/")
    assert await clicks.discovery(page) == (fresh, "opener")
