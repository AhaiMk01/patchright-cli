"""The CLI waits longer than a request can take, and still notices a daemon that answers nothing."""

import _thread
import asyncio
import contextlib
import json
import signal
import socket
import struct
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import AsyncMock, MagicMock

import anyio
import pytest

from patchright_cli import cli, mcp_server, protocol
from patchright_cli.daemon import DaemonState, Session, _fetch_cdp_version, handle_command


@pytest.mark.parametrize(
    ("command", "args", "options"),
    [
        ("goto", [], {"timeout-navigation": "600000"}),
        ("click", [], {"timeout-action": "600000"}),
        ("open", ["https://example.com"], {"timeout-navigation": 600000}),  # from a config file
        ("eval", ["el => el.id", "e3"], {"timeout-action": "600000"}),
        ("wait", [], {"url": "**/done", "timeout-navigation": "600000"}),
        ("attach", [], {"cdp-timeout": "600000"}),
        ("wait", ["600000"], {}),
    ],
)
def test_the_wait_outlasts_a_long_request_and_the_wait_for_its_session(command, args, options):
    assert cli._socket_timeout(command, options, args) > 600 + protocol.SESSION_START_WAIT_SECONDS


@pytest.mark.parametrize("flag", ["timeout-action", "timeout-navigation"])
@pytest.mark.parametrize("zero", ["0", 0])
def test_a_timeout_of_zero_is_no_limit(flag, zero):
    assert cli._socket_timeout("click", {flag: zero}) is None


@pytest.mark.parametrize(
    ("command", "args", "options"),
    [
        ("click", [], {}),
        ("click", [], {"timeout-action": "junk", "timeout-navigation": True}),
        ("run-code", ["1"], {}),
        ("wait", ["0"], {}),
    ],
)
def test_a_request_that_names_no_timeout_keeps_the_usual_wait(command, args, options):
    assert cli._socket_timeout(command, options, args) == cli.DEFAULT_SOCKET_TIMEOUT


def test_an_attach_that_names_no_timeout_is_given_two_default_ones_after_the_wait_for_its_session():
    both_phases = 2 * protocol.DEFAULT_CDP_TIMEOUT / 1000
    assert cli._socket_timeout("attach", {"web-only": True}) > cli.DEFAULT_SOCKET_TIMEOUT + both_phases


@pytest.mark.parametrize(
    ("command", "options"),
    [
        ("background-open", {"timeout-navigation": "600000"}),  # what `open --background` sends
        ("goto", {"timeout-action": "600000"}),  # navigations fall back on it
        ("press", {"timeout-action": "600000"}),  # the snapshot after the key
        ("attach", {"cdp-timeout": "600000"}),  # spent twice on a guarded http endpoint
        ("a-command-added-later", {"timeout-action": "600000"}),
    ],
)
def test_a_named_timeout_bounds_the_wait_well_past_it(command, options):
    assert 3 * 600 < cli._socket_timeout(command, options) < float("inf")


def test_kill_all_gives_up_quickly_whatever_the_timeouts_say():
    assert cli._socket_timeout("kill-all", {"timeout-action": "0"}) == cli.KILL_ALL_SOCKET_TIMEOUT


async def test_the_daemon_asks_a_cdp_endpoint_without_limit_for_a_timeout_of_zero():
    class Endpoint(BaseHTTPRequestHandler):
        def do_GET(self):
            time.sleep(0.2)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps({"webSocketDebuggerUrl": "ws://x/devtools/browser/1"}).encode())

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Endpoint)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        reply = await _fetch_cdp_version(f"http://127.0.0.1:{server.server_port}", {}, timeout=0)
    finally:
        server.shutdown()
        server.server_close()

    assert reply == {"webSocketDebuggerUrl": "ws://x/devtools/browser/1"}


