"""Background policy must survive reuse, empty contexts, and launch failures."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from patchright_cli import background, cli, daemon
from tests.session_helpers import attached
from tests.test_cli_axi import _run, _run_reply


def _context():
    page = MagicMock(url="about:blank")
    page.is_closed.return_value = False
    context = MagicMock()
    context.pages = [page]
    context.close = AsyncMock()
    context.new_page = AsyncMock(side_effect=AssertionError("foreground page creation"))
    return context


@pytest.fixture
def state(monkeypatch):
    state = daemon.DaemonState()
    state.playwright = MagicMock()
    monkeypatch.setattr(state, "_launch", AsyncMock(return_value=_context()))
    monkeypatch.setattr(daemon.Session, "setup_listeners", AsyncMock())
    monkeypatch.setattr(daemon, "_page_info", AsyncMock(side_effect=lambda *a, **k: {"success": True, "output": ""}))
    return state


@pytest.mark.asyncio
async def test_protected_operation_requires_background_even_when_option_is_false(state):
    reply = await daemon.handle_command(state, {"command": "background-open", "options": {"background": False}})
    assert reply["success"], reply
    assert state.sessions["default"].background is True
    assert state._launch.await_args.kwargs["background"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["background-open", "open"])
async def test_background_is_a_noted_noop_on_a_new_headless_session(state, command):
    """Issue #56: a headless browser has no window to focus, so --background is already satisfied."""
    reply = await daemon.handle_command(state, {"command": command, "options": {"background": True, "headless": True}})
    assert reply["success"], reply
    assert reply["output"].splitlines()[0] == f"Note: {daemon.BACKGROUND_IGNORED_NOTE}"
    session = state.sessions["default"]
    assert session.headless is True
    assert session.background is False
    assert state._launch.await_args.kwargs["background"] is False
    assert state._launch.await_args.args[1] is True


