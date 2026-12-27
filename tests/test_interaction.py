"""How Interaction reads Chrome's events. TestLinkClicks and TestErrorPage in tests/test_e2e.py use a real Chrome."""

import ast
import asyncio
import gc
import inspect
import time
import weakref
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from patchright._impl._frame import Frame
from pyee import EventEmitter

from patchright_cli import daemon, interaction
from patchright_cli.interaction import End, FrameLoads, Interaction, Interactions, PlainClick
from tests.ref_helpers import FakeCdp, use_link

MAIN = "opener"  # the id of the main frame is the one that FakeCdp gives as its target


class Click:
    """A click on a link in the main frame. `emit` sends Chrome's events."""

    def __init__(self, clicks=None, page=None, **options):
        self.clicks = clicks or Interactions()
        self.page = page or MagicMock()
        # Every click on a page hears Chrome through the page's one CDP session.
        self.cdp = getattr(self.page, "cdp", None)
        if not isinstance(self.cdp, FakeCdp):
            self.cdp = self.page.cdp = use_link(self.page, MagicMock(), "http://a.test/")
        self.link = Interaction(self.page, self.clicks, **{"named": False, "new_tab": True, **options})
        self.emit = self.cdp.emit

    def run(self, click=None, timeout=5):
        return self.link.run(MagicMock(parent_frame=None), click or AsyncMock(), timeout)

    async def settle(self):
        for _ in range(10):
            await asyncio.sleep(0)

    def goes(self, disposition):
        self.emit("Page.frameRequestedNavigation", frameId=MAIN, disposition=disposition, url="http://a.test/")

    def starts(self, frame_id=MAIN, loader="next"):
        """Chrome's own process starts a navigation. One from before the event with the loader id names none."""
        if loader is not None:
            kind = {"url": "http://a.test/next", "navigationType": "differentDocument"}
            self.emit("Page.frameStartedNavigating", frameId=frame_id, loaderId=loader, **kind)
        self.emit("Page.frameStartedLoading", frameId=frame_id)

    def arrives(self, frame_id=MAIN, loader="next", **frame):
        self.emit("Page.frameNavigated", frame={"id": frame_id, "loaderId": loader, **frame})

    def stops(self, frame_id=MAIN):
        self.emit("Page.frameStoppedLoading", frameId=frame_id)

    def target(self, target_id, url="", **info):
        self.emit("Target.targetCreated", targetInfo={"targetId": target_id, "type": "page", "url": url, **info})


@pytest.fixture
def click():
    return Click()


async def start(click, disposition, timeout=5, settles=True):
    """Run the click, with Chrome announcing `disposition` while the mouse button goes down."""
    if not settles:
        click.cdp.send.side_effect = leaves_one_evaluation_unanswered()
    task = asyncio.create_task(click.run(AsyncMock(side_effect=lambda: click.goes(disposition)), timeout))
    await click.settle()
    assert not task.done()
    return task


def leaves_one_evaluation_unanswered():
    unanswered = ["Runtime.evaluate"]

    async def send(method, *_):
        if method in unanswered:
            unanswered.remove(method)
            await asyncio.Event().wait()
        return {"targetInfo": {"targetId": "opener"}}

    return send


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


async def test_a_file_ends_the_wait_when_chrome_reported_its_loading_before_its_request(click):
    """The two events come from different processes. A file brings no page, so no more events follow."""

    def leave():
        click.emit("Page.frameStartedLoading", frameId=MAIN)
        click.goes("currentTab")
        click.emit("Page.frameStoppedLoading", frameId=MAIN)

    task = asyncio.create_task(click.run(AsyncMock(side_effect=leave)))
    await click.settle()
    assert not task.done()
    click.emit("Page.downloadWillBegin", frameId="another frame")
    await click.settle()
    assert not task.done()
    click.emit("Page.downloadWillBegin", frameId=MAIN)
    assert await asyncio.wait_for(task, 1) is None


async def test_a_file_saved_by_a_page_that_leaves_does_not_end_the_wait_for_the_next_one(click):
    """`<a download>` with a script that goes elsewhere: the file is not where the page goes."""
    task = await start(click, "currentTab")
    click.emit("Page.frameStartedLoading", frameId=MAIN)
    click.emit("Page.downloadWillBegin", frameId=MAIN)
    await click.settle()
    assert not task.done()
    click.emit("Page.frameStoppedLoading", frameId=MAIN)
    assert await asyncio.wait_for(task, 1) is None


@pytest.fixture(params=["next", None], ids=["loader id", "old Chrome"])
def loader(request):
    """The id that `frameStartedNavigating` gives the next document. Chrome did not always send that event."""
    return request.param


@pytest.mark.parametrize("ends", ["a page", "Chrome's error page", "no page"])
async def test_a_navigation_ends_once_its_frame_stops_loading(click, loader, ends):
    task = await start(click, "currentTab")
    click.stops()  # the page before it
    click.starts(loader=loader)
    if ends != "no page":
        click.arrives(**({"unreachableUrl": "http://a.test/next"} if ends == "Chrome's error page" else {}))
    await click.settle()
    assert not task.done()
    click.stops()
    assert await asyncio.wait_for(task, 1) is None
    assert click.link.unreachable == ("http://a.test/next" if ends == "Chrome's error page" else None)


