"""`open`: one path for a new session, an open one and a named tab (issues #89 and #91)."""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from patchright_cli import daemon
from patchright_cli.daemon import DaemonState, Session, handle_command

URL = "https://site.example/"


def _page(url="about:blank"):
    page = MagicMock(url=url)
    page.is_closed.return_value = False
    page.title = AsyncMock(return_value="Site")
    page.aria_snapshot = AsyncMock(return_value='- heading "Site" [ref=e1]')

    async def goto(target, **_options):
        page.url = target

    page.goto = AsyncMock(side_effect=goto)
    return page


def _running(*pages, **session_options):
    """A daemon whose session `default` has `pages`; its next page is the second value."""
    fresh = _page()
    context = MagicMock(new_page=AsyncMock(return_value=fresh))
    session = Session("default", context, list(pages), **session_options)
    state = DaemonState()
    state.sessions["default"] = session
    return state, session, fresh


@pytest.fixture
def launching(monkeypatch):
    """A daemon with no session yet, the page its Chrome starts with, and that Chrome's context."""
    page = _page()
    context = MagicMock(pages=[page], close=AsyncMock())
    context.new_cdp_session = AsyncMock(side_effect=RuntimeError("no CDP in unit tests"))
    state = DaemonState()
    state.playwright = MagicMock(devices={})
    monkeypatch.setattr(state, "_launch", AsyncMock(return_value=context))
    monkeypatch.setattr(state, "_claim_profile", MagicMock())
    monkeypatch.setattr(state, "_release_profile", MagicMock())
    return state, page, context


async def _run(state, command, *args, **options):
    options = {name.replace("_", "-"): value for name, value in options.items()}
    return await handle_command(state, {"command": command, "args": list(args), "options": options})


@pytest.mark.asyncio
async def test_on_an_open_session_it_loads_the_url_in_the_current_tab():
    page = _page("https://before.example/")
    state, session, fresh = _running(page)

    reply = await _run(state, "open", URL)

    assert reply["success"] is True and URL in reply["output"]
    page.goto.assert_awaited_once_with(URL)
    assert session.pages == [page]
    assert session._history[-1] == URL


@pytest.mark.asyncio
async def test_without_a_url_it_loads_nothing():
    page = _page("https://before.example/")
    state, _, _ = _running(page)

    reply = await _run(state, "open")

    assert reply["success"] is True and "https://before.example/" in reply["output"]
    page.goto.assert_not_awaited()


@pytest.mark.asyncio
async def test_it_loads_in_the_default_tab_after_a_command_in_a_named_one():
    page, mail = _page(), _page("https://mail.example/")
    state, session, _ = _running(page, mail)
    session.adopt_page("mail", mail)

    await _run(state, "url", tab="mail")
    await _run(state, "open", URL)

    page.goto.assert_awaited_once_with(URL)
    mail.goto.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_session_with_no_page_left_gets_one_for_the_url():
    page = _page()
    state, session, fresh = _running(page)
    session._forget_page(page)

    reply = await _run(state, "open", URL)

    assert reply["success"] is True and URL in reply["output"]
    assert session.page is fresh


@pytest.mark.asyncio
async def test_it_does_not_replace_a_page_of_the_host():
    theirs = _page("https://their-form.example/")
    state, session, fresh = _running(theirs, uses_host_context=True, is_attached=True)

    first = await _run(state, "open", URL)
    second = await _run(state, "open", "https://other.example/")

    assert first["success"] is second["success"] is True
    theirs.goto.assert_not_awaited()
    assert [call.args[0] for call in fresh.goto.await_args_list] == [URL, "https://other.example/"]
    assert session.pages == [theirs, fresh]


