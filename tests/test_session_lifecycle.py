"""Sessions and tabs that go away or arrive while `open` runs."""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from patchright_cli import daemon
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
    context.pages = list(pages)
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


# -- `open` after the browser ended -------------------------------------------


class TargetClosedError(Exception):
    """Patchright's, matched by name."""


def _end(context: _Context) -> None:
    """Chrome ends: its pages report they closed, then the context does, and nothing works on it."""
    for page in [*context.pages, *context.opened]:
        page.closed = True
        page.fire("close")
    context.fire("close")
    context.new_page.side_effect = TargetClosedError("BrowserContext.new_page: Target page has been closed")
    context.cookies = AsyncMock(side_effect=TargetClosedError("BrowserContext.cookies: has been closed"))


EVERY_OPEN = [
    ("open", [URL], {}),
    ("open", [], {}),
    ("open", [URL], {"tab": "mail"}),
    ("open", [], {"tab": "mail"}),
    ("open", [URL], {"background": True}),
    ("background-open", [], {}),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("command, args, options", EVERY_OPEN)
async def test_every_open_starts_an_ended_session_again(launching, command, args, options):
    state, launched = launching
    await _run(state, "open", URL)
    _end(launched[0])

    reply = await _run(state, command, *args, headed=True, **options)

    assert reply["success"] is True, reply
    assert "Replaced stale session 'default': its browser had ended" in reply["output"]
    assert len(launched) == 2
    # With this request's own options.
    assert state._launch.await_args.args[1] is False
    assert list(state.profile_owners.values()) == ["default"]
    assert "had ended" not in (await _run(state, "open"))["output"]


@pytest.mark.asyncio
async def test_an_ended_session_reopens_on_another_profile(launching):
    state, launched = launching
    await _run(state, "open", profile="first")
    _end(launched[0])

    reply = await _run(state, "open", profile="second")

    assert reply["success"] is True, reply
    assert state.profile_owners == {state.sessions["default"].profile.key: "default"}
    assert state.sessions["default"].profile.name == "second"


@pytest.mark.asyncio
async def test_an_ended_session_does_not_hold_its_profile_against_another(launching):
    state, launched = launching
    await _run(state, "open", profile="shared")
    _end(launched[0])

    reply = await _run(state, "open", session="other", profile="shared")

    assert reply["success"] is True, reply
    assert "its browser had ended" in reply["output"]
    assert list(state.sessions) == ["other"] and list(state.profile_owners.values()) == ["other"]


@pytest.mark.asyncio
async def test_an_attach_over_an_ended_launched_session_frees_its_profile_first(launching):
    """Another session may take the profile while the attach is still connecting."""
    state, launched = launching
    await _run(state, "open", profile="shared")
    _end(launched[0])
    connecting = asyncio.Event()

    async def connect(*_args, **_kwargs):
        connecting.set()
        await asyncio.Event().wait()

    state.playwright = MagicMock()
    state.playwright.chromium.connect_over_cdp = connect
    attach = asyncio.ensure_future(_run(state, "attach", cdp="http://127.0.0.1:9222"))
    await asyncio.wait_for(connecting.wait(), 5)

    assert state.profile_owners == {}
    other = await _run(state, "open", session="other", profile="shared")
    attach.cancel()

    assert other["success"] is True, other
    assert list(state.profile_owners.values()) == ["other"]


@pytest.mark.asyncio
async def test_opens_that_meet_an_ended_session_together_start_one_browser(launching):
    state, launched = launching
    await _run(state, "open")
    _end(launched[0])

    replies = await asyncio.gather(_run(state, "open", URL, tab="a"), _run(state, "open", URL, tab="b"))

    assert [reply["success"] for reply in replies] == [True, True], replies
    assert len(launched) == 2


@pytest.mark.asyncio
async def test_a_session_without_pages_on_a_live_browser_is_not_started_again(launching):
    state, launched = launching
    await _run(state, "open")
    launched[0].pages[0].fire("close")

    reply = await _run(state, "open", URL)

    assert reply["success"] is True and "had ended" not in reply["output"], reply
    assert len(launched) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "command, code",
    [("title", "no_page"), ("tab-close", "no_page"), ("tab-new", "target_closed"), ("cookie-list", "target_closed")],
)
async def test_other_commands_on_an_ended_session_name_open(launching, command, code):
    state, launched = launching
    await _run(state, "open")
    _end(launched[0])

    reply = await _run(state, command)

    assert reply["success"] is False and reply["code"] == code, reply
    assert reply["output"] == (
        "The browser of session 'default' has ended.\nhelp: run `open [url]` to start the session again"
    )


