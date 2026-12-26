from unittest.mock import AsyncMock, MagicMock

import pytest

from patchright_cli.daemon import DaemonState, Session, handle_command


class _Page:
    def __init__(self):
        self.url = "https://site.example/"
        self.handlers: dict[str, list] = {}
        self.title = AsyncMock(return_value="Site")
        self.aria_snapshot = AsyncMock(return_value='- heading "Site" [ref=e1]')

    def on(self, event, handler):
        self.handlers.setdefault(event, []).append(handler)

    def remove_listener(self, event, handler):
        self.handlers[event].remove(handler)

    def is_closed(self) -> bool:
        return False

    def request(self, url: str) -> None:
        req = MagicMock(method="GET", url=url, resource_type="fetch", headers={}, post_data=None)
        for handler in self.handlers.get("request", []):
            handler(req)


@pytest.fixture
async def opened():
    page = _Page()
    session = Session("default", MagicMock(), [page])
    await session.setup_listeners()
    state = MagicMock(spec=DaemonState)
    state.sessions = {"default": session}
    state.shutdown_event = None
    return state, session, page


async def _run(state, command, args=None, **options):
    return await handle_command(state, {"command": command, "args": args or [], "options": options})


@pytest.mark.asyncio
async def test_a_request_id_is_not_reused_after_clear(opened):
    state, _session, page = opened
    page.request("https://site.example/a")
    page.request("https://site.example/b")
    before = await _run(state, "requests", clear=True)
    page.request("https://site.example/c")
    after = await _run(state, "requests")

    assert [r["id"] for r in before["data"]] == [0, 1]
    assert [r["id"] for r in after["data"]] == [2]
    assert (await _run(state, "request", ["0"]))["success"] is False
    assert "https://site.example/c" in (await _run(state, "request", ["2"]))["output"]


@pytest.mark.asyncio
async def test_the_request_log_keeps_the_latest_1000_under_their_own_ids(opened):
    state, _session, page = opened
    for i in range(1003):
        page.request(f"https://site.example/{i}")

    assert (await _run(state, "requests"))["total"] == 1000
    assert (await _run(state, "request", ["2"]))["success"] is False
    assert "https://site.example/3\n" in (await _run(state, "request", ["3"]))["output"]
    assert "https://site.example/1002\n" in (await _run(state, "request", ["1002"]))["output"]


@pytest.mark.asyncio
async def test_the_console_buffer_keeps_the_latest_1000(opened):
    state, session, page = opened
    session.start_console_capture = AsyncMock(return_value=True)
    for i in range(1003):
        session._on_console_event({"type": "log", "args": [{"value": f"m{i}"}]}, page)

    reply = await _run(state, "console")
    assert reply["total"] == 1000
    assert reply["data"][-1]["text"] == "m1002"


@pytest.mark.asyncio
async def test_open_records_the_requests_of_the_page_it_opens():
    page = _Page()
    page.goto = AsyncMock(side_effect=page.request)
    context = MagicMock(pages=[page])
    browser = MagicMock(contexts=[], new_context=AsyncMock(return_value=context))
    state = DaemonState()
    state.playwright = MagicMock(devices={})
    state.playwright.chromium.connect_over_cdp = AsyncMock(return_value=browser)

    await state.get_or_create_session("default", cdp_endpoint="http://127.0.0.1:9", url="https://site.example/first")

    reply = await _run(state, "requests")
    assert [r["url"] for r in reply["data"]] == ["https://site.example/first"]
