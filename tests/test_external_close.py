"""Issues #44 and #79: what happens to the session's tabs when a page closes."""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from patchright_cli.daemon import DaemonState, Session, handle_command
from tests.ref_helpers import use_link, use_refs
from tests.session_helpers import attached


class _Page:
    """A page whose `close` and `crash` events the test fires, as Chrome would."""

    def __init__(self, url: str):
        self.url = url
        self._handlers: dict[str, list] = {}
        self.main_frame = MagicMock(page=self, parent_frame=None)
        self.frames = [self.main_frame]
        self.title = AsyncMock(return_value=url)
        self.bring_to_front = AsyncMock()
        self.close = AsyncMock()
        self.aria_snapshot = AsyncMock(return_value=f'- heading "{url}" [ref=e1]')

    def on(self, event, handler):
        self._handlers.setdefault(event, []).append(handler)

    def remove_listener(self, event, handler):
        self._handlers.get(event, []).remove(handler)

    def listeners(self, event) -> int:
        return len(self._handlers.get(event, []))

    def is_closed(self) -> bool:
        return False

    def fire(self, event: str, about=None) -> None:
        for handler in list(self._handlers.get(event, [])):
            handler(about or self)


async def _state(*urls: str, host_has: int | None = None) -> tuple[DaemonState, Session, list[_Page]]:
    """With `host_has`, a session in a Host Context where the first so many pages are the Host's."""
    pages = [_Page(u) for u in urls]
    mode = attached(host=True) if host_has is not None else None
    session = Session("default", MagicMock(), pages, mode, own_pages=pages[host_has or 0 :])
    await session.setup_listeners()
    state = MagicMock(spec=DaemonState)
    state.sessions = {"default": session}
    state.shutdown_event = None
    state.get_or_create_session = AsyncMock(return_value=session)
    return state, session, pages


def _opens(session, *pages):
    """context.new_page hands out `pages`, emitting Chrome's page event before it resolves."""
    queue = list(pages)

    async def new_page():
        page = queue.pop(0)
        _page_event_handler(session)(page)
        await asyncio.sleep(0)
        return page

    session.context.new_page = new_page


async def _run(state, command, args=None, **options):
    return await handle_command(state, {"command": command, "args": args or [], "options": options})


@pytest.mark.asyncio
@pytest.mark.parametrize("event", ["close", "crash"])
async def test_a_page_gone_outside_the_daemon_leaves_tab_list(event):
    state, session, (a, b, c) = await _state("https://a.test", "https://b.test", "https://c.test")
    session.registry.select(session.pages[2])
    a.fire(event)
    listed = (await _run(state, "tab-list"))["data"]
    assert [t["url"] for t in listed] == ["https://b.test", "https://c.test"]
    assert (await _run(state, "title"))["output"] == "https://c.test"


@pytest.mark.asyncio
@pytest.mark.parametrize("event", ["close", "crash"])
async def test_the_default_tab_does_not_slide_onto_a_neighbour(event):
    state, session, (a, b) = await _state("https://a.test", "https://b.test")
    session.registry.select(b)
    b.fire(event)
    reply = await _run(state, "title")
    assert reply["success"] is False and reply["code"] == "target_closed"
    a.title.assert_not_awaited()
    assert (await _run(state, "tab-select", ["0"]))["success"] is True
    assert (await _run(state, "title"))["output"] == "https://a.test"


@pytest.mark.asyncio
async def test_a_named_tab_whose_page_closed_outside_is_not_open():
    state, session, _ = await _state("https://a.test")
    _opens(session, _Page("https://inbox.test"))
    tab = await session.open_tab("inbox")
    tab.page.fire("close")
    reply = await _run(state, "title", tab="inbox")
    assert reply["success"] is False and reply["code"] == "tab_not_open"
    assert (await _run(state, "title"))["output"] == "https://a.test"


@pytest.mark.asyncio
async def test_the_last_page_gone_outside_leaves_an_open_session_without_pages():
    state, session, (a,) = await _state("https://a.test")
    a.fire("close")
    assert state.sessions["default"] is session
    assert (await _run(state, "title"))["code"] == "no_page"
    assert (await _run(state, "tab-list"))["data"] == []


@pytest.mark.asyncio
async def test_tab_close_still_moves_the_default_tab_to_the_next_page():
    state, session, (a, b) = await _state("https://a.test", "https://b.test")
    session.registry.select(b)
    assert (await _run(state, "tab-close", ["1"]))["success"] is True
    b.fire("close")
    assert (await _run(state, "title"))["output"] == "https://a.test"


def _page_event_handler(session):
    """The context `page` handler setup_listeners registered, as Chrome's page event calls it."""
    return next(call.args[1] for call in session.context.on.call_args_list if call.args[0] == "page")


@pytest.mark.asyncio
async def test_opening_a_named_tab_keeps_the_default_tab_off_a_neighbour():
    state, session, (a, b) = await _state("https://a.test", "https://b.test")
    session.registry.select(b)
    b.fire("close")
    _opens(session, _Page("https://inbox.test"))
    assert (await _run(state, "open", tab="inbox"))["success"] is True
    reply = await _run(state, "title")
    assert reply["code"] == "target_closed"
    a.title.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_popup_does_not_become_the_default_tab_while_its_page_is_gone():
    state, session, (a, b) = await _state("https://a.test", "https://b.test")
    session.registry.select(b)
    b.fire("close")
    _page_event_handler(session)(_Page("https://popup.test"))
    await asyncio.sleep(0)
    assert (await _run(state, "title"))["code"] == "target_closed"


@pytest.mark.asyncio
async def test_a_running_command_stays_on_its_tab_when_another_request_drops_it():
    state, session, (a,) = await _state("https://a.test")
    inbox = _Page("https://inbox.test")
    _opens(session, inbox)
    await _run(state, "open", tab="inbox")
    release = asyncio.Event()

    async def slow_reload():
        await release.wait()

    inbox.reload = slow_reload
    running = asyncio.ensure_future(_run(state, "reload", tab="inbox"))
    await asyncio.sleep(0)
    inbox.fire("close")
    assert (await _run(state, "title", tab="inbox"))["code"] == "tab_not_open"
    release.set()
    reply = await running
    assert "https://inbox.test" in reply["output"]
    assert "https://a.test" not in reply["output"]


