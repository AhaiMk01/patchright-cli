"""Unit tests for `attach --context=new|host` (Isolated vs Host Context)."""

import asyncio
import sys
from unittest.mock import AsyncMock, MagicMock

import pytest

from patchright_cli import cli, daemon
from patchright_cli.daemon import DaemonState, handle_command
from tests.ref_helpers import FakeCdp, use_link
from tests.session_helpers import report_page


def _fake_page(url="https://example.com", opener=None):
    page = MagicMock()
    page.url = url
    page.close = AsyncMock()
    page.goto = AsyncMock()
    page.opener = AsyncMock(return_value=opener)
    page.is_closed = MagicMock(return_value=False)
    return page


def _fake_context(pages=None):
    context = MagicMock()
    context.pages = list(pages or [])
    context.new_page = AsyncMock(side_effect=lambda: _fake_page("about:blank"))
    context.new_cdp_session = AsyncMock(side_effect=RuntimeError("no CDP in unit tests"))
    context.close = AsyncMock()
    return context


def _fake_browser(contexts):
    browser = MagicMock()
    browser.contexts = contexts
    browser.new_context = AsyncMock(side_effect=lambda **_: _fake_context())
    browser.close = AsyncMock()
    browser.is_connected = MagicMock(return_value=True)
    return browser


def _state_with_browser(existing_contexts):
    """A DaemonState whose Playwright connects to a fake CDP browser."""
    browser = _fake_browser(existing_contexts)
    state = DaemonState()
    state.playwright = MagicMock()
    state.playwright.devices = {}
    state.playwright.chromium.connect_over_cdp = AsyncMock(return_value=browser)
    return state, browser


@pytest.fixture(autouse=True)
def _host_key_is_the_endpoint(monkeypatch):
    """No real Chrome to ask for its browser id; tests that care override this."""

    async def fake(endpoint, headers):
        return endpoint

    monkeypatch.setattr(daemon, "_resolve_host_key", fake)


@pytest.fixture
def no_page_info(monkeypatch):
    monkeypatch.setattr(daemon, "_page_info", AsyncMock(return_value={"success": True, "output": "PAGE"}))


async def _host_session(state, name="s", endpoint="http://cdp"):
    return await state.get_or_create_session(name, cdp_endpoint=endpoint, context_mode="host")


async def _run(state, command, args=None, **options):
    return await handle_command(state, {"command": command, "args": args or [], "options": options})


async def _tab_new(state, session):
    """The page that `tab-new` opens."""
    reply = await _run(state, "tab-new", session=session.name)
    assert reply["success"] is True, reply
    return session.page


# -- choosing the context ------------------------------------------------------


@pytest.mark.asyncio
async def test_attach_defaults_to_a_new_isolated_context():
    host = _fake_context([_fake_page()])
    state, browser = _state_with_browser([host])

    session = await state.get_or_create_session("s", cdp_endpoint="http://cdp")

    browser.new_context.assert_awaited_once_with(no_viewport=True)
    assert session.context is not host
    assert session.uses_host_context is False


@pytest.mark.asyncio
async def test_attach_isolated_context_omits_no_viewport_when_viewport_is_given():
    host = _fake_context([_fake_page()])
    state, browser = _state_with_browser([host])

    await state.get_or_create_session("s", cdp_endpoint="http://cdp", viewport={"width": 800, "height": 600})

    browser.new_context.assert_awaited_once_with(viewport={"width": 800, "height": 600})


@pytest.mark.asyncio
async def test_attach_context_host_uses_the_host_context():
    host_page = _fake_page("https://logged-in.example")
    host = _fake_context([host_page])
    state, browser = _state_with_browser([host])

    session = await _host_session(state)

    browser.new_context.assert_not_awaited()
    assert session.context is host
    assert session.page is host_page
    assert session.uses_host_context is True


@pytest.mark.asyncio
async def test_attached_sessions_record_no_profile_of_ours():
    state, _ = _state_with_browser([_fake_context([_fake_page()])])

    await _host_session(state)
    await state.get_or_create_session("iso", cdp_endpoint="http://cdp")

    assert state.profile_owners == {}


@pytest.mark.asyncio
async def test_attach_context_host_fails_and_disconnects_without_a_host_context():
    state, browser = _state_with_browser([])

    with pytest.raises(RuntimeError, match="no Host Context"):
        await _host_session(state)

    browser.close.assert_awaited_once()
    assert "s" not in state.sessions


@pytest.mark.asyncio
async def test_attach_disconnects_when_setup_fails_after_connecting():
    host = _fake_context([_fake_page()])
    host.on = MagicMock(side_effect=RuntimeError("listener boom"))
    state, browser = _state_with_browser([host])

    with pytest.raises(RuntimeError, match="listener boom"):
        await _host_session(state)

    browser.close.assert_awaited_once()
    assert state.sessions == {}