@pytest.mark.asyncio
async def test_it_loads_in_a_session_that_another_open_started_meanwhile(launching, monkeypatch):
    state, _, _ = launching
    page = _page()

    async def other_open_wins(_guard, _url, what):
        if what == "Proxy":
            state.sessions["default"] = Session("default", MagicMock(), [page])

    monkeypatch.setattr(daemon.NetworkGuard, "check_url", other_open_wins)

    reply = await _run(state, "open", URL, block_networks="link-local", proxy="http://proxy.example:8080")

    assert reply["success"] is True, reply
    page.goto.assert_awaited_once_with(URL)


def _starts_slowly(state, context):
    """Chrome takes a moment to start, so that commands sent together overlap."""

    async def launch(*_args, **_options):
        await asyncio.sleep(0.01)
        return context

    state._launch = AsyncMock(side_effect=launch)
    context.new_page = AsyncMock(side_effect=_page)


@pytest.mark.asyncio
async def test_parallel_first_opens_share_one_session(launching):
    """All but one failed, naming a Chrome outside the daemon that did not exist (#93)."""
    state, _, context = launching
    _starts_slowly(state, context)

    replies = await asyncio.gather(*[_run(state, "open", URL, tab=f"agent-{i}") for i in range(5)])

    assert [reply["success"] for reply in replies] == [True] * 5, replies
    state._launch.assert_awaited_once()
    session = state.sessions["default"]
    assert len({id(session.tabs[f"agent-{i}"].page) for i in range(5)}) == 5
    assert session.default_in_use is False
    assert not state._session_locks


@pytest.mark.asyncio
async def test_an_open_gives_up_on_a_session_that_takes_too_long_to_open(launching, monkeypatch):
    state, page, context = launching
    context.new_page = AsyncMock(side_effect=_page)
    monkeypatch.setattr(daemon, "SESSION_START_WAIT_SECONDS", 0.05)
    answered = asyncio.Event()

    async def goto(_url):
        await answered.wait()

    page.goto.side_effect = goto

    first = asyncio.create_task(_run(state, "open", URL))
    await asyncio.sleep(0)
    second = await _run(state, "open", URL, tab="agent")
    answered.set()

    assert second["success"] is False and "waiting for another `open`" in second["output"]
    assert (await first)["success"] is True
    context.new_page.assert_not_awaited()
    assert (await _run(state, "open", URL, tab="agent"))["success"] is True


@pytest.mark.asyncio
async def test_a_host_attach_waiting_for_another_does_not_hold_up_its_session():
    state, _, _ = _running(_page())
    async with state._host_attach_lock:
        attach = asyncio.create_task(
            state.get_or_create_session(cdp_endpoint="http://127.0.0.1:9", context_mode="host")
        )
        await asyncio.sleep(0.01)

        reply = await asyncio.wait_for(_run(state, "open"), 1)

        assert reply["success"] is True
        attach.cancel()


@pytest.mark.asyncio
async def test_a_host_attach_gives_up_waiting_for_another(monkeypatch):
    monkeypatch.setattr(daemon, "SESSION_START_WAIT_SECONDS", 0.05)
    state = DaemonState()
    async with state._host_attach_lock:
        reply = await asyncio.wait_for(_run(state, "attach", cdp="http://127.0.0.1:9", context="host"), 1)

    assert reply["success"] is False and "waiting for another `open` or `attach`" in reply["output"]
    assert not state._host_attach_lock.locked()


@pytest.mark.asyncio
async def test_an_open_behind_one_that_failed_starts_the_session_itself(launching):
    state, _, context = launching
    _starts_slowly(state, context)
    launch, starts = state._launch.side_effect, []

    async def fails_once(*args, **options):
        starts.append(args)
        if len(starts) == 1:
            raise RuntimeError("Chrome did not start")
        return await launch(*args, **options)

    state._launch.side_effect = fails_once

    first, second = await asyncio.gather(_run(state, "open", URL), _run(state, "open", URL))

    assert (first["success"], second["success"]) == (False, True), (first, second)


@pytest.mark.asyncio
async def test_a_failed_load_leaves_an_open_session_open():
    page = _page()
    state, session, _ = _running(page)
    page.goto.side_effect = RuntimeError("net::ERR_CONNECTION_REFUSED")

    reply = await _run(state, "open", URL)

    assert reply["success"] is False and "ERR_CONNECTION_REFUSED" in reply["output"]
    assert state.sessions == {"default": session}