@pytest.mark.asyncio
async def test_a_gone_named_tab_does_not_keep_the_browser_open():
    _, session, _ = await _state("https://a.test")
    session.default_in_use = False
    _opens(session, _Page("https://one.test"), _Page("https://two.test"))
    await session.open_tab("one")
    two = await session.open_tab("two")
    two.page.fire("close")
    assert await session.close_tab("one") is False


@pytest.mark.asyncio
async def test_tab_close_by_index_works_while_the_default_page_is_gone():
    state, session, (a, b, c) = await _state("https://a.test", "https://b.test", "https://c.test")
    session.registry.select(c)
    c.fire("close")
    refused = await _run(state, "tab-close")
    assert refused["success"] is False and refused["code"] == "target_closed"
    b.close.assert_not_awaited()
    assert (await _run(state, "tab-close", ["0"]))["success"] is True
    a.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_tab_close_without_an_index_closes_nothing_when_its_page_closes_just_before(monkeypatch):
    state, _, (a, b) = await _state("https://a.test", "https://b.test")

    async def closes_meanwhile(*_):
        a.fire("close")

    monkeypatch.setattr("patchright_cli.daemon._draw_action_callout", closes_meanwhile)
    refused = await _run(state, "tab-close")
    assert refused["success"] is False and refused["code"] == "target_closed"
    b.close.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_crashed_page_is_closed_when_the_session_may_close_it():
    _, session, (a, b) = await _state("https://a.test", "https://b.test")
    a.fire("crash")
    await asyncio.sleep(0)
    a.close.assert_awaited_once()
    assert session.pages == [b]


@pytest.mark.asyncio
async def test_a_page_that_closed_before_the_session_saw_it_is_not_tracked():
    _, session, (a,) = await _state("https://a.test")
    gone = _Page("https://popup.test")
    gone.is_closed = lambda: True
    _page_event_handler(session)(gone)
    await asyncio.sleep(0)
    assert session.pages == [a]


@pytest.mark.asyncio
async def test_open_with_a_url_gives_a_default_tab_whose_page_is_gone_a_new_one():
    state, session, (a, b) = await _state("https://a.test", "https://b.test")
    session.registry.select(b)
    b.fire("close")
    c = _Page("https://c.test")
    c.goto = AsyncMock()
    _opens(session, c)

    reply = await _run(state, "open", ["https://c.test"])

    assert reply["success"] is True and "https://c.test" in reply["output"]
    c.goto.assert_awaited_once_with("https://c.test")
    assert session.pages == [a, c] and session.page is c


def _opens_then(session, page, during):
    """context.new_page emits the page event, runs `during` (what else happens meanwhile), then resolves."""

    async def new_page():
        _page_event_handler(session)(page)
        await asyncio.sleep(0)
        await during()
        return page

    session.context.new_page = new_page


@pytest.mark.asyncio
@pytest.mark.parametrize("closes", ["after-page-event", "before-page-event"])
async def test_the_default_page_closing_while_a_named_tab_opens_still_counts(closes):
    state, session, (a, b) = await _state("https://a.test", "https://b.test")
    session.registry.select(b)
    inbox = _Page("https://inbox.test")
    if closes == "before-page-event":

        async def new_page():
            b.fire("close")
            _page_event_handler(session)(inbox)
            await asyncio.sleep(0)
            return inbox

        session.context.new_page = new_page
    else:

        async def close_b():
            b.fire("close")

        _opens_then(session, inbox, close_b)
    await _run(state, "open", tab="inbox")
    inbox.title.reset_mock()  # open --tab reads its own page's title
    assert (await _run(state, "title"))["code"] == "target_closed"
    a.title.assert_not_awaited()
    inbox.title.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_tab_select_while_a_named_tab_opens_is_kept():
    state, session, (a, b) = await _state("https://a.test", "https://b.test")
    session.registry.select(b)

    async def select_a():
        assert (await _run(state, "tab-select", ["0"]))["success"] is True

    _opens_then(session, _Page("https://inbox.test"), select_a)
    await _run(state, "open", tab="inbox")
    assert (await _run(state, "title"))["output"] == "https://a.test"


@pytest.mark.asyncio
async def test_a_named_tab_whose_page_closed_while_opening_is_not_open():
    state, session, _ = await _state("https://a.test")
    inbox = _Page("https://inbox.test")

    async def close_inbox():
        inbox.fire("close")
        inbox.is_closed = lambda: True

    _opens_then(session, inbox, close_inbox)
    await _run(state, "open", tab="inbox")
    assert (await _run(state, "title", tab="inbox"))["code"] == "tab_not_open"
    assert [t["url"] for t in (await _run(state, "tab-list"))["data"]] == ["https://a.test"]


@pytest.mark.asyncio
async def test_a_host_popup_that_crashes_during_the_opener_lookup_is_dropped_and_closed():
    ours = _Page("https://ours.test")
    session = Session("default", MagicMock(), [ours], attached(host=True), own_pages=[ours])
    await session.setup_listeners()
    popup = _Page("https://popup.test")

    async def opener():
        popup.fire("crash")  # a renderer crash leaves is_closed() False
        return ours

    popup.opener = opener
    _page_event_handler(session)(popup)
    for _ in range(3):
        await asyncio.sleep(0)
    assert session.pages == [ours]
    popup.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_tab_close_on_a_session_without_pages_is_no_page():
    state, session, (a,) = await _state("https://a.test")
    a.fire("close")
    assert (await _run(state, "tab-close"))["code"] == "no_page"


@pytest.mark.asyncio
async def test_a_task_bound_in_one_session_does_not_reach_a_reopened_one():
    _, first, _ = await _state("https://a.test")
    first.context.new_page = AsyncMock(return_value=_Page("https://inbox.test"))
    await first.open_tab("inbox")
    first.activate_tab("inbox")
    reopened = Session("default", MagicMock(), [_Page("https://b.test")])
    assert reopened.active_tab.name == "default"