@pytest.mark.asyncio
async def test_attach_context_host_rejects_emulation_options_before_connecting():
    state, _ = _state_with_browser([_fake_context()])

    with pytest.raises(ValueError, match="locale"):
        await state.get_or_create_session("s", cdp_endpoint="http://cdp", context_mode="host", locale="de-DE")

    state.playwright.chromium.connect_over_cdp.assert_not_awaited()


@pytest.mark.asyncio
async def test_attach_rejects_unknown_context_mode():
    state, _ = _state_with_browser([_fake_context()])

    with pytest.raises(ValueError, match="Invalid --context"):
        await state.get_or_create_session("s", cdp_endpoint="http://cdp", context_mode="bogus")


@pytest.mark.asyncio
async def test_attach_command_passes_context_option_through(no_page_info):
    host = _fake_context([_fake_page()])
    state, _ = _state_with_browser([host])

    response = await _run(state, "attach", session="s", cdp="http://cdp", context="host")

    assert response["success"] is True
    assert state.sessions["s"].context is host


async def test_attach_no_snapshot_takes_and_writes_none(monkeypatch, tmp_path):
    snapshot = AsyncMock()
    monkeypatch.setattr(daemon, "_ai_snapshot", snapshot)
    page = _fake_page()
    page.title = AsyncMock(return_value="Host page")
    state, _ = _state_with_browser([_fake_context([page])])
    options = {"session": "s", "cdp": "http://cdp", "context": "host", "no-snapshot": True}

    response = await handle_command(state, {"command": "attach", "options": options, "cwd": str(tmp_path)})

    assert response["success"] is True, response
    assert "- Page Title: Host page" in response["output"]
    assert "### Snapshot" not in response["output"]
    snapshot.assert_not_awaited()
    assert list(tmp_path.iterdir()) == []


def test_attach_accepts_no_snapshot_on_the_command_line(monkeypatch):
    sent = []
    monkeypatch.setattr(cli, "_send_command", lambda *a: sent.append(a) or {"success": True, "output": ""})
    monkeypatch.setattr(cli, "ensure_daemon_running", lambda *a: False)
    monkeypatch.setattr(cli, "_warn_stale_skills", lambda: None)
    monkeypatch.setattr(cli, "_load_config", lambda _: {})
    monkeypatch.setattr(sys, "argv", ["patchright-cli", "attach", "--cdp=http://cdp", "--no-snapshot"])

    cli.main()

    assert sent[0][2]["no-snapshot"] is True


# -- one Session per Host Context ----------------------------------------------


@pytest.mark.asyncio
async def test_second_session_cannot_use_the_same_host_context_under_another_spelling(monkeypatch):
    async def same_chrome(endpoint, headers):
        return "browser-guid-1"

    monkeypatch.setattr(daemon, "_resolve_host_key", same_chrome)
    state, _ = _state_with_browser([_fake_context([_fake_page()])])
    await _host_session(state, "first", "http://localhost:9222")

    with pytest.raises(ValueError, match="already uses this Host Context"):
        await _host_session(state, "second", "http://127.0.0.1:9222/")

    assert state.playwright.chromium.connect_over_cdp.await_count == 1


@pytest.mark.asyncio
async def test_concurrent_host_attaches_cannot_both_win():
    state, _ = _state_with_browser([_fake_context([_fake_page()])])
    connect = state.playwright.chromium.connect_over_cdp
    browser = connect.return_value

    async def slow_connect(*args, **kwargs):
        await asyncio.sleep(0.01)
        return browser

    connect.side_effect = slow_connect

    results = await asyncio.gather(_host_session(state, "a"), _host_session(state, "b"), return_exceptions=True)

    assert sum(isinstance(r, ValueError) for r in results) == 1
    assert len(state.sessions) == 1


@pytest.mark.asyncio
async def test_isolated_sessions_can_share_a_host_with_a_host_context_session():
    state, _ = _state_with_browser([_fake_context([_fake_page()])])
    await _host_session(state, "host")

    isolated = await state.get_or_create_session("iso", cdp_endpoint="http://cdp")

    assert isolated.uses_host_context is False


# -- stale Sessions after the Host restarts Chrome -----------------------------


@pytest.mark.asyncio
async def test_reattach_by_name_replaces_a_stale_session_and_says_so(no_page_info):
    state, old_browser = _state_with_browser([_fake_context([_fake_page()])])
    stale = await _host_session(state)
    old_browser.is_connected.return_value = False
    fresh_host = _fake_context([_fake_page()])
    state.playwright.chromium.connect_over_cdp = AsyncMock(return_value=_fake_browser([fresh_host]))

    response = await _run(state, "attach", session="s", cdp="http://cdp", context="host")

    assert response["success"] is True
    assert state.sessions["s"] is not stale
    assert state.sessions["s"].context is fresh_host
    assert "Replaced stale session 's'" in response["output"]


