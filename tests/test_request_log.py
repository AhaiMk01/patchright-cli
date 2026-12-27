import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from patchright_cli.daemon import DaemonState, Session, handle_command
from tests.session_helpers import attached


class _Page:
    def __init__(self):
        self.url = "https://site.example/"
        self.handlers: dict[str, list] = {}
        self.title = AsyncMock(return_value="Site")
        self.close = AsyncMock()
        self.aria_snapshot = AsyncMock(return_value='- heading "Site" [ref=e1]')

    def on(self, event, handler):
        self.handlers.setdefault(event, []).append(handler)

    def remove_listener(self, event, handler):
        self.handlers[event].remove(handler)

    def is_closed(self) -> bool:
        return False


class _Context:
    """Hands requests to the context's listeners, as Patchright does for every page."""

    def __init__(self, *pages):
        self.pages = list(pages)
        self.handlers: dict[str, list] = {}

    def on(self, event, handler):
        self.handlers.setdefault(event, []).append(handler)

    def fire(self, event, value) -> None:
        for handler in self.handlers.get(event, []):
            handler(value)

    def request(self, url: str, page=None, *, service_worker=None):
        req = _Request(url, page, service_worker)
        self.fire("request", req)
        return req


class _Request:
    method, resource_type, headers, post_data = "GET", "fetch", {}, None

    def __init__(self, url, page, service_worker=None):
        self.url, self.page, self.service_worker = url, page, service_worker

    @property
    def frame(self):
        if self.page is None:
            raise RuntimeError("Frame for this navigation request is not available")
        return MagicMock(page=self.page)


@pytest.fixture
async def opened():
    page = _Page()
    context = _Context(page)
    session = Session("default", context, [page])
    await session.setup_listeners()
    state = MagicMock(spec=DaemonState)
    state.sessions = {"default": session}
    state.shutdown_event = None
    return state, session, context


async def _run(state, command, args=None, **options):
    return await handle_command(state, {"command": command, "args": args or [], "options": options})


@pytest.mark.asyncio
async def test_a_request_id_is_not_reused_after_clear(opened):
    state, _session, context = opened
    context.request("https://site.example/a")
    context.request("https://site.example/b")
    before = await _run(state, "requests", clear=True)
    context.request("https://site.example/c")
    after = await _run(state, "requests")

    assert [r["id"] for r in before["data"]] == [0, 1]
    assert [r["id"] for r in after["data"]] == [2]
    assert (await _run(state, "request", ["0"]))["success"] is False
    assert "https://site.example/c" in (await _run(state, "request", ["2"]))["output"]


@pytest.mark.asyncio
async def test_the_request_log_keeps_the_latest_1000_under_their_own_ids(opened):
    state, _session, context = opened
    for i in range(1003):
        context.request(f"https://site.example/{i}")

    assert (await _run(state, "requests"))["total"] == 1000
    assert (await _run(state, "request", ["2"]))["success"] is False
    assert "https://site.example/3\n" in (await _run(state, "request", ["3"]))["output"]
    assert "https://site.example/1002\n" in (await _run(state, "request", ["1002"]))["output"]


@pytest.mark.asyncio
async def test_the_console_buffer_keeps_the_latest_1000(opened):
    state, session, context = opened
    session.start_console_capture = AsyncMock(return_value=True)
    for i in range(1003):
        session._on_console_event({"type": "log", "args": [{"value": f"m{i}"}]}, context.pages[0])

    reply = await _run(state, "console")
    assert reply["total"] == 1000
    assert reply["data"][-1]["text"] == "m1002"


@pytest.mark.asyncio
async def test_open_records_the_requests_of_the_page_it_opens(monkeypatch):
    page = _Page()
    context = _Context(page)
    page.goto = AsyncMock(side_effect=lambda url, **_: context.request(url, page) and None)
    state = DaemonState()
    state.playwright = MagicMock(devices={})
    monkeypatch.setattr(state, "_launch", AsyncMock(return_value=context))
    monkeypatch.setattr(state, "_claim_profile", MagicMock())

    await _run(state, "open", ["https://site.example/first"])

    reply = await _run(state, "requests")
    assert [r["url"] for r in reply["data"]] == ["https://site.example/first"]