@pytest.mark.asyncio
async def test_background_is_a_noted_noop_when_the_daemon_defaults_to_headless(state):
    state.default_headless = True
    reply = await daemon.handle_command(state, {"command": "background-open", "options": {}})
    assert reply["success"], reply
    assert f"Note: {daemon.BACKGROUND_IGNORED_NOTE}" in reply["output"]
    assert state.sessions["default"].background is False
    assert state._launch.await_args.kwargs["background"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("options", [{}, {"headless": True}])
async def test_background_is_a_noted_noop_on_an_existing_headless_session(state, options):
    session = await state.get_or_create_session("work", headless=True)
    plain = await daemon.handle_command(state, {"command": "open", "options": {"session": "work", **options}})
    daemon._page_info.reset_mock()

    for _ in range(2):  # the note is reported on every such open, once each
        reply = await daemon.handle_command(
            state, {"command": "background-open", "options": {"session": "work", **options}}
        )
        assert reply["success"], reply
        assert reply["output"] == f"Note: {daemon.BACKGROUND_IGNORED_NOTE}\n" + plain["output"]
        assert "data" not in reply
    assert daemon._page_info.await_count == 2
    assert state.sessions["work"] is session
    assert session.background is False
    assert state._launch.await_count == 1
    session.context.close.assert_not_awaited()

    reply = await daemon.handle_command(state, {"command": "open", "options": {"session": "work"}})
    assert "Note:" not in reply["output"]


@pytest.mark.asyncio
async def test_headed_background_open_carries_no_headless_note(state):
    reply = await daemon.handle_command(state, {"command": "background-open", "options": {}})
    assert reply["success"], reply
    assert "Note:" not in reply["output"]
    assert state.sessions["default"].background is True


@pytest.mark.asyncio
async def test_headless_flag_does_not_stop_background_on_an_existing_headed_session(state):
    """The session's real mode decides: a headed one still has a window that could take focus."""
    session = await state.get_or_create_session("work")
    reply = await daemon.handle_command(
        state, {"command": "background-open", "options": {"session": "work", "headless": True}}
    )
    assert reply["success"], reply
    assert "Note:" not in reply["output"]
    assert session.background is True


@pytest.mark.asyncio
async def test_owned_headed_session_promotes_without_replacing_tabs(state, monkeypatch):
    session = await state.get_or_create_session("work")
    original_pages = list(session.pages)
    new_page = MagicMock(url="about:blank#new")
    new_page.is_closed.return_value = False
    creator = AsyncMock(return_value=new_page)
    monkeypatch.setattr(daemon, "new_background_page", creator)

    assert await state.get_or_create_session("work", background=True) is session
    assert await state.get_or_create_session("work", background=True) is session
    tab = await session.open_tab("later")

    assert session.background is True
    assert session.pages[: len(original_pages)] == original_pages
    assert tab.page is new_page
    assert state._launch.await_count == 1
    creator.assert_awaited_once_with(session.context)
    session.context.close.assert_not_awaited()


def _cdp_context(
    pages=None, *, context_id=None, create_error=None, lookup_error=None, detach_error=None, expect_error=None
):
    create_calls: list[dict] = []
    close_calls: list[dict] = []
    browser_cdps: list[SimpleNamespace] = []
    page_cdps: list[SimpleNamespace] = []
    pending: list = []

    def _make_page(url="about:blank"):
        page = MagicMock(url=url)
        page.is_closed.return_value = False
        page.goto = AsyncMock()
        page.close = AsyncMock()
        page.emulate_media = AsyncMock()
        return page

    context = MagicMock()
    context.pages = list(pages) if pages is not None else [_make_page()]
    context.close = AsyncMock()
    context.new_page = AsyncMock(side_effect=lambda: _make_page("about:blank#fg"))

    class ExpectedPage:
        def __init__(self, predicate):
            self.predicate = predicate
            self.value = asyncio.get_running_loop().create_future()

        async def __aenter__(self):
            pending.append(self)
            return self

        async def __aexit__(self, *exc):
            pending.remove(self)
            if expect_error is not None and exc[0] is None:
                raise expect_error

    context.expect_page.side_effect = lambda predicate: ExpectedPage(predicate)

    async def browser_send(method, params=None):
        if method == "Target.closeTarget":
            close_calls.append(dict(params or {}))
            return {"success": True}
        assert method == "Target.createTarget"
        create_calls.append(dict(params or {}))
        if create_error is not None:
            raise create_error
        await asyncio.sleep(0)
        if expect_error is None:
            page = _make_page(params["url"])
            context.pages.append(page)
            for expected in list(pending):
                if expected.predicate(page):
                    expected.value.set_result(page)
        return {"targetId": params["url"]}

    async def new_browser_cdp():
        cdp = SimpleNamespace(send=AsyncMock(side_effect=browser_send), detach=AsyncMock(side_effect=detach_error))
        browser_cdps.append(cdp)
        return cdp

    async def new_page_cdp(page):
        if lookup_error is not None:
            raise lookup_error
        target_info = {"browserContextId": context_id} if context_id is not None else {}

        async def page_send(method, params=None):
            assert method == "Target.getTargetInfo"
            return {"targetInfo": target_info}

        cdp = SimpleNamespace(send=AsyncMock(side_effect=page_send), detach=AsyncMock(side_effect=detach_error))
        page_cdps.append(cdp)
        return cdp

    browser = MagicMock()
    browser.contexts = [context]
    browser.is_connected.return_value = True
    browser.close = AsyncMock()
    browser.new_browser_cdp_session = AsyncMock(side_effect=new_browser_cdp)
    browser.new_context = AsyncMock(return_value=context)

    context.browser = browser
    context.new_cdp_session = AsyncMock(side_effect=new_page_cdp)
    return SimpleNamespace(
        context=context,
        browser=browser,
        create_calls=create_calls,
        close_calls=close_calls,
        browser_cdps=browser_cdps,
        page_cdps=page_cdps,
    )


@pytest.mark.asyncio
async def test_browser_context_id_reads_and_detaches_page_cdp():
    rig = _cdp_context(context_id="ctx-123")
    assert await background.browser_context_id(rig.context) == "ctx-123"
    assert len(rig.page_cdps) == 1
    rig.page_cdps[0].detach.assert_awaited_once()

    explicit_page = rig.context.pages[0]
    rig.context.pages = []
    assert await background.browser_context_id(rig.context, explicit_page) == "ctx-123"
    assert len(rig.page_cdps) == 2
    rig.page_cdps[1].detach.assert_awaited_once()

    assert await background.browser_context_id(rig.context) is None
    assert len(rig.page_cdps) == 2

    no_id = _cdp_context(context_id=None)
    assert await background.browser_context_id(no_id.context) is None
    no_id.page_cdps[0].detach.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("bc_id", [None, "ctx-42"])
@pytest.mark.parametrize("empty", [False, True])
async def test_new_background_page_passes_browser_context_id_when_given(bc_id, empty):
    rig = _cdp_context(pages=[] if empty else None)
    kwargs = {"browser_context_id": bc_id} if bc_id is not None else {}

    page = await background.new_background_page(rig.context, **kwargs)

    assert len(rig.create_calls) == 1
    params = rig.create_calls[0]
    assert params["url"] == page.url
    assert params["background"] is True
    assert params["newWindow"] is empty
    if bc_id is None:
        assert "browserContextId" not in params
    else:
        assert params["browserContextId"] == bc_id
    rig.browser_cdps[0].detach.assert_awaited_once()
    rig.context.new_page.assert_not_awaited()


@pytest.mark.asyncio
async def test_background_launch_rejects_cdp_endpoint(state):
    with pytest.raises(ValueError, match="attach first"):
        await state.get_or_create_session("work", cdp_endpoint="http://127.0.0.1:9222", background=True)


@pytest.mark.asyncio
async def test_attached_host_session_opens_named_tab_in_background(state, monkeypatch):
    rig = _cdp_context()
    state.playwright.chromium.connect_over_cdp = AsyncMock(return_value=rig.browser)
    monkeypatch.setattr(daemon, "_resolve_host_key", AsyncMock(return_value="host-1"))
    session = await state.get_or_create_session("work", cdp_endpoint="http://127.0.0.1:9222", context_mode="host")
    rig.context.new_page.reset_mock()

    reply = await daemon.handle_command(
        state,
        {
            "command": "background-open",
            "args": ["https://example.com/"],
            "options": {"session": "work", "tab": "side"},
        },
    )

    assert reply["success"], reply
    assert "Note:" not in reply["output"]
    assert session.background is True
    assert len(rig.create_calls) == 1
    assert rig.create_calls[0]["background"] is True
    assert rig.create_calls[0]["newWindow"] is False
    assert "browserContextId" not in rig.create_calls[0]
    rig.context.new_page.assert_not_awaited()
    tab_page = session.tabs["side"].page
    tab_page.goto.assert_awaited_once_with("https://example.com/")


@pytest.mark.asyncio
async def test_attached_isolated_session_opens_named_tab_in_background_and_caches_context_id(state):
    rig = _cdp_context(pages=[], context_id="iso-ctx-1")
    state.playwright.chromium.connect_over_cdp = AsyncMock(return_value=rig.browser)
    session = await state.get_or_create_session("work", cdp_endpoint="http://127.0.0.1:9222")
    assert session.browser_context_id == "iso-ctx-1"
    rig.context.pages = list(session.pages)
    rig.context.new_page.reset_mock()

    first = await daemon.handle_command(
        state,
        {
            "command": "background-open",
            "args": ["https://example.com/a"],
            "options": {"session": "work", "tab": "t1"},
        },
    )
    assert first["success"], first
    assert rig.create_calls[-1]["background"] is True
    assert rig.create_calls[-1]["newWindow"] is False
    assert rig.create_calls[-1]["browserContextId"] == "iso-ctx-1"

    rig.context.pages = []
    second = await daemon.handle_command(
        state,
        {
            "command": "background-open",
            "args": ["https://example.com/b"],
            "options": {"session": "work", "tab": "t2"},
        },
    )
    assert second["success"], second
    assert rig.create_calls[-1]["background"] is True
    assert rig.create_calls[-1]["newWindow"] is True
    assert rig.create_calls[-1]["browserContextId"] == "iso-ctx-1"
    rig.context.new_page.assert_not_awaited()


@pytest.mark.asyncio
async def test_attached_isolated_session_lazily_resolves_browser_context_id(state):
    rig = _cdp_context(context_id="lazy-ctx-9")
    session = daemon.Session("work", rig.context, list(rig.context.pages), attached(browser=rig.browser))
    state.sessions["work"] = session

    reply = await daemon.handle_command(
        state,
        {
            "command": "background-open",
            "args": ["https://example.com/"],
            "options": {"session": "work", "tab": "side"},
        },
    )

    assert reply["success"], reply
    assert session.browser_context_id == "lazy-ctx-9"
    assert rig.create_calls[0]["browserContextId"] == "lazy-ctx-9"
    assert rig.create_calls[0]["background"] is True
    rig.context.new_page.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["no_pages", "missing_id", "lookup_error"])