def ends_after(loader, *events) -> list[str | None]:
    """How the navigations of a frame ended that began while Chrome sent `events`. None is under way."""
    loads, seen = FrameLoads(), []

    def goes_to(loader_id):
        if loader:
            loads.on_started_navigating(
                {"frameId": MAIN, "loaderId": loader_id, "url": "http://a.test/", "navigationType": "differentDocument"}
            )
        loads.on_started_loading(MAIN)

    chrome = {
        "asks": lambda: loads.ask(MAIN),
        "starts": lambda: goes_to("next"),
        "history": lambda: goes_to("back"),
        "page": lambda: loads.on_navigated({"id": MAIN, "loaderId": "next"}, main=False),
        "error": lambda: loads.on_navigated(
            {"id": MAIN, "loaderId": "next", "unreachableUrl": "http://a/"}, main=False
        ),
        "other page": lambda: loads.on_navigated({"id": MAIN, "loaderId": "other"}, main=False),
        "parent": lambda: loads.on_navigated({"id": "parent", "loaderId": "parents"}, main=True),
        "stops": lambda: loads.on_stopped_loading(MAIN),
        "file": lambda: loads.on_file(MAIN),
        "stays": loads.on_stay,
        "removed": lambda: loads.finish(MAIN, End.GONE),
    }
    for event in events:
        chrome[event]()
        if (load := loads.going.get(MAIN)) is not None and load not in seen:
            seen.append(load)
    return [load.end.name if load.end else None for load in seen]


@pytest.mark.parametrize(
    ("events", "ends"),
    [
        (["asks", "stops"], [None]),
        (["asks", "starts", "page"], [None]),
        (["asks", "starts", "page", "stops", "removed"], ["PAGE"]),
        (["asks", "starts", "error", "stops"], ["ERROR_PAGE"]),
        (["asks", "starts", "stops", "file"], ["NO_PAGE"]),
        (["asks", "file"], ["NO_PAGE"]),
        (["asks", "starts", "file"], [None]),
        (["asks", "stays"], ["NO_PAGE"]),
        (["asks", "starts", "asks", "stops"], ["OVERTAKEN", None]),
        (["asks", "starts", "parent"], ["GONE"]),
        (["asks", "starts", "removed"], ["GONE"]),
        (["starts", "page", "stops"], []),
    ],
    ids=str,
)
def test_a_navigation_ends_once_and_says_how(loader, events, ends):
    assert ends_after(loader, *events) == ends


def test_the_loader_id_tells_a_navigation_from_the_next_one_in_its_frame():
    assert ends_after("next", "asks", "starts", "history", "stops") == ["OVERTAKEN", "NO_PAGE"]
    assert ends_after("next", "asks", "starts", "other page", "stops") == ["NO_PAGE"]


async def test_a_page_that_changes_its_own_address_meanwhile_does_not_end_the_wait(click, loader):
    task = await start(click, "currentTab")
    click.starts(loader=loader)
    click.emit("Page.frameStartedLoading", frameId=MAIN)
    click.emit("Page.navigatedWithinDocument", frameId=MAIN, url="http://a.test/#state", navigationType="historyApi")
    await click.settle()
    assert not task.done()
    click.arrives()
    click.stops()
    assert await asyncio.wait_for(task, 1) is None


async def test_a_frame_that_sets_off_again_is_waited_for_until_the_last_page(click, loader):
    task = await start(click, "currentTab")
    click.starts(loader=loader)
    click.goes("currentTab")
    click.stops()  # Chrome gave up the first one
    await click.settle()
    assert not task.done()
    click.starts(loader=loader and "last")
    click.arrives(loader="last")
    await click.settle()
    assert not task.done()
    click.stops()
    assert await asyncio.wait_for(task, 1) is None


async def test_a_frame_that_comes_back_to_the_pages_process_holds_up_no_input(click):
    """Its loading starts in the process that it leaves, whose events do not come here. The page and its end do."""

    def leave():
        click.emit("Page.frameRequestedNavigation", frameId="returns", disposition="currentTab")
        click.arrives("returns")
        click.stops("returns")

    assert await asyncio.wait_for(click.run(AsyncMock(side_effect=leave)), 1) is None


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
        left = asyncio.Event()

        async def leave():
            first.emit("Page.frameRequestedNavigation", **leaves)
            left.set()

        overtaking = asyncio.create_task(second.run(leave))
        await left.wait()
        overtaking.cancel()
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
        first.arrives()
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


async def test_another_clicks_tab_casts_no_doubt_on_whose_the_first_one_is():
    clicks = Interactions()
    first, second = Click(clicks), Click(clicks)
    tasks = [await start(first, "newTab"), await start(second, "newTab")]
    came = {"userTypedURL": "http://a.test/", "url": "http://a.test/"}
    for tab, certain in [("one", True), ("two", True), ("someone else's", False)]:
        for click in (first, second):
            click.target(tab)
        await first.settle()
        assert clicks.opened_from["one"].is_certain("one", came) is certain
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


async def test_the_next_page_takes_the_frames_of_the_one_before_with_it(click):
    """A form sent to a hidden frame, and then the page leaves: Chrome may say no more about that frame."""

    def leave():
        click.emit("Page.frameRequestedNavigation", frameId="hidden", disposition="currentTab")
        click.emit("Page.frameStartedLoading", frameId="hidden")
        click.goes("currentTab")

    task = asyncio.create_task(click.run(AsyncMock(side_effect=leave)))
    await click.settle()
    click.emit("Page.frameStartedLoading", frameId=MAIN)
    click.arrives()
    await click.settle()
    assert not task.done()  # the page itself still loads
    click.emit("Page.frameStoppedLoading", frameId=MAIN)
    assert await asyncio.wait_for(task, 1) is None