@pytest.mark.asyncio
async def test_a_stale_session_on_the_same_host_does_not_block_a_new_name():
    state, old_browser = _state_with_browser([_fake_context([_fake_page()])])
    await _host_session(state, "old")
    old_browser.is_connected.return_value = False
    state.playwright.chromium.connect_over_cdp = AsyncMock(return_value=_fake_browser([_fake_context([_fake_page()])]))

    await _host_session(state, "new")

    # It stays, so that an `open` of it still fails instead of launching a browser.
    assert list(state.sessions) == ["old", "new"]
    reply = await _run(state, "open", session="old")
    assert reply["success"] is False and reply["code"] == "target_closed"


@pytest.mark.asyncio
async def test_an_attach_whose_chrome_closes_meanwhile_does_not_name_the_old_endpoint(no_page_info):
    state, old_browser = _state_with_browser([_fake_context([_fake_page()])])
    await _host_session(state)
    old_browser.is_connected.return_value = False
    closed = type("TargetClosedError", (Exception,), {})("Target closed")
    state.playwright.chromium.connect_over_cdp = AsyncMock(side_effect=closed)

    response = await _run(state, "attach", session="s", cdp="http://other", context="host")

    assert response["success"] is False and "code" not in response
    assert "Chrome closed while opening session 's'" in response["output"]


@pytest.mark.asyncio
async def test_close_all_leaves_a_session_that_was_attached_after_it_began(no_page_info):
    state, _ = _state_with_browser([])
    slow = await state.get_or_create_session("a", cdp_endpoint="http://cdp")
    ended = await state.get_or_create_session("b", cdp_endpoint="http://cdp")
    ending, go_on = asyncio.Event(), asyncio.Event()

    async def end():
        ending.set()
        await go_on.wait()

    slow.end = end
    closing = asyncio.ensure_future(_run(state, "close-all"))
    await asyncio.wait_for(ending.wait(), 5)
    ended.mode.browser.is_connected.return_value = False
    assert (await _run(state, "attach", session="b", cdp="http://cdp"))["success"] is True
    again = state.sessions["b"]
    go_on.set()

    assert (await closing)["success"] is True
    assert again is not ended and state.sessions == {"b": again}


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["close", "close-all"])
async def test_a_close_during_a_reattach_leaves_the_new_session_alone(no_page_info, command):
    """It neither waits for the attach nor ends what the attach brings."""
    state, old_browser = _state_with_browser([])
    await state.get_or_create_session("s", cdp_endpoint="http://cdp")
    old_browser.is_connected.return_value = False
    connecting, answered = asyncio.Event(), asyncio.Event()

    async def connect(*_args, **_kwargs):
        connecting.set()
        await answered.wait()
        return _fake_browser([_fake_context([_fake_page()])])

    state.playwright.chromium.connect_over_cdp = connect
    attach = asyncio.ensure_future(_run(state, "attach", session="s", cdp="http://cdp", context="host"))
    await asyncio.wait_for(connecting.wait(), 5)

    closed = await asyncio.wait_for(_run(state, command, session="s"), 5)
    answered.set()

    assert closed["success"] is True and (await attach)["success"] is True
    assert state.sessions["s"].uses_host_context is True


@pytest.mark.asyncio
async def test_an_attach_that_fails_keeps_the_stale_session(no_page_info):
    state, old_browser = _state_with_browser([_fake_context([_fake_page()])])
    stale = await _host_session(state)
    old_browser.is_connected.return_value = False
    state.playwright.chromium.connect_over_cdp = AsyncMock(side_effect=RuntimeError("connect ECONNREFUSED"))

    response = await _run(state, "attach", session="s", cdp="http://cdp", context="host")

    assert response["success"] is False and "ECONNREFUSED" in response["output"]
    assert state.sessions == {"s": stale}
    old_browser.close.assert_not_awaited()


# -- reattaching an open Session -------------------------------------------------


@pytest.mark.asyncio
async def test_reattach_with_the_same_mode_returns_the_open_session():
    state, _ = _state_with_browser([_fake_context([_fake_page()])])
    first = await _host_session(state)

    assert await _host_session(state) is first


@pytest.mark.asyncio
async def test_reattach_with_a_different_mode_is_refused_not_ignored():
    state, _ = _state_with_browser([_fake_context([_fake_page()])])
    await state.get_or_create_session("s", cdp_endpoint="http://cdp")

    with pytest.raises(ValueError, match="already attached .* --context=new"):
        await _host_session(state)


@pytest.mark.asyncio
async def test_attach_onto_a_launched_session_name_is_refused():
    state, _ = _state_with_browser([])
    launched = MagicMock(spec=daemon.Session)
    launched.name = "s"
    launched.browser_ended = False
    launched.mode = daemon.Launched()
    state.sessions["s"] = launched

    with pytest.raises(ValueError, match="started with `open`"):
        await _host_session(state)