async def test_attached_isolated_without_browser_context_id_fails_loudly_without_promoting(state, reason):
    rig = _cdp_context(
        pages=[] if reason == "no_pages" else None,
        context_id=None,
        lookup_error=RuntimeError("cdp unavailable") if reason == "lookup_error" else None,
    )
    session = daemon.Session("work", rig.context, list(rig.context.pages), attached(browser=rig.browser))
    state.sessions["work"] = session

    failed = await daemon.handle_command(
        state,
        {"command": "background-open", "options": {"session": "work", "tab": "side"}},
    )

    assert failed["success"] is False
    assert "browserContextId" in failed["output"]
    assert rig.create_calls == []
    rig.context.new_page.assert_not_awaited()
    assert session.background is False

    retry = await daemon.handle_command(
        state,
        {"command": "open", "options": {"session": "work", "tab": "side"}},
    )
    assert retry["success"], retry
    assert "side" in session.tabs
    rig.context.new_page.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["host", "isolated"])
@pytest.mark.parametrize("already_background", [False, True])
async def test_attached_background_failure_preserves_existing_background_state(state, kind, already_background):
    rig = _cdp_context(
        context_id="iso-ctx-err" if kind == "isolated" else None,
        create_error=RuntimeError("Target.createTarget unsupported"),
    )
    session = daemon.Session(
        "work",
        rig.context,
        list(rig.context.pages),
        attached(host=kind == "host", browser=rig.browser),
        browser_context_id="iso-ctx-err" if kind == "isolated" else None,
    )
    session.background = already_background
    state.sessions["work"] = session

    failed = await daemon.handle_command(
        state,
        {"command": "background-open", "options": {"session": "work", "tab": "side"}},
    )

    assert failed["success"] is False
    assert "Target.createTarget unsupported" in failed["output"]
    rig.context.new_page.assert_not_awaited()
    assert session.background is already_background

    if not already_background:
        retry = await daemon.handle_command(
            state,
            {"command": "open", "options": {"session": "work", "tab": "side"}},
        )
        assert retry["success"], retry
        rig.context.new_page.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["host", "isolated"])