def an_ad_hangs(click):
    click.emit("Page.frameRequestedNavigation", frameId="ad", disposition="currentTab")
    click.emit("Page.frameStartedLoading", frameId="ad")


@pytest.mark.parametrize("timeout", [0.01, 5])
async def test_another_frame_that_does_not_answer_fails_no_input(click, monkeypatch, timeout):
    monkeypatch.setattr(interaction, "OTHER_FRAMES_SECONDS", 0.05, raising=False)
    act = AsyncMock(side_effect=lambda: an_ad_hangs(click))
    assert await asyncio.wait_for(click.run(act, timeout), 1) is None


async def test_the_limit_for_other_frames_does_not_cut_the_pages_own_wait_short(click, monkeypatch):
    monkeypatch.setattr(interaction, "OTHER_FRAMES_SECONDS", 0.01, raising=False)

    def leave():
        an_ad_hangs(click)
        click.goes("currentTab")

    task = asyncio.create_task(click.run(AsyncMock(side_effect=leave)))
    await asyncio.sleep(0.05)
    assert not task.done()
    click.emit("Page.frameStartedLoading", frameId=MAIN)
    click.emit("Page.frameStoppedLoading", frameId=MAIN)
    assert await asyncio.wait_for(task, 1) is None


@pytest.mark.parametrize("answers", [True, False])
async def test_the_frame_it_acted_in_is_no_other_frame(click, monkeypatch, answers):
    """One that shares the page's process, for which Chrome gives no id. Its request says which it is."""
    monkeypatch.setattr(interaction, "OTHER_FRAMES_SECONDS", 0.01, raising=False)
    goes_to, asked = Goes(click.clicks), []
    frame = in_an_iframe(click)

    def leave():
        click.emit("Page.frameRequestedNavigation", frameId="inner", disposition="currentTab")
        asked.append(goes_to.asks(frame))

    task = asyncio.create_task(click.link.run(frame, AsyncMock(side_effect=leave), 5 if answers else 0.05))
    if answers:
        await asyncio.sleep(0.05)
        assert not task.done()
        goes_to.answers(asked[0])
        goes_to.arrives(frame, "http://a.test/next")
        assert await asyncio.wait_for(task, 1) is None
        frame.wait_for_load_state.assert_awaited_once()
    else:
        with pytest.raises(TimeoutError):
            await task


def in_an_iframe(click):
    """An iframe of the click's page that shares its process, so that Chrome gives no id for it."""
    page, attach = click.page, click.page.context.new_cdp_session

    async def only_for_the_page(target):
        if target is not page:
            raise RuntimeError("no process of its own")
        return await attach(target)

    page.context.new_cdp_session = only_for_the_page
    return MagicMock(page=page, parent_frame=page.main_frame, wait_for_load_state=AsyncMock())


async def test_the_frame_it_acted_in_fails_it_when_its_second_page_does_not_answer(click, monkeypatch):
    monkeypatch.setattr(interaction, "OTHER_FRAMES_SECONDS", 0.01)
    goes_to, frame = Goes(click.clicks), in_an_iframe(click)
    leaves = {"frameId": "inner", "disposition": "currentTab"}

    def leave():
        click.emit("Page.frameRequestedNavigation", **leaves)
        goes_to.answers(goes_to.asks(frame))
        goes_to.arrives(frame, "http://a.test/leads")
        click.emit("Page.frameRequestedNavigation", **leaves)
        goes_to.asks(frame)

    with pytest.raises(TimeoutError):
        await click.link.run(frame, AsyncMock(side_effect=leave), 0.05)


async def test_a_frame_that_went_with_its_page_fails_nothing_while_the_next_page_loads(click):
    goes_to, frame = Goes(click.clicks), in_an_iframe(click)

    def leave():
        click.emit("Page.frameRequestedNavigation", frameId="inner", disposition="currentTab")
        goes_to.asks(frame)
        click.goes("currentTab")
        click.emit("Page.frameStartedLoading", frameId=MAIN)
        click.arrives()

    assert await click.link.run(frame, AsyncMock(side_effect=leave), 0.05) is None


async def test_the_frame_it_acted_in_is_waited_for_when_its_request_comes_late(click, monkeypatch):
    monkeypatch.setattr(interaction, "OTHER_FRAMES_SECONDS", 0.05)
    goes_to, frame = Goes(click.clicks), in_an_iframe(click)
    leave = AsyncMock(
        side_effect=lambda: click.emit("Page.frameRequestedNavigation", frameId="inner", disposition="currentTab")
    )
    task = asyncio.create_task(click.link.run(frame, leave, 5))
    await click.settle()
    request = goes_to.asks(frame)
    await asyncio.sleep(0.1)
    assert not task.done()
    goes_to.answers(request)
    goes_to.arrives(frame, "http://a.test/next")
    assert await asyncio.wait_for(task, 1) is None