# -- whose Pages we may close ----------------------------------------------------


@pytest.mark.asyncio
async def test_tab_close_refuses_a_host_page(no_page_info):
    host_page = _fake_page()
    state, _ = _state_with_browser([_fake_context([host_page])])
    await _host_session(state)

    response = await _run(state, "tab-close", ["0"], session="s")

    assert response["success"] is False
    assert "belongs to the Host" in response["output"]
    host_page.close.assert_not_awaited()


@pytest.mark.asyncio
async def test_tab_close_allows_a_page_we_opened(no_page_info):
    state, _ = _state_with_browser([_fake_context([_fake_page()])])
    session = await _host_session(state)
    ours = await _tab_new(state, session)

    response = await _run(state, "tab-close", ["1"], session="s")

    assert response["success"] is True, response
    ours.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_popups_of_our_pages_are_ours_and_popups_of_host_pages_are_not():
    host_page = _fake_page()
    state, _ = _state_with_browser([_fake_context([host_page])])
    session = await _host_session(state)
    ours = await _tab_new(state, session)

    our_popup = _fake_page(opener=ours)
    host_popup = _fake_page(opener=host_page)
    await report_page(session, our_popup)
    await report_page(session, host_popup)

    for page, closes in ((our_popup, True), (host_popup, False)):
        reply = await _run(state, "tab-close", [str(session.pages.index(page))], session="s")
        assert reply["success"] is closes, reply
    our_popup.close.assert_awaited_once()
    host_popup.close.assert_not_awaited()


# -- leaving the Host's own browsing alone ---------------------------------------


def _listener(target, event):
    """The handler the Session registered on a fake page or context for `event`."""
    return next(call.args[1] for call in target.on.call_args_list if call.args[0] == event)


def _fake_dialog(page):
    dialog = MagicMock()
    dialog.page = page
    dialog.accept = AsyncMock()
    dialog.dismiss = AsyncMock()
    return dialog


@pytest.mark.asyncio
async def test_only_a_host_attach_leaves_the_browsers_defaults_alone():
    """Without no_defaults, Playwright sends the Host's downloads to a temp dir it deletes."""
    state, _ = _state_with_browser([_fake_context([_fake_page()])])
    connect = state.playwright.chromium.connect_over_cdp

    await _host_session(state)
    await state.get_or_create_session("iso", cdp_endpoint="http://cdp")

    assert [call.kwargs["no_defaults"] for call in connect.await_args_list] == [True, False]


@pytest.mark.asyncio
async def test_a_dialog_on_a_host_page_is_left_for_the_person():
    host_page = _fake_page()
    state, _ = _state_with_browser([_fake_context([host_page])])
    session = await _host_session(state)
    ours = await session.new_page()
    await report_page(session, ours)

    host_dialog, our_dialog = _fake_dialog(host_page), _fake_dialog(ours)
    _listener(session.context, "dialog")(host_dialog)
    _listener(session.context, "dialog")(our_dialog)
    await asyncio.sleep(0)

    host_dialog.accept.assert_not_awaited()
    host_dialog.dismiss.assert_not_awaited()
    our_dialog.dismiss.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_host_page_dialog_does_not_use_up_a_pending_dialog_action():
    host_page = _fake_page()
    state, _ = _state_with_browser([_fake_context([host_page])])
    session = await _host_session(state)
    session._pending_dialog_action = ("accept", "yes")

    _listener(session.context, "dialog")(_fake_dialog(host_page))

    assert session._pending_dialog_action == ("accept", "yes")


@pytest.mark.asyncio
async def test_requests_of_host_pages_are_not_recorded():
    host_page = _fake_page()
    state, _ = _state_with_browser([_fake_context([host_page])])
    session = await _host_session(state)
    ours = await session.new_page()
    await report_page(session, ours)

    host_req = MagicMock(url="https://bank.example/login", service_worker=None)
    host_req.frame.page = host_page
    our_req = MagicMock(url="https://site.example/", service_worker=None)
    our_req.frame.page = ours
    _listener(session.context, "request")(host_req)
    _listener(session.context, "request")(our_req)

    assert [entry["_request"] for entry in session.network_log] == [our_req]


@pytest.mark.asyncio
async def test_a_new_host_tab_shows_its_dialog_before_its_page_listeners_exist():
    """The dialog listener is on the context, so no page is ever without one."""
    state, _ = _state_with_browser([_fake_context([_fake_page()])])
    session = await _host_session(state)
    new_host_tab = _fake_page()
    dialog = _fake_dialog(new_host_tab)

    _listener(session.context, "dialog")(dialog)  # before _on_new_page ran
    await asyncio.sleep(0)

    dialog.dismiss.assert_not_awaited()
    dialog.accept.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_tab_the_host_opens_does_not_become_the_default_tab():
    host_page = _fake_page()
    state, _ = _state_with_browser([_fake_context([host_page])])
    session = await _host_session(state)
    ours = await _tab_new(state, session)

    host_tab = _fake_page()
    await report_page(session, host_tab)

    assert session.page is ours
    assert host_tab in session.pages