@pytest.mark.asyncio
async def test_an_ended_attached_session_names_attach():
    state, session = await _state(_Page())
    session.is_attached, session.cdp_endpoint = True, "http://127.0.0.1:9222"
    _end(session.context)

    reply = await _run(state, "title")

    assert reply["code"] == "no_page"
    assert "help: run `attach --cdp=http://127.0.0.1:9222`" in reply["output"]


@pytest.mark.asyncio
@pytest.mark.parametrize("context_mode", ["new", "host"])
async def test_a_named_tab_of_an_ended_attached_session_names_attach(context_mode):
    """`open <url>` there would swap the attachment for a launched browser."""
    state, session = await _state(_Page())
    session.is_attached, session.cdp_endpoint = True, "http://127.0.0.1:9222"
    session.uses_host_context = context_mode == "host"
    _end(session.context)

    reply = await _run(state, "title", tab="inbox")

    step = "attach --cdp=http://127.0.0.1:9222" + (" --context=host" if context_mode == "host" else "")
    assert reply["code"] == "tab_not_open"
    assert f"help: run `{step}` to start" in reply["output"], reply


@pytest.mark.asyncio
async def test_tab_list_of_a_session_with_no_page_names_a_command_that_opens_one():
    page = _Page()
    state, _ = await _state(page)
    page.fire("close")

    reply = await _run(state, "tab-list")

    assert "(`open <url>` opens one)" in reply["output"], reply
    assert reply["browser_ended"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("attached, step", [(False, "open [url]"), (True, "attach --cdp=http://127.0.0.1:9222")])
async def test_tab_list_of_an_ended_session_names_the_step_that_starts_it_again(attached, step):
    state, session = await _state()
    session.is_attached, session.cdp_endpoint = attached, "http://127.0.0.1:9222" if attached else None
    _end(session.context)

    reply = await _run(state, "tab-list")

    assert f"(`{step}` starts the browser again)" in reply["output"], reply
    assert reply["data"] == [] and reply["browser_ended"] is True


# -- tabs that are still opening ----------------------------------------------


def _holds_new_pages(context: _Context) -> asyncio.Event:
    """`new_page` shows Chrome's page at once, and returns when the test lets it."""
    release = asyncio.Event()

    async def new_page():
        page = _Page()
        context.opened.append(page)
        context.fire("page", page)
        await release.wait()
        return page

    context.new_page.side_effect = new_page
    return release


async def _settle() -> None:
    for _ in range(20):
        await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_two_opens_of_one_new_tab_share_its_page(launching):
    state, launched = launching
    await _run(state, "open")
    release = _holds_new_pages(launched[0])

    opens = [asyncio.ensure_future(_run(state, "open", URL, tab="mail")) for _ in range(2)]
    await _settle()
    release.set()
    replies = await asyncio.gather(*opens)

    assert [reply["success"] for reply in replies] == [True, True], replies
    assert len(launched[0].opened) == 1
    listed = (await _run(state, "tab-list"))["data"]
    assert [tab["url"] for tab in listed] == ["about:blank", URL]


@pytest.mark.asyncio
async def test_an_open_behind_one_that_could_not_open_the_tab_opens_it(launching):
    state, launched = launching
    await _run(state, "open")
    new_page = launched[0].new_page.side_effect
    failures = [RuntimeError("Chrome could not open a page")]

    async def fails_once():
        await asyncio.sleep(0)
        if failures:
            raise failures.pop()
        return await new_page()

    launched[0].new_page.side_effect = fails_once

    first, second = await asyncio.gather(_run(state, "open", tab="mail"), _run(state, "open", tab="mail"))

    assert (first["success"], second["success"]) == (False, True), (first, second)


@pytest.mark.asyncio
async def test_closing_the_last_open_tab_keeps_a_session_that_is_opening_another(launching):
    state, launched = launching
    await _run(state, "open", tab="a")
    release = _holds_new_pages(launched[0])
    opening = asyncio.ensure_future(_run(state, "open", tab="b"))
    await _settle()

    closed = await _run(state, "close", tab="a")
    release.set()
    opened = await opening

    assert "1 tab(s) still in use" in closed["output"] and "plus 1 unused page(s)" in closed["output"], closed
    assert opened["success"] is True, opened
    assert "it was the last tab in use" in (await _run(state, "close", tab="b"))["output"]


@pytest.mark.asyncio
async def test_a_tab_the_sessions_guard_is_still_checking_is_in_use(launching, monkeypatch):
    state, _ = launching
    await _run(state, "open", tab="a")
    release = asyncio.Event()

    async def slow_lookup(_session, _url, _web_only=False):
        await release.wait()

    monkeypatch.setattr(Session, "check_navigation", slow_lookup)
    opening = asyncio.ensure_future(_run(state, "open", URL, tab="b"))
    await _settle()

    closed = await _run(state, "close", tab="a")
    release.set()

    assert "still in use" in closed["output"], closed
    assert (await opening)["success"] is True


@pytest.mark.asyncio
async def test_a_tab_new_that_still_loads_keeps_the_session_open(launching):
    state, launched = launching
    await _run(state, "open", tab="a")
    release = _holds_new_pages(launched[0])
    opening = asyncio.ensure_future(_run(state, "tab-new"))
    await _settle()

    closed = await _run(state, "close", tab="a")
    release.set()

    assert "still in use" in closed["output"], closed
    assert (await opening)["success"] is True


@pytest.mark.asyncio
async def test_an_open_whose_browser_closes_while_the_tab_opens_still_replies(launching):
    """Patchright can leave `new_page` unanswered then, and the command held the daemon up for good."""
    state, launched = launching
    await _run(state, "open", tab="a")
    _holds_new_pages(launched[0])  # and never lets one go
    launched[0].close.side_effect = lambda: launched[0].fire("close")
    opening = asyncio.ensure_future(_run(state, "open", tab="b"))
    await _settle()

    await _run(state, "close")
    reply = await asyncio.wait_for(opening, 5)

    assert reply["success"] is False and reply["code"] == "target_closed", reply


@pytest.mark.asyncio
async def test_an_open_sent_during_a_close_keeps_its_profile(launching):
    """The `close` still running released the new session's claim, and another session could take the profile."""
    state, launched = launching
    await _run(state, "open")
    closing = asyncio.Event()

    async def slow_close():
        await closing.wait()

    launched[0].close.side_effect = slow_close
    close = asyncio.ensure_future(_run(state, "close"))
    await _settle()
    again = asyncio.ensure_future(_run(state, "open"))
    await _settle()
    assert len(launched) == 1, "the new Chrome must wait for the old one"
    closing.set()

    assert (await close)["success"] is True and (await again)["success"] is True
    assert list(state.profile_owners.values()) == ["default"]


@pytest.mark.asyncio
@pytest.mark.parametrize("late", [0, 0.05])
@pytest.mark.parametrize("command, options", [("open", {"tab": "b"}), ("tab-new", {})])
async def test_a_page_that_arrives_after_the_browser_closed_is_no_success(launching, command, options, late):
    state, launched = launching
    await _run(state, "open", tab="a")

    async def new_page():
        launched[0].fire("close")
        await asyncio.sleep(late)
        return _Page()

    launched[0].new_page.side_effect = new_page

    reply = await _run(state, command, **options)

    assert reply["success"] is False and reply["code"] == "target_closed", reply


# -- closing while an `open` is busy -------------------------------------------


def _never_answers_for_proxies(monkeypatch) -> asyncio.Event:
    """The DNS lookup of a `--proxy` host answers when the test lets it."""
    answer = asyncio.Event()

    async def check_url(_guard, _url, what):
        if what == "Proxy":
            await answer.wait()

    monkeypatch.setattr(daemon.NetworkGuard, "check_url", check_url)
    return answer


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["close", "close-all", "kill-all"])
async def test_closing_does_not_wait_for_an_open_that_looks_up_its_proxy(launching, monkeypatch, command):
    state, _ = launching
    state.shutdown_event = asyncio.Event()
    await _run(state, "open")
    _never_answers_for_proxies(monkeypatch)
    busy = asyncio.ensure_future(_run(state, "open", block_networks="private", proxy="http://proxy.example"))
    await _settle()

    other = await asyncio.wait_for(_run(state, "open"), 5)
    closed = await asyncio.wait_for(_run(state, command), 5)

    assert other["success"] is True and closed["success"] is True and not state.sessions
    assert state.shutdown_event.is_set() is (command == "kill-all")
    busy.cancel()