@pytest.mark.parametrize("own", [True, False])
async def test_a_frame_that_moves_to_another_process_is_waited_for_like_any_other(click, monkeypatch, own):
    """Without a limit when it is the one acted in, and only for a while when it is not."""
    monkeypatch.setattr(interaction, "OTHER_FRAMES_SECONDS", 0.03)
    frame, loaded = in_an_iframe(click), asyncio.Event()
    moves = frame if own else MagicMock()
    moves.wait_for_load_state = loaded.wait

    def leave():
        click.emit("Page.frameRequestedNavigation", frameId="moves", disposition="currentTab")
        click.link._on_moved(moves)
        click.emit("Page.frameDetached", frameId="moves", reason="swap")

    task = asyncio.create_task(click.link.run(frame, AsyncMock(side_effect=leave), 5))
    await asyncio.sleep(0.01)
    assert not task.done()
    await asyncio.sleep(0.1)
    assert task.done() is not own
    loaded.set()
    assert await asyncio.wait_for(task, 1) is None


async def test_a_page_that_answered_but_still_loads_is_no_error(click):
    def leave():
        click.goes("currentTab")
        click.arrives()

    assert await click.run(AsyncMock(side_effect=leave), 0.01) is None


async def test_the_page_of_an_earlier_navigation_is_no_answer(click):
    """The page set off twice at once, and the first page came just before Chrome gave it up."""

    def leave():
        click.goes("currentTab")
        click.starts(loader="first")
        click.goes("currentTab")
        click.starts(loader="second")
        click.arrives(loader="first")

    with pytest.raises(TimeoutError):
        await click.run(AsyncMock(side_effect=leave), 0.01)


async def test_another_frames_page_is_no_answer(click):
    def leave():
        click.goes("currentTab")
        click.arrives("ad")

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
    assert click.clicks.opened_from.pop("links").page is click.link.page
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
    listening = {event: len(handlers) for event, handlers in first.cdp.handlers.items()}
    assert await second.run() is None
    # One round trip, by which Chrome has said what the click started.
    assert [call.args[0] for call in first.cdp.send.await_args_list[sent:]] == ["Runtime.evaluate"]
    first.page.context.new_cdp_session.assert_awaited_once()
    assert {event: len(handlers) for event, handlers in first.cdp.handlers.items()} == listening


ERROR_PAGE = "chrome-error://chromewebdata/"


async def never(*_):
    await asyncio.Event().wait()


class Goes:
    """What a Session passes on: the requests of a context's frames, and the pages that come of them."""

    def __init__(self, clicks):
        self.clicks = clicks

    def asks(self, frame, url="http://dead.test/", *, navigation=True, redirected_from=None):
        if not isinstance(frame._impl_obj._event_emitter, EventEmitter):
            frame._impl_obj._event_emitter = EventEmitter()
        request = MagicMock(frame=frame, failure=None, url=url, redirected_from=redirected_from)
        request.is_navigation_request.return_value = navigation
        self.clicks.on_request(request)
        return request

    def fails(self, request, reason="net::ERR_FAILED"):
        """Patchright first says that the document will not come, with the address that the frame still has."""
        request.failure = reason
        if request.is_navigation_request():
            self._moves(request.frame, {"url": request.frame.page.url, "newDocument": {}, "error": reason})
        self.clicks.trips.on_failed(request)

    def answers(self, request, status=200, **headers):
        self.clicks.trips.on_response(MagicMock(request=request, status=status, headers=headers))

    def arrives(self, frame, url):
        self._moves(frame, {"url": url, "newDocument": {}})

    def changes_its_address(self, frame, url):
        """`history.pushState`, or a link to a place on the page."""
        self._moves(frame, {"url": url})

    def _moves(self, frame, event):
        frame.page.url = event["url"]
        frame._impl_obj._event_emitter.emit("navigated", event)


class Failing(Plain):
    """A plain click during which requests fail."""

    def __init__(self, page_url="http://a.test/"):
        super().__init__()
        self.goes_to = Goes(self.clicks)
        self.page.url = page_url

    def fails(self, frame=None, reason="net::ERR_FAILED", navigation=True):
        self.goes_to.fails(self.goes_to.asks(frame or self.page.main_frame, navigation=navigation), reason)

    def moves(self, url, frame=None):
        self.goes_to.arrives(frame or self.page.main_frame, url)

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
    iframe = MagicMock(page=click.page)
    click.fails(iframe)
    click.goes_to.arrives(iframe, click.page.url)
    await asyncio.sleep(0.02)
    assert not task.done()
    click.moves(ERROR_PAGE)
    with pytest.raises(RuntimeError, match="^net::ERR_FAILED at http://dead.test/$"):
        await asyncio.wait_for(task, 1)


@pytest.mark.parametrize("ends", ["another page", "the page closes"])
async def test_a_plain_click_whose_error_page_was_overtaken_succeeds(no_hurry, ends):
    click = Failing()
    task = await click.press()
    if ends == "another page":
        click.goes_to.answers(click.goes_to.asks(click.page.main_frame))
        click.moves("http://a.test/ok")
    else:
        click.clicks.trips.drop(click.page)
    assert await asyncio.wait_for(task, 1) is None


@pytest.mark.parametrize(
    "failure", [{"reason": "net::ERR_ABORTED"}, {"navigation": False}, {"frame": "an iframe"}], ids=str
)
async def test_a_plain_click_waits_for_no_error_page_that_will_not_come(no_hurry, failure):
    click = Failing()
    if "frame" in failure:
        failure = {"frame": MagicMock(page=click.page)}
    assert await asyncio.wait_for(await click.press(**failure), 1) is None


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
    task = await pressed(plain, "window")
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