async def test_background_open_promotes_existing_attached_session_without_tab_or_url(state, kind):
    rig = _cdp_context(context_id="iso-ctx-2" if kind == "isolated" else None)
    session = daemon.Session(
        "work",
        rig.context,
        list(rig.context.pages),
        attached(host=kind == "host", browser=rig.browser),
        browser_context_id="iso-ctx-2" if kind == "isolated" else None,
    )
    state.sessions["work"] = session

    reply = await daemon.handle_command(state, {"command": "background-open", "options": {"session": "work"}})

    assert reply == {
        "success": True,
        "output": "Session 'work' uses background page creation.",
        "data": {"background": True},
    }
    assert session.background is True
    rig.context.new_page.assert_not_awaited()
    state._launch.assert_not_awaited()


@pytest.mark.asyncio
async def test_failed_concurrent_named_open_does_not_clear_promoted_background(state, monkeypatch):
    rig = _cdp_context()
    session = daemon.Session(
        "work",
        rig.context,
        list(rig.context.pages),
        attached(host=True, browser=rig.browser),
    )
    state.sessions["work"] = session

    release_bad = asyncio.Event()
    bad_started = asyncio.Event()
    original_check = session.check_navigation

    async def gated_check(url, web_only=False):
        if "bad" in url:
            bad_started.set()
            await release_bad.wait()
            raise ValueError("Blocked by guard.")
        return await original_check(url, web_only)

    monkeypatch.setattr(session, "check_navigation", gated_check)

    bad_task = asyncio.create_task(
        daemon.handle_command(
            state,
            {
                "command": "background-open",
                "args": ["https://bad.example/"],
                "options": {"session": "work", "tab": "bad"},
            },
        )
    )
    await bad_started.wait()

    good_reply = await daemon.handle_command(
        state,
        {
            "command": "background-open",
            "args": ["https://good.example/"],
            "options": {"session": "work", "tab": "good"},
        },
    )
    assert good_reply["success"], good_reply

    release_bad.set()
    bad_reply = await bad_task
    assert bad_reply["success"] is False
    assert session.background is True

    later_reply = await daemon.handle_command(
        state,
        {
            "command": "open",
            "args": ["https://later.example/"],
            "options": {"session": "work", "tab": "later"},
        },
    )
    assert later_reply["success"], later_reply
    assert len(rig.create_calls) == 2
    rig.context.new_page.assert_not_awaited()


@pytest.mark.asyncio
async def test_cdp_detach_failure_after_target_creation_preserves_host_page_ownership(state):
    rig = _cdp_context(detach_error=RuntimeError("cdp detach failed"))
    session = daemon.Session(
        "work",
        rig.context,
        list(rig.context.pages),
        attached(host=True, browser=rig.browser),
    )
    state.sessions["work"] = session

    reply = await daemon.handle_command(
        state,
        {
            "command": "background-open",
            "args": ["https://example.com/"],
            "options": {"session": "work", "tab": "side"},
        },
    )

    assert reply["success"], reply
    tab_page = session.tabs["side"].page
    rig.browser_cdps[0].detach.assert_awaited_once()

    await session.detach()
    tab_page.close.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("expect_error", [TimeoutError("page never arrived"), asyncio.CancelledError("cancelled")])
async def test_new_background_page_closes_created_target_when_expect_page_fails(expect_error):
    rig = _cdp_context(expect_error=expect_error)

    with pytest.raises(type(expect_error)):
        await background.new_background_page(rig.context)

    assert len(rig.create_calls) == 1
    assert rig.close_calls == [{"targetId": rig.create_calls[0]["url"]}]
    rig.browser_cdps[0].detach.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["policy_only", "existing_tab"])
async def test_isolated_promotion_validates_browser_context_id_before_enabling_background(state, mode):
    rig = _cdp_context(context_id=None)
    session = daemon.Session("work", rig.context, list(rig.context.pages), attached(browser=rig.browser))
    if mode == "existing_tab":
        session.adopt_page("side", rig.context.pages[0])
    state.sessions["work"] = session

    options = {"session": "work", **({"tab": "side"} if mode == "existing_tab" else {})}
    failed = await daemon.handle_command(state, {"command": "background-open", "options": options})

    assert failed["success"] is False
    assert "browserContextId" in failed["output"]
    assert session.background is False

    follow_up = await daemon.handle_command(
        state,
        {"command": "open", "options": {"session": "work", "tab": "fresh"}},
    )
    assert follow_up["success"], follow_up
    rig.context.new_page.assert_awaited_once()


@pytest.mark.asyncio
async def test_policy_only_background_open_caches_isolated_context_id_for_later_empty_context(state):
    rig = _cdp_context(context_id="cached-on-promote")
    session = daemon.Session("work", rig.context, list(rig.context.pages), attached(browser=rig.browser))
    state.sessions["work"] = session

    promoted = await daemon.handle_command(state, {"command": "background-open", "options": {"session": "work"}})
    assert promoted["success"], promoted
    assert session.background is True
    assert session.browser_context_id == "cached-on-promote"

    rig.context.pages = []
    opened = await daemon.handle_command(
        state,
        {"command": "open", "options": {"session": "work", "tab": "later"}},
    )
    assert opened["success"], opened
    assert rig.create_calls[-1]["browserContextId"] == "cached-on-promote"
    assert rig.create_calls[-1]["newWindow"] is True
    rig.context.new_page.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("first_failure", ["closed", "cdp_error"])