@pytest.mark.asyncio
async def test_close_does_not_wait_for_an_open_that_asks_the_browser_for_its_context(monkeypatch):
    state, session = await _state(_Page())
    session.is_attached, session.cdp_endpoint = True, "http://127.0.0.1:9222"

    async def no_answer(*_args):
        await asyncio.Event().wait()

    monkeypatch.setattr(daemon, "browser_context_id", no_answer)
    busy = asyncio.ensure_future(_run(state, "open", background=True))
    await _settle()

    closed = await asyncio.wait_for(_run(state, "close"), 5)

    assert closed["success"] is True and not state.sessions
    busy.cancel()


@pytest.mark.asyncio
async def test_kill_all_gives_up_a_session_that_is_still_starting(launching):
    """Its client got no answer, and the daemon stayed up for it after `kill-all` had replied."""
    state, _ = launching

    async def never(*_args, **_kwargs):
        await asyncio.Event().wait()

    state._launch.side_effect = never
    opening = asyncio.ensure_future(_run(state, "open"))
    await _settle()

    await _run(state, "kill-all")
    reply = await asyncio.wait_for(opening, 5)
    later = await _run(state, "open")

    assert reply["success"] is False and "daemon is stopping" in reply["output"], reply
    assert later["success"] is False and "daemon is stopping" in later["output"], later
    assert not state.sessions and not state.profile_owners