async def test_two_first_clicks_at_once_make_one_session():
    clicks, page = Interactions(), MagicMock()
    cdp = use_link(page, MagicMock(), "http://a.test/")

    async def attach(_target):
        await asyncio.sleep(0)  # as long as it takes the second click to ask too
        return cdp

    page.context.new_cdp_session.side_effect = attach
    first, second = await asyncio.gather(clicks.watch(page), clicks.watch(page))
    assert first == second == (cdp, "opener")
    page.context.new_cdp_session.assert_awaited_once()


async def test_a_session_that_ended_is_made_again():
    clicks, page = Interactions(), MagicMock()
    ended = use_link(page, MagicMock(), "http://a.test/")
    await clicks.watch(page)
    ended.emit("close")
    fresh = use_link(page, MagicMock(), "http://a.test/")
    assert await clicks.watch(page) == (fresh, "opener")


def window_of(opener=None, url="http://a.test/two"):
    """A page that is open already, and that `opener` opened."""
    window = MagicMock(url=url, wait_for_load_state=AsyncMock(), opener=AsyncMock(return_value=opener))
    window.main_frame = MagicMock(page=window, parent_frame=None)
    return window


@pytest.fixture(params=[Click, Plain])
def beside(request):
    """A click on a page that has a window open already."""
    click = request.param()
    click.window_there = window_of(click.page)
    click.page.context.pages = [click.page, click.window_there]
    click.goes_to = Goes(click.clicks)
    return click


async def sends(click, window):
    """Start a click that sends `window` elsewhere. Returns its task and the request."""
    asked = []
    task = asyncio.create_task(
        click.run(AsyncMock(side_effect=lambda: asked.append(click.goes_to.asks(window.main_frame))))
    )
    await click.settle()
    return task, asked[0]


async def test_a_click_waits_for_the_open_window_that_it_sends_elsewhere(beside):
    task, request = await sends(beside, beside.window_there)
    # The page it leaves can still change its own address.
    beside.goes_to.changes_its_address(beside.window_there.main_frame, "http://a.test/two#state")
    beside.goes_to.answers(request)
    redirected = beside.goes_to.asks(beside.window_there.main_frame, redirected_from=request)
    beside.goes_to.changes_its_address(beside.window_there.main_frame, "http://a.test/two#state2")
    await beside.settle()
    assert not task.done()
    beside.goes_to.fails(redirected)
    beside.goes_to.arrives(beside.window_there.main_frame, ERROR_PAGE)
    assert await asyncio.wait_for(task, 1) is None
    assert beside.link.windows == [beside.window_there]


async def test_a_window_whose_page_changes_its_address_after_the_answer_is_still_on_its_way(beside):
    """Its script runs until the next page is there, and the click said that the window was fine."""
    window = beside.window_there
    task, request = await sends(beside, window)
    beside.goes_to.answers(request)
    beside.goes_to.changes_its_address(window.main_frame, "http://a.test/two#state")
    await beside.settle()
    assert not task.done()
    beside.goes_to.arrives(window.main_frame, "http://a.test/next")
    assert await asyncio.wait_for(task, 1) is None
    assert beside.link.windows == [window]


async def test_a_page_that_changes_its_address_while_its_error_page_comes_fails_the_click(no_hurry):
    click = Failing()
    task = await click.press()
    click.goes_to.changes_its_address(click.page.main_frame, "http://a.test/#state")
    await click.settle()
    assert not task.done()
    click.moves(ERROR_PAGE)
    with pytest.raises(RuntimeError, match="ERR_FAILED"):
        await asyncio.wait_for(task, 1)


@pytest.mark.parametrize("fails", ["at once", "after its first page"])
async def test_a_frame_that_does_not_answer_hides_no_window_when_the_time_is_short(click, fails):
    """The limit of the command is below that for other frames, so it ends while the frame is on its way."""
    window = window_of(click.page)
    click.page.context.pages = [click.page, window]
    goes_to = Goes(click.clicks)

    def fail():
        goes_to.fails(goes_to.asks(window.main_frame))
        goes_to.arrives(window.main_frame, ERROR_PAGE)

    def leave():
        an_ad_hangs(click)
        if fails == "at once":
            fail()
        else:
            goes_to.answers(goes_to.asks(window.main_frame))
            goes_to.arrives(window.main_frame, "http://a.test/js")

    task = asyncio.create_task(click.run(AsyncMock(side_effect=leave), 0.1))
    await asyncio.sleep(0.03)
    if fails != "at once":
        fail()
    assert await asyncio.wait_for(task, 1) is None
    assert click.link.windows == [window]


@pytest.mark.parametrize("ends", ["the error page", "nothing more"])
async def test_a_window_whose_answer_breaks_off_is_waited_for_until_its_error_page(beside, monkeypatch, ends):
    window = beside.window_there
    monkeypatch.setattr(interaction, "ERROR_PAGE_SECONDS", 3600 if ends == "the error page" else 0.05)
    task, request = await sends(beside, window)
    beside.goes_to.answers(request)
    beside.goes_to.fails(request, "net::ERR_CONTENT_DECODING_FAILED")
    await beside.settle()
    assert not task.done()
    if ends == "the error page":
        beside.goes_to.arrives(window.main_frame, ERROR_PAGE)
    assert await asyncio.wait_for(task, 1) is None
    assert beside.link.windows == ([window] if ends == "the error page" else [])