@pytest.mark.asyncio
async def test_media_emulation_leaves_host_pages_alone():
    host_page = _fake_page()
    host_page.emulate_media = AsyncMock()
    state, _ = _state_with_browser([_fake_context([host_page])])
    session = await _host_session(state)
    ours = await session.new_page()
    ours.emulate_media = AsyncMock()
    await report_page(session, ours)

    response = await _run(state, "set-color-scheme", ["dark"], session="s")
    later_host_tab = _fake_page()
    later_host_tab.emulate_media = AsyncMock()
    await report_page(session, later_host_tab)

    assert response["success"] is True, response
    ours.emulate_media.assert_awaited()
    host_page.emulate_media.assert_not_awaited()
    later_host_tab.emulate_media.assert_not_awaited()


@pytest.mark.asyncio
async def test_console_capture_does_not_enable_runtime_on_host_pages():
    host_page = _fake_page()
    host = _fake_context([host_page])
    host_page.context = host
    state, _ = _state_with_browser([host])
    session = await _host_session(state)

    await session.start_console_capture()

    host.new_cdp_session.assert_not_awaited()


# -- ending a Host Context Session -----------------------------------------------


@pytest.mark.asyncio
async def test_close_refuses_the_default_tab_of_a_host_session():
    host_page = _fake_page()
    state, browser = _state_with_browser([_fake_context([host_page])])
    await _host_session(state)

    response = await _run(state, "close", session="s")

    assert response["success"] is False
    assert "detach" in response["output"]
    assert "s" in state.sessions
    host_page.close.assert_not_awaited()
    browser.close.assert_not_awaited()


@pytest.mark.asyncio
async def test_close_of_a_named_tab_in_a_host_session_keeps_the_session_attached():
    state, browser = _state_with_browser([_fake_context([_fake_page()])])
    session = await _host_session(state)
    ours = (await session.open_tab("worker")).page

    response = await _run(state, "close", session="s", tab="worker")

    assert response["success"] is True, response
    ours.close.assert_awaited_once()
    assert "s" in state.sessions
    browser.close.assert_not_awaited()


@pytest.mark.asyncio
async def test_detach_closes_every_page_we_opened_and_no_host_page():
    host_page = _fake_page()
    host = _fake_context([host_page])
    state, browser = _state_with_browser([host])
    session = await _host_session(state)
    named = (await session.open_tab("worker")).page
    from_tab_new = await _tab_new(state, session)

    response = await _run(state, "detach", session="s")

    assert response["success"] is True
    named.close.assert_awaited_once()
    from_tab_new.close.assert_awaited_once()
    host_page.close.assert_not_awaited()
    host.close.assert_not_awaited()
    browser.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_detach_closes_the_page_attach_created_in_an_empty_host():
    host = _fake_context([])
    state, _ = _state_with_browser([host])
    session = await _host_session(state)
    created = session.page

    await _run(state, "detach", session="s")

    created.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_bulk_close_of_a_host_session_detaches_and_keeps_host_pages():
    host_page = _fake_page()
    host = _fake_context([host_page])
    state, browser = _state_with_browser([host])
    session = await _host_session(state)
    ours = (await session.open_tab("worker")).page

    assert await state.close_session(state.sessions["s"]) is True

    host.close.assert_not_awaited()
    host_page.close.assert_not_awaited()
    ours.close.assert_awaited_once()
    browser.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_closing_an_isolated_session_closes_its_context_and_disconnects():
    state, browser = _state_with_browser([_fake_context()])
    session = await state.get_or_create_session("s", cdp_endpoint="http://cdp")

    await state.close_session(state.sessions["s"])

    session.context.close.assert_awaited_once()
    browser.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_kill_all_leaves_the_host_context_alone():
    host_page = _fake_page()
    host = _fake_context([host_page])
    state, browser = _state_with_browser([host])
    await _host_session(state)

    response = await _run(state, "kill-all", session="s")

    assert response["success"] is True
    host.close.assert_not_awaited()
    host_page.close.assert_not_awaited()
    browser.close.assert_awaited_once()
    assert state.sessions == {}


@pytest.mark.asyncio
async def test_delete_data_refuses_an_attached_session():
    state, browser = _state_with_browser([_fake_context([_fake_page()])])
    await _host_session(state)

    response = await _run(state, "delete-data", session="s")

    assert response["success"] is False
    assert "belongs to the Host" in response["output"]
    assert "s" in state.sessions
    browser.close.assert_not_awaited()


# -- a tab from a Ctrl+click in a Host Context -------------------------------------