# -- who is using a session ----------------------------------------------------


def _holds_the_navigation_guard(monkeypatch, *, refuse: bool = False) -> asyncio.Event:
    """The session's check of a URL answers when the test lets it."""
    answer = asyncio.Event()

    async def check_navigation(_session, url, _web_only=False):
        await answer.wait()
        if refuse:
            raise ValueError(f"URL {url} is refused")

    monkeypatch.setattr(Session, "check_navigation", check_navigation)
    return answer


@pytest.mark.asyncio
async def test_an_open_sent_before_the_last_tab_closes_keeps_its_tab(launching, monkeypatch):
    """The `close` counted no tab in use, waited for the `open`, and then ended the session with its new tab."""
    state, _ = launching
    await _run(state, "open", tab="a")
    answer = _never_answers_for_proxies(monkeypatch)
    opening = asyncio.ensure_future(
        _run(state, "open", tab="b", block_networks="private", proxy="http://proxy.example")
    )
    await _settle()
    closing = asyncio.ensure_future(_run(state, "close", tab="a"))
    await _settle()
    answer.set()

    assert (await opening)["success"] is True and (await closing)["success"] is True
    assert "b" in state.sessions["default"].tabs


@pytest.mark.asyncio
async def test_closing_a_tab_leaves_a_later_session_of_the_same_name(launching):
    state, launched = launching
    await _run(state, "open", tab="a")
    page_closed = asyncio.Event()
    launched[0].opened[0].close.side_effect = page_closed.wait
    closing = asyncio.ensure_future(_run(state, "close", tab="a"))
    await _settle()

    await _run(state, "close")
    await _run(state, "open")
    page_closed.set()
    reply = await closing

    assert reply["output"] == "Tab 'a' closed; its session 'default' had already closed."
    assert "default" in state.sessions
    launched[1].close.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["open", "tab-new"])
async def test_a_default_tab_about_to_open_keeps_the_session(launching, monkeypatch, command):
    state, _ = launching
    await _run(state, "open", tab="a")
    answer = _holds_the_navigation_guard(monkeypatch)
    opening = asyncio.ensure_future(_run(state, command, URL))
    await _settle()

    closed = await _run(state, "close", tab="a")
    answer.set()
    reply = await opening

    assert "1 tab(s) still in use" in closed["output"], closed
    assert reply["success"] is True and "default" in state.sessions, reply


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["refused", "cancelled"])
@pytest.mark.parametrize("command, options", [("open", {"tab": "b"}), ("open", {}), ("tab-new", {})])
async def test_a_failed_open_that_alone_kept_the_session_ends_it(launching, monkeypatch, command, options, failure):
    state, launched = launching
    await _run(state, "open", tab="a")
    answer = _holds_the_navigation_guard(monkeypatch, refuse=True)
    opening = asyncio.ensure_future(_run(state, command, URL, **options))
    await _settle()
    closed = await _run(state, "close", tab="a")
    assert "still in use" in closed["output"], closed

    if failure == "refused":
        answer.set()
    else:
        opening.cancel()
    await asyncio.wait({opening}, timeout=5)

    assert opening.done() and not state.sessions and not state.profile_owners
    launched[0].close.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("command, options", [("open", {"tab": "b"}), ("tab-new", {})])