@pytest.mark.asyncio
async def test_a_host_named_tab_page_that_crashes_while_opening_is_closed():
    host = _Page("https://host.test")
    session = Session("default", MagicMock(), [host], attached(host=True))
    await session.setup_listeners()
    inbox = _Page("https://inbox.test")
    inbox.opener = AsyncMock(return_value=None)

    async def crash_inbox():
        inbox.fire("crash")  # before new_page resolves, so the session does not own it yet

    _opens_then(session, inbox, crash_inbox)
    tab = await session.open_tab("inbox")
    await asyncio.sleep(0)
    assert tab.gone and session.pages == [host]
    inbox.close.assert_awaited_once()
    host.close.assert_not_awaited()


@pytest.mark.asyncio
async def test_tab_close_without_an_index_from_a_named_tab_leaves_the_default_page():
    """Issue #46: without an index it means the default tab's page, not the named tab's."""
    state, session, (a,) = await _state("https://a.test")
    inbox = _Page("https://inbox.test")
    _opens(session, inbox)
    await session.open_tab("inbox")
    refused = await _run(state, "tab-close", tab="inbox")
    assert refused["success"] is False
    assert "close --tab inbox" in refused["output"]
    a.close.assert_not_awaited()
    inbox.close.assert_not_awaited()
    assert "inbox" in session.tabs
    assert (await _run(state, "title"))["output"] == "https://a.test"
    assert (await _run(state, "title", tab="inbox"))["output"] == "https://inbox.test"


@pytest.mark.asyncio
async def test_tab_close_by_index_from_a_named_tab_still_closes_that_index():
    state, session, (a, b) = await _state("https://a.test", "https://b.test")
    _opens(session, _Page("https://inbox.test"))
    await session.open_tab("inbox")
    assert (await _run(state, "tab-close", ["1"], tab="inbox"))["success"] is True
    b.close.assert_awaited_once()
    a.close.assert_not_awaited()


async def _with_named_tab(state, session, name="inbox"):
    page = _Page(f"https://{name}.test")
    _opens(session, page)
    await _run(state, "open", tab=name)
    return page


@pytest.mark.asyncio
@pytest.mark.parametrize("order", [["mine", "inbox", "spare"], ["spare", "inbox", "mine"]])
async def test_closing_the_default_page_skips_named_tabs(order):
    state, session, pages = await _state(*[f"https://{name}.test" for name in order])
    session.adopt_page("inbox", pages[1])
    session.registry.select(pages[order.index("mine")])
    assert (await _run(state, "tab-close"))["success"] is True
    assert (await _run(state, "title"))["output"] == "https://spare.test"


@pytest.mark.asyncio
async def test_closing_the_default_page_with_only_named_tabs_left_leaves_it_without_a_page():
    state, session, _ = await _state("https://mine.test")
    inbox = await _with_named_tab(state, session)
    inbox.goto = AsyncMock()
    assert (await _run(state, "tab-close", ["0"]))["success"] is True
    reply = await _run(state, "goto", ["https://elsewhere.test"])
    assert reply["success"] is False and reply["code"] == "target_closed"
    assert "tab-new" in reply["output"]
    inbox.goto.assert_not_awaited()
    assert (await _run(state, "title", tab="inbox"))["output"] == "https://inbox.test"


@pytest.mark.asyncio
async def test_closing_the_default_page_while_a_named_tab_opens_does_not_take_its_page():
    state, session, _ = await _state("https://mine.test")

    async def close_mine():
        assert (await _run(state, "tab-close", ["0"]))["success"] is True

    _opens_then(session, _Page("https://inbox.test"), close_mine)
    await _run(state, "open", tab="inbox")
    assert (await _run(state, "title"))["code"] == "target_closed"


@pytest.mark.asyncio
@pytest.mark.parametrize("caller", [{}, {"tab": "other"}])
async def test_tab_close_by_index_refuses_another_callers_named_tab(caller):
    state, session, _ = await _state("https://mine.test")
    inbox = await _with_named_tab(state, session)
    await _with_named_tab(state, session, "other")
    refused = await _run(state, "tab-close", ["1"], **caller)
    assert refused["success"] is False
    assert "close --tab inbox" in refused["output"]
    inbox.close.assert_not_awaited()
    assert (await _run(state, "title", tab="inbox"))["output"] == "https://inbox.test"


@pytest.mark.asyncio
async def test_a_named_tab_can_close_its_own_index():
    state, session, _ = await _state("https://mine.test")
    inbox = await _with_named_tab(state, session)
    assert (await _run(state, "tab-close", ["1"], tab="inbox"))["success"] is True
    inbox.close.assert_awaited_once()
    assert "inbox" not in session.tabs


@pytest.mark.asyncio
async def test_a_named_tab_opened_after_the_last_page_closed_is_not_the_default_tab():
    state, session, _ = await _state("https://mine.test")
    assert (await _run(state, "tab-close"))["success"] is True
    await _with_named_tab(state, session)
    assert (await _run(state, "title"))["code"] == "target_closed"


async def _popup(session, opener, url="https://popup.test"):
    page = _Page(url)
    page.opener = AsyncMock(return_value=opener)
    _page_event_handler(session)(page)
    for _ in range(3):
        await asyncio.sleep(0)
    assert page in session.pages
    return page


@pytest.mark.asyncio
async def test_a_popup_of_a_named_tab_does_not_move_the_default_tab():
    state, session, (mine,) = await _state("https://mine.test")
    inbox = await _with_named_tab(state, session)
    first = await _popup(session, inbox)
    await _popup(session, first)  # nor does a popup of that popup
    assert (await _run(state, "title"))["output"] == "https://mine.test"


@pytest.mark.asyncio
async def test_a_popup_of_the_default_tab_still_becomes_the_default_tab():
    state, session, (mine,) = await _state("https://mine.test")
    inbox = await _with_named_tab(state, session)
    await _popup(session, mine)
    assert (await _run(state, "title"))["output"] == "https://popup.test"
    # Selecting a named tab's popup makes it the default caller's, its popups included.
    theirs = await _popup(session, inbox, "https://theirs.test")
    assert (await _run(state, "tab-select", [str(session.pages.index(theirs))]))["success"] is True
    await _popup(session, theirs, "https://next.test")
    assert (await _run(state, "title"))["output"] == "https://next.test"