SITE = "http://a.test"
ASKED = f"{SITE}/asked"


class HostChrome:
    """A Host Context in which a tab of ours has a link to ASKED, and so has each that `add_tab` opens.

    Chrome reports a tab from a Ctrl+click the same way whoever clicked: with no opener, and with no address yet.
    """

    def __init__(self, monkeypatch):
        self.host_page = _fake_page()
        self.context = _fake_context([self.host_page])
        # By page: ours with their link and what they hear of Chrome, and the new ones with what tells of them.
        self.links: dict[object, MagicMock] = {}
        self.chromes: dict[object, FakeCdp] = {}
        self.new_tabs: dict[object, FakeCdp] = {}
        self.arrived: dict[str, object] = {}
        self.open: list[dict] = []
        monkeypatch.setattr(daemon, "_resolve_ref", AsyncMock(side_effect=lambda _, page, ref: self.links[page]))

    async def attach(self, tab):
        self.state, _ = _state_with_browser([self.context])
        self.session = await _host_session(self.state)
        self.tab = tab
        await self.add_tab(tab)
        return self

    async def add_tab(self, tab):
        page = (await self.session.open_tab(tab)).page if tab else await _tab_new(self.state, self.session)
        page.context, page.frames = self.context, []
        self.links[page] = MagicMock()
        self.chromes[page] = use_link(page, self.links[page], ASKED)
        self.context.new_cdp_session = AsyncMock(side_effect=lambda page: {**self.chromes, **self.new_tabs}[page])

    def page_of(self, tab):
        return self.session.tabs[tab].page if tab else next(iter(self.links))

    async def run(self, command, *args, **options):
        return await _run(self.state, command, list(args), session="s", **options)

    async def click(self, *events, **options):
        """Click the link with Ctrl, while Chrome reports `events`."""
        tab = options.pop("tab", self.tab)

        def happen(**_):
            for event, *args in events:
                getattr(self, event)(*args)

        self.links[self.page_of(tab)].click = AsyncMock(side_effect=happen)
        return await self.run("click", "e1", **{**({"tab": tab} if tab else {}), "modifiers": "Control", **options})

    def asks(self, url=ASKED, disposition="newTab", tab=None):
        event = {"frameId": "opener", "disposition": disposition, "url": url}
        self.chromes[self.page_of(tab or self.tab)].emit("Page.frameRequestedNavigation", **event)

    def _tell_all(self, event, **params):
        for chrome in self.chromes.values():
            chrome.emit(event, **params)

    def opens(self, tab, **info):
        self.open.append({"targetId": tab, "type": "page", "url": "", **info})
        self._tell_all("Target.targetCreated", targetInfo=self.open[-1])

    def opens_popup(self, tab):
        self.opens(tab, openerId="opener")

    def shows(self, tab, url):
        self._tell_all("Target.targetInfoChanged", targetInfo={"targetId": tab, "type": "page", "url": url})

    def closes(self, tab):
        self.open = [info for info in self.open if info["targetId"] != tab]
        self._tell_all("Target.targetDestroyed", targetId=tab)

    def arrives(self, tab, url, asked=None, history=None):
        """Its page is there. Chrome's history says that `asked` was asked for, and that `url` came."""
        page = self.arrived[tab] = _fake_page(url)
        page.context, page.wait_for_load_state = self.context, AsyncMock()
        cdp = self.new_tabs[page] = FakeCdp()
        info = {"targetId": tab, "url": url}
        if history is None:
            history = [{"userTypedURL": url if asked is None else asked, "url": url}]
        cdp.send = AsyncMock(
            side_effect=lambda method: {
                "Target.getTargetInfo": {"targetInfo": info},
                "Target.getTargets": {"targetInfos": self.open},
                "Page.getNavigationHistory": {"currentIndex": 0, "entries": history},
            }[method]
        )
        self.session._on_page(page)

    async def is_ours(self, tab):
        """Whether a caller can take the tab, which must agree with whether `detach` closes it."""
        page = self.arrived[tab]
        index = str(self.session.pages.index(page))
        usable = self.session.page is page or (await self.run("adopt", index, tab="taken"))["success"]
        assert (await self.run("detach"))["success"] is True
        self.host_page.close.assert_not_awaited()
        assert page.close.await_count == int(usable)
        return usable


@pytest.fixture(params=[None, "worker"], ids=["default tab", "named tab"])
async def host_chrome(request, monkeypatch, no_page_info):
    return await HostChrome(monkeypatch).attach(request.param)


FINAL = f"{SITE}/final"