async def test_an_open_that_gets_no_page_ends_the_session_it_alone_kept(launching, command, options):
    state, launched = launching
    await _run(state, "open", tab="a")
    fail = asyncio.Event()

    async def no_page():
        await fail.wait()
        raise RuntimeError("no page")

    launched[0].new_page.side_effect = no_page
    opening = asyncio.ensure_future(_run(state, command, **options))
    await _settle()
    await _run(state, "close", tab="a")
    fail.set()

    assert (await opening)["success"] is False and not state.sessions


@pytest.mark.asyncio
async def test_a_default_open_whose_page_never_loads_does_not_keep_the_session(launching):
    state, launched = launching
    await _run(state, "open", tab="a")
    give_up = asyncio.Event()

    async def never_loads(_url, **_options):
        await give_up.wait()
        raise RuntimeError("Timeout 2000ms exceeded.")

    launched[0].pages[0].goto.side_effect = never_loads
    opening = asyncio.ensure_future(_run(state, "open", URL))
    await _settle()
    closed = await _run(state, "close", tab="a")
    give_up.set()

    assert "1 tab(s) still in use" in closed["output"], closed
    assert (await opening)["success"] is False and not state.sessions and not state.profile_owners


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "command, options, slow_step",
    [("tab-new", {}, "_page_info"), ("open", {"no_downloads": True}, "refuse_downloads")],
    ids=["tab-new-still-replying", "open-without-a-url"],
)
async def test_a_default_tab_is_in_use_until_its_command_ends(launching, monkeypatch, command, options, slow_step):
    state, _ = launching
    await _run(state, "open", tab="a")
    go_on = asyncio.Event()
    owner = daemon if slow_step == "_page_info" else state.sessions["default"]
    step = getattr(owner, slow_step)

    async def slow(*args, **kwargs):
        await go_on.wait()
        return await step(*args, **kwargs)

    monkeypatch.setattr(owner, slow_step, slow)
    running = asyncio.ensure_future(_run(state, command, **options))
    await _settle()
    closed = await _run(state, "close", tab="a")
    go_on.set()

    assert "still in use" in closed["output"], closed
    assert (await running)["success"] is True and "default" in state.sessions


@pytest.mark.asyncio
async def test_a_failed_open_leaves_a_session_that_nobody_closed_a_tab_of(launching, monkeypatch):
    state, _ = launching
    await _run(state, "open", tab="a")
    _holds_the_navigation_guard(monkeypatch, refuse=True).set()

    reply = await _run(state, "open", URL, tab="b")

    assert reply["success"] is False and "default" in state.sessions


@pytest.mark.asyncio
async def test_a_failed_open_leaves_a_session_that_another_tab_uses(launching, monkeypatch):
    state, _ = launching
    await _run(state, "open", tab="a")
    await _run(state, "open", tab="c")
    answer = _holds_the_navigation_guard(monkeypatch, refuse=True)
    opening = asyncio.ensure_future(_run(state, "open", URL, tab="b"))
    await _settle()
    await _run(state, "close", tab="a")
    answer.set()

    assert (await opening)["success"] is False and "c" in state.sessions["default"].tabs


@pytest.mark.asyncio
async def test_the_last_of_several_pending_opens_to_fail_ends_the_session(launching, monkeypatch):
    state, _ = launching
    await _run(state, "open", tab="a")
    answers = {name: asyncio.Event() for name in ("b", "c")}

    async def check_navigation(_session, url, _web_only=False):
        await answers[url[-1]].wait()
        raise ValueError("refused")

    monkeypatch.setattr(Session, "check_navigation", check_navigation)
    opening = {name: asyncio.ensure_future(_run(state, "open", URL + name, tab=name)) for name in answers}
    await _settle()
    await _run(state, "close", tab="a")

    answers["b"].set()
    await opening["b"]
    assert "default" in state.sessions
    answers["c"].set()
    await opening["c"]
    assert not state.sessions