async def test_browser_context_id_falls_back_to_next_live_page(first_failure):
    first = MagicMock(url="about:blank#first")
    first.is_closed.return_value = first_failure == "closed"
    second = MagicMock(url="about:blank#second")
    second.is_closed.return_value = False
    context = MagicMock()
    context.pages = [first, second]
    cdps = []

    async def new_page_cdp(page):
        if page is first:
            raise RuntimeError("target crashed")
        cdp = SimpleNamespace(
            send=AsyncMock(return_value={"targetInfo": {"browserContextId": "live-ctx"}}),
            detach=AsyncMock(),
        )
        cdps.append(cdp)
        return cdp

    context.new_cdp_session = AsyncMock(side_effect=new_page_cdp)

    assert await background.browser_context_id(context) == "live-ctx"
    assert len(cdps) == 1
    cdps[0].detach.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("default_headless,flag_headless", [(True, False), (False, True)])
async def test_attached_background_open_ignores_headless_default_and_flag(state, default_headless, flag_headless):
    state.default_headless = default_headless
    rig = _cdp_context()
    session = daemon.Session(
        "work",
        rig.context,
        list(rig.context.pages),
        attached(host=True, browser=rig.browser),
    )
    state.sessions["work"] = session

    options = {"session": "work", "tab": "side", **({"headless": True} if flag_headless else {})}
    reply = await daemon.handle_command(
        state,
        {"command": "background-open", "args": ["https://example.com/"], "options": options},
    )

    assert reply["success"], reply
    assert "Note:" not in reply["output"]
    assert session.background is True
    assert len(rig.create_calls) == 1
    assert rig.create_calls[0]["background"] is True
    rig.context.new_page.assert_not_awaited()


@pytest.mark.asyncio
async def test_new_headless_session_records_launch_fact(state):
    session = await state.get_or_create_session("work", headless=True)
    assert session.headless is True


@pytest.mark.asyncio
async def test_protected_policy_open_survives_closed_default_tab(state):
    context = _context()
    first = context.pages[0]
    live = MagicMock(url="about:blank#live")
    live.is_closed.return_value = False
    session = daemon.Session("work", context, [first, live])
    session.adopt_page("live", live)
    session.registry.lost(first)
    state.sessions["work"] = session

    reply = await daemon.handle_command(state, {"command": "background-open", "options": {"session": "work"}})
    assert reply["success"], reply
    assert session.background is True
    assert session.pages == [live]
    assert session.tabs["live"].page is live
    daemon._page_info.assert_not_awaited()
    context.new_page.assert_not_awaited()

    reply = await daemon.handle_command(state, {"command": "open", "options": {"session": "work"}})
    assert reply["success"], reply
    assert session.pages == [live]
    context.new_page.assert_not_awaited()


@pytest.mark.asyncio
async def test_empty_initial_context_uses_background_creator(state, monkeypatch):
    context = state._launch.return_value
    context.pages = []
    page = MagicMock(url="about:blank")
    creator = AsyncMock(return_value=page)
    monkeypatch.setattr(daemon, "new_background_page", creator)
    session = await state.get_or_create_session("work", background=True)
    assert session.pages == [page]
    creator.assert_awaited_once_with(context)
    context.new_page.assert_not_awaited()


def test_cli_translates_public_background_flag(monkeypatch, capsys):
    code, _, _, sent = _run(["open", "--background"], monkeypatch, capsys)
    assert code == 0
    assert sent["command"] == "background-open"


def test_cli_sends_background_headless_to_the_daemon(monkeypatch, capsys):
    """Issue #56: the daemon knows whether the session is headless, so the CLI no longer refuses."""
    code, _, _, sent = _run(["open", "--background", "--headless", "about:blank"], monkeypatch, capsys)
    assert code == 0
    assert sent["command"] == "background-open"
    assert sent["options"]["headless"] is True
    assert sent["args"] == ["about:blank"]


@pytest.mark.parametrize("flags", [[], ["--json"]])
def test_cli_prints_the_background_ignored_note(monkeypatch, capsys, flags):
    reply = {"success": True, "output": f"Note: {daemon.BACKGROUND_IGNORED_NOTE}\n### Page\n- URL: about:blank"}
    code, out = _run_reply(["open", "--headless", "--background", *flags], reply, monkeypatch, capsys)
    assert code == 0
    assert f"Note: {daemon.BACKGROUND_IGNORED_NOTE}" in out
    if flags:
        assert json.loads(out)["output"].startswith("Note: --background ignored")


def test_background_help_says_headless_ignores_it():
    assert "headless" in cli.COMMAND_SPECS["open"]["flags"]["background"]