@pytest.mark.asyncio
async def test_a_popup_of_the_default_tab_is_followed_while_a_named_tab_opens():
    state, session, (mine,) = await _state("https://mine.test")

    async def pop():
        await _popup(session, mine)

    _opens_then(session, _Page("https://inbox.test"), pop)
    await _run(state, "open", tab="inbox")
    assert (await _run(state, "title"))["output"] == "https://popup.test"


@pytest.mark.asyncio
async def test_adopt_names_an_open_tab_without_loading_it_again():
    state, session, _ = await _state("https://mine.test")
    inbox = await _with_named_tab(state, session)
    popup = await _popup(session, inbox)
    popup.goto = popup.reload = AsyncMock()
    reply = await _run(state, "adopt", ["2"], tab="report")
    assert reply["success"] is True and "https://popup.test" in reply["output"]
    popup.goto.assert_not_awaited()
    assert (await _run(state, "title", tab="report"))["output"] == "https://popup.test"
    assert (await _run(state, "title", tab="inbox"))["output"] == "https://inbox.test"
    assert (await _run(state, "title"))["output"] == "https://mine.test"
    # From here on it is a named tab like any other.
    assert (await _run(state, "tab-close", ["2"]))["success"] is False
    assert (await _run(state, "close", tab="report"))["success"] is True
    popup.close.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("index", "tab", "why"),
    [
        ("2", {}, "needs a name"),
        ("2", {"tab": "inbox"}, "already open"),
        ("1", {"tab": "report"}, "named tab 'inbox'"),
        ("0", {"tab": "report"}, "default tab"),
        ("9", {"tab": "report"}, "Invalid tab index"),
    ],
)
async def test_adopt_refuses_a_tab_or_name_that_is_taken(index, tab, why):
    state, session, _ = await _state("https://mine.test")
    inbox = await _with_named_tab(state, session)
    await _popup(session, inbox)
    reply = await _run(state, "adopt", [index], **tab)
    assert reply["success"] is False and why in reply["output"]
    assert set(session.tabs) == {"default", "inbox"}
    assert (await _run(state, "title"))["output"] == "https://mine.test"


@pytest.mark.asyncio
async def test_adopt_reuses_the_name_of_a_tab_whose_page_is_gone():
    state, session, _ = await _state("https://mine.test")
    inbox = await _with_named_tab(state, session)
    await _popup(session, inbox)
    inbox.fire("close")
    assert (await _run(state, "adopt", ["1"], tab="inbox"))["success"] is True
    assert (await _run(state, "title", tab="inbox"))["output"] == "https://popup.test"


@pytest.mark.asyncio
async def test_adopting_the_page_of_an_unused_default_tab_moves_that_tab_off_it():
    state, session, _ = await _state("https://launch.test")
    session.default_in_use = False
    assert (await _run(state, "adopt", ["0"], tab="work"))["success"] is True
    assert (await _run(state, "title"))["code"] == "target_closed"
    assert (await _run(state, "title", tab="work"))["output"] == "https://launch.test"


@pytest.mark.asyncio
async def test_adopt_refuses_a_tab_of_the_host():
    state, session, (theirs, ours) = await _state("https://theirs.test", "https://ours.test", host_has=1)
    session.registry.select(ours)
    reply = await _run(state, "adopt", ["0"], tab="work")
    assert reply["success"] is False and "belongs to the Host" in reply["output"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("command", "options"), [("adopt", {"tab": "thief"}), ("tab-select", {}), ("tab-close", {})])
async def test_a_page_whose_named_tab_is_still_opening_cannot_be_taken(command, options):
    state, session, _ = await _state("https://mine.test")
    inbox = _Page("https://inbox.test")
    replies = []

    async def take():
        replies.append(await _run(state, command, ["1"], **options))

    _opens_then(session, inbox, take)
    await _run(state, "open", tab="inbox")
    assert replies[0]["success"] is False and "still opening" in replies[0]["output"]
    inbox.close.assert_not_awaited()
    assert set(session.tabs) == {"default", "inbox"}
    assert (await _run(state, "title", tab="inbox"))["output"] == "https://inbox.test"
    assert (await _run(state, "title"))["output"] == "https://mine.test"


@pytest.mark.asyncio
async def test_adopt_refuses_the_name_of_a_tab_that_is_still_opening():
    state, session, _ = await _state("https://mine.test", "https://spare.test")
    replies = []

    async def adopt():
        replies.append(await _run(state, "adopt", ["1"], tab="inbox"))

    _opens_then(session, _Page("https://inbox.test"), adopt)
    await _run(state, "open", tab="inbox")
    assert replies[0]["success"] is False and "already open" in replies[0]["output"]
    # Once it is open, the tab next to it is free to adopt.
    assert (await _run(state, "adopt", ["1"], tab="spare"))["success"] is True


@pytest.mark.asyncio
async def test_a_page_that_arrived_while_a_named_tab_opened_can_be_selected_afterwards():
    state, session, _ = await _state("https://mine.test")
    by_hand = _Page("https://by-hand.test")

    async def person_opens_a_tab():
        _page_event_handler(session)(by_hand)
        await asyncio.sleep(0)

    _opens_then(session, _Page("https://inbox.test"), person_opens_a_tab)
    await _run(state, "open", tab="inbox")
    index = str(session.pages.index(by_hand))
    assert (await _run(state, "tab-select", [index]))["success"] is True
    assert (await _run(state, "title"))["output"] == "https://by-hand.test"


@pytest.mark.asyncio
async def test_closing_our_page_does_not_move_the_default_tab_to_a_page_of_the_host():
    state, session, (theirs, ours) = await _state("https://theirs.test", "https://ours.test", host_has=1)
    session.registry.select(ours)
    assert (await _run(state, "tab-close"))["success"] is True
    assert (await _run(state, "title"))["code"] == "target_closed"
    theirs.title.assert_not_awaited()


@pytest.mark.asyncio
async def test_closing_the_default_page_does_not_move_it_to_a_named_tabs_popup():
    state, session, _ = await _state("https://mine.test")
    inbox = await _with_named_tab(state, session)
    popup = await _popup(session, inbox)
    assert (await _run(state, "tab-close", ["0"]))["success"] is True
    assert (await _run(state, "title"))["code"] == "target_closed"
    popup.title.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_popup_whose_named_opener_closed_before_it_loaded_does_not_move_the_default_tab():
    state, session, _ = await _state("https://mine.test")
    await _with_named_tab(state, session)
    assert (await _run(state, "close", tab="inbox"))["success"] is True
    await _popup(session, None)  # Patchright no longer knows a closed opener
    assert (await _run(state, "title"))["output"] == "https://mine.test"