async def test_a_plain_click_whose_answer_breaks_off_fails_with_its_error_page(no_hurry):
    click = Failing()

    def breaks_off():
        request = click.goes_to.asks(click.page.main_frame)
        click.goes_to.answers(request)
        click.goes_to.fails(request, "net::ERR_CONTENT_DECODING_FAILED")

    task = asyncio.create_task(click.run(AsyncMock(side_effect=breaks_off)))
    await click.settle()
    assert not task.done()
    click.moves(ERROR_PAGE)
    with pytest.raises(RuntimeError, match="ERR_CONTENT_DECODING_FAILED"):
        await asyncio.wait_for(task, 1)


async def test_chromes_own_retry_of_a_windows_error_page_is_not_the_clicks(beside, monkeypatch):
    monkeypatch.setattr(interaction, "ERROR_PAGE_SECONDS", 0.01)
    beside.window_there.url = ERROR_PAGE
    task, request = await sends(beside, beside.window_there)
    beside.goes_to.fails(request)  # and no page comes of it
    assert await asyncio.wait_for(task, 1) is None
    assert beside.link.windows == []


@pytest.mark.parametrize("ends", ["it turned into a file", "it closed", "204"])
async def test_a_window_that_gets_no_page_holds_up_no_click(beside, ends):
    task, request = await sends(beside, beside.window_there)
    if ends == "it closed":
        beside.clicks.trips.drop(beside.window_there)
    elif ends == "204":  # Patchright says no more about it
        beside.goes_to.answers(request, 204)
    else:
        beside.goes_to.answers(request)
        beside.goes_to.fails(request, "net::ERR_ABORTED")
    assert await asyncio.wait_for(task, 1) is None
    assert beside.link.windows == []


async def test_a_window_that_the_page_cannot_reach_is_someone_elses(beside):
    stranger = window_of()
    beside.page.context.pages.append(stranger)
    task, _ = await sends(beside, stranger)
    assert await asyncio.wait_for(task, 1) is None
    assert beside.link.windows == []


async def test_no_answer_for_a_window_in_time_is_an_error(beside):
    act = AsyncMock(side_effect=lambda: beside.goes_to.asks(beside.window_there.main_frame))
    with pytest.raises(TimeoutError):
        await beside.run(act, 0.05)


async def test_a_window_belongs_to_the_last_click_that_can_reach_it():
    clicks = Interactions()
    root, popup, stranger = (Click(clicks, new_tab=False) for _ in range(3))
    popup.page.opener = AsyncMock(return_value=root.page)
    window = window_of(root.page)
    for click in (root, popup, stranger):
        click.page.context.pages = [root.page, popup.page, stranger.page, window]
    pressing = asyncio.Event()
    tasks = {}
    for click in (root, popup, stranger):
        tasks[click] = asyncio.create_task(click.run(pressing.wait))
        await click.settle()
    goes_to = Goes(clicks)
    request = goes_to.asks(window.main_frame)
    pressing.set()
    await root.settle()
    assert [tasks[click].done() for click in (root, popup, stranger)] == [True, False, True]
    goes_to.fails(request)
    goes_to.arrives(window.main_frame, ERROR_PAGE)
    await asyncio.wait_for(tasks[popup], 1)
    assert [click.link.windows for click in (root, popup, stranger)] == [[], [window], []]


@pytest.mark.parametrize("settled", [False, True])
@pytest.mark.parametrize("last", ["its own click", "the other click"])
async def test_a_window_is_sent_by_the_click_on_it_and_not_by_one_that_could_reach_it(settled, last):
    clicks = Interactions()
    opener, own = Click(clicks, new_tab=False), Click(clicks, new_tab=False)
    own.page.opener = AsyncMock(return_value=opener.page)
    own.page.main_frame.parent_frame = None
    opener.page.context.pages = own.page.context.pages = [opener.page, own.page]
    pressing = asyncio.Event()

    async def leave():
        if settled:  # Chrome has said where it goes, and its request is still to come
            own.emit("Page.frameRequestedNavigation", frameId="opener", disposition="currentTab")
        else:
            await pressing.wait()

    acts = {own: leave, opener: pressing.wait}
    tasks = {}
    for click in (own, opener) if last == "the other click" else (opener, own):
        tasks[click] = asyncio.create_task(click.run(acts[click]))
        await click.settle()
    goes_to = Goes(clicks)
    request = goes_to.asks(own.page.main_frame)
    pressing.set()
    assert await asyncio.wait_for(tasks[opener], 1) is None
    goes_to.fails(request)
    goes_to.arrives(own.page.main_frame, ERROR_PAGE)
    assert opener.link.windows == []
    tasks[own].cancel()