@pytest.mark.asyncio
@pytest.mark.parametrize("surviving_page", [False, True])
async def test_context_cookies_remain_readable_after_default_page_closes(state, surviving_page):
    context = _context()
    context.cookies = AsyncMock(return_value=[])
    context.pages = [_context().pages[0] for _ in range(2 if surviving_page else 1)]
    session = daemon.Session("work", context, list(context.pages))
    session.registry.lost(context.pages.pop(0))
    state.sessions["work"] = session

    reply = await daemon.handle_command(state, {"command": "cookie-list", "options": {"session": "work"}})

    assert reply["success"], reply
    assert reply["output"] == "0 cookies in this session"
    assert state.sessions["work"] is session


@pytest.mark.asyncio
@pytest.mark.parametrize("empty", [False, True])
async def test_concurrent_pages_use_public_browser_cdp_without_an_existing_page(empty):
    context = _context()
    context.pages = [] if empty else context.pages
    pending = []
    sessions = []

    class ExpectedPage:
        def __init__(self, predicate):
            self.predicate = predicate
            self.value = asyncio.get_running_loop().create_future()

        async def __aenter__(self):
            pending.append(self)
            return self

        async def __aexit__(self, *exc):
            pending.remove(self)

    async def send(method, params):
        assert method == "Target.createTarget"
        assert params["background"] is True
        assert params.get("newWindow", False) is empty
        await asyncio.sleep(0)
        page = SimpleNamespace(url=params["url"])
        for expected in list(pending):
            if expected.predicate(page):
                expected.value.set_result(page)
        return {"targetId": params["url"]}

    async def new_cdp():
        cdp = SimpleNamespace(send=AsyncMock(side_effect=send), detach=AsyncMock())
        sessions.append(cdp)
        return cdp

    context.browser.new_browser_cdp_session = AsyncMock(side_effect=new_cdp)
    context.new_cdp_session = AsyncMock(side_effect=AssertionError("page CDP is not allowed"))
    context.expect_page.side_effect = lambda predicate: ExpectedPage(predicate)
    pages = await asyncio.gather(*(background.new_background_page(context) for _ in range(4)))
    assert len({page.url for page in pages}) == 4
    assert all(cdp.detach.await_count == 1 for cdp in sessions)
    context.new_page.assert_not_awaited()


def _failed_websocket(monkeypatch, error):
    ws_manager = MagicMock()
    ws_manager.__aenter__ = AsyncMock(side_effect=error)
    http = MagicMock()
    http.ws_connect.return_value = ws_manager
    http_manager = MagicMock()
    http_manager.__aenter__ = AsyncMock(return_value=http)
    monkeypatch.setattr(background.aiohttp, "ClientSession", MagicMock(return_value=http_manager))


@pytest.mark.asyncio
async def test_failed_bootstrap_drains_late_launch_and_preserves_error(tmp_path, monkeypatch):
    injected = RuntimeError("injected bootstrap failure")
    _failed_websocket(monkeypatch, injected)
    context = _context()
    launched = asyncio.Event()
    release = asyncio.Event()
    cancelled = []
    calls = []

    async def launch(profile, **options):
        calls.append(options)
        (tmp_path / "DevToolsActivePort").write_text("1234\n/devtools/browser/test\n")
        launched.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            cancelled.append(True)
            raise
        return context

    task = asyncio.create_task(
        background.launch_background(SimpleNamespace(launch_persistent_context=launch), str(tmp_path), {"args": []})
    )
    await launched.wait()
    await asyncio.sleep(0.1)
    release.set()
    with pytest.raises(RuntimeError) as exc:
        await task
    assert exc.value is injected
    assert not cancelled
    assert 0 < calls[0]["timeout"] <= 30_000
    context.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_cancellation_during_bootstrap_completes_startup_then_closes(tmp_path, monkeypatch):
    context = _context()
    bootstrap_started = asyncio.Event()
    startup_complete = asyncio.Event()
    attempts = []

    async def launch(profile, **options):
        (tmp_path / "DevToolsActivePort").write_text("1234\n/devtools/browser/test\n")
        await startup_complete.wait()
        return context

    async def create_target(endpoint):
        attempts.append(endpoint)
        if len(attempts) == 1:
            bootstrap_started.set()
            await asyncio.Event().wait()
        startup_complete.set()

    monkeypatch.setattr(background, "_create_background_target", create_target)
    task = asyncio.create_task(
        background.launch_background(SimpleNamespace(launch_persistent_context=launch), str(tmp_path), {"args": []})
    )
    await bootstrap_started.wait()
    task.cancel("bootstrap cancellation")
    with pytest.raises(asyncio.CancelledError, match="bootstrap cancellation"):
        await asyncio.wait_for(task, 1)
    assert len(attempts) == 2
    context.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_bootstrap_requires_matching_reply_and_background_window_flags(monkeypatch):
    ws = MagicMock()
    ws.send_json = AsyncMock()
    ws.__aiter__.return_value = [
        MagicMock(json=lambda: {"method": "Target.targetCreated"}),
        MagicMock(json=lambda: {"id": 1, "result": {"targetId": "target"}}),
    ]
    manager = MagicMock()
    manager.__aenter__ = AsyncMock(return_value=ws)
    http = MagicMock()
    http.ws_connect.return_value = manager
    http_manager = MagicMock()
    http_manager.__aenter__ = AsyncMock(return_value=http)
    monkeypatch.setattr(background.aiohttp, "ClientSession", MagicMock(return_value=http_manager))

    await background._create_background_target("http://127.0.0.1:1234/devtools/browser/test")
    assert ws.send_json.await_args.args[0]["params"] == {"url": "about:blank", "background": True, "newWindow": True}
    ws.__aiter__.return_value = []
    with pytest.raises(RuntimeError, match="without a response"):
        await background._create_background_target("http://127.0.0.1:1234/devtools/browser/test")