@contextlib.contextmanager
def daemon_answering_after(seconds, list_after=0):
    """A daemon that takes `seconds` to answer a command and `list_after` to answer `list`.

    Yields its port and the commands it was sent.
    """
    server = socket.create_server(("127.0.0.1", 0))
    done = threading.Event()
    reply = json.dumps({"success": True, "output": "answered"}).encode()
    commands = []

    server.settimeout(0.1)  # closing a socket does not wake an accept() on Linux

    def answer(connection):
        with connection, contextlib.suppress(OSError):
            command = json.loads(connection.recv(65536)[4:])["command"]
            commands.append(command)
            done.wait(list_after if command == "list" else seconds)
            connection.sendall(struct.pack("!I", len(reply)) + reply)

    def serve():
        while not done.is_set():
            try:
                connection, _ = server.accept()
            except TimeoutError:
                continue
            except OSError:  # closed
                return
            threading.Thread(target=answer, args=(connection,), daemon=True).start()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        yield server.getsockname()[1], commands
    finally:
        done.set()
        server.close()
        thread.join(5)


@pytest.fixture
def short_waits(monkeypatch):
    monkeypatch.setattr(cli, "DEFAULT_SOCKET_TIMEOUT", 0.5)
    monkeypatch.setattr(cli, "PROBE_INTERVAL", 0.2)
    monkeypatch.setattr(cli, "PROBE_TIMEOUT", 0.5)
    monkeypatch.setattr(cli, "INTERRUPT_POLL", 0.05)


def _main(monkeypatch, port, *argv):
    monkeypatch.setattr(cli, "ensure_daemon_running", lambda *a: False)
    monkeypatch.setattr(cli, "_warn_stale_skills", lambda: None)
    monkeypatch.setattr(cli, "_load_config", lambda _: {})
    monkeypatch.setattr(sys, "argv", ["patchright-cli", f"--port={port}", *argv])
    cli.main()


def _given_up(monkeypatch, capsys, port, *argv):
    """Run a command that is to fail for want of a reply; returns how long that took."""
    started = time.monotonic()
    with pytest.raises(SystemExit) as stopped:
        _main(monkeypatch, port, *argv)
    assert stopped.value.code == 1
    assert f"cannot reach the daemon on port {port}" in capsys.readouterr().out
    return time.monotonic() - started


@pytest.mark.parametrize("flag", ["--timeout-navigation=600000", "--timeout-action=0"])
def test_a_reply_after_the_usual_wait_arrives_while_the_daemon_answers(short_waits, monkeypatch, capsys, flag):
    with daemon_answering_after(1.5) as (port, commands):
        _main(monkeypatch, port, "goto", "https://example.com", flag)

    assert capsys.readouterr().out.strip() == "answered"
    assert commands.count("list") > 1  # asked, and asked again


@pytest.mark.parametrize("flags", [[], ["--timeout-navigation=600000"], ["--timeout-action=0"]])
def test_a_daemon_that_answers_nothing_is_still_noticed(short_waits, monkeypatch, capsys, flags):
    with daemon_answering_after(30, list_after=30) as (port, _):
        assert _given_up(monkeypatch, capsys, port, "goto", "https://example.com", *flags) < 5


def test_a_command_that_never_ends_is_given_up_at_the_limit(short_waits, monkeypatch, capsys):
    with daemon_answering_after(30) as (port, commands):
        # 0.5 s, and five times the 200 ms named.
        took = _given_up(monkeypatch, capsys, port, "goto", "https://example.com", "--timeout-navigation=200")

    assert 1.4 < took < 5
    assert "list" in commands


@pytest.fixture
def ctrl_c_raises():
    """Also where the test runner's parent ignores SIGINT."""
    before = signal.signal(signal.SIGINT, signal.default_int_handler)
    yield
    signal.signal(signal.SIGINT, before)