@pytest.mark.parametrize("first", ["the load", "the click"])
async def test_a_window_that_a_load_sends_elsewhere_is_not_the_clicks(beside, first):
    window, pressing = beside.window_there, asyncio.Event()
    load = beside.clicks.unwatched(window)
    if first == "the load":
        await load.__aenter__()
    task = asyncio.create_task(beside.run(pressing.wait))
    await beside.settle()
    if first == "the click":
        await load.__aenter__()
    request = beside.goes_to.asks(window.main_frame)
    beside.goes_to.answers(request)
    beside.goes_to.arrives(window.main_frame, "http://a.test/js")
    # The page that the load brought goes on by itself.
    beside.goes_to.fails(beside.goes_to.asks(window.main_frame))
    beside.goes_to.arrives(window.main_frame, ERROR_PAGE)
    pressing.set()
    assert await asyncio.wait_for(task, 1) is None
    assert beside.link.windows == []
    await load.__aexit__(None, None, None)


async def test_a_window_that_the_click_takes_from_a_load_is_the_clicks(beside):
    window = beside.window_there
    async with beside.clicks.unwatched(window):
        beside.goes_to.asks(window.main_frame)
        task, request = await sends(beside, window)
        assert not task.done()
        beside.goes_to.fails(request)
        beside.goes_to.arrives(window.main_frame, ERROR_PAGE)
        assert await asyncio.wait_for(task, 1) is None
    assert beside.link.windows == [window]


@pytest.mark.parametrize("while_it", ["is on its way", "loads"])
async def test_a_load_that_takes_a_clicks_window_ends_the_wait_for_it(beside, while_it):
    window = beside.window_there
    task, request = await sends(beside, window)
    if while_it == "loads":
        window.wait_for_load_state = never
        beside.goes_to.answers(request)
        beside.goes_to.arrives(window.main_frame, "http://a.test/slow")
        await beside.settle()
    assert not task.done()
    async with beside.clicks.unwatched(window):
        request = beside.goes_to.asks(window.main_frame)
        # Nothing answers the load.
        assert await asyncio.wait_for(task, 1) is None
    assert beside.link.windows == []


async def test_a_window_whose_page_goes_on_by_itself_stays_the_clicks(beside):
    window = beside.window_there
    task, request = await sends(beside, window)
    beside.goes_to.answers(request)
    beside.goes_to.arrives(window.main_frame, "http://a.test/js")
    request = beside.goes_to.asks(window.main_frame)
    await beside.settle()
    assert not task.done()
    beside.goes_to.fails(request)
    beside.goes_to.arrives(window.main_frame, ERROR_PAGE)
    assert await asyncio.wait_for(task, 1) is None
    assert beside.link.windows == [window]


async def test_a_load_that_takes_the_clicks_own_page_takes_the_blame():
    click = Click(new_tab=False)
    goes_to = Goes(click.clicks)
    leave = AsyncMock(
        side_effect=lambda: click.emit("Page.frameRequestedNavigation", frameId="opener", disposition="currentTab")
    )
    task = asyncio.create_task(click.run(leave))
    await click.settle()
    goes_to.asks(click.page.main_frame)
    assert not click.link.overtaken
    async with click.clicks.unwatched(click.page):
        goes_to.asks(click.page.main_frame)
        assert click.link.overtaken
    task.cancel()


async def test_a_load_that_takes_a_plain_clicks_own_page_takes_the_blame(no_hurry, monkeypatch):
    monkeypatch.setattr(interaction, "TURN_SECONDS", 0.01)
    click, pressing = Failing(), asyncio.Event()
    task = asyncio.create_task(click.run(pressing.wait))
    await click.settle()
    async with click.clicks.unwatched(click.page):
        click.fails()
        click.moves(ERROR_PAGE)
        pressing.set()
        assert await asyncio.wait_for(task, 1) is None


async def test_a_plain_click_is_not_blamed_for_a_blocked_page_that_another_click_led_to(monkeypatch):
    """Chrome blocks it before any request, so only its event tells of it, and every click on the page hears that."""
    monkeypatch.setattr(interaction, "TURN_SECONDS", 0.01)
    clicks, page = Interactions(), MagicMock()
    first, second = Plain(clicks, page), Plain(clicks, page)
    uncovered = asyncio.Event()
    waiting = asyncio.create_task(first.run(uncovered.wait))
    await first.settle()
    blocked = {"id": MAIN, "loaderId": "next", "url": ERROR_PAGE, "unreachableUrl": "chrome-extension://a/x.html"}
    await second.run(AsyncMock(side_effect=lambda: second.emit("Page.frameNavigated", frame=blocked)))
    uncovered.set()
    assert await asyncio.wait_for(waiting, 1) is None
    assert (first.link.unreachable, second.link.unreachable) == (None, "chrome-extension://a/x.html")


async def test_a_load_holds_up_the_next_click_only_until_it_sets_off():
    click = Click()
    async with click.clicks.unwatched(click.page):
        Goes(click.clicks).asks(click.page.main_frame)
        started = time.monotonic()
        task = asyncio.create_task(click.run())
        assert await asyncio.wait_for(task, 5) is None
        assert time.monotonic() - started < 0.5


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_a_redirect_is_no_answer_yet(status):
    clicks, window = Interactions(), window_of()
    goes_to = Goes(clicks)
    request = goes_to.asks(window.main_frame)
    goes_to.answers(request, status, location="/two")
    goes_to.changes_its_address(window.main_frame, "http://a.test/one#state")  # the page it leaves
    trip = clicks.trips.of(window.main_frame)
    assert trip is not None and not trip.answered
    redirected = goes_to.asks(window.main_frame, redirected_from=request)
    assert clicks.trips.of(window.main_frame) is trip
    goes_to.answers(redirected)
    goes_to.arrives(window.main_frame, "http://a.test/two")
    assert trip.arrived and clicks.trips.of(window.main_frame) is None