@pytest.mark.asyncio
async def test_repeated_cancellation_waits_for_late_context_close(tmp_path):
    context = _context()
    launch_started = asyncio.Event()
    release_launch = asyncio.Event()
    close_started = asyncio.Event()
    release_close = asyncio.Event()
    cancelled = []

    async def launch(*args, **kwargs):
        launch_started.set()
        try:
            await release_launch.wait()
        except asyncio.CancelledError:
            cancelled.append(True)
            raise
        return context

    async def close():
        close_started.set()
        await release_close.wait()

    context.close.side_effect = close
    task = asyncio.create_task(
        background.launch_background(SimpleNamespace(launch_persistent_context=launch), str(tmp_path), {"args": []})
    )
    try:
        await launch_started.wait()
        task.cancel("original cancellation")
        await asyncio.sleep(0)
        task.cancel("repeated cancellation during drain")
        release_launch.set()
        await asyncio.wait_for(close_started.wait(), 1)
        task.cancel("repeated cancellation during close")
        await asyncio.sleep(0)
        assert not task.done()
        release_close.set()
        with pytest.raises(asyncio.CancelledError, match="original cancellation"):
            await task
        assert not cancelled
        context.close.assert_awaited_once()
    finally:
        release_launch.set()
        release_close.set()
        await asyncio.gather(task, return_exceptions=True)


def _stale_attached(state):
    context = _context()
    stale = daemon.Session("work", context, list(context.pages), attached())
    stale.mode.browser.is_connected.return_value = False
    stale.detach = AsyncMock()
    state.sessions["work"] = stale
    return stale


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["open", "background-open"])
@pytest.mark.parametrize("args", [[], ["https://a.test"]])
@pytest.mark.parametrize("tab", [{}, {"tab": "mail"}])
async def test_no_open_replaces_an_attached_session_whose_browser_ended(state, command, args, tab):
    stale = _stale_attached(state)

    reply = await daemon.handle_command(
        state, {"command": command, "args": args, "options": {"session": "work", **tab}}
    )

    assert (reply["success"], reply["code"]) == (False, "target_closed"), reply
    assert "The browser of session 'work' has ended.\nhelp: run `attach --cdp=http://127.0.0.1:9222`" in reply["output"]
    assert state.sessions == {"work": stale}
    state._launch.assert_not_awaited()


@pytest.mark.asyncio
async def test_opens_that_meet_an_ended_attached_session_together_all_fail(state):
    stale = _stale_attached(state)
    requests = [{}, {"tab": "mail"}, {"tab": "work"}, {"background": True}]

    replies = await asyncio.gather(
        *(
            daemon.handle_command(state, {"command": "open", "options": {"session": "work", **options}})
            for options in requests
        )
    )

    assert [reply.get("code") for reply in replies] == ["target_closed"] * len(requests), replies
    assert state.sessions == {"work": stale}
    state._launch.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("options", [{}, {"background": True}])
async def test_an_open_during_which_the_attached_browser_ends_fails(state, monkeypatch, options):
    session = _stale_attached(state)
    session.mode.browser.is_connected.return_value = True

    async def ends_meanwhile(*_args, **_kwargs):
        session.mode.browser.is_connected.return_value = False
        return {"success": True, "output": "### Page\n- The page closed after the command."}

    async def no_context_id(*_args):
        session.mode.browser.is_connected.return_value = False
        raise RuntimeError("disconnected")

    monkeypatch.setattr(daemon, "_page_info", ends_meanwhile)
    monkeypatch.setattr(daemon, "browser_context_id", no_context_id)

    reply = await daemon.handle_command(state, {"command": "open", "options": {"session": "work", **options}})

    assert (reply["success"], reply["code"]) == (False, "target_closed"), reply
    assert "help: run `attach --cdp=http://127.0.0.1:9222`" in reply["output"]


@pytest.mark.asyncio
@pytest.mark.parametrize("used_ends", [False, True])
async def test_an_open_goes_by_the_session_it_used_not_by_who_has_the_name_now(state, monkeypatch, used_ends):
    used = _stale_attached(state)
    browser = used.mode.browser
    browser.is_connected.return_value = True
    if not used_ends:
        used.mode = daemon.Launched()

    async def replaced_meanwhile(*_args, **_kwargs):
        browser.is_connected.return_value = not used_ends
        now = _stale_attached(state)
        now.mode.browser.is_connected.return_value = used_ends
        return {"success": True, "output": "### Page"}

    monkeypatch.setattr(daemon, "_page_info", replaced_meanwhile)

    reply = await daemon.handle_command(state, {"command": "open", "options": {"session": "work"}})

    assert reply["success"] is not used_ends, reply
    assert reply.get("code") == ("target_closed" if used_ends else None)