@pytest.mark.parametrize("disposition", ["newTab", "newWindow"])
@pytest.mark.parametrize(
    "way",
    [
        [("shows", "t", ASKED), ("arrives", "t", ASKED)],
        [("shows", "t", FINAL), ("arrives", "t", FINAL, ASKED)],
        [("shows", "t", ASKED), ("shows", "t", FINAL), ("arrives", "t", FINAL)],
        [("shows", "t", ASKED), ("arrives", "t", ASKED, "")],
    ],
    ids=["page", "redirect", "redirect by script", "error page"],
)
async def test_a_tab_that_our_ctrl_click_opened_is_ours(host_chrome, way, disposition):
    reply = await host_chrome.click(("asks", ASKED, disposition), ("opens", "t"), *way)
    assert reply["success"] is True and "### New tab" in reply["output"], reply
    assert (host_chrome.session.page is host_chrome.arrived["t"]) is (host_chrome.tab is None)
    assert await host_chrome.is_ours("t")


@pytest.mark.parametrize(
    "way",
    [
        [("shows", "t", FINAL), ("arrives", "t", FINAL)],
        # The person's link redirects to the address that ours has.
        [("shows", "t", ASKED), ("arrives", "t", ASKED, FINAL)],
        # So does this one, and then that page gives itself another address.
        [("shows", "t", ASKED), ("arrives", "t", f"{ASKED}?clean", FINAL)],
        # Or Chrome does not say what was asked for.
        [("shows", "t", ASKED), ("arrives", "t", ASKED, None, [])],
        [("arrives", "t", "")],
    ],
    ids=["another page", "a redirect", "a redirect to a page that renames itself", "no history", "no address"],
)
async def test_a_tab_that_the_person_opened_while_we_clicked_is_the_hosts(host_chrome, way):
    await host_chrome.click(("asks",), ("opens", "t"), *way)
    assert host_chrome.session.page is not host_chrome.arrived["t"]
    assert not await host_chrome.is_ours("t")


@pytest.mark.parametrize(
    ("other", "ours"),
    [([("shows", "u", FINAL)], True), ([], False), ([("shows", "u", ASKED)], False)],
    ids=["another page", "no address yet", "the same page"],
)
async def test_two_tabs_at_once_are_told_apart_by_their_address_or_not_at_all(host_chrome, other, ours):
    """The first of two is taken for the click's, but it may be the person's."""
    first = [("shows", "t", ASKED), ("arrives", "t", ASKED)]
    await host_chrome.click(("asks",), ("opens", "t"), ("opens", "u"), *other, *first)
    assert await host_chrome.is_ours("t") is ours


async def test_a_redirect_does_not_tell_two_tabs_apart(host_chrome):
    """It may send each of them elsewhere, so the other one can be the click's although its address differs."""
    first = [("shows", "t", FINAL), ("arrives", "t", FINAL, ASKED)]
    await host_chrome.click(("asks",), ("opens", "t"), ("opens", "u"), ("shows", "u", f"{SITE}/else"), *first)
    assert not await host_chrome.is_ours("t")


async def test_the_second_tab_at_once_is_the_hosts_whatever_its_address(host_chrome):
    both = [("opens", "t"), ("opens", "u"), ("shows", "t", FINAL), ("shows", "u", ASKED)]
    await host_chrome.click(("asks",), *both, ("arrives", "u", ASKED), ("arrives", "t", FINAL))
    assert not await host_chrome.is_ours("u")


async def test_a_click_that_asked_for_no_address_proves_nothing(host_chrome):
    await host_chrome.click(("asks", ""), ("opens", "t"), ("arrives", "t", ""))
    assert not await host_chrome.is_ours("t")


async def test_a_tab_that_took_the_place_of_another_address_still_casts_doubt(host_chrome):
    """Chrome blocks the second tab that the click asks for, so the click takes its own tab for that one."""
    both = [event for tab in ("person", "ours") for event in [("shows", tab, ASKED), ("arrives", tab, ASKED)]]
    await host_chrome.click(("asks",), ("asks", FINAL), ("opens", "person"), ("opens", "ours"), *both)
    assert not await host_chrome.is_ours("person")


async def _settle():
    for _ in range(30):
        await asyncio.sleep(0)


@pytest.fixture(params=["first", "last"])
async def two_callers(request, monkeypatch, no_page_info):
    """Two named tabs, of which `a` hears of every new tab first or last."""
    names = ["a", "b"] if request.param == "first" else ["b", "a"]
    chrome = await HostChrome(monkeypatch).attach(names[0])
    await chrome.add_tab(names[1])
    return chrome


@pytest.mark.parametrize("shown", [True, False])
async def test_a_tab_that_another_callers_click_took_still_casts_doubt(two_callers, shown):
    """The person's tab comes first, so `a` takes that one, and `b` the tab of `a`."""
    a = asyncio.create_task(two_callers.click(("asks", ASKED, "newTab", "a"), ("opens", "person"), tab="a"))
    await _settle()
    b = asyncio.create_task(two_callers.click(("asks", FINAL, "newTab", "b"), ("opens", "of a"), tab="b"))
    await _settle()
    two_callers.shows("person", ASKED)
    if shown:
        two_callers.shows("of a", ASKED)
    two_callers.arrives("person", ASKED)
    await _settle()
    two_callers.arrives("of a", ASKED)
    await asyncio.wait_for(asyncio.gather(a, b), 5)
    assert not await two_callers.is_ours("person")