@pytest.mark.parametrize("probing", [False, True])
def test_ctrl_c_ends_a_wait_without_a_limit(short_waits, ctrl_c_raises, monkeypatch, probing):
    # Before the first probe, and during one that gets no answer.
    monkeypatch.setattr(cli, "DEFAULT_SOCKET_TIMEOUT", 0.2 if probing else 60)
    monkeypatch.setattr(cli, "PROBE_TIMEOUT", 30)
    # interrupt_main(), like Ctrl-C on Windows, does not cut a blocking recv() short.
    with daemon_answering_after(30, list_after=30) as (port, commands):
        interrupt = threading.Timer(1, _thread.interrupt_main)
        interrupt.start()
        started = time.monotonic()
        with pytest.raises(KeyboardInterrupt):
            cli._send_command("click", ["e5"], {"timeout-action": "0"}, port)

    assert time.monotonic() - started < 5
    assert commands == (["click", "list"] if probing else ["click"])


@pytest.mark.parametrize(
    ("tool", "params", "seconds"),
    [
        ("patchright_wait", {"milliseconds": 600000, "url_pattern": ""}, 600),
        ("patchright_attach", {"cdp_url": "http://127.0.0.1:1", "cdp_timeout": 600000}, 1200),  # two phases
    ],
)
def test_the_mcp_server_outlasts_the_cli(monkeypatch, tool, params, seconds):
    limits = _mcp_limits(monkeypatch, tool, params)

    assert limits[0] > seconds + protocol.SESSION_START_WAIT_SECONDS


def test_the_mcp_server_outlasts_the_cli_on_an_attach(monkeypatch):
    params = {"cdp_url": "http://127.0.0.1:1", "cdp_timeout": 30000}

    assert _mcp_limits(monkeypatch, "patchright_attach", params)[0] > cli._socket_timeout(
        "attach", {"cdp-timeout": 30000}
    )


def test_the_mcp_server_sets_no_limit_on_an_attach_without_one(monkeypatch):
    params = {"cdp_url": "http://127.0.0.1:1", "cdp_timeout": 0}

    assert _mcp_limits(monkeypatch, "patchright_attach", params) == [None]


def _mcp_limits(monkeypatch, tool, params):
    limits = []

    async def run(args, session=None, timeout=0):
        limits.append(timeout)
        return "ok"

    monkeypatch.setattr(mcp_server, "_run_patchright", run)
    defaults = {name: default for name, _, _, default, _ in mcp_server.TOOL_SPECS[tool]["params"]}
    asyncio.run(mcp_server._run_registered_tool(tool, {**defaults, **params}))
    return limits


async def test_a_cancelled_mcp_call_ends_its_cli(tmp_path, monkeypatch):
    beats = tmp_path / "beats"
    # A CLI that would go on for 20s, leaving a mark while it lives.
    child = f"import time\nfor _ in range(200):\n    open({str(beats)!r}, 'a').write('.')\n    time.sleep(0.1)\n"
    monkeypatch.setattr(mcp_server, "CLI", [sys.executable, "-c", child])
    monkeypatch.setattr(mcp_server, "OUTPUT_ROOT", tmp_path)

    # How FastMCP cancels a request: every await inside the scope is cancelled from here on.
    with anyio.move_on_after(3):
        await mcp_server._run_patchright(["list"], timeout=None)
    at_cancel = beats.stat().st_size
    await asyncio.sleep(1)

    assert beats.stat().st_size == at_cancel


@pytest.mark.parametrize("zero", [0, "0"])
async def test_the_daemon_takes_a_timeout_of_zero_as_no_limit(zero):
    page = MagicMock()
    page.url = "https://example.com"
    page.title = AsyncMock(return_value="Example")
    context = MagicMock()
    context.pages = [page]
    state = MagicMock(spec=DaemonState)
    state.sessions = {"default": Session("default", context, [page])}

    options = {"timeout-action": zero, "timeout-navigation": zero}
    await handle_command(state, {"command": "url", "options": options})

    page.set_default_timeout.assert_called_once_with(0.0)
    page.set_default_navigation_timeout.assert_called_once_with(0.0)