@pytest.mark.asyncio
async def test_a_tab_opened_by_hand_becomes_the_default_tab_in_a_session_without_named_tabs():
    state, session, _ = await _state("https://mine.test")
    await _popup(session, None, "https://by-hand.test")
    assert (await _run(state, "title"))["output"] == "https://by-hand.test"


@pytest.mark.asyncio
async def test_tab_select_refuses_a_named_tab():
    state, session, _ = await _state("https://mine.test")
    inbox = await _with_named_tab(state, session)
    refused = await _run(state, "tab-select", ["1"])
    assert refused["success"] is False and "--tab=inbox" in refused["output"]
    inbox.bring_to_front.assert_not_awaited()
    assert (await _run(state, "title"))["output"] == "https://mine.test"


def _slow_popup(session, opener):
    """Announce a popup whose opener lookup hangs until the returned event is set."""
    page, found = _Page("https://popup.test"), asyncio.Event()

    async def look_up():
        await found.wait()
        return opener

    page.opener = look_up
    _page_event_handler(session)(page)
    return page, found


@pytest.mark.asyncio
async def test_a_popup_of_a_popup_waits_until_its_openers_owner_is_known():
    state, session, _ = await _state("https://mine.test")
    inbox = await _with_named_tab(state, session)
    first, found = _slow_popup(session, inbox)
    second = _Page("https://second.test")
    second.opener = AsyncMock(return_value=first)
    _page_event_handler(session)(second)
    for _ in range(5):
        await asyncio.sleep(0)
    assert second not in session.pages
    found.set()
    for _ in range(5):
        await asyncio.sleep(0)
    assert first in session.pages and second in session.pages
    assert (await _run(state, "title"))["output"] == "https://mine.test"


@pytest.mark.asyncio
async def test_a_popup_inherits_from_an_opener_that_closed_while_its_owner_was_looked_up():
    state, session, _ = await _state("https://mine.test")
    inbox = await _with_named_tab(state, session)
    first, found = _slow_popup(session, inbox)
    second = _Page("https://second.test")
    second.opener = AsyncMock(return_value=first)
    _page_event_handler(session)(second)
    await asyncio.sleep(0)
    first.is_closed = lambda: True
    first.fire("close")
    found.set()
    for _ in range(5):
        await asyncio.sleep(0)
    assert first not in session.pages and second in session.pages
    assert (await _run(state, "title"))["output"] == "https://mine.test"


@pytest.mark.asyncio
async def test_adopt_refuses_a_page_that_a_default_command_is_working_on():
    state, session, (launch,) = await _state("https://launch.test")
    session.default_in_use = False
    release = asyncio.Event()

    async def slow_reload():
        await release.wait()

    launch.reload = slow_reload
    running = asyncio.ensure_future(_run(state, "reload"))
    await asyncio.sleep(0)
    refused = await _run(state, "adopt", ["0"], tab="work")
    assert refused["success"] is False and "default tab" in refused["output"]
    release.set()
    assert (await running)["success"] is True


@pytest.mark.asyncio
async def test_adopt_refuses_a_page_whose_default_command_still_runs_after_a_popup_took_over():
    state, session, (mine,) = await _state("https://mine.test")
    release = asyncio.Event()

    async def slow_reload():
        await release.wait()

    mine.reload = slow_reload
    running = asyncio.ensure_future(_run(state, "reload"))
    await asyncio.sleep(0)
    await _popup(session, mine)
    assert (await _run(state, "adopt", ["0"], tab="work"))["success"] is False
    release.set()
    await running
    assert (await _run(state, "adopt", ["0"], tab="work"))["success"] is True


@pytest.mark.asyncio
async def test_adopt_refuses_a_tab_that_tab_new_is_still_loading():
    state, session, _ = await _state("https://launch.test")
    session.default_in_use = False
    new, release = _Page("https://new.test"), asyncio.Event()

    async def slow_goto(*_args, **_kwargs):
        await release.wait()

    new.goto = slow_goto
    _opens(session, new)
    running = asyncio.ensure_future(_run(state, "tab-new", ["https://new.test"]))
    for _ in range(5):
        await asyncio.sleep(0)
    assert session.pages[1] is new
    assert (await _run(state, "adopt", ["1"], tab="work"))["success"] is False
    release.set()
    assert (await running)["success"] is True


@pytest.mark.asyncio
async def test_a_named_tab_that_failed_to_open_changes_nothing_for_the_default_tab():
    state, session, _ = await _state("https://mine.test")
    session.context.new_page = AsyncMock(side_effect=RuntimeError("no page"))
    assert (await _run(state, "open", tab="inbox"))["success"] is False
    await _popup(session, None, "https://by-hand.test")
    assert (await _run(state, "title"))["output"] == "https://by-hand.test"


@pytest.mark.asyncio
@pytest.mark.parametrize("shared", [False, True])
@pytest.mark.parametrize("command", ["adopt", "tab-close"])
async def test_a_page_that_tab_new_is_still_opening_cannot_be_taken(command, shared):
    state, session, _ = await _state("https://mine.test")
    if shared:
        await _with_named_tab(state, session)
    session.default_in_use = False
    new, replies = _Page("https://new.test"), []

    async def take():
        index = str(session.pages.index(new))
        replies.append(await _run(state, command, [index], **({"tab": "thief"} if command == "adopt" else {})))

    _opens_then(session, new, take)
    assert (await _run(state, "tab-new"))["success"] is True
    assert replies[0]["success"] is False and "still opening" in replies[0]["output"]
    new.close.assert_not_awaited()
    assert "thief" not in session.tabs
    assert (await _run(state, "title"))["output"] == "https://new.test"