def test_a_redirect_without_an_address_is_the_answer():
    """Chrome shows its body."""
    clicks, window = Interactions(), window_of()
    goes_to = Goes(clicks)
    goes_to.answers(goes_to.asks(window.main_frame), 302)
    goes_to.arrives(window.main_frame, "http://a.test/nowhere")
    assert clicks.trips.of(window.main_frame) is None


@pytest.mark.parametrize(
    "event",
    [
        {"url": "http://a.test/#x"},
        {"url": "http://a.test/two", "newDocument": {}},
        {"url": "http://a.test/", "newDocument": {}, "error": "net::ERR_ABORTED"},
    ],
)
def test_patchright_passes_on_whether_another_document_came(event):
    """Not in its public API, so an upgrade can change it, and every wait for a window would then time out."""
    frame, heard = SimpleNamespace(_event_emitter=EventEmitter(), _page=None), []
    frame._event_emitter.on("navigated", heard.append)
    Frame._on_frame_navigated(frame, {"name": "", **event})
    assert heard == [{"name": "", **event}]


def test_a_frame_that_is_gone_is_not_kept():
    trips, page = Interactions().trips, window_of()

    class Frame:
        parent_frame = page.main_frame
        _impl_obj = SimpleNamespace(_event_emitter=EventEmitter())

    frame = Frame()
    frame.page = page
    request = MagicMock(frame=frame, redirected_from=None)
    trip = trips.begin(request)
    trips.drop_frame(frame)
    assert trip.over.is_set()
    gone, over = weakref.ref(frame), weakref.ref(trip)
    del trip
    assert over() is None  # at once, with no cycle left for the garbage collector
    del frame, request
    gc.collect()
    assert gone() is None


@pytest.mark.parametrize("kind", [Click, Plain])
async def test_a_blank_window_that_chrome_says_nothing_about_is_an_error(kind):
    """It is on its way, and its request came before its page was known."""
    click = kind()
    tab = window_of(click.page, url="about:blank")
    use_link(tab, MagicMock(), "http://a.test/").send.side_effect = never
    task = asyncio.create_task(click.run(AsyncMock(side_effect=lambda: click.target("tab", openerId="opener")), 0.05))
    await click.settle()
    click.link.tab_ready(tab)
    with pytest.raises(TimeoutError):
        await task


@pytest.mark.parametrize("leaves", [True, False])
@pytest.mark.parametrize("kind", [Click, Plain])
async def test_a_blank_window_is_waited_for_only_when_it_goes_on(kind, leaves):
    click = kind()
    goes_to = Goes(click.clicks)
    tab = window_of(click.page, url="about:blank")
    use = use_link(tab, MagicMock(), "http://a.test/")
    task = asyncio.create_task(click.run(AsyncMock(side_effect=lambda: click.target("tab", openerId="opener"))))
    await click.settle()
    if leaves:
        # Chrome says nothing about a page that is leaving.
        use.send.side_effect = never
        request = goes_to.asks(tab.main_frame)
    click.link.tab_ready(tab)
    await click.settle()
    assert task.done() is not leaves
    if leaves:
        goes_to.answers(request)
        goes_to.arrives(tab.main_frame, "http://a.test/two")
    assert await asyncio.wait_for(task, 1) is tab


async def test_a_window_in_another_process_is_not_taken_for_a_frame(click):
    """Chrome names it on the page that sends it elsewhere, but says there no more about it."""
    leaves = lambda: click.emit("Page.frameRequestedNavigation", frameId="window", disposition="currentTab")  # noqa: E731
    await click.clicks.watch(click.page)
    click.target("window", url="http://b.test/")
    assert await asyncio.wait_for(click.run(AsyncMock(side_effect=leaves)), 1) is None


@pytest.mark.parametrize("left", [True, False])
async def test_an_act_that_looks_again_ends_when_its_page_has_gone(click, left):
    async def check():
        if left:
            click.arrives()
            await asyncio.Event().wait()
        raise RuntimeError("Clicking the checkbox did not change its state")

    running = click.link.run(MagicMock(parent_frame=None), check, 5, looks_again=True)
    if left:
        assert await asyncio.wait_for(running, 1) is None
    else:
        with pytest.raises(RuntimeError, match="did not change"):
            await running


INPUT = {"click", "dblclick", "hover", "check", "uncheck", "select_option", "drag_to", "drop", "set_input_files"}
INPUT |= {"fill", "press", "type", "down", "up", "move", "wheel", "tap"}


def test_no_command_sends_input_past_the_wait():
    """One command after the other said it worked when it ended on the error page (#90, #104, #106, #109)."""

    def awaited_calls(node):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.AsyncFunctionDef | ast.Lambda):
                continue  # handed to `_act`
            if isinstance(child, ast.Await) and isinstance(child.value, ast.Call):
                yield child.value.func
            yield from awaited_calls(child)

    commands = [
        node
        for node in ast.parse(inspect.getsource(daemon)).body
        if isinstance(node, ast.AsyncFunctionDef) and node.name.startswith("cmd_")
    ]
    assert len(commands) > 50
    past = [
        (c.name, f.attr) for c in commands for f in awaited_calls(c) if isinstance(f, ast.Attribute) and f.attr in INPUT
    ]
    assert past == []