NOTE_LINE = f"Note: {daemon.BACKGROUND_IGNORED_NOTE}"


@pytest.mark.asyncio
async def test_raw_open_with_background_is_a_noted_noop_on_an_existing_headless_session(state):
    session = await state.get_or_create_session("work", headless=True)
    reply = await daemon.handle_command(state, {"command": "open", "options": {"session": "work", "background": True}})
    assert reply["success"], reply
    assert reply["output"].splitlines()[0] == NOTE_LINE
    assert session.background is False
    assert session.attach_notices == []


@pytest.mark.asyncio
async def test_background_with_tab_and_url_is_a_noted_noop_on_an_existing_headless_session(state, monkeypatch):
    session = await state.get_or_create_session("work", headless=True)
    page = MagicMock(url="https://example.com/")
    page.is_closed.return_value = False
    session.context.new_page = AsyncMock(return_value=page)
    creator = AsyncMock(side_effect=AssertionError("background page creation on a headless session"))
    monkeypatch.setattr(daemon, "new_background_page", creator)
    monkeypatch.setattr(daemon.Session, "check_navigation", AsyncMock())
    goto = AsyncMock()
    monkeypatch.setattr(daemon.Session, "goto", goto)

    reply = await daemon.handle_command(
        state,
        {
            "command": "background-open",
            "args": ["https://example.com/"],
            "options": {"session": "work", "tab": "side", "headless": True},
        },
    )
    assert reply["success"], reply
    assert reply["output"].splitlines()[0] == NOTE_LINE
    assert session.tabs["side"].page is page
    assert goto.await_args.args[:2] == (page, "https://example.com/")
    assert session.background is False
    creator.assert_not_awaited()


@pytest.mark.asyncio
async def test_headed_overrides_a_default_headless_daemon_and_keeps_background(state):
    state.default_headless = True
    reply = await daemon.handle_command(state, {"command": "background-open", "options": {"headed": True}})
    assert reply["success"], reply
    assert "Note:" not in reply["output"]
    session = state.sessions["default"]
    assert session.headless is False
    assert session.background is True
    assert state._launch.await_args.args[1] is False
    assert state._launch.await_args.kwargs["background"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["navigation", "gone", "page-info"])
async def test_note_stays_with_a_failed_background_open_and_never_leaks(state, monkeypatch, failure):
    """The note belongs to the reply of the command that passed --background, whatever its outcome."""
    session = await state.get_or_create_session("work", headless=True)
    options = {"session": "work"}
    args = []
    if failure == "navigation":
        monkeypatch.setattr(daemon.Session, "check_navigation", AsyncMock(side_effect=ValueError("Blocked by guard.")))
        options["tab"] = "bad"
        args = ["http://127.0.0.1/"]
    elif failure == "gone":
        args = ["https://site.example/"]
        live = MagicMock(url="about:blank#live")
        live.is_closed.return_value = False
        first = session.pages[0]
        session.adopt_page("live", live)
        session.registry.lost(first)
    else:
        monkeypatch.setattr(daemon, "_page_info", AsyncMock(side_effect=RuntimeError("Page info failed.")))

    reply = await daemon.handle_command(state, {"command": "background-open", "args": args, "options": options})
    assert reply["success"] is False
    lines = reply["output"].splitlines()
    assert lines[0] != NOTE_LINE  # the first line stays the error message
    assert lines.count(NOTE_LINE) == 1
    assert session.attach_notices == []

    monkeypatch.undo()
    monkeypatch.setattr(daemon, "_page_info", AsyncMock(side_effect=lambda *a, **k: {"success": True, "output": ""}))
    later = await daemon.handle_command(state, {"command": "open", "options": {"session": "work"}})
    assert NOTE_LINE not in later["output"]


@pytest.mark.asyncio
async def test_note_stays_with_a_background_open_whose_headless_launch_fails(state):
    state._launch.side_effect = RuntimeError("Chrome did not start.")
    reply = await daemon.handle_command(state, {"command": "background-open", "options": {"headless": True}})
    assert reply["success"] is False
    lines = reply["output"].splitlines()
    assert "Chrome did not start." in lines[0]
    assert lines.count(NOTE_LINE) == 1


def test_cli_prints_the_note_under_the_error_of_a_failed_open(monkeypatch, capsys):
    reply = {"success": False, "output": f"Blocked by guard.\n{NOTE_LINE}\nhelp: use another url"}
    code, out = _run_reply(["open", "--headless", "--background", "http://127.0.0.1/"], reply, monkeypatch, capsys)
    assert code == 1
    assert out.splitlines() == ["error: blocked by guard", NOTE_LINE, "help: use another url"]