@pytest.mark.asyncio
async def test_adopt_refuses_a_tab_that_tab_select_is_still_moving_to():
    state, session, (_, spare) = await _state("https://launch.test", "https://spare.test")
    session.default_in_use = False
    release = asyncio.Event()

    async def slow_bring_to_front():
        await release.wait()

    spare.bring_to_front = slow_bring_to_front
    running = asyncio.ensure_future(_run(state, "tab-select", ["1"]))
    await asyncio.sleep(0)
    await _popup(session, spare)  # the default tab moves on, the command does not
    assert (await _run(state, "adopt", ["1"], tab="work"))["success"] is False
    release.set()
    assert (await running)["success"] is True


@pytest.mark.asyncio
async def test_adopt_refuses_the_popup_a_running_default_command_moved_to():
    state, session, (launch,) = await _state("https://launch.test")
    session.default_in_use = False
    release = asyncio.Event()

    async def slow_reload():
        await release.wait()

    launch.reload = slow_reload
    running = asyncio.ensure_future(_run(state, "reload"))
    await asyncio.sleep(0)
    await _popup(session, launch)
    assert (await _run(state, "adopt", ["1"], tab="work"))["success"] is False
    release.set()
    await running


@pytest.mark.asyncio
async def test_a_page_that_arrived_during_a_failed_named_open_is_an_ordinary_one():
    state, session, _ = await _state("https://mine.test")

    async def new_page():
        await _popup(session, None, "https://by-hand.test")
        raise RuntimeError("no page")

    session.context.new_page = new_page
    assert (await _run(state, "open", tab="inbox"))["success"] is False
    assert (await _run(state, "tab-close", ["0"]))["success"] is True
    assert (await _run(state, "title"))["output"] == "https://by-hand.test"


def _frames(session, frames):
    """Let Chrome name each page's main frame, and the frame that opened it, over CDP."""

    async def new_cdp_session(page):
        frame, opener = frames[page]
        info = {"targetId": frame, **({"openerFrameId": opener} if opener else {})}
        return MagicMock(send=AsyncMock(return_value={"targetInfo": info}), detach=AsyncMock())

    session.context.new_cdp_session = new_cdp_session


@pytest.mark.asyncio
async def test_a_host_sessions_popup_is_ours_when_its_opener_closed_before_it_loaded():
    """Issue #81: Patchright no longer knows a closed opener, but Chrome still names its frame."""
    state, session, _ = await _state("https://theirs.test", host_has=1)
    ours, popup, theirs = _Page("https://ours.test"), _Page("https://popup.test"), _Page("https://theirs-popup.test")
    _frames(session, {ours: ("F1", None), popup: ("F2", "F1"), theirs: ("F3", "unknown")})
    _opens(session, ours)
    await _run(state, "open", tab="me")
    await asyncio.sleep(0)
    await _run(state, "close", tab="me")
    ours.is_closed = lambda: True
    await _popup_page(session, popup)
    await _popup_page(session, theirs)
    assert (await _run(state, "tab-close", [str(session.pages.index(theirs))]))["success"] is False
    assert (await _run(state, "adopt", [str(session.pages.index(popup))], tab="late"))["success"] is True
    assert (await _run(state, "close", tab="late"))["success"] is True
    popup.close.assert_awaited_once()
    theirs.close.assert_not_awaited()


async def _popup_page(session, page):
    page.opener = AsyncMock(return_value=None)
    _page_event_handler(session)(page)
    for _ in range(5):
        await asyncio.sleep(0)
    assert page in session.pages


@pytest.mark.asyncio
async def test_a_session_remembers_only_the_latest_closed_openers(monkeypatch):
    monkeypatch.setattr("patchright_cli.tabs.MAX_CLOSED_OPENERS", 2)
    _, session, _ = await _state("https://mine.test")
    session.registry.shared = True
    oldest, *pages = [_Page(f"https://{n}.test") for n in range(6)]
    _frames(session, {page: (f"F{n}", None) for n, page in enumerate([oldest, *pages])})
    await _popup_page(session, oldest)
    for page in pages[:-1]:
        await _popup_page(session, page)
        if page is pages[-2]:
            oldest.is_closed = lambda: True
            oldest.fire("close")  # opened first, closed among the last
        page.is_closed = lambda: True
        page.fire("close")
    assert [n for n in range(6) if session.registry.opener_with_frame(f"F{n}")] == [0, 4]


@pytest.mark.asyncio
async def test_a_command_stays_on_its_page_while_tab_new_opens_another():
    """Issue #82."""
    state, session, (mine,) = await _state("https://mine.test")
    mine.reload = AsyncMock()
    new, titles = _Page("https://new.test"), []

    async def reload():
        assert new in session.pages
        await _run(state, "reload")
        titles.append((await _run(state, "title"))["output"])

    _opens_then(session, new, reload)
    assert (await _run(state, "tab-new"))["success"] is True
    mine.reload.assert_awaited_once()
    assert titles == ["https://mine.test"]
    assert (await _run(state, "title"))["output"] == "https://new.test"


@pytest.mark.asyncio
async def test_a_failed_tab_new_leaves_the_default_tab_where_it_was():
    state, session, _ = await _state("https://mine.test")
    session.emulation = {"color_scheme": "dark"}
    new = _Page("https://new.test")
    new.emulate_media = AsyncMock(side_effect=RuntimeError("gone"))
    _opens(session, new)
    assert (await _run(state, "tab-new"))["success"] is False
    assert (await _run(state, "title"))["output"] == "https://mine.test"


@pytest.mark.asyncio
async def test_the_default_tab_follows_its_ctrl_click_while_another_tab_opens():
    state, session, _ = await _state("https://mine.test")
    linked = _Page("https://linked.test")
    _frames(session, {linked: ("F1", None)})
    session.interactions.tabs["F1"] = MagicMock(named=False)

    async def arrives():
        await _popup_page(session, linked)

    _opens_then(session, _Page("https://inbox.test"), arrives)
    await _run(state, "open", tab="inbox")
    assert (await _run(state, "title"))["output"] == "https://linked.test"


