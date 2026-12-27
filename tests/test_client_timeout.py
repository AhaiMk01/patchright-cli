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
        ("click", [], {"timeout-action": "5000"}),
        ("click", [], {"timeout-action": "junk", "timeout-navigation": True}),
        ("wait", ["0"], {}),
        ("goto", [], {"cdp-timeout": "600000"}),  # only `attach` reads it
        ("list", [], {"timeout-action": "0"}),
        ("close", [], {"timeout-navigation": "600000"}),
        # Nothing here waits on either page timeout.
        ("url", [], {"timeout-action": "0"}),
        ("show", [], {"timeout-action": 0}),
        ("console", [], {"timeout-action": 0}),
        ("network", [], {"timeout-navigation": "0"}),
        ("run-code", ["1"], {"timeout-action": "600000"}),
        ("press", ["Enter"], {"timeout-action": "0"}),
        ("eval", ["1 + 1"], {"timeout-action": "0"}),
        ("html", [], {"timeout-action": "0"}),
        ("open", [], {"timeout-navigation": "0"}),
        ("tab-new", [], {"timeout-navigation": "0"}),
        ("wait", ["100"], {"timeout-navigation": "0"}),
        ("goto", [], {"timeout-action": "0"}),  # a navigation
        ("a-command-added-later", [], {"timeout-action": "0", "timeout-navigation": "600000"}),
        ("attach", [], {"block-networks": "none"}),
    ],
)
def test_other_requests_keep_the_wait_that_notices_a_wedged_daemon(command, args, options):
    assert cli._socket_timeout(command, options, args) == cli.DEFAULT_SOCKET_TIMEOUT


@pytest.mark.parametrize("guard", [{"web-only": True}, {"block-networks": "link-local"}])
def test_the_wait_outlasts_both_phases_of_a_guarded_attach(guard):
    both = 2 * protocol.DEFAULT_CDP_TIMEOUT / 1000 + protocol.SESSION_START_WAIT_SECONDS

    assert cli._socket_timeout("attach", guard) > both
    assert cli._socket_timeout("attach", {**guard, "cdp-timeout": "600000"}) > 1200


def test_every_command_with_a_longer_wait_exists():
    assert cli._PAGE_WAITS.keys() <= cli.COMMAND_SPECS.keys()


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
def daemon_answering_after(seconds):
    """A daemon that takes `seconds` to answer each request. Yields its port."""
    server = socket.create_server(("127.0.0.1", 0))
    done = threading.Event()
    reply = json.dumps({"success": True, "output": "answered"}).encode()

    server.settimeout(0.1)  # closing a socket does not wake an accept() on Linux

    def serve():
        while not done.is_set():
            try:
                connection, _ = server.accept()
            except TimeoutError:
                continue
            except OSError:  # closed
                return
            with connection, contextlib.suppress(OSError):
                connection.recv(65536)
                done.wait(seconds)
                connection.sendall(struct.pack("!I", len(reply)) + reply)

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        yield server.getsockname()[1]
    finally:
        done.set()
        server.close()
        thread.join(5)


@pytest.fixture
def short_waits(monkeypatch):
    monkeypatch.setattr(cli, "DEFAULT_SOCKET_TIMEOUT", 0.5)
    monkeypatch.setattr(cli, "SESSION_START_WAIT_SECONDS", 0)
    monkeypatch.setattr(cli, "SOCKET_MARGIN", 0)
    monkeypatch.setattr(cli, "INTERRUPT_POLL", 0.05)


def _main(monkeypatch, port, *argv):
    monkeypatch.setattr(cli, "ensure_daemon_running", lambda *a: False)
    monkeypatch.setattr(cli, "_warn_stale_skills", lambda: None)
    monkeypatch.setattr(cli, "_load_config", lambda _: {})
    monkeypatch.setattr(sys, "argv", ["patchright-cli", f"--port={port}", *argv])
    cli.main()


@pytest.mark.parametrize("flag", ["--timeout-navigation=60000", "--timeout-navigation=0"])
def test_a_reply_after_the_usual_wait_still_arrives(short_waits, monkeypatch, capsys, flag):
    with daemon_answering_after(1.5) as port:
        _main(monkeypatch, port, "goto", "https://example.com", flag)

    assert capsys.readouterr().out.strip() == "answered"


def test_a_daemon_that_answers_nothing_is_still_noticed(short_waits, monkeypatch, capsys):
    with daemon_answering_after(30) as port, pytest.raises(SystemExit) as stopped:
        _main(monkeypatch, port, "goto", "https://example.com")

    assert stopped.value.code == 1
    assert f"cannot reach the daemon on port {port}" in capsys.readouterr().out


@pytest.fixture
def ctrl_c_raises():
    """Also where the test runner's parent ignores SIGINT."""
    before = signal.signal(signal.SIGINT, signal.default_int_handler)
    yield
    signal.signal(signal.SIGINT, before)


def test_ctrl_c_ends_a_wait_without_a_limit(ctrl_c_raises):
    # interrupt_main(), like Ctrl-C on Windows, does not cut a blocking recv() short.
    with daemon_answering_after(10) as port:
        interrupt = threading.Timer(0.5, _thread.interrupt_main)
        interrupt.start()
        started = time.monotonic()
        with pytest.raises(KeyboardInterrupt):
            cli._send_command("click", ["e5"], {"timeout-action": "0"}, port)

    assert time.monotonic() - started < 5


@pytest.mark.parametrize(
    ("tool", "params", "seconds"),
    [
        ("patchright_wait", {"milliseconds": 600000, "url_pattern": ""}, 600),
        ("patchright_attach", {"cdp_url": "http://127.0.0.1:1", "cdp_timeout": 600000}, 1200),  # guarded: two phases
    ],
)
def test_the_mcp_server_outlasts_the_cli(monkeypatch, tool, params, seconds):
    limits = _mcp_limits(monkeypatch, tool, params)

    assert limits[0] > seconds + protocol.SESSION_START_WAIT_SECONDS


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
