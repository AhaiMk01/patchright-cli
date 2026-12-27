"""What a client of the daemon protocol relies on: codes, the daemon's version, and what `open` does and skips."""

import asyncio
import contextlib
from unittest.mock import AsyncMock, MagicMock

import pytest

from patchright_cli import __version__, cli, daemon, protocol
from patchright_cli.daemon import DaemonState, Session, handle_command


async def _ask(monkeypatch, tmp_path, *messages, token="right"):
    """Send raw messages to a daemon's connection handler, over real sockets."""
    monkeypatch.setattr(protocol, "_DAEMON_DIR", tmp_path)
    state = DaemonState()
    state.auth_token = "right"

    async def handler(reader, writer):
        await daemon._handle_client(reader, writer, state)

    replies = []
    async with await asyncio.start_server(handler, "127.0.0.1", 0) as server:
        for message in messages:
            reader, writer = await asyncio.open_connection(*server.sockets[0].getsockname())
            await daemon._write_message(writer, message)
            replies.append(await asyncio.wait_for(daemon._read_message(reader), 2))
            writer.close()
            with contextlib.suppress(ConnectionError):
                await writer.wait_closed()
    return replies


@pytest.mark.asyncio
async def test_a_refused_token_has_a_code(monkeypatch, tmp_path):
    command = {"command": "list", "args": [], "options": {}}

    missing, wrong, right = await _ask(
        monkeypatch, tmp_path, command, {**command, "token": "old"}, {**command, "token": "right"}
    )

    assert (missing["success"], missing["code"]) == (False, "auth_rejected")
    assert (wrong["success"], wrong["code"]) == (False, "auth_rejected")
    assert right["success"] is True
    assert "code" not in right


@pytest.mark.asyncio
async def test_every_reply_names_the_daemons_version(monkeypatch, tmp_path):
    messages = [
        {"command": "list", "token": "right"},
        {"command": "url", "token": "right"},
        {"command": "list"},
        ["list"],
    ]

    replies = await _ask(monkeypatch, tmp_path, *messages)

    assert [reply["success"] for reply in replies] == [True, False, False, False]
    assert {reply["daemon_version"] for reply in replies} == {__version__}


def _state(*pages):
    session = Session("default", MagicMock(), list(pages))
    state = MagicMock(spec=DaemonState)
    state.sessions = {"default": session} if pages else {}
    state.shutdown_event = None
    state.get_or_create_session = AsyncMock(return_value=session)
    return state, session


def _page(url="https://site.example/"):
    page = MagicMock(url=url)
    page.is_closed.return_value = False
    page.title = AsyncMock(return_value="Site")
    page.aria_snapshot = AsyncMock(return_value='- heading "Site" [ref=e1]')
    page.goto = AsyncMock()
    page.wait_for_load_state = AsyncMock()
    return page


async def _run(state, cwd, command, args=None, **options):
    return await handle_command(state, {"command": command, "args": args or [], "options": options, "cwd": str(cwd)})


@pytest.mark.asyncio
@pytest.mark.parametrize("pages", [0, 1])
async def test_an_unknown_command_has_a_code_with_or_without_a_session(tmp_path, pages):
    state, _ = _state(*[_page() for _ in range(pages)])

    reply = await _run(state, tmp_path, "no-such")

    assert reply == {"success": False, "output": "Unknown command: no-such", "code": "unknown_command"}


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["close", "detach", "adopt", "goto"])
async def test_a_known_command_without_a_session_is_not_unknown(tmp_path, command):
    state, _ = _state()

    assert (await _run(state, tmp_path, command, ["0"])).get("code") != "unknown_command"


@pytest.mark.asyncio
@pytest.mark.parametrize("tab", ["default", "mail"])
async def test_open_no_snapshot_takes_none_and_writes_no_file(tmp_path, tab):
    page, mail = _page(), _page("https://mail.example/")
    state, session = _state(page)
    session.open_tab = AsyncMock(
        side_effect=lambda name, background=None: session.adopt_page(name, mail) or session.tabs[name]
    )

    reply = await _run(state, tmp_path, "open", ["https://site.example/"], tab=tab, **{"no-snapshot": True})

    assert reply["success"] is True
    assert "- Page Title: Site" in reply["output"]
    assert "Snapshot" not in reply["output"]
    assert "snapshot_path" not in reply
    page.aria_snapshot.assert_not_awaited()
    mail.aria_snapshot.assert_not_awaited()
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_open_without_a_url_succeeds_on_a_session_whose_default_tab_has_no_page(tmp_path):
    first, mail = _page(), _page("https://mail.example/")
    state, session = _state(first, mail)
    session.adopt_page("mail", mail)
    session._forget_page(first)

    bare = await _run(state, tmp_path, "open")
    with_url = await _run(state, tmp_path, "open", ["https://site.example/"])

    assert bare["success"] is True
    assert "Its default tab has no page" in bare["output"]
    assert session.pages == [mail]
    # It was not loaded anywhere, so this one still fails.
    assert (with_url["success"], with_url["code"]) == (False, "target_closed")


def test_the_cli_knows_no_snapshot():
    assert "no-snapshot" in cli.COMMAND_SPECS["open"]["flags"]