@pytest.mark.asyncio
async def test_a_session_whose_first_load_fails_closes_again(launching):
    state, page, context = launching
    page.goto.side_effect = RuntimeError("net::ERR_PROXY_CONNECTION_FAILED")

    reply = await _run(state, "open", URL)

    assert reply["success"] is False
    assert state.sessions == {}
    context.close.assert_awaited_once()
    state._release_profile.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("options", [{}, {"tab": "mail"}])
async def test_a_refused_url_starts_no_chrome(launching, options):
    state, _, _ = launching

    reply = await _run(state, "open", "file:///etc/passwd", web_only=True, **options)

    assert reply["success"] is False and "--web-only" in reply["output"]
    state._launch.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_sessions_own_guard_refuses_before_a_page_opens():
    page = _page()
    state, session, _ = _running(page)
    session.network_guard = daemon.NetworkGuard("none", web_only=True)
    session._forget_page(page)

    reply = await _run(state, "open", "file:///etc/passwd")

    assert reply["success"] is False and "--web-only" in reply["output"]
    session.context.new_page.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("command, options", [("open", {}), ("open", {"tab": "mail"}), ("tab-new", {})])
@pytest.mark.parametrize("has_page", [True, False])
async def test_the_page_that_loads_the_url_has_the_requests_timeout(command, options, has_page):
    page = _page()
    state, session, fresh = _running(page)
    if not has_page:
        session._forget_page(page)

    reply = await _run(state, command, URL, timeout_navigation="3000", **options)

    assert reply["success"] is True, reply
    [loaded] = [p for p in (page, fresh) if p.goto.await_count]
    loaded.goto.assert_awaited_once_with(URL, timeout=3000.0)


@pytest.mark.asyncio
async def test_a_sessions_first_load_has_the_requests_timeout(launching):
    state, page, _ = launching

    reply = await _run(state, "open", URL, timeout_navigation="3000")

    assert reply["success"] is True, reply
    page.goto.assert_awaited_once_with(URL, timeout=3000.0)


@pytest.mark.asyncio
@pytest.mark.parametrize("args", [[], [URL]])
async def test_the_timeout_of_an_open_stays_out_of_later_commands(args):
    page = _page()
    state, _, _ = _running(page)

    await _run(state, "open", *args, timeout_navigation="50")

    page.set_default_navigation_timeout.assert_not_called()


@pytest.mark.asyncio
async def test_a_tab_select_while_the_url_loads_does_not_change_the_history():
    page, other = _page(), _page("https://other.example/")
    state, session, _ = _running(page, other)

    async def goto(target):
        await _run(state, "tab-select", "1")
        page.url = target

    page.goto.side_effect = goto

    await _run(state, "open", URL)

    assert session.page is other
    assert URL in session._history and "https://other.example/" not in session._history


@pytest.mark.asyncio
async def test_a_plain_open_beside_a_named_first_one_keeps_the_default_tab_in_use(launching, monkeypatch):
    state, _, context = launching
    context.new_page = AsyncMock(side_effect=_page)

    async def slow_lookup(_session, url, _web_only=False):
        await asyncio.sleep(0.05 if "slow" in url else 0)

    monkeypatch.setattr(Session, "check_navigation", slow_lookup)

    named = asyncio.create_task(_run(state, "open", "https://slow.example/", tab="agent"))
    while "default" not in state.sessions:
        await asyncio.sleep(0)
    await _run(state, "open", URL)
    await named

    assert state.sessions["default"].default_in_use is True


@pytest.mark.asyncio
async def test_codegen_records_an_open_that_loaded_a_url():
    state, session, _ = _running(_page())
    session._codegen = []

    await _run(state, "open", URL)
    await _run(state, "open")

    assert session._codegen == [f"patchright-cli open {URL}"]