@pytest.mark.asyncio
@pytest.mark.parametrize("fails", [False, True])
async def test_a_command_stays_on_its_page_until_tab_new_has_loaded_its_url(fails):
    state, session, (mine,) = await _state("https://mine.test")
    mine.reload = AsyncMock()
    new, release = _Page("https://new.test"), asyncio.Event()

    async def slow_goto(*_args, **_kwargs):
        await release.wait()
        if fails:
            raise RuntimeError("no answer")

    new.goto = slow_goto
    _opens(session, new)
    running = asyncio.ensure_future(_run(state, "tab-new", ["https://new.test"]))
    for _ in range(5):
        await asyncio.sleep(0)
    assert new in session.pages
    await _run(state, "reload")
    mine.reload.assert_awaited_once()
    assert (await _run(state, "adopt", ["1"], tab="work"))["success"] is False
    release.set()
    assert (await running)["success"] is not fails
    # A tab that failed to load is still the one the caller asked for.
    assert (await _run(state, "title"))["output"] == "https://new.test"


@pytest.mark.asyncio
@pytest.mark.parametrize("ticks", [0, 1], ids=["at once", "later"])
async def test_detach_closes_our_popup_that_has_only_just_arrived(ticks):
    ours, popup = _Page("https://ours.test"), _Page("https://popup.test")
    session = Session("default", MagicMock(), [ours], attached(host=True), own_pages=[ours])
    await session.setup_listeners()
    popup.opener = AsyncMock(return_value=ours)
    answer = asyncio.Event()

    async def new_cdp_session(_page):
        await answer.wait()
        raise RuntimeError("no CDP")

    session.context.new_cdp_session = new_cdp_session
    _page_event_handler(session)(popup)
    for _ in range(ticks):
        await asyncio.sleep(0)
    asyncio.get_running_loop().call_later(0.01, answer.set)
    await session.detach()
    popup.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_detach_does_not_wait_forever_for_a_tab_that_is_never_known(monkeypatch):
    monkeypatch.setattr("patchright_cli.daemon.PLACING_SECONDS", 0.05)
    ours, popup = _Page("https://ours.test"), _Page("https://popup.test")
    session = Session("default", MagicMock(), [ours], attached(host=True), own_pages=[ours])
    await session.setup_listeners()
    _slow_popup(session, ours)
    await asyncio.sleep(0)
    await asyncio.wait_for(session.detach(), 2)
    ours.close.assert_awaited_once()
    popup.close.assert_not_awaited()


def _loading_tab_new(state, session, new):
    """Start `tab-new` on `new`, whose URL loads until the returned event is set."""
    release = asyncio.Event()

    async def slow_goto(*_args, **_kwargs):
        await release.wait()

    new.goto = slow_goto
    _opens(session, new)
    return asyncio.ensure_future(_run(state, "tab-new", ["https://new.test"])), release


@pytest.mark.asyncio
async def test_a_popup_of_a_tab_that_still_loads_does_not_move_the_default_tab():
    state, session, _ = await _state("https://mine.test")
    new = _Page("https://new.test")
    running, release = _loading_tab_new(state, session, new)
    for _ in range(5):
        await asyncio.sleep(0)
    popup = await _popup(session, new)
    await _popup(session, popup, "https://next.test")
    assert (await _run(state, "title"))["output"] == "https://mine.test"
    release.set()
    await running
    assert (await _run(state, "title"))["output"] == "https://new.test"
    await _popup(session, new, "https://later.test")
    assert (await _run(state, "title"))["output"] == "https://later.test"


@pytest.mark.asyncio
async def test_closing_the_default_page_does_not_move_it_to_a_tab_that_still_loads():
    state, session, _ = await _state("https://mine.test")
    running, release = _loading_tab_new(state, session, _Page("https://new.test"))
    for _ in range(5):
        await asyncio.sleep(0)
    assert (await _run(state, "tab-close", ["0"]))["success"] is True
    assert (await _run(state, "title"))["code"] == "target_closed"
    release.set()
    assert (await running)["success"] is True
    assert (await _run(state, "title"))["output"] == "https://new.test"


@pytest.mark.asyncio
async def test_adopt_refuses_a_tab_that_tab_new_is_still_describing():
    state, session, _ = await _state("https://mine.test")
    new, asked, release = _Page("https://new.test"), asyncio.Event(), asyncio.Event()

    async def slow_title():
        asked.set()
        await release.wait()
        return "new"

    new.title = slow_title
    _opens(session, new)
    running = asyncio.ensure_future(_run(state, "tab-new"))
    await asked.wait()
    assert (await _run(state, "tab-select", ["0"]))["success"] is True
    assert (await asyncio.wait_for(_run(state, "adopt", ["1"], tab="work"), 2))["success"] is False
    release.set()
    assert (await running)["success"] is True


@pytest.mark.asyncio
async def test_detach_also_waits_for_a_popup_that_arrives_meanwhile():
    ours = _Page("https://ours.test")
    session = Session("default", MagicMock(), [ours], attached(host=True), own_pages=[ours])
    await session.setup_listeners()
    first, first_found = _slow_popup(session, ours)
    detaching = asyncio.ensure_future(session.detach())
    await asyncio.sleep(0)
    second, second_found = _slow_popup(session, ours)
    first_found.set()
    for _ in range(5):
        await asyncio.sleep(0)
    second_found.set()
    await detaching
    first.close.assert_awaited_once()
    second.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_slow_tab_new_does_not_undo_a_later_move_of_the_default_tab():
    state, session, _ = await _state("https://mine.test")
    slow, release = _loading_tab_new(state, session, _Page("https://slow.test"))
    for _ in range(5):
        await asyncio.sleep(0)
    assert (await _run(state, "tab-select", ["0"]))["success"] is True
    release.set()
    await slow
    assert (await _run(state, "title"))["output"] == "https://mine.test"
    # The same between two `tab-new`: the one asked for last wins.
    slow, release = _loading_tab_new(state, session, _Page("https://slower.test"))
    for _ in range(5):
        await asyncio.sleep(0)
    _opens(session, _Page("https://quick.test"))
    await _run(state, "tab-new")
    release.set()
    await slow
    assert (await _run(state, "title"))["output"] == "https://quick.test"


@pytest.mark.asyncio
async def test_a_slow_tab_new_takes_the_default_tab_when_the_later_page_is_gone():
    state, session, (mine, spare) = await _state("https://mine.test", "https://spare.test")
    slow, release = _loading_tab_new(state, session, _Page("https://slow.test"))
    for _ in range(5):
        await asyncio.sleep(0)
    await _run(state, "tab-select", ["1"])
    spare.fire("close")
    release.set()
    await slow
    assert (await _run(state, "title"))["output"] == "https://slow.test"


