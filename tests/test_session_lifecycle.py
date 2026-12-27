"""Sessions and tabs that go away or arrive while `open` runs."""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from patchright_cli.daemon import DaemonState, Session, handle_command

URL = "https://site.example/"


class _Target:
    """A page or context whose events the test fires, as Chrome would."""

    def __init__(self):
        self._handlers: dict[str, list] = {}

    def on(self, event, handler):
        self._handlers.setdefault(event, []).append(handler)

    def remove_listener(self, event, handler):
        self._handlers.get(event, []).remove(handler)

    def fire(self, event: str, *args) -> None:
        for handler in list(self._handlers.get(event, [])):
            handler(*(args or (self,)))


class _Page(_Target):
    def __init__(self, url: str = "about:blank"):
        super().__init__()
        self.url = url
        self.closed = False
        self.main_frame = object()
        self.title = AsyncMock(return_value="Site")
        self.aria_snapshot = AsyncMock(return_value='- heading "Site" [ref=e1]')
        self.goto = AsyncMock(side_effect=self._goto)
        self.close = AsyncMock(side_effect=self._close)
        self.bring_to_front = AsyncMock()
        self.opener = AsyncMock(return_value=None)
        self.set_default_timeout = MagicMock()
        self.set_default_navigation_timeout = MagicMock()

    async def _goto(self, url, **_options):
        self.url = url

    async def _close(self):
        self.closed = True

    def is_closed(self) -> bool:
        return self.closed


class _Context(_Target):
    """A Chrome this daemon launched: its first page, and a new one for each `new_page`."""

    def __init__(self):
        super().__init__()
        self.pages = [_Page()]
        self.opened: list[_Page] = []
        self.new_page = AsyncMock(side_effect=self._new_page)
        self.close = AsyncMock()
        self.new_cdp_session = AsyncMock(side_effect=RuntimeError("no CDP in unit tests"))

    async def _new_page(self):
        page = _Page()
        self.opened.append(page)
        self.fire("page", page)
        await asyncio.sleep(0)
        return page


async def _run(state, command, *args, **options):
    options = {name.replace("_", "-"): value for name, value in options.items()}
    return await handle_command(state, {"command": command, "args": list(args), "options": options})


async def _state(*pages: _Page) -> tuple[DaemonState, Session]:
    """A daemon whose session `default` has `pages`."""
    context = _Context()
    session = Session("default", context, list(pages))
    await session.setup_listeners()
    state = DaemonState()
    state.sessions["default"] = session
    return state, session


# -- help when the default tab has no page ------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["title", "open"])
async def test_the_help_of_a_default_tab_without_a_page_names_open(command):
    page = _Page("https://a.test")
    state, _ = await _state(page, _Page("https://b.test"))
    page.fire("close")

    reply = await _run(state, command)

    assert "has no page" in reply["output"] and "help: run `open <url>`" in reply["output"]


# -- a command's timeouts stay on its own page --------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "command, args", [("tab-new", [URL]), ("tab-new", []), ("tab-select", ["1"]), ("tab-list", [])]
)
async def test_a_command_that_works_elsewhere_leaves_the_current_pages_timeouts(command, args):
    page, other = _Page("https://a.test"), _Page("https://b.test")
    state, _ = await _state(page, other)

    reply = await _run(state, command, *args, timeout_navigation="50", timeout_action="60")

    assert reply["success"] is True, reply
    page.set_default_navigation_timeout.assert_not_called()
    page.set_default_timeout.assert_not_called()


# -- the history of a first `open` --------------------------------------------


@pytest.fixture
def launching(monkeypatch):
    """A daemon with no session yet, and the Chromes it launches, in order."""
    launched: list[_Context] = []
    state = DaemonState()
    state.playwright = MagicMock(devices={})

    async def launch(*_args, **_options):
        launched.append(_Context())
        return launched[-1]

    monkeypatch.setattr(state, "_launch", AsyncMock(side_effect=launch))
    return state, launched


@pytest.mark.asyncio
async def test_the_first_open_records_the_page_that_loaded_the_url_not_its_popup(launching):
    state, _ = launching
    popup = _Page("https://popup.example/")

    async def launch(*_args, **_options):
        context = _Context()
        page = context.pages[0]
        popup.opener.return_value = page

        async def goto(url, **_options):
            page.url = url
            context.fire("page", popup)
            await asyncio.sleep(0.01)

        page.goto.side_effect = goto
        return context

    state._launch.side_effect = launch

    opened = await _run(state, "open", URL)
    assert "https://popup.example/" in opened["output"]
    await _run(state, "goto", "https://next.example/")
    back = await _run(state, "go-back")

    assert f"Page URL: {URL}" in back["output"], back
