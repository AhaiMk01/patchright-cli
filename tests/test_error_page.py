"""A navigation that ends on Chrome's error page fails (#90). tests/test_e2e.py::TestErrorPage uses a real Chrome."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from patchright_cli.daemon import Session
from tests.ref_helpers import use_link, use_refs
from tests.test_downloads import _open, _Page, _run

ERROR_PAGE = "chrome-error://chromewebdata/"
DEAD = "http://127.0.0.1:47999/"


def _fire(page, event, value) -> None:
    for handler in list(page.handlers.get(event, [])):
        handler(value)


def _fail(page, url=DEAD, reason="net::ERR_CONNECTION_REFUSED", *, frame=None, navigation=True) -> None:
    request = MagicMock(url=url, failure=reason, frame=frame or page.main_frame)
    request.is_navigation_request.return_value = navigation
    _fire(page, "requestfailed", request)


def _page(url="https://site.example/"):
    page = _Page(url)
    page.main_frame = MagicMock()
    page.reload = AsyncMock()
    return page


def _navigates(page, ends_on, *failures):
    async def navigate(*_args):
        for failure in failures:
            _fail(page, **failure)
        page.url = ends_on

    page.goto = page.reload = AsyncMock(side_effect=navigate)


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["goto", "reload", "tab-new"])
async def test_ending_on_the_error_page_fails_with_the_address_and_the_reason(tmp_path, command):
    page = _page()
    state, session = await _open(page)
    target = page
    if command == "tab-new":
        target = _page("about:blank")
        session.context.new_page = AsyncMock(return_value=target)
        session.context.new_cdp_session = AsyncMock(side_effect=RuntimeError)
    # The second failure is Chrome giving up one navigation for another, which says nothing about the error page.
    _navigates(target, ERROR_PAGE, {}, {"url": "https://site.example/f", "reason": "net::ERR_ABORTED"})

    reply = await _run(state, tmp_path, command, [] if command == "reload" else ["https://site.example/js"])

    assert reply == {"success": False, "output": f"Error: net::ERR_CONNECTION_REFUSED at {DEAD}"}
    assert ERROR_PAGE not in session._history


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("ends_on", "failure"),
    [
        ("https://site.example/next", {}),
        (ERROR_PAGE, {"reason": "net::ERR_ABORTED"}),
        (ERROR_PAGE, {"frame": "an iframe"}),
        (ERROR_PAGE, {"navigation": False}),
    ],
    ids=["another-navigation-arrived", "cancelled", "iframe", "not-a-navigation"],
)
async def test_other_failed_requests_are_not_the_commands(tmp_path, ends_on, failure):
    """A page that was on an error page before the command stays on it when nothing new loads."""
    page = _page(ERROR_PAGE)
    state, _ = await _open(page)
    _navigates(page, ends_on, failure)

    reply = await _run(state, tmp_path, "goto", ["https://site.example/next"])

    assert reply["success"] is True, reply


@pytest.mark.asyncio
async def test_a_file_saved_from_an_error_page_is_no_failure(tmp_path):
    """Chrome retries the error page's address by itself, also while the file is on its way."""
    page = _page(ERROR_PAGE)
    state, _ = await _open(page)

    async def goto(_url):
        _fail(page)
        page.download("report.csv")
        raise RuntimeError("Page.goto: Download is starting")

    page.goto = AsyncMock(side_effect=goto)

    reply = await _run(state, tmp_path, "goto", ["https://site.example/report"])

    assert reply["success"] is True, reply


@pytest.mark.asyncio
@pytest.mark.parametrize("href", ["https://blocked.example/", None], ids=["link", "button"])
@pytest.mark.parametrize("blocked", [True, False])
async def test_a_click_to_a_page_that_chrome_blocks_before_any_request_fails(tmp_path, href, blocked):
    """A policy of the browser does that. No request fails then, and only Chrome's event has the address."""
    page = _page()
    page.context = MagicMock()
    state, session = await _open(page)
    locator = MagicMock()
    chrome = use_link(page, locator, href)
    page.frames = [page.main_frame]
    use_refs(session, locator)
    arrives = {"id": "opener", "loaderId": "next", "url": "https://blocked.example/"}
    if blocked:
        arrives = {"id": "opener", "loaderId": "next", "url": ERROR_PAGE, "unreachableUrl": "https://blocked.example/"}

    async def click(**_options):
        chrome.emit("Page.frameRequestedNavigation", frameId="opener", disposition="currentTab")
        chrome.emit("Page.frameStartedLoading", frameId="opener")
        page.url = arrives["url"]
        _fire(page, "framenavigated", page.main_frame)
        chrome.emit("Page.frameNavigated", frame=arrives)
        chrome.emit("Page.frameStoppedLoading", frameId="opener")

    locator.click = click

    reply = await _run(state, tmp_path, "click", ["e1"])

    assert reply["success"] is not blocked, reply
    if blocked:
        assert "https://blocked.example/" in reply["output"]


def test_the_error_page_never_enters_the_history():
    """A file saved by a page left on it, or an `attach` to such a tab, would record it, and going there fails."""
    session = Session("s", MagicMock())
    session.push_history("https://site.example/a")
    session.push_history(ERROR_PAGE)
    assert session._history == ["https://site.example/a"]