async def _urls(state):
    return [r["url"] for r in (await _run(state, "requests"))["data"]]


@pytest.mark.asyncio
async def test_a_request_sent_before_its_new_tab_is_known_is_recorded_with_its_status(opened):
    """Issue #78: Chrome reports a popup's document request before the popup itself."""
    state, _session, context = opened
    req = context.request("https://site.example/popup")
    context.fire("response", MagicMock(request=req, status=200, status_text="OK", headers={}))
    [entry] = (await _run(state, "requests"))["data"]
    assert (entry["url"], entry["status"]) == ("https://site.example/popup", 200)


@pytest.mark.asyncio
async def test_a_service_workers_requests_are_not_recorded(opened):
    state, _session, context = opened
    context.request("https://site.example/sw-fetch", service_worker=object())
    assert await _urls(state) == []


async def _settle():
    for _ in range(5):
        await asyncio.sleep(0)


@pytest.fixture
async def host():
    """A session in a Host Context: one page of the person's, one of ours."""
    theirs, ours = _Page(), _Page()
    context = _Context(theirs, ours)
    session = Session("default", context, [theirs, ours], attached(host=True), own_pages=[ours])
    await session.setup_listeners()
    state = MagicMock(spec=DaemonState)
    state.sessions = {"default": session}
    state.shutdown_event = None
    return state, session, context, theirs, ours


@pytest.mark.asyncio
@pytest.mark.parametrize("opener", ["theirs", "ours", None])
async def test_a_host_contexts_new_tab_is_recorded_only_once_it_is_known_to_be_ours(host, opener):
    state, session, context, theirs, ours = host
    popup = _Page()
    popup.opener = AsyncMock(return_value={"theirs": theirs, "ours": ours, None: None}[opener])
    early = context.request("https://bank.example/login")  # no page yet
    context.fire("response", MagicMock(request=early, status=302, status_text="Found", headers={}))
    early.page = popup
    context.request("https://bank.example/early-script", popup)
    context.request("https://site.example/ours", ours)
    assert await _urls(state) == ["https://site.example/ours"]

    context.fire("page", popup)
    await _settle()
    context.request("https://bank.example/late", popup)

    data = (await _run(state, "requests"))["data"]
    expected = ["https://site.example/ours"]
    if opener == "ours":
        expected = [
            "https://bank.example/login",
            "https://bank.example/early-script",
            "https://site.example/ours",
            "https://bank.example/late",
        ]
        assert data[0]["status"] == 302
        assert [r["id"] for r in data] == [0, 1, 2, 3]
    assert [r["url"] for r in data] == expected
    assert session._unclaimed_requests == []


@pytest.mark.asyncio
async def test_a_host_pages_own_requests_are_not_kept(host):
    state, session, context, theirs, _ours = host
    context.request("https://bank.example/login", theirs)
    assert await _urls(state) == []
    assert session._unclaimed_requests == []


@pytest.mark.asyncio
async def test_clear_also_drops_requests_whose_tab_is_not_known_yet(host):
    state, session, context, _theirs, ours = host
    popup = _Page()
    popup.opener = AsyncMock(return_value=ours)
    context.request("https://site.example/before", popup)
    await _run(state, "requests", clear=True)
    context.request("https://site.example/after", popup)
    context.fire("page", popup)
    await _settle()
    assert await _urls(state) == ["https://site.example/after"]


@pytest.mark.asyncio
async def test_a_popup_of_our_popup_is_ours_even_when_it_is_looked_up_first(host):
    state, session, context, _theirs, ours = host
    first, second, found = _Page(), _Page(), asyncio.Event()

    async def look_up():
        await found.wait()
        return ours

    first.opener = look_up
    second.opener = AsyncMock(return_value=first)
    context.request("https://site.example/second", second)
    context.fire("page", first)
    context.fire("page", second)
    await _settle()
    found.set()
    await _settle()
    assert await _urls(state) == ["https://site.example/second"]
    assert (await _run(state, "tab-close", [str(session.pages.index(second))]))["success"] is True