@pytest.mark.asyncio
async def test_a_popup_of_a_loaded_tab_is_followed_while_another_tab_new_loads():
    state, session, _ = await _state("https://mine.test")
    done = _Page("https://done.test")
    first, first_loaded = _loading_tab_new(state, session, done)
    for _ in range(5):
        await asyncio.sleep(0)
    popup = await _popup(session, done)
    second, second_loaded = _loading_tab_new(state, session, _Page("https://slow.test"))
    for _ in range(5):
        await asyncio.sleep(0)
    first_loaded.set()
    await first
    await _popup(session, popup, "https://next.test")
    assert (await _run(state, "title"))["output"] == "https://next.test"
    second_loaded.set()
    await second


@pytest.mark.asyncio
async def test_closed_openers_stay_bounded_when_chrome_names_them_late(monkeypatch):
    monkeypatch.setattr("patchright_cli.tabs.MAX_CLOSED_OPENERS", 2)
    _, session, _ = await _state("https://mine.test")
    session.registry.shared = True
    pages = [_Page(f"https://{n}.test") for n in range(5)]
    _frames(session, {page: (f"F{n}", None) for n, page in enumerate(pages)})
    answer_now, named = session.context.new_cdp_session, asyncio.Event()

    async def answer_late(page):
        await named.wait()
        return await answer_now(page)

    session.context.new_cdp_session = answer_late
    for page in pages:
        _page_event_handler(session)(page)
    await asyncio.sleep(0)
    for page in pages:
        page.is_closed = lambda: True
        page.fire("close")
    named.set()
    for _ in range(5):
        await asyncio.sleep(0)
    assert [n for n in range(5) if session.registry.opener_with_frame(f"F{n}")] == [3, 4]


def _closes(page):
    page.is_closed = lambda: True
    page.fire("close")


@pytest.mark.asyncio
@pytest.mark.parametrize("last", ["the page", "its target"])
async def test_a_click_on_a_link_to_a_file_leaves_the_default_tab_on_the_page_with_the_link(last):
    """Issue #111: on a busy computer the session takes in a file's tab before Chrome closes it."""
    state, session, (mine,) = await _state("https://mine.test")
    mine.context = session.context
    link = use_refs(session, raw=mine.aria_snapshot.return_value)
    chrome = use_link(mine, link, "https://mine.test/file")
    file, meanwhile = _Page(""), []
    file.wait_for_load_state = AsyncMock()

    async def new_cdp_session(page):
        target = {"targetInfo": {"targetId": "F1"}}
        return MagicMock(send=AsyncMock(return_value=target), detach=AsyncMock()) if page is file else chrome

    session.context.new_cdp_session = new_cdp_session

    async def click(**_):
        chrome.emit("Page.frameRequestedNavigation", frameId="opener", disposition="newTab", url="http://a.test/")
        chrome.emit("Target.targetCreated", targetInfo={"targetId": "F1", "type": "page", "url": ""})
        await _popup_page(session, file)
        meanwhile.append((await _run(state, "title"))["output"])
        closing = [lambda: _closes(file), lambda: chrome.emit("Target.targetDestroyed", targetId="F1")]
        for close in closing if last == "its target" else reversed(closing):
            close()

    link.click = click
    clicked = await _run(state, "click", ["e1"], modifiers="ControlOrMeta")
    assert "### New tab\n- It closed without a page" in clicked["output"]
    assert "Page URL: https://mine.test" in clicked["output"]
    assert meanwhile == ["https://mine.test"]
    assert (await _run(state, "title"))["output"] == "https://mine.test"


@pytest.mark.asyncio
async def test_the_default_tab_goes_to_a_new_tab_whose_page_comes_late():
    state, session, (mine,) = await _state("https://mine.test")
    late = await _popup(session, mine, "")
    late.fire("framenavigated")  # still no address
    assert (await _run(state, "title"))["output"] == "https://mine.test"
    late.url = "https://late.test"
    late.title.return_value = "late"
    late.fire("framenavigated")
    assert (await _run(state, "title"))["output"] == "late"
    assert late.listeners("framenavigated") == mine.listeners("framenavigated")


@pytest.mark.asyncio
async def test_a_new_tab_that_has_its_address_is_not_listened_to_for_one():
    _, session, (mine,) = await _state("https://mine.test")
    popup = await _popup(session, mine, "https://popup.test")
    assert session.page is popup
    assert popup.listeners("framenavigated") == mine.listeners("framenavigated")


@pytest.mark.asyncio
async def test_a_popup_that_closes_after_it_had_an_address_leaves_the_default_tab_without_a_page():
    state, session, (mine,) = await _state("https://mine.test")
    _closes(await _popup(session, mine))
    assert (await _run(state, "title"))["code"] == "target_closed"


@pytest.mark.asyncio
async def test_a_tab_close_during_another_callers_close_does_not_hit_the_tab_that_moved_up():
    """Issue #79: index 1 is `one` when the caller reads it, and `two` once `one` is closing."""
    state, session, _ = await _state("https://mine.test")
    one = await _with_named_tab(state, session, "one")
    two = await _with_named_tab(state, session, "two")
    release = asyncio.Event()
    one.close = AsyncMock(side_effect=release.wait)
    closing = asyncio.ensure_future(_run(state, "close", tab="one"))
    await asyncio.sleep(0)
    refused = await _run(state, "tab-close", ["1"])
    release.set()
    assert (await closing)["success"] is True
    assert refused["success"] is False and "close --tab two" in refused["output"]
    two.close.assert_not_awaited()
    assert (await _run(state, "title", tab="two"))["output"] == "https://two.test"
    assert (await _run(state, "title"))["output"] == "https://mine.test"


@pytest.mark.asyncio
async def test_a_frame_that_leaves_and_is_removed_is_let_go():
    _, session, (page,) = await _state("https://a.test")
    iframe = MagicMock(page=page)
    session.interactions.on_request(MagicMock(frame=iframe, redirected_from=None))
    assert session.is_leaving(iframe)
    page.fire("framedetached", iframe)
    assert not session.is_leaving(iframe)