@pytest.mark.parametrize("address", [ASKED, FINAL], ids=["the same address", "another address"])
async def test_two_callers_who_click_at_once_both_get_their_tab(two_callers, address):
    a = asyncio.create_task(two_callers.click(("asks", ASKED, "newTab", "a"), ("opens", "of a"), tab="a"))
    await _settle()
    b = asyncio.create_task(two_callers.click(("asks", address, "newTab", "b"), ("opens", "of b"), tab="b"))
    await _settle()
    two_callers.shows("of a", ASKED)
    two_callers.shows("of b", address)
    two_callers.arrives("of a", ASKED)
    two_callers.arrives("of b", address)
    await asyncio.wait_for(asyncio.gather(a, b), 5)
    assert (await two_callers.run("detach"))["success"] is True
    assert [two_callers.arrived[tab].close.await_count for tab in ("of a", "of b")] == [1, 1]


async def test_a_click_does_not_take_the_persons_tab_for_its_new_tab(host_chrome):
    reply = await host_chrome.click(("asks",), ("opens", "t"), ("shows", "t", FINAL), ("arrives", "t", FINAL))
    assert reply["success"] is True
    assert FINAL not in reply["output"] and "run `tab-list`" in reply["output"], reply


async def test_a_click_waits_on_for_its_own_tab_when_the_persons_came_first(host_chrome):
    click = asyncio.create_task(
        host_chrome.click(("asks", FINAL), ("asks",), ("opens", "person"), ("opens", "ours"), ("shows", "ours", ASKED))
    )
    await _settle()
    host_chrome.shows("person", f"{SITE}/theirs")
    host_chrome.arrives("person", f"{SITE}/theirs")
    await _settle()
    host_chrome.arrives("ours", ASKED)
    reply = await asyncio.wait_for(click, 5)
    assert ASKED in reply["output"], reply
    assert await host_chrome.is_ours("ours")


async def test_a_popup_that_names_its_opener_needs_no_look_at_its_history(host_chrome):
    way = [("opens_popup", "t"), ("shows", "t", ASKED), ("arrives", "t", ASKED)]
    await host_chrome.click(*way)
    page = host_chrome.arrived["t"]
    asked = [call.args[0] for call in host_chrome.new_tabs[page].send.await_args_list]
    assert "Target.getTargetInfo" in asked and "Page.getNavigationHistory" not in asked
    assert await host_chrome.is_ours("t")


async def test_a_tab_that_comes_after_the_click_gave_up_is_still_ours(host_chrome):
    reply = await host_chrome.click(("asks",), ("opens", "t"), **{"timeout-navigation": "10"})
    assert reply["success"] is False
    host_chrome.arrives("t", FINAL, ASKED)
    await asyncio.sleep(0.01)
    assert await host_chrome.is_ours("t")


async def test_a_double_click_with_ctrl_opens_two_tabs_of_ours(host_chrome):
    tabs = [("asks",), ("opens", "t"), ("asks",), ("opens", "u")]
    ways = [event for tab in "tu" for event in [("shows", tab, ASKED), ("arrives", tab, ASKED)]]
    await host_chrome.click(*tabs, *ways)
    assert (await host_chrome.run("detach"))["success"] is True
    assert [host_chrome.arrived[tab].close.await_count for tab in "tu"] == [1, 1]


async def test_a_file_in_a_tab_of_its_own_leaves_nothing_that_claims_the_next_tab(host_chrome):
    gone = ("closes", "t")
    reply = await host_chrome.click(("asks",), ("opens", "t"), gone)
    assert "It closed without a page" in reply["output"], reply
    host_chrome.arrives("u", ASKED)
    await asyncio.sleep(0.01)
    assert not await host_chrome.is_ours("u")


# -- identifying the Host ----------------------------------------------------------


@pytest.mark.asyncio
async def test_host_key_reads_the_browser_id_from_a_ws_endpoint(monkeypatch):
    monkeypatch.undo()  # use the real resolver
    key = await daemon._resolve_host_key("ws://127.0.0.1:9222/devtools/browser/abc-123", None)
    assert key == "abc-123"


@pytest.mark.asyncio
async def test_host_key_falls_back_to_the_endpoint_when_chrome_cannot_be_asked(monkeypatch):
    monkeypatch.undo()
    monkeypatch.setattr(daemon.asyncio, "to_thread", AsyncMock(side_effect=OSError("refused")))
    key = await daemon._resolve_host_key("http://127.0.0.1:9/", None)
    assert key == "http://127.0.0.1:9"
