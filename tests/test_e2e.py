"""End-to-end tests exercising real daemon + browser."""

import asyncio
import contextlib
import json
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.request import urlopen

import pytest
from patchright.sync_api import sync_playwright

from patchright_cli.cli import ensure_daemon_running
from patchright_cli.daemon import DaemonState, handle_command
from patchright_cli.protocol import daemon_dir, read_daemon_token

FIXTURE_URL = "file://" + os.path.join(os.path.dirname(__file__), "fixture.html")
WEBMCP_FIXTURE_URL = (Path(__file__).parent / "webmcp_fixture.html").resolve().as_uri()
DETECT_FIXTURE_URL = (Path(__file__).parent / "detect_fixture.html").resolve().as_uri()
# Overridable so parallel runs (one per worktree) do not share a daemon.
TEST_PORT = int(os.environ.get("PATCHRIGHT_CLI_E2E_PORT", "19321"))


def _send_tcp(port: int, cmd: str, args=None, options=None, cwd=None) -> dict:
    if cmd in ("open", "attach"):
        # The daemon is started --headless, so this only restates its default;
        # kept so a regression can't open a focus-stealing headed window.
        options = {"headless": True, **(options or {})}
    msg = {"command": cmd, "args": args or [], "options": options or {}, "cwd": cwd, "token": read_daemon_token(port)}
    data = json.dumps(msg).encode("utf-8")
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(30)
    sock.connect(("127.0.0.1", port))
    sock.sendall(struct.pack("!I", len(data)) + data)
    header = sock.recv(4)
    length = struct.unpack("!I", header)[0]
    resp = b""
    while len(resp) < length:
        chunk = sock.recv(length - len(resp))
        if not chunk:
            break
        resp += chunk
    sock.close()
    return json.loads(resp.decode("utf-8"))


@pytest.fixture(scope="module")
def daemon():
    # Ensure port is free
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(1)
        s.connect(("127.0.0.1", TEST_PORT))
        s.close()
        pytest.skip(f"Port {TEST_PORT} already in use")
    except (ConnectionRefusedError, OSError, TimeoutError):
        pass

    ensure_daemon_running(port=TEST_PORT, headless=True)

    # Open fixture
    profile = {} if TEST_PORT == 19321 else {"profile": f"e2e-{TEST_PORT}"}
    resp = _send_tcp(TEST_PORT, "open", args=[FIXTURE_URL], options=profile)
    assert resp["success"] is True

    yield TEST_PORT

    # Teardown
    try:
        _send_tcp(TEST_PORT, "kill-all")
    except Exception:
        pass
    time.sleep(0.5)


def _cmd(port: int, action: str, args=None, options=None) -> dict:
    return _send_tcp(port, action, args, options)


def _read_snapshot(port: int) -> str:
    resp = _cmd(port, "snapshot")
    assert resp["success"] is True
    path = resp["snapshot_path"]
    return Path(path).read_text(encoding="utf-8")


def _find_ref(snapshot_text: str, role: str) -> str:
    for line in snapshot_text.splitlines():
        if f"- {role}" in line and "[ref=" in line:
            start = line.index("[ref=") + 5
            end = line.index("]", start)
            return line[start:end]
    raise ValueError(f"No ref found for role '{role}' in snapshot")


@pytest.mark.e2e
class TestE2E:
    def test_open_returns_url_and_title(self, daemon):
        resp = _cmd(daemon, "url")
        assert resp["success"] is True
        assert "fixture.html" in resp["output"]

        resp = _cmd(daemon, "title")
        assert resp["success"] is True
        assert resp["output"] == "Test Fixture"

    def test_snapshot_has_refs(self, daemon):
        snap = _read_snapshot(daemon)
        # Playwright's own refs: eN on a first document, fKeN after a navigation or in a frame.
        assert re.search(r"\[ref=(f\d+)?e\d+\]", snap)

    def test_fill_textbox(self, daemon):
        snap = _read_snapshot(daemon)
        ref = _find_ref(snap, "textbox")
        resp = _cmd(daemon, "fill", args=[ref, "E2E-Alice"])
        assert resp["success"] is True
        resp = _cmd(daemon, "eval", args=["document.getElementById('name').value"])
        assert '"E2E-Alice"' in resp["output"]

    def test_click_button(self, daemon):
        snap = _read_snapshot(daemon)
        ref = _find_ref(snap, "button")
        resp = _cmd(daemon, "click", args=[ref])
        assert resp["success"] is True
        resp = _cmd(daemon, "eval", args=["document.getElementById('output').textContent"])
        assert '"clicked"' in resp["output"]

    def test_select_dropdown(self, daemon):
        snap = _read_snapshot(daemon)
        ref = _find_ref(snap, "combobox")
        resp = _cmd(daemon, "select", args=[ref, "Green"])
        assert resp["success"] is True
        resp = _cmd(daemon, "eval", args=["document.getElementById('color').value"])
        assert '"green"' in resp["output"]

    def test_check_uncheck(self, daemon):
        snap = _read_snapshot(daemon)
        ref = _find_ref(snap, "checkbox")
        resp = _cmd(daemon, "check", args=[ref])
        assert resp["success"] is True
        resp = _cmd(daemon, "eval", args=["document.getElementById('agree').checked"])
        assert "true" in resp["output"].lower()

    def test_scroll(self, daemon):
        resp = _cmd(daemon, "scroll", args=["0", "100"])
        assert resp["success"] is True

    def test_wait(self, daemon):
        resp = _cmd(daemon, "wait", args=["50"])
        assert resp["success"] is True

    def test_wait_for_element(self, daemon):
        snap = _read_snapshot(daemon)
        ref = _find_ref(snap, "button")
        resp = _cmd(daemon, "wait-for", args=[ref])
        assert resp["success"] is True

    # `find` tests run last: the first one clicks the fixture button, which sets
    # #output to "clicked". test_click_button above asserts that same transition,
    # so these must not run before it.

    def test_find_returns_actionable_ref(self, daemon):
        goto = _cmd(daemon, "goto", args=[FIXTURE_URL])
        assert goto["success"] is True

        resp = _cmd(daemon, "find", args=["Click me"])
        assert resp["success"] is True
        assert 'button "Click me"' in resp["output"]

        match = re.search(r"\[ref=((?:f\d+)?e\d+)\]", resp["output"])
        assert match is not None, f"No ref found in find output: {resp['output']!r}"

        resp = _cmd(daemon, "click", args=[match.group(1)])
        assert resp["success"] is True
        resp = _cmd(daemon, "text", args=["#output"])
        assert "clicked" in resp["output"]

    def test_find_no_matches_is_not_an_error(self, daemon):
        goto = _cmd(daemon, "goto", args=[FIXTURE_URL])
        assert goto["success"] is True

        resp = _cmd(daemon, "find", args=["nonexistent-element"])
        assert resp["success"] is True
        assert "0 matches" in resp["output"]

    def test_snapshot_scoped_by_css_selector(self, daemon):
        goto = _cmd(daemon, "goto", args=[FIXTURE_URL])
        assert goto["success"] is True

        full = _read_snapshot(daemon)
        resp = _cmd(daemon, "snapshot", options={"selector": "#color"})
        assert resp["success"] is True
        scoped = Path(resp["snapshot_path"]).read_text(encoding="utf-8")

        assert "combobox" in scoped
        assert "heading" not in scoped
        assert len(scoped) < len(full)

    def test_snapshot_selector_without_a_match_fails(self, daemon):
        resp = _cmd(daemon, "snapshot", options={"selector": "#not-on-this-page"})
        assert resp["success"] is False
        assert "#not-on-this-page" in resp["output"]

    def test_wait_for_url_pattern_matches_current_page(self, daemon):
        goto = _cmd(daemon, "goto", args=[FIXTURE_URL])
        assert goto["success"] is True

        resp = _cmd(daemon, "wait", options={"url": "**/fixture.html"})
        assert resp["success"] is True

    def test_highlight_shows_and_hides_the_native_overlay(self, daemon):
        goto = _cmd(daemon, "goto", args=[FIXTURE_URL])
        assert goto["success"] is True
        ref = _find_ref(_read_snapshot(daemon), "button")

        shown = _cmd(daemon, "highlight", args=[ref], options={"style": "outline: 3px dashed blue"})
        assert (shown["success"], shown["output"]) == (True, f"Highlighted {ref}.")
        # Playwright draws the overlay inside its own glass-pane element.
        glass = _cmd(daemon, "eval", args=["document.querySelectorAll('x-pw-glass').length"])
        assert glass["output"] == "1"

        hidden = _cmd(daemon, "highlight", args=[ref], options={"hide": True})
        assert hidden["output"] == f"Hid highlight on {ref}."
        again = _cmd(daemon, "highlight", args=[ref], options={"hide": True})
        assert "(no-op)" in again["output"]

    def test_scroll_none_refuses_an_element_outside_the_viewport(self, daemon):
        page = "data:text/html,<div style='height:3000px'></div><button>Far</button>"
        assert _cmd(daemon, "goto", args=[page])["success"] is True
        ref = _find_ref(_read_snapshot(daemon), "button")

        refused = _cmd(daemon, "click", args=[ref], options={"scroll": "none", "timeout-action": "1500"})
        assert refused["success"] is False
        assert "outside of the viewport" in refused["output"]

        clicked = _cmd(daemon, "click", args=[ref], options={"scroll": "auto", "timeout-action": "30000"})
        assert clicked["success"] is True

    def test_console_messages_carry_the_page_timestamp(self, daemon):
        assert _cmd(daemon, "goto", args=[FIXTURE_URL])["success"] is True
        assert _cmd(daemon, "console", options={"clear": True})["success"] is True
        logged = _cmd(daemon, "eval", args=["(() => { const t = Date.now(); console.log('stamp'); return t; })()"])
        page_ms = float(logged["output"])

        resp = _cmd(daemon, "console")
        stamp = next(m for m in resp["data"] if m["text"] == "stamp")
        assert abs(stamp["timestamp"] - page_ms) < 1000

    def test_request_shows_the_http_version(self, daemon):
        import http.server
        import threading

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), http.server.SimpleHTTPRequestHandler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            url = f"http://127.0.0.1:{server.server_address[1]}/"
            assert _cmd(daemon, "goto", args=[url])["success"] is True
            listing = _cmd(daemon, "network")
            entry = next(r for r in reversed(listing["data"]) if r["url"] == url)
            detail = _cmd(daemon, "request", args=[str(entry["id"])])
            assert re.search(r"^- HTTP version: http/1\.[01]$", detail["output"], re.MULTILINE | re.IGNORECASE)
        finally:
            server.shutdown()

    # Tab tests run last: they add pages to the shared session, and the
    # index-based tests above assume only the fixture page is open.

    def test_named_tabs_keep_independent_refs(self, daemon):
        goto = _cmd(daemon, "goto", args=[FIXTURE_URL])
        assert goto["success"] is True

        opened = _cmd(daemon, "open", args=["data:text/html,<button>Archive</button>"], options={"tab": "inbox"})
        assert opened["success"] is True

        inbox = _cmd(daemon, "find", args=["Archive"], options={"tab": "inbox"})
        assert inbox["success"] is True
        assert 'button "Archive"' in inbox["output"]

        # The default tab still sees the fixture, not the tab's page.
        default = _cmd(daemon, "find", args=["Click me"])
        assert default["success"] is True
        assert 'button "Click me"' in default["output"]

        listing = _cmd(daemon, "tab-list")
        assert "(inbox)" in listing["output"]

    def test_command_for_an_unopened_tab_fails(self, daemon):
        resp = _cmd(daemon, "url", options={"tab": "never-opened"})
        assert resp["success"] is False
        assert "never-opened" in resp["output"]

    def test_closing_a_named_tab_leaves_the_session_open(self, daemon):
        # Open the tab this test closes rather than relying on a sibling test
        # having created it -- that made the test order load-bearing.
        opened = _cmd(daemon, "open", args=["data:text/html,<p>scratch</p>"], options={"tab": "scratch"})
        assert opened["success"] is True

        resp = _cmd(daemon, "close", options={"tab": "scratch"})
        assert resp["success"] is True
        assert "still in use" in resp["output"]

        still_there = _cmd(daemon, "url")
        assert still_there["success"] is True


_DROP_PAGE = (
    "data:text/html,<div id=zone role=region aria-label=dropzone style='width:200px;height:100px'>drop</div>"
    "<div id=nodrop role=region aria-label=nodrop style='width:200px;height:50px'>no</div>"
    "<div id=out>none</div><script>"
    "zone.addEventListener('dragover',e=>e.preventDefault());"
    "zone.addEventListener('drop',async e=>{e.preventDefault();const dt=e.dataTransfer,s=[];"
    "for(const f of dt.files)s.push('file:'+f.name+':'+f.type+':'+(await f.text()));"
    "for(const t of dt.types)if(t!=='Files')s.push(t+'='+dt.getData(t));out.textContent=s.join('|')});"
    "</script>"
)


@pytest.fixture(scope="module")
def http_origin(tmp_path_factory):
    """A real http:// origin (localStorage and storage state need one; data: URLs are opaque)."""
    import http.server
    import threading
    from functools import partial

    root = tmp_path_factory.mktemp("site")
    (root / "page.html").write_text(
        "<title>storage</title><p>storage page</p><a href='report.csv'>report</a>", encoding="utf-8"
    )
    (root / "report.csv").write_bytes(b"a,b\n")
    server = http.server.ThreadingHTTPServer(
        ("127.0.0.1", 0), partial(http.server.SimpleHTTPRequestHandler, directory=str(root))
    )
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


PASSKEY_PAGE = r"""<!doctype html><html><body>
<button onclick="run()">Register then sign in</button><pre id="out">idle</pre>
<script>
const b64u = b => btoa(String.fromCharCode(...new Uint8Array(b)))
  .replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
async function run() {
  const out = document.getElementById('out');
  try {
    const c = await navigator.credentials.create({publicKey: {challenge: new Uint8Array(32),
      rp: {name: 'Test', id: 'localhost'},
      user: {id: new TextEncoder().encode('alice'), name: 'alice', displayName: 'Alice'},
      pubKeyCredParams: [{type: 'public-key', alg: -7}], authenticatorSelection: {residentKey: 'required'}}});
    const a = await navigator.credentials.get({publicKey: {challenge: new Uint8Array(32), rpId: 'localhost'}});
    out.textContent = 'created=' + b64u(c.rawId) + ' signed=' + b64u(a.rawId);
  } catch (e) { out.textContent = 'ERR ' + e.name + ': ' + e.message; }
}
</script></body></html>"""


@pytest.fixture(scope="module")
def passkey_site(tmp_path_factory):
    """WebAuthn needs a secure context with a real rp id, so serve the page from http://localhost."""
    root = tmp_path_factory.mktemp("passkey-site")
    (root / "passkey.html").write_text(PASSKEY_PAGE, encoding="utf-8")
    server = ThreadingHTTPServer(("127.0.0.1", 0), partial(SimpleHTTPRequestHandler, directory=str(root)))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://localhost:{server.server_port}/passkey.html"
    server.shutdown()


@pytest.mark.e2e
class TestOpen:
    @pytest.fixture
    def site(self):
        """Every page has its path as its title, except `/hang`, which answers only when the test is over."""
        over = threading.Event()

        class Site(SimpleHTTPRequestHandler):
            def log_message(self, *_args) -> None:
                pass

            def do_GET(self) -> None:
                if self.path == "/hang":
                    over.wait(20)
                body = f"<title>{self.path}</title>".encode()
                with contextlib.suppress(OSError):  # the browser gave up on /hang
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

        with ThreadingHTTPServer(("127.0.0.1", 0), Site) as server:
            threading.Thread(target=server.serve_forever, daemon=True).start()
            yield f"http://127.0.0.1:{server.server_port}"
            over.set()
            server.shutdown()

    @pytest.fixture
    def session(self, daemon):
        options = {"session": "open-e2e", "profile": f"open-e2e-{daemon}"}
        yield options
        _cmd(daemon, "close", options=options)

    def test_every_open_loads_its_url(self, daemon, site, session):
        """A second `open <url>` said it worked and stayed on the page before (#91)."""
        for path in ("/first", "/second"):
            reply = _cmd(daemon, "open", [site + path], session)
            assert reply["success"] is True and f"- Page Title: {path}" in reply["output"], reply
        assert _cmd(daemon, "tab-close", ["0"], session)["success"] is True

        reply = _cmd(daemon, "open", [f"{site}/third"], session)

        assert reply["success"] is True and "- Page Title: /third" in reply["output"], reply
        assert [tab["url"] for tab in _cmd(daemon, "tab-list", options=session)["data"]] == [f"{site}/third"]

    def test_parallel_first_opens_share_one_session(self, daemon, site, session):
        """All but one failed, naming a Chrome outside the daemon that did not exist (#93)."""
        with ThreadPoolExecutor(5) as pool:
            sent = [pool.submit(_cmd, daemon, "open", [f"{site}/{i}"], {**session, "tab": f"t{i}"}) for i in range(5)]
            replies = [reply.result() for reply in sent]

        for i, reply in enumerate(replies):
            assert reply["success"] is True and f"- Page Title: /{i}" in reply["output"], reply

    def test_the_navigation_timeout_holds_for_every_page_a_command_opens(self, daemon, site, session):
        """Only `goto` kept to it; the others waited for 30 s (#89)."""
        short = {**session, "timeout-navigation": "1000"}

        def times_out(command, **options):
            started = time.monotonic()
            reply = _cmd(daemon, command, [f"{site}/hang"], {**short, **options})
            assert reply["success"] is False and "timed out after 1s" in reply["output"], reply
            return time.monotonic() - started

        # Starting Chrome counts here too.
        assert times_out("open") < 15
        assert _cmd(daemon, "open", [], session)["success"] is True
        assert times_out("open") < 8
        assert times_out("open", tab="other") < 8
        assert times_out("tab-new") < 8


@pytest.fixture
def file_on_load():
    """`/` goes to a file while it loads, `/late` answers after 2 s, and `/image` waits 2 s for its image.

    `/bare` and `/bare-204` leave before their body begins, `/svg` has none, and `/stream` sends its body 2 s late.
    """

    class Site(SimpleHTTPRequestHandler):
        def log_message(self, *_args) -> None:
            pass

        def do_GET(self) -> None:
            if self.path == "/204":
                self.send_response(204)
                self.end_headers()
                return
            if self.path == "/stream":
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.end_headers()
                self.wfile.write(b"<title>stream</title>" + b" " * 2048)
                self.wfile.flush()
                time.sleep(2)
                self.wfile.write(b"<button>late body</button>")
                return
            file = self.path == "/file.zip"
            svg = self.path == "/svg"
            body = {
                "/": b"<title>page</title><p>hi</p><script>location.href = '/file.zip'</script>",
                "/late": b"<title>late</title>",
                "/image": b"<title>image</title><img src=/slow.png>",
                "/bare": b"<title>page</title><script>location.href = '/file.zip'</script>",
                "/bare-204": b"<title>page</title><script>location.href = '/204'</script>",
                "/svg": b"<svg xmlns='http://www.w3.org/2000/svg'/>",
                "/moved": b"<body><button>go</button><script>onload = () => { const div = "
                b"document.createElement('div'); document.documentElement.append(div); div.append(document.body) }"
                b"</script>",
                "/shadow": b"<body><button>go</button><script>onload = () => { const div = "
                b"document.createElement('div'); document.documentElement.append(div); "
                b"div.attachShadow({mode: 'open'}).append(document.body) }</script>",
            }.get(self.path, b"zip")
            if self.path in ("/late", "/slow.png"):
                time.sleep(2)
            self.send_response(200)
            self.send_header("Content-Type", "application/zip" if file else "image/svg+xml" if svg else "text/html")
            if file:
                self.send_header("Content-Disposition", "attachment; filename=file.zip")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with ThreadingHTTPServer(("127.0.0.1", 0), Site) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        yield f"http://127.0.0.1:{server.server_port}/"
        server.shutdown()


def _outcome(reply: dict) -> tuple[bool, str]:
    return reply["success"], reply["output"]


@pytest.fixture
def error_site():
    """Yields a site and an address nothing listens on. `/js` goes there as it loads, and so does `/once` after
    its first visit."""
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        dead = f"http://127.0.0.1:{free.getsockname()[1]}/"
    leaves = f"<title>js</title><p>hi</p><script>location.href = '{dead}'</script>"
    pages = {
        "/js": leaves,
        "/leads": leaves,
        "/iframe": f"<title>iframe</title><iframe src='{dead}'></iframe>",
        "/cancel": f"<title>cancel</title><script>location.href = '{dead}'; location.href = '/ok'</script>",
        "/links": f"<title>links</title><a href='{dead}'>same</a> <a href='/moved'>redirected</a> "
        f"<a href='{dead}' target='_blank'>blank</a> <a href='{dead}' target='inner'>framed</a>"
        "<iframe name='inner'></iframe>",
        "/buttons": f"<title>buttons</title><form action='{dead}'><button>form</button></form>"
        f"<button onclick=\"location.href = '{dead}'\">script</button>"
        f"<button onclick=\"window.open('{dead}')\">window</button>"
        f"<button onclick=\"document.querySelector('iframe').src = '{dead}'\">framed</button>"
        "<button onclick=\"location.href = '/ok'\">fine</button><iframe></iframe>"
        "<button onclick=\"window.open('/slow')\">slow window</button>",
        "/keys": f"<title>keys</title><form action='{dead}'><input aria-label='form'></form>"
        f"<form action='{dead}' target='_blank'><input aria-label='window'></form>"
        f"<input aria-label='script' onkeydown=\"if (event.key == 'Enter') location.href = '{dead}'\">"
        "<form action='/slow'><input aria-label='slow'></form><form action='/file'><input aria-label='file'></form>"
        "<input aria-label='dialog' onkeydown=\"if (event.key == 'Enter') alert('hi')\"><input aria-label='plain'>"
        "<form action='/drop'><input aria-label='drop'></form><form action='/leads'><input aria-label='leads'></form>"
        "<iframe></iframe><script>"
        "document.querySelector('iframe').src = location.origin.replace('127.0.0.1', 'localhost') + '/inner';"
        "addEventListener('keydown', event => {"
        " if (event.key == 'o') window.open('/ok?' + document.title);"
        f" if (event.key == 'r') location.href = '{dead}';"
        " if (event.key == 'w') window.open('/slow') });"
        "onmessage = event => { document.title = event.data }</script>",
        "/inputs": f"<title>inputs</title><form action='{dead}'><button>form</button><input aria-label='form'></form>"
        f"<select aria-label='select' onchange=\"location.href = '{dead}'\"><option>a<option>b</select>"
        f"<select aria-label='fine' onchange=\"location.href = '/slow'\"><option>a<option>b</select>"
        f"<button onmouseover=\"location.href = '{dead}'\">hover</button>"
        f"<button onmousedown=\"location.href = '{dead}'\">down</button>"
        f"<input aria-label='keyup' onkeyup=\"location.href = '{dead}'\">"
        f"<input aria-label='fill' oninput=\"location.href = '{dead}'\">"
        f"<input type='checkbox' aria-label='check' onchange=\"location.href = '{dead}'\">"
        f"<input type='checkbox' aria-label='uncheck' checked onchange=\"location.href = '{dead}'\">"
        "<input type='checkbox' aria-label='check fine' onchange=\"location.href = '/ok'\">"
        "<input type='checkbox' aria-label='stuck' onclick='event.preventDefault()'>"
        f"<input type='file' aria-label='upload' onchange=\"location.href = '{dead}'\">"
        "<button draggable='true'>drag</button><button ondragover='event.preventDefault()' "
        f"ondrop=\"event.preventDefault(); location.href = '{dead}'\">drop</button><button>plain</button>",
        "/windows": "<title>windows</title><button onclick=\"window.open('/two', 'win')\">open</button>"
        "<button onclick=\"window.open(origin.replace('127.0.0.1', 'localhost') + '/two', 'win')\">other site</button>"
        f"<a href='{dead}' target='win'>link</a> <a href='/slow' target='win'>slow link</a> "
        "<a href='/nowhere' target='win'>nowhere</a> "
        f"<button onclick=\"window.open('{dead}', 'win')\">button</button>"
        f"<button onclick=\"window.open('about:blank').location = '{dead}'\">blank</button>"
        f"<a href='#' onclick=\"window.open('about:blank').location = '{dead}'\">blank link</a>"
        "<button onclick=\"window.open('about:blank').location = '/slow'\">blank slow</button>"
        "<button onclick=\"window.open('about:blank')\">stays blank</button><button>nothing</button>"
        f"<input aria-label='key' onkeydown=\"window.open('about:blank').location = '{dead}'\">",
        "/new-tab": "<title>new tab</title><a href='/stream' target='_blank'>streams</a>",
        "/overtaken": "<title>overtaken</title><form action='/slow'><input aria-label='slow'></form><a href='/slow'>slow link</a>",
        "/inner": "<title>inner</title><form action='/slow'><input aria-label='inner'></form><script>"
        "addEventListener('keydown', event => { if (event.key == 'i') parent.postMessage('heard', '*') })</script>",
    }
    visits = []

    class Site(SimpleHTTPRequestHandler):
        def log_message(self, *_args) -> None:
            pass

        def do_GET(self) -> None:
            self.path = self.path.removesuffix("?")  # a form without fields to send adds it
            body = pages.get(self.path, f"<title>{self.path[1:]}</title>")
            if self.path in ("/slow", "/leads"):
                time.sleep(1.5)
            if self.path == "/hang":
                time.sleep(6)
            if self.path == "/stream":  # its body ends late, so it stays loading
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.end_headers()
                self.wfile.write(b"<title>stream</title>" + b" " * 2048)
                self.wfile.flush()
                time.sleep(3)
                self.close_connection = True
                return
            if self.path == "/drop":
                time.sleep(1.5)
                self.close_connection = True
                return
            if self.path == "/once":
                visits.append(self.path)
                body = leaves if len(visits) > 1 else body
            if self.path in ("/moved", "/nowhere"):
                self.send_response(302)
                if self.path == "/nowhere":
                    self.send_header("Content-Type", "text/html")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body.encode())
                    return
                self.send_header("Location", dead)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            if self.path == "/file":
                self.send_header("Content-Disposition", "attachment; filename=error-site.csv")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body.encode())

    with ThreadingHTTPServer(("127.0.0.1", 0), Site) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        yield f"http://127.0.0.1:{server.server_port}", dead
        server.shutdown()


@pytest.mark.e2e
class TestErrorPage:
    """A page arrives and its script goes to an address that fails: the command said it worked (#90)."""

    @pytest.fixture
    def session(self, daemon):
        options = {"session": "error-e2e", "profile": f"error-e2e-{daemon}"}
        yield options
        _cmd(daemon, "close", options=options)

    def test_every_navigation_fails_with_the_address_and_the_reason(self, daemon, error_site, session):
        site, dead = error_site
        failed = (False, f"Error: net::ERR_CONNECTION_REFUSED at {dead}")

        assert _outcome(_cmd(daemon, "open", [f"{site}/js"], session)) == failed
        assert "error-e2e" not in _cmd(daemon, "list")["output"]

        for page in ("/once", "/two"):
            assert _cmd(daemon, "open", [site + page], session)["success"] is True
        assert _outcome(_cmd(daemon, "go-back", options=session)) == failed
        assert _cmd(daemon, "goto", [f"{site}/three"], session)["success"] is True
        assert _outcome(_cmd(daemon, "goto", [f"{site}/js"], session)) == failed
        # The error page is not in the history: back is the page before the last one that loaded.
        assert "- Page Title: two" not in _cmd(daemon, "go-forward", options=session).get("output", "")
        assert _outcome(_cmd(daemon, "open", [f"{site}/js"], session)) == failed
        assert _outcome(_cmd(daemon, "open", [f"{site}/js"], {**session, "tab": "named"})) == failed
        assert _outcome(_cmd(daemon, "tab-new", [f"{site}/js"], session)) == failed

    def test_reload_and_go_forward_fail_too(self, daemon, error_site, session):
        site, dead = error_site
        failed = (False, f"Error: net::ERR_CONNECTION_REFUSED at {dead}")
        assert _cmd(daemon, "open", [f"{site}/one"], session)["success"] is True
        assert _cmd(daemon, "goto", [f"{site}/once"], session)["success"] is True
        assert _outcome(_cmd(daemon, "reload", options=session)) == failed
        assert _cmd(daemon, "goto", [f"{site}/one"], session)["success"] is True
        assert _outcome(_cmd(daemon, "go-back", options=session)) == failed
        assert _cmd(daemon, "goto", [f"{site}/two"], session)["success"] is True
        assert _cmd(daemon, "go-back", options=session)["success"] is True
        assert _outcome(_cmd(daemon, "go-back", options=session)) == failed

    def test_what_still_succeeds(self, daemon, error_site, session):
        site, _ = error_site
        assert _cmd(daemon, "open", [f"{site}/iframe"], session)["success"] is True
        reply = _cmd(daemon, "goto", [f"{site}/cancel"], session)
        assert reply["success"] is True and "- Page Title: ok" in reply["output"], reply
        assert _cmd(daemon, "goto", [f"{site}/js"], session)["success"] is False
        reply = _cmd(daemon, "goto", [f"{site}/fine"], session)
        assert reply["success"] is True and "- Page Title: fine" in reply["output"], reply

    def test_a_click_on_a_link_to_a_dead_address_fails_too(self, daemon, error_site, session):
        site, dead = error_site
        failed = f"Error: net::ERR_CONNECTION_REFUSED at {dead}"

        def click(name, **tab):
            options = {**session, **tab}
            found = _cmd(daemon, "find", options={**options, "role": "link", "name": name, "exact": True})
            return _outcome(_cmd(daemon, "click", [found["data"][0]["ref"]], options))

        assert _cmd(daemon, "open", [f"{site}/one"], session)["success"] is True
        for name in ("same", "redirected"):
            assert _cmd(daemon, "goto", [f"{site}/links"], session)["success"] is True
            assert click(name) == (False, failed)
            # The error page is not in the history: back is the page before the links.
            assert "- Page Title: one" in _cmd(daemon, "go-back", options=session)["output"]

        assert _cmd(daemon, "goto", [f"{site}/links"], session)["success"] is True
        assert click("framed")[0] is True
        new_tab = (False, f"{failed}\nhelp: the click opened a new tab; run `tab-list`")
        assert _cmd(daemon, "open", [f"{site}/links"], {**session, "tab": "named"})["success"] is True
        assert click("blank", tab="named") == new_tab
        assert _cmd(daemon, "title", options={**session, "tab": "named"})["output"] == "links"
        assert click("blank") == new_tab

    def test_a_click_on_a_button_or_form_to_a_dead_address_fails_too(self, daemon, error_site, session):
        site, dead = error_site
        failed = f"Error: net::ERR_CONNECTION_REFUSED at {dead}"

        def click(name, **options):
            # With its own limit, because the one of a click stays with the page.
            arrived = _cmd(daemon, "goto", [f"{site}/buttons"], {**session, "timeout-navigation": 30_000})
            assert arrived["success"] is True, arrived
            found = _cmd(daemon, "find", options={**session, "role": "button", "name": name, "exact": True})
            return _outcome(_cmd(daemon, "click", [found["data"][0]["ref"]], {**session, **options}))

        assert _cmd(daemon, "open", [f"{site}/one"], session)["success"] is True
        succeeded, output = click("form")
        assert not succeeded and output in (failed, f"{failed}?"), output
        assert click("script") == (False, failed)
        # That limit is for a window, and cuts no wait for the error page short.
        for _ in range(5):
            assert click("form", **{"timeout-navigation": 1})[0] is False
        assert click("framed")[0] is True
        succeeded, output = click("fine")
        assert succeeded and "- Page Title: ok" in output, output
        assert click("window") == (False, f"{failed}\nhelp: the click opened a new tab; run `tab-list`")

    def test_enter_waits_for_the_page_it_leads_to_and_fails_when_that_does(self, daemon, error_site, session):
        """The reply came before the next page, described the one before it, and said it worked (#106)."""
        site, dead = error_site

        def enter(name, how):
            assert _cmd(daemon, "goto", [f"{site}/keys"], session)["success"] is True
            found = _cmd(daemon, "find", options={**session, "role": "textbox", "name": name, "exact": True})
            ref = found["data"][0]["ref"]
            if how == "fill":
                return _cmd(daemon, "fill", [ref, "x"], {**session, "submit": True})
            assert _cmd(daemon, "click", [ref], session)["success"] is True
            if how == "submit":
                return _cmd(daemon, "type", ["x"], {**session, "submit": True})
            return _cmd(daemon, *{"newline": ("type", ["x\n"]), "press": ("press", ["Enter"])}[how], session)

        assert _cmd(daemon, "open", [f"{site}/one"], session)["success"] is True
        failed = f"Error: net::ERR_CONNECTION_REFUSED at {dead}"
        for how in ("fill", "submit", "newline", "press"):
            assert _outcome(enter("form", how)) == (False, f"{failed}?"), how
            slow = enter("slow", how)
            assert slow["success"] is True and "- Page Title: slow" in slow["output"], (how, slow)
            assert f"- Page URL: {site}/slow" in slow["output"], (how, slow)
        assert _outcome(enter("script", "press")) == (False, failed)
        for name in ("plain", "dialog"):
            started = time.monotonic()
            reply = enter(name, "press")
            assert reply["success"] is True and "- Page Title: keys" in reply["output"], reply
            assert time.monotonic() - started < 5, name
        saved = enter("file", "press")
        assert saved["success"] is True, saved
        Path(re.search(r"- Saved to (.+\.csv)", saved["output"])[1]).unlink()
        assert _outcome(enter("window", "press")) == (
            False,
            f"{failed}?\nhelp: the key press opened a new tab; run `tab-list`",
        )

    def test_a_key_press_is_not_blamed_for_the_failure_of_another_one(self, daemon, error_site, session):
        site, dead = error_site
        named = {**session, "tab": "named"}

        def send(name):
            found = _cmd(daemon, "find", options={**named, "role": "textbox", "name": name, "exact": True})
            return _cmd(daemon, "fill", [found["data"][0]["ref"], "x"], {**named, "submit": True})

        assert _cmd(daemon, "open", [f"{site}/keys"], named)["success"] is True
        with ThreadPoolExecutor(1) as other:
            opens = other.submit(_cmd, daemon, "press", ["w"], named)
            time.sleep(0.5)
            assert _outcome(send("form")) == (False, f"Error: net::ERR_CONNECTION_REFUSED at {dead}?")
            assert opens.result()["success"] is True, opens.result()

            # While the page waits for the next one, a key still goes to it, and not to the next one.
            assert _cmd(daemon, "goto", [f"{site}/keys"], named)["success"] is True
            leaves = other.submit(send, "drop")
            time.sleep(1)
            reply = _cmd(daemon, "press", ["o"], named)
            assert reply["success"] is True, reply
            assert _outcome(leaves.result()) == (False, f"Error: net::ERR_EMPTY_RESPONSE at {site}/drop?")
            assert f"{site}/ok?keys" in [tab["url"] for tab in _cmd(daemon, "tab-list", options=named)["data"]]

            # A key that sends the page elsewhere meanwhile: its failure is not the first one's.
            assert _cmd(daemon, "goto", [f"{site}/keys"], named)["success"] is True
            overtaken = other.submit(send, "drop")
            time.sleep(1)
            _cmd(daemon, "press", ["r"], named)
            assert overtaken.result()["success"] is True, overtaken.result()

            # A key that leads nowhere does not hide where the page goes that the first one led to.
            assert _cmd(daemon, "goto", [f"{site}/keys"], named)["success"] is True
            leads = other.submit(send, "leads")
            time.sleep(1)
            _cmd(daemon, "press", ["a"], named)
            assert _outcome(leads.result()) == (False, f"Error: net::ERR_CONNECTION_REFUSED at {dead}")

    def test_keys_on_the_error_page_are_not_blamed_for_it(self, daemon, error_site, session):
        """Chrome tries its address again by itself after a second, here while the keys go in."""
        site, _ = error_site
        opened = _cmd(daemon, "open", [f"{site}/one"], session)
        assert opened["success"] is True, opened
        assert _cmd(daemon, "goto", [f"{site}/js"], session)["success"] is False
        started = time.monotonic()
        reply = _cmd(daemon, "type", ["x" * 8000], session)
        assert time.monotonic() - started > 1.5, "the keys went in before Chrome tried again"
        assert reply["success"] is True, reply

    def test_a_key_goes_to_a_frame_that_waits_for_its_next_page(self, daemon, error_site, session):
        site, _ = error_site
        opened = _cmd(daemon, "open", [f"{site}/keys"], session)
        assert opened["success"] is True, opened
        snapshot = Path(_cmd(daemon, "snapshot", options=session)["snapshot_path"]).read_text(encoding="utf-8")
        ref = re.search(r'textbox "inner".*?\[ref=(\w+)\]', snapshot)[1]
        with ThreadPoolExecutor(1) as other:
            other.submit(_cmd, daemon, "fill", [ref, "x"], {**session, "submit": True})
            time.sleep(0.7)
            assert _cmd(daemon, "press", ["i"], session)["success"] is True
        assert _cmd(daemon, "title", options=session)["output"] == "heard"

    def test_the_navigation_timeout_covers_a_form_in_a_frame_of_another_site(self, daemon, error_site, session):
        site, _ = error_site
        opened = _cmd(daemon, "open", [f"{site}/keys"], session)
        assert opened["success"] is True, opened
        snapshot = Path(_cmd(daemon, "snapshot", options=session)["snapshot_path"]).read_text(encoding="utf-8")
        ref = re.search(r'textbox "inner".*?\[ref=(\w+)\]', snapshot)[1]
        reply = _cmd(daemon, "fill", [ref, "x"], {**session, "submit": True, "timeout-navigation": 300})
        assert reply["success"] is False and "did not answer within 0.3s" in reply["output"], reply

    @pytest.fixture
    def on(self, daemon, error_site, session):
        """Opens a page of the site. Yields `run`, which runs a command there and takes `role=name` for a ref."""
        site, _ = error_site

        def run(command, *args, **options):
            tab = {"tab": options["tab"]} if "tab" in options else {}
            refs = []
            for arg in args:
                role, is_ref, name = arg.partition("=")
                if is_ref and role in ("button", "textbox", "combobox", "checkbox", "link"):
                    found = _cmd(daemon, "find", options={**session, **tab, "role": role, "name": name, "exact": True})
                    arg = found["data"][0]["ref"]
                refs.append(arg)
            return _cmd(daemon, command, refs, {**session, **options})

        def on(path, **tab):
            reply = run("open", site + path, **tab)
            assert reply["success"] is True, reply
            return run

        return on

    def _over(self, run, name):
        """Move the mouse over a button, by its coordinates."""
        box = f"(r => [r.x + 3, r.y + 3])([...document.querySelectorAll('button')].find(b => b.textContent == '{name}').getBoundingClientRect())"
        return run("mousemove", *map(str, json.loads(run("eval", box)["output"])))

    @pytest.mark.parametrize(
        ("before", "command"),
        [
            ([], ["dblclick", "button=form"]),
            ([], ["select", "combobox=select", "b"]),
            ([], ["hover", "button=hover"]),
            ([], ["check", "checkbox=check"]),
            ([], ["uncheck", "checkbox=uncheck"]),
            ([], ["drag", "button=drag", "button=drop"]),
            ([], ["fill", "textbox=fill", "x"]),
            ([], ["upload", __file__, "button=upload"]),
            ([["click", "textbox=form"]], ["keydown", "Enter"]),
            ([["click", "textbox=keyup"], ["keydown", "Shift"]], ["keyup", "Shift"]),
            ([["over", "form"], ["mousedown"]], ["mouseup"]),
            ([["over", "down"]], ["mousedown"]),
            ([], ["over", "hover"]),
        ],
        ids=lambda value: value[0] if value and isinstance(value[0], str) else "",
    )
    def test_every_input_fails_when_it_ends_on_the_error_page(self, error_site, on, before, command):
        """They replied at once, and said it worked (#109)."""
        run = on("/inputs")

        def do(name, *args):
            return self._over(run, *args) if name == "over" else run(name, *args)

        for step in before:
            assert do(*step)["success"] is True
        succeeded, output = _outcome(do(*command))
        assert not succeeded and output.rstrip("?") == f"Error: net::ERR_CONNECTION_REFUSED at {error_site[1]}", output

    @pytest.mark.parametrize(
        "command", [["click", "link=go"], ["click", "button=go"], ["hover", "button=over"]], ids=str
    )
    def test_a_page_that_chrome_blocks_before_any_request_fails_the_input(self, on, command):
        """An extension that is not there. Chrome shows its error page, and no request fails."""
        blocked = f"chrome-extension://{'a' * 32}/x.html"
        run = on("/one")
        body = (
            f"<a href='{blocked}'>go</a><button onclick=\"location.href = '{blocked}'\">go</button>"
            f"<button onmouseover=\"location.href = '{blocked}'\">over</button>"
        )
        assert run("eval", f"document.body.innerHTML = {json.dumps(body)}, 0")["success"] is True
        reply = run(*command)
        assert reply["success"] is False and "chrome-extension://" in reply["output"], reply

    def test_an_input_waits_for_the_page_it_leads_to(self, on):
        reply = on("/inputs")("select", "combobox=fine", "b")
        assert reply["success"] is True and "- Page Title: slow" in reply["output"], reply
        reply = on("/inputs")("check", "checkbox=check fine")
        assert reply["success"] is True and "- Page Title: ok" in reply["output"], reply
        reply = on("/inputs")("check", "checkbox=stuck")
        assert reply["success"] is False and "did not change its state" in reply["output"], reply

    @pytest.mark.parametrize(
        "command", [["click", "button=blank"], ["click", "link=blank link"], ["press", "x"]], ids=str
    )
    def test_a_blank_window_that_goes_to_a_dead_address_fails(self, error_site, on, command):
        """The blank page had loaded already, so the wait ended before the address did (#110)."""
        for _ in range(3):
            run = on("/windows", tab="named")
            if command[0] == "press":
                assert run("click", "textbox=key", tab="named")["success"] is True
            action = "key press" if command[0] == "press" else "click"
            assert _outcome(run(*command, tab="named")) == (
                False,
                f"Error: net::ERR_CONNECTION_REFUSED at {error_site[1]}\nhelp: the {action} opened a new tab; run `tab-list`",
            )

    def test_a_blank_window_is_waited_for_only_while_it_goes_somewhere(self, error_site, on):
        run = on("/windows", tab="named")
        started = time.monotonic()
        reply = run("click", "button=stays blank", tab="named")
        assert time.monotonic() - started < 3
        assert reply["success"] is True and "] about:blank" in reply["output"], reply
        reply = run("click", "button=blank slow", tab="named")
        assert reply["success"] is True and f"] {error_site[0]}/slow" in reply["output"], reply

    @pytest.mark.parametrize("sender", ["link=link", "button=button"])
    @pytest.mark.parametrize("window", ["open", "other site"])
    def test_a_window_that_was_open_already_and_fails_fails_the_click(self, error_site, on, window, sender):
        """No tab opens then, so the click did not look at the window (#102)."""
        run = on("/windows", tab="named")
        assert run("click", f"button={window}", tab="named")["success"] is True
        failed = (
            False,
            f"Error: net::ERR_CONNECTION_REFUSED at {error_site[1]}\n"
            "help: the click sent another window there; run `tab-list`",
        )
        # The second time it is on the error page already.
        for _ in range(2):
            assert _outcome(run("click", sender, tab="named")) == failed
        # Chrome tries that address again by itself, and that is nobody's failure.
        deadline = time.monotonic() + 1.5
        while time.monotonic() < deadline:
            reply = run("click", "button=nothing", tab="named")
            assert reply["success"] is True, reply

        started = time.monotonic()
        assert run("click", "link=slow link", tab="named")["success"] is True
        assert time.monotonic() - started > 1.4
        assert f"{error_site[0]}/slow" in [tab["url"] for tab in run("tab-list")["data"]]

    def test_a_frame_that_never_answers_hides_no_window_that_fails(self, error_site, on):
        run = on("/windows", tab="named")
        assert run("click", "button=open", tab="named")["success"] is True
        ad = "document.body.append(document.createElement('iframe'))"
        both = "[...document.links].find(a => a.textContent == 'link').onclick = () => { frames[0].location = '/hang' }"
        assert run("eval", f"{ad}, {both}, 0", tab="named")["success"] is True
        reply = run("click", "link=link", tab="named", **{"timeout-navigation": 2000})
        assert _outcome(reply) == (
            False,
            f"Error: net::ERR_CONNECTION_REFUSED at {error_site[1]}\n"
            "help: the click sent another window there; run `tab-list`",
        )

    def test_a_click_is_not_blamed_for_another_callers_window(self, daemon, error_site, session, on):
        run = on("/windows", tab="one")
        on("/windows", tab="two")
        for tab in ("one", "two"):
            assert run("click", "button=open", tab=tab)["success"] is True
        with ThreadPoolExecutor(2) as callers:
            for _ in range(3):
                fine = callers.submit(run, "click", "link=slow link", tab="one")
                dead = callers.submit(run, "click", "link=link", tab="two")
                assert dead.result()["success"] is False, dead.result()
                assert fine.result()["success"] is True, fine.result()

    @pytest.fixture
    def shared(self, error_site, on):
        """Tab `one` on a page that opened a window, and tab `two` in that window. Yields `run`."""
        run = on("/windows", tab="one")
        assert run("click", "button=open", tab="one")["success"] is True
        window = next(tab["index"] for tab in run("tab-list")["data"] if tab["url"] == f"{error_site[0]}/two")
        assert run("adopt", str(window), tab="two")["success"] is True
        return run

    @pytest.mark.parametrize("command", ["click", "press", "goto", "goto redirecting", "reload"])
    def test_an_input_is_not_blamed_for_what_a_command_in_a_window_it_can_reach_does(self, error_site, shared, command):
        """A `hover` failed when a caller in the window that its page had opened went to a dead address meanwhile."""
        run, (site, dead) = shared, error_site
        button = run("find", role="button", name="nothing", tab="one")["data"][0]["ref"]
        done = threading.Event()

        def hover() -> list[str]:
            failures = []
            while not done.is_set():
                reply = run("hover", button, tab="one")
                if not reply["success"]:
                    failures.append(reply["output"])
            return failures

        def goes_to_the_dead_address() -> dict:
            if command == "goto":
                return run("goto", dead, tab="two")
            if command == "goto redirecting":
                return run("goto", f"{site}/js", tab="two")
            assert run("goto", site + ("/keys" if command == "press" else "/links"), tab="two")["success"] is True
            if command == "click":
                return run("click", "link=same", tab="two")
            if command == "press":
                assert run("click", "textbox=form", tab="two")["success"] is True
                return run("press", "Enter", tab="two")
            assert run("eval", "history.replaceState(null, '', '/js')", tab="two")["success"] is True
            return run("reload", tab="two")

        with ThreadPoolExecutor(1) as other:
            hovering = other.submit(hover)
            try:
                for _ in range(8):
                    reply = goes_to_the_dead_address()
                    assert reply["success"] is False and "ERR_CONNECTION_REFUSED" in reply["output"], reply
            finally:
                done.set()
            assert hovering.result() == []

    def test_a_click_is_not_blamed_for_a_load_that_took_its_window(self, error_site, shared):
        run = shared
        with ThreadPoolExecutor(1) as other:
            waiting = other.submit(run, "click", "link=slow link", tab="one")
            time.sleep(0.8)
            assert run("goto", error_site[1], tab="two")["success"] is False
            assert waiting.result()["success"] is True, waiting.result()

    def test_a_click_is_not_blamed_for_a_load_that_took_its_new_tab(self, daemon, error_site, on):
        """The default tab is in the new tab before that has loaded, and so is its next command."""
        run = on("/new-tab")
        with ThreadPoolExecutor(1) as other:
            waiting = other.submit(run, "click", "link=streams")
            deadline = time.monotonic() + 5
            while not run("url")["output"].endswith("/stream"):
                assert time.monotonic() < deadline
            assert run("goto", error_site[1])["success"] is False
            assert waiting.result()["success"] is True, waiting.result()

    @pytest.mark.parametrize("command", [["click", "link=slow link"], ["press", "Enter"]], ids=lambda value: value[0])
    def test_an_input_is_not_blamed_for_a_load_that_took_its_own_page(self, error_site, on, command):
        run = on("/overtaken", tab="one")
        assert run("click", "textbox=slow", tab="one")["success"] is True
        with ThreadPoolExecutor(1) as other:
            waiting = other.submit(run, *command, tab="one")
            time.sleep(0.8)
            assert run("goto", error_site[1], tab="one")["success"] is False
            assert waiting.result()["success"] is True, waiting.result()

    def test_a_redirect_that_leads_nowhere_is_a_page(self, shared):
        """Chrome shows the body of a 302 without a `Location`, and asks for no other page."""
        started = time.monotonic()
        reply = shared("click", "link=nowhere", tab="one")
        assert reply["success"] is True, reply
        assert time.monotonic() - started < 10
        assert shared("title", tab="two")["output"] == "nowhere"

    def test_a_click_is_not_blamed_for_a_failure_that_is_not_its_own(self, daemon, error_site, session):
        site, dead = error_site
        named = {**session, "tab": "named"}
        assert _cmd(daemon, "open", [f"{site}/buttons"], named)["success"] is True
        refs = {
            name: _cmd(daemon, "find", options={**named, "role": "button", "name": name, "exact": True})["data"][0][
                "ref"
            ]
            for name in ("slow window", "form")
        }
        with ThreadPoolExecutor(1) as other:
            waiting = other.submit(_cmd, daemon, "click", [refs["slow window"]], named)
            time.sleep(0.7)
            assert _cmd(daemon, "click", [refs["form"]], named)["success"] is False
            assert waiting.result()["success"] is True, waiting.result()

        # A click that leads the error page to a failure of its own is another matter.
        assert _cmd(daemon, "goto", [f"{site}/js"], session)["success"] is False
        again = f"""(() => {{
          const button = document.body.appendChild(document.createElement('button'));
          button.textContent = 'again';
          button.onclick = () => {{ location.href = '{dead}?again' }};
        }})()"""
        assert _cmd(daemon, "eval", [again], session)["success"] is True
        found = _cmd(daemon, "find", options={**session, "role": "button", "name": "again", "exact": True})
        reply = _cmd(daemon, "click", [found["data"][0]["ref"]], session)
        assert _outcome(reply) == (False, f"Error: net::ERR_CONNECTION_REFUSED at {dead}?again")

        # Chrome tries the error page's address again after a second, here while the click waits for its button.
        assert _cmd(daemon, "goto", [f"{site}/js"], session)["success"] is False
        late = """(() => {
          const button = document.body.appendChild(document.createElement('button'));
          button.textContent = 'late';
          button.disabled = true;
          setTimeout(() => { button.disabled = false }, 1300);
        })()"""
        assert _cmd(daemon, "eval", [late], session)["success"] is True
        found = _cmd(daemon, "find", options={**session, "role": "button", "name": "late", "exact": True})
        reply = _cmd(daemon, "click", [found["data"][0]["ref"]], session)
        assert reply["success"] is True, reply

    def test_a_file_saved_on_the_error_page_leaves_the_history_alone(self, daemon, error_site, session):
        site, _ = error_site
        assert _cmd(daemon, "open", [f"{site}/one"], session)["success"] is True
        assert _cmd(daemon, "goto", [f"{site}/two"], session)["success"] is True
        assert _cmd(daemon, "goto", [f"{site}/js"], session)["success"] is False
        saved = _cmd(daemon, "goto", [f"{site}/file"], session)
        assert saved["success"] is True, saved
        Path(re.search(r"- Saved to (.+\.csv)", saved["output"])[1]).unlink()
        assert "- Page Title: one" in _cmd(daemon, "go-back", options=session)["output"]
        assert "- Page Title: two" in _cmd(daemon, "go-forward", options=session)["output"]
        assert _cmd(daemon, "go-forward", options=session)["success"] is False


@pytest.mark.e2e
class TestFileOnLoad:
    @pytest.mark.parametrize("action", ["open", "goto", "reload"])
    def test_the_page_has_loaded_and_the_file_is_saved(self, daemon, file_on_load, action):
        """Chrome never reports `load` for such a page, and the command waited for that (#85)."""
        opened = _cmd(daemon, "open", ["about:blank"], {"tab": "file-on-load"})
        assert opened["success"] is True, opened
        try:
            resp = opened
            for step in ["goto", "reload"] if action == "reload" else [action]:
                args = [] if step == "reload" else [file_on_load]
                resp = _cmd(daemon, step, args, {"tab": "file-on-load", "timeout-navigation": "5000"})
                assert resp["success"] is True, resp
            assert "- Page Title: page" in resp["output"]
            saved = re.search(r"- Saved to (.+file.*\.zip)", resp["output"])
            assert saved, resp["output"]
            assert Path(saved[1]).read_bytes() == b"zip"
            Path(saved[1]).unlink()
        finally:
            _cmd(daemon, "close", options={"tab": "file-on-load"})

    @pytest.mark.parametrize("page", ["bare", "bare-204", "svg"])
    def test_a_page_without_a_body_is_not_waited_for(self, daemon, file_on_load, page):
        """The snapshot after it waited 30 s for one."""
        tab = {"tab": "no-body"}
        assert _cmd(daemon, "open", ["about:blank"], tab)["success"] is True
        try:
            started = time.monotonic()
            reply = _cmd(daemon, "goto", [file_on_load + page], tab)
            assert reply["success"] is True and time.monotonic() - started < 10, reply
            if page == "bare":
                saved = re.search(r"- Saved to (.+file.*\.zip)", reply["output"])
                assert saved, reply["output"]
                Path(saved[1]).unlink()
        finally:
            _cmd(daemon, "close", options=tab)

    @pytest.mark.parametrize("page", ["moved", "shadow"])
    def test_a_body_moved_under_another_element_is_still_read(self, daemon, file_on_load, page):
        """`document.body` is null there, while the snapshot's own `body` selector still finds it."""
        tab = {"tab": "moved-body"}
        assert _cmd(daemon, "open", ["about:blank"], tab)["success"] is True
        try:
            reply = _cmd(daemon, "goto", [file_on_load + page], tab)
            assert 'button "go"' in Path(reply["snapshot_path"]).read_text(encoding="utf-8"), reply
        finally:
            _cmd(daemon, "close", options=tab)

    def test_a_body_that_is_still_coming_is_waited_for(self, daemon, file_on_load):
        tab = {"tab": "stream"}
        assert _cmd(daemon, "open", ["about:blank"], tab)["success"] is True
        try:
            leave = f"setTimeout(() => location.href = '{file_on_load}stream')"
            assert _cmd(daemon, "eval", [leave], tab)["success"] is True
            time.sleep(0.5)
            loading = _cmd(daemon, "eval", ["[document.title, !!document.body]"], tab)
            assert json.loads(loading["output"]) == ["stream", False]
            reply = _cmd(daemon, "snapshot", options=tab)
            assert "late body" in Path(reply["snapshot_path"]).read_text(encoding="utf-8")
        finally:
            _cmd(daemon, "close", options=tab)

    def test_a_held_goto_does_not_take_the_page_before_for_its_own(self, daemon, file_on_load):
        session = {"session": "debugger-load-e2e"}
        opened = _cmd(daemon, "open", [f"{file_on_load}image"], {**session, "profile": f"debugger-load-e2e-{daemon}"})
        assert opened["success"] is True, opened
        try:
            change = "() => { setInterval(() => history.pushState(0, '', '/x' + Math.random()), 50) }"
            assert _cmd(daemon, "eval", [change], session)["success"] is True
            _cmd(daemon, "debugger-pause", options=session)
            held = _cmd(daemon, "goto", [f"{file_on_load}late"], session)
            assert held.get("paused") is True, held
            time.sleep(1.5)
            resumed = _cmd(daemon, "debugger-resume", options=session)
            assert "- Page Title: late" in resumed["output"], resumed
        finally:
            _cmd(daemon, "close", options=session)

    def test_a_step_does_not_stop_inside_a_navigation(self, daemon, file_on_load):
        session = {"session": "debugger-load-e2e"}
        opened = _cmd(daemon, "open", [FIXTURE_URL], {**session, "profile": f"debugger-load-e2e-{daemon}"})
        assert opened["success"] is True, opened
        try:
            _cmd(daemon, "debugger-pause", options=session)
            held = _cmd(daemon, "goto", [f"{file_on_load}image"], session)
            assert held.get("paused") is True, held
            stepped = _cmd(daemon, "debugger-step", options=session)
            assert not stepped.get("paused"), stepped
            assert "- Page Title: image" in stepped["output"]
            assert _cmd(daemon, "debugger-status", options=session)["data"]["state"] == "armed"
        finally:
            _cmd(daemon, "close", options=session)


@pytest.mark.e2e
class TestNativeStorageAndDrop:
    def test_drop_files_and_data(self, daemon, tmp_path):
        tab = {"tab": "drop"}
        assert _cmd(daemon, "open", args=[_DROP_PAGE], options=tab)["success"] is True
        snap = _cmd(daemon, "snapshot", options=tab)
        zone = re.search(r'region "dropzone".*?\[ref=((?:f\d+)?e\d+)\]', Path(snap["snapshot_path"]).read_text("utf-8"))
        assert zone
        note = tmp_path / "note.txt"
        note.write_text("hello file", encoding="utf-8")

        resp = _cmd(
            daemon,
            "drop",
            args=[zone.group(1)],
            options={**tab, "path": str(note), "data": "text/uri-list=https://x.test/"},
        )
        assert resp["success"] is True, resp
        out = _cmd(daemon, "eval", args=["out.textContent"], options=tab)
        assert json.loads(out["output"]) == "file:note.txt:text/plain:hello file|text/uri-list=https://x.test/"
        _cmd(daemon, "close", options=tab)

    def test_web_storage_commands(self, daemon, http_origin):
        tab = {"tab": "storage"}
        assert _cmd(daemon, "open", args=[f"{http_origin}/page.html"], options=tab)["success"] is True
        for prefix, store in (("localstorage", "localStorage"), ("sessionstorage", "sessionStorage")):
            _cmd(daemon, f"{prefix}-clear", options=tab)
            empty = _cmd(daemon, f"{prefix}-list", options=tab)
            assert empty["output"] == f"0 {store} keys on this page"
            assert _cmd(daemon, f"{prefix}-set", args=["k1", "v1"], options=tab)["output"] == f"{store}['k1'] set."
            _cmd(daemon, f"{prefix}-set", args=["e", ""], options=tab)
            listed = _cmd(daemon, f"{prefix}-list", options=tab)
            raw = _cmd(daemon, "eval", args=[f"JSON.stringify({store})"], options=tab)
            assert listed["output"] == json.loads(raw["output"])
            assert _cmd(daemon, f"{prefix}-get", args=["k1"], options=tab)["output"] == '"v1"'
            assert _cmd(daemon, f"{prefix}-get", args=["nope"], options=tab)["output"] == "null"
            assert _cmd(daemon, f"{prefix}-delete", args=["e"], options=tab)["output"] == f"{store}['e'] deleted."
            assert (
                _cmd(daemon, f"{prefix}-delete", args=["e"], options=tab)["output"] == f"{store} has no key 'e' (no-op)"
            )
            assert _cmd(daemon, f"{prefix}-clear", options=tab)["output"] == f"{store} cleared."
        _cmd(daemon, "close", options=tab)

    def test_state_save_then_load_round_trips(self, daemon, http_origin, tmp_path):
        tab = {"tab": "state"}
        assert _cmd(daemon, "open", args=[f"{http_origin}/page.html"], options=tab)["success"] is True
        _cmd(daemon, "localstorage-set", args=["tok", "abc"], options=tab)
        state_file = tmp_path / "state.json"
        assert _cmd(daemon, "state-save", args=[str(state_file)], options=tab)["success"] is True
        saved = json.loads(state_file.read_text(encoding="utf-8"))
        # Another origin in the file: state-load applies it too, without visiting it first.
        other = http_origin.replace("127.0.0.1", "localhost")
        saved["origins"].append({"origin": other, "localStorage": [{"name": "other", "value": "o"}]})
        state_file.write_text(json.dumps(saved), encoding="utf-8")

        _cmd(daemon, "localstorage-clear", options=tab)
        resp = _cmd(daemon, "state-load", args=[str(state_file)], options=tab)
        assert (resp["success"], resp["output"]) == (True, f"State loaded from {state_file}")
        assert _cmd(daemon, "localstorage-get", args=["tok"], options=tab)["output"] == '"abc"'
        _cmd(daemon, "goto", args=[f"{other}/page.html"], options=tab)
        assert _cmd(daemon, "localstorage-get", args=["other"], options=tab)["output"] == '"o"'
        _cmd(daemon, "close", options=tab)


@pytest.mark.e2e
class TestPickLocator:
    """A click in the page ends `pick-locator` with that element's locator."""

    def _pick_while(self, port: int, act, options=None) -> dict:
        import threading

        result = {}
        thread = threading.Thread(
            target=lambda: result.update(
                _cmd(port, "pick-locator", options=options or {"wait": "20", "detectable": True})
            )
        )
        thread.start()
        time.sleep(1.5)
        act()
        thread.join(25)
        assert not thread.is_alive()
        return result

    def test_click_returns_locator_and_ref(self, daemon):
        _read_snapshot(daemon)  # gives the pick a snapshot to match a ref in
        box = _cmd(
            daemon,
            "eval",
            args=[
                "(() => { const r = document.getElementById('btn').getBoundingClientRect();"
                " return `at ${Math.round(r.x + r.width / 2)},${Math.round(r.y + r.height / 2)}`; })()"
            ],
        )
        x, y = re.search(r"at (\d+),(\d+)", box["output"]).groups()

        def click():
            _cmd(daemon, "mousemove", args=[x, y])
            _cmd(daemon, "mousedown")
            _cmd(daemon, "mouseup")

        resp = self._pick_while(daemon, click)
        assert resp["success"] is True, resp
        assert resp["data"]["locator"] == 'internal:role=button[name="Click me"i]'
        assert resp["data"]["ref"] == _find_ref(_read_snapshot(daemon), 'button "Click me"')

    def test_cancel_ends_the_pick(self, daemon):
        resp = self._pick_while(daemon, lambda: _cmd(daemon, "pick-locator", options={"cancel": True}))
        assert resp["success"] is False
        assert "cancelled" in resp["output"]

    def test_wait_expiry_cancels_pick_mode(self, daemon):
        resp = _cmd(daemon, "pick-locator", options={"wait": "1", "detectable": True})
        assert resp["success"] is False
        assert "No element was picked within 1s" in resp["output"]
        again = _cmd(daemon, "pick-locator", options={"cancel": True})
        assert "no-op" in again["output"]


class TestPasskeysE2E:
    def test_page_ceremony_uses_the_virtual_authenticator(self, daemon, passkey_site, tmp_path):
        opts = {"session": f"e2e-passkeys-{daemon}"}
        try:
            assert _cmd(daemon, "open", args=[passkey_site], options=opts)["success"] is True
            # Installed after the page loaded: the override still reaches the open page.
            first = _cmd(daemon, "passkey-list", options=opts)
            assert first["output"].startswith("Virtual passkey authenticator installed")
            assert first["data"] == []

            snap = _cmd(daemon, "snapshot", options=opts)
            ref = _find_ref(Path(snap["snapshot_path"]).read_text(encoding="utf-8"), "button")
            assert _cmd(daemon, "click", args=[ref], options=opts)["success"] is True
            out = ""
            for _ in range(20):
                out = _cmd(daemon, "eval", args=["document.getElementById('out').textContent"], options=opts)["output"]
                if "idle" not in out:
                    break
                time.sleep(0.25)
            created = re.search(r"created=([\w-]+) signed=([\w-]+)", out)
            assert created, out
            assert created.group(1) == created.group(2)

            listed = _cmd(daemon, "passkey-list", options=opts)
            assert listed["data"] == [
                {"id": created.group(1), "rpId": "localhost", "userHandle": "YWxpY2U", "signCount": 1}
            ]

            # Export, clear, import: the credential comes back with its keys.
            exported = tmp_path / "passkeys.json"
            assert _cmd(daemon, "passkey-export", args=[str(exported)], options=opts)["success"] is True
            assert json.loads(exported.read_text(encoding="utf-8"))[0]["privateKey"]
            assert _cmd(daemon, "passkey-clear", options=opts)["output"] == "Deleted 1 passkey(s)."
            assert _cmd(daemon, "passkey-list", options=opts)["data"] == []
            assert _cmd(daemon, "passkey-import", args=[str(exported)], options=opts)["success"] is True
            assert [c["id"] for c in _cmd(daemon, "passkey-list", options=opts)["data"]] == [created.group(1)]
        finally:
            _cmd(daemon, "close", options=opts)

    def test_passkeys_still_work_after_state_load_of_a_state_without_any(self, daemon, passkey_site, tmp_path):
        # Loading a state without credentials disposes the native authenticator.
        opts = {"session": f"e2e-passkeys-state-{daemon}"}
        plain = tmp_path / "plain-state.json"
        plain.write_text('{"cookies": [], "origins": []}', encoding="utf-8")
        try:
            assert _cmd(daemon, "open", args=[passkey_site], options=opts)["success"] is True
            assert _cmd(daemon, "passkey-add", args=["localhost"], options=opts)["success"] is True
            assert _cmd(daemon, "state-load", args=[str(plain)], options=opts)["success"] is True
            added = _cmd(daemon, "passkey-add", args=["localhost"], options=opts)
            assert added["success"] is True, added
            assert _cmd(daemon, "reload", options=opts)["success"] is True

            snap = _cmd(daemon, "snapshot", options=opts)
            ref = _find_ref(Path(snap["snapshot_path"]).read_text(encoding="utf-8"), "button")
            assert _cmd(daemon, "click", args=[ref], options=opts)["success"] is True
            out = ""
            for _ in range(20):
                out = _cmd(daemon, "eval", args=["document.getElementById('out').textContent"], options=opts)["output"]
                if "idle" not in out:
                    break
                time.sleep(0.25)
            done = re.search(r"created=([\w-]+) signed=([\w-]+)", out)
            assert done, out
            listed = {c["id"] for c in _cmd(daemon, "passkey-list", options=opts)["data"]}
            assert {done.group(1), done.group(2)} <= listed
        finally:
            _cmd(daemon, "close", options=opts)


@pytest.mark.e2e
class TestWebMCPE2E:
    """`open --webmcp` on a page that registers tools through `document.modelContext`."""

    SESSION = "webmcp-e2e"

    def _cmd(self, port, action, args=None, **options):
        return _cmd(port, action, args, {"session": self.SESSION, **options})

    def test_without_webmcp_the_tools_are_refused(self, daemon):
        resp = _cmd(daemon, "webmcp-list")
        assert resp["success"] is False
        assert "open --webmcp" in resp["output"]

    def test_list_and_call(self, daemon):
        opened = self._cmd(daemon, "open", [WEBMCP_FIXTURE_URL], webmcp=True)
        assert opened["success"] is True, opened
        try:
            listing = self._cmd(daemon, "webmcp-list")
            assert listing["success"] is True, listing
            assert [t["name"] for t in listing["data"]] == ["add", "refuse", "set_greeting"]
            assert listing["data"][0]["annotations"] == {"readOnly": True}
            assert "- add [readOnly]: Add two numbers" in listing["output"]

            called = self._cmd(daemon, "webmcp-call", ["add", '{"a": 2, "b": 40}'])
            assert called["success"] is True, called
            assert called["data"] == {"content": [{"type": "text", "text": "42"}]}

            greeted = self._cmd(daemon, "webmcp-call", ["set_greeting"], params='{"name": "Ada"}')
            assert greeted["success"] is True, greeted
            text = self._cmd(daemon, "eval", ["document.getElementById('out').textContent"])
            assert json.loads(text["output"]) == "Hello Ada"

            refused = self._cmd(daemon, "webmcp-call", ["refuse"])
            assert refused["success"] is False
            assert refused["data"]["isError"] is True

            unknown = self._cmd(daemon, "webmcp-call", ["nope"])
            assert unknown["success"] is False
            assert 'No WebMCP tool named "nope"' in unknown["output"]
        finally:
            self._cmd(daemon, "close")


def _chrome() -> str | None:
    places = [os.path.join(os.environ.get(v, ""), "Google/Chrome/Application/chrome.exe") for v in PROGRAM_DIRS]
    places += [shutil.which("google-chrome") or "", "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"]
    return next((place for place in places if os.path.isfile(place)), None)


PROGRAM_DIRS = ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA")


@contextlib.contextmanager
def _chrome_outside_the_daemon(tmp_path, port=0):
    """A headless Chrome the daemon did not launch, by its CDP address."""
    if not (chrome := _chrome()):
        pytest.skip("Google Chrome not found")
    profile = tmp_path / "chrome"
    # What it downloads by itself must not land in the person's own Downloads folder.
    (profile / "Default").mkdir(parents=True, exist_ok=True)
    (profile / "DevToolsActivePort").unlink(missing_ok=True)
    preferences = {"download": {"default_directory": str(tmp_path / "host-downloads"), "prompt_for_download": False}}
    (profile / "Default" / "Preferences").write_text(json.dumps(preferences))
    flags = ["--headless=new", f"--remote-debugging-port={port}", f"--user-data-dir={profile}", "--no-first-run"]
    process = subprocess.Popen([chrome, *flags, "about:blank"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        port_file = profile / "DevToolsActivePort"
        deadline = time.monotonic() + 15
        # Chrome writes the file only when it chose the port.
        while not port and not (port_file.exists() and port_file.read_text().strip()):
            assert time.monotonic() < deadline, "Chrome did not start"
            time.sleep(0.1)
        endpoint = f"http://127.0.0.1:{port or port_file.read_text().splitlines()[0]}"
        while True:
            with contextlib.suppress(OSError), urlopen(f"{endpoint}/json/version", timeout=2):
                break
            assert time.monotonic() < deadline, "Chrome does not answer"
            time.sleep(0.1)
        yield endpoint
    finally:
        process.terminate()
        process.wait(10)


@pytest.fixture
def running_chrome(tmp_path):
    with _chrome_outside_the_daemon(tmp_path) as endpoint:
        yield endpoint


@pytest.mark.e2e
class TestAttachedChrome:
    @pytest.mark.parametrize("context", ["host", "new"])
    def test_an_ended_chrome_is_not_replaced_with_a_launched_one(self, daemon, tmp_path, context):
        """The page would load in an empty profile, without the person's logins, and look like a success (#103)."""
        url = "data:text/html,<title>mine</title>"

        def run(action, *args, **options):
            return _cmd(daemon, action, list(args), {"session": "attached-ended-e2e", **options})

        def refused():
            for reply in (
                run("open", url),
                run("open", url, tab="t"),
                run("open"),
                run("background-open", url),
                run("tab-new", url),
            ):
                assert (reply["success"], reply.get("code")) == (False, "target_closed"), reply
                assert f"help: run `attach --cdp={endpoint}{mode}` to start" in reply["output"]
            assert run("tab-list")["browser_ended"] is True

        mode = " --context=host" if context == "host" else ""
        try:
            with _chrome_outside_the_daemon(tmp_path) as endpoint:
                attach = {"cdp": endpoint, "context": context}
                assert run("attach", **attach)["success"] is True
                assert run("tab-list")["browser_ended"] is False
            deadline = time.monotonic() + 5
            while not run("tab-list")["browser_ended"] and time.monotonic() < deadline:
                time.sleep(0.1)
            refused()
            assert run("attach", **attach, **{"cdp-timeout": 2000})["success"] is False
            refused()
            with _chrome_outside_the_daemon(tmp_path, endpoint.rpartition(":")[2]):
                refused()
                again = run("attach", **attach)
                assert again["success"] is True and "Replaced stale session" in again["output"], again
                assert run("open", url)["success"] is True
                with urlopen(f"{endpoint}/json/list", timeout=5) as targets:
                    assert "mine" in [target["title"] for target in json.load(targets)]
        finally:
            run("detach")

    def test_a_background_tab_can_be_screenshotted_after_it_went_idle(self, daemon, running_chrome, tmp_path):
        """Chrome stops drawing such a tab, and a screenshot waited for a frame that did not come (#84)."""

        def run(action, args=None, **options):
            return _cmd(daemon, action, args, {"session": "attached-e2e", **options})

        attached = run("attach", cdp=running_chrome, context="host")
        assert attached["success"] is True, attached
        try:
            for tab in ("one", "two", "three"):
                opened = run("open", ["data:text/html,<p>hello"], tab=tab, background=True)
                assert opened["success"] is True, opened
                for shot in range(3):
                    time.sleep(1)
                    name = f"{tab}-{shot}.png"
                    taken = run("screenshot", tab=tab, filename=str(tmp_path / name), **{"timeout-action": "10000"})
                    assert taken["success"] is True, (name, taken)
                    assert (tmp_path / name).read_bytes().startswith(b"\x89PNG")
        finally:
            run("close")

    def test_attach_no_snapshot_writes_no_file(self, daemon, running_chrome, tmp_path):
        options = {"session": "attached-quiet-e2e", "cdp": running_chrome, "no-snapshot": True}
        attached = _send_tcp(daemon, "attach", options=options, cwd=str(tmp_path))
        try:
            assert attached["success"] is True, attached
            assert "### Page" in attached["output"] and "### Snapshot" not in attached["output"]
            assert not (tmp_path / ".patchright-cli").exists()
        finally:
            _cmd(daemon, "close", options={"session": "attached-quiet-e2e"})


@pytest.mark.e2e
class TestGeneratedFiles:
    """Playwright writes into a name the daemon has already claimed (output_files.py)."""

    def test_captures_fill_files_of_their_own_and_a_failed_one_leaves_none(self, daemon, tmp_path):
        options = {"session": f"files-e2e-{TEST_PORT}"}

        def run(action, args=None, **extra):
            return _send_tcp(daemon, action, args, {**options, **extra}, cwd=str(tmp_path))

        def files(pattern):
            return sorted((tmp_path / ".patchright-cli").glob(pattern))

        opened = run("open", ["data:text/html,<button>Go</button>"])
        assert opened["success"] is True, opened
        try:
            run("tracing-start")
            for command in ("screenshot", "screenshot", "pdf", "tracing-stop"):
                reply = run(command)
                assert reply["success"] is True, reply
            shots, (pdf,), (trace,) = files("page-*.png"), files("page-*.pdf"), files("trace-*.zip")
            assert len(shots) == 2
            assert all(shot.read_bytes().startswith(b"\x89PNG") for shot in shots)
            assert pdf.read_bytes().startswith(b"%PDF")
            assert trace.read_bytes().startswith(b"PK")

            ref = _find_ref(Path(run("snapshot")["snapshot_path"]).read_text(encoding="utf-8"), "button")
            run("eval", ["document.querySelector('button').style.visibility = 'hidden'"])
            failed = run("screenshot", [ref], **{"timeout-action": "1000"})
            assert failed["success"] is False, failed
            assert files("element-*") == []
        finally:
            run("delete-data")


@pytest.mark.e2e
class TestDebuggerE2E:
    """BrowserContext.debugger: a paused command is held, other commands keep working."""

    SESSION = "debugger-e2e"

    def _cmd(self, port, action, args=None, **options):
        return _cmd(port, action, args, {"session": self.SESSION, **options})

    def test_pause_hold_step_resume(self, daemon):
        opened = self._cmd(daemon, "open", [FIXTURE_URL], profile=f"debugger-e2e-{daemon}")
        assert opened["success"] is True, opened
        try:
            armed = self._cmd(daemon, "debugger-pause")
            assert armed["data"]["state"] == "armed", armed

            # aria_snapshot is not a pausable driver call: it runs through and says so.
            snap = self._cmd(daemon, "snapshot")
            assert snap["success"] is True, snap
            assert "paused" not in snap
            assert "Debugger: `snapshot` ran without pausing" in snap["output"]

            held = self._cmd(daemon, "eval", ["document.title = 'stepped'"])
            assert held.get("paused") is True, held
            assert held["data"]["title"] == "Evaluate"
            assert held["data"]["command"] == "eval document.title = 'stepped'"

            # Not paused itself: the driver lets every call through while one is paused.
            title = self._cmd(daemon, "title")
            assert title["success"] is True, title
            assert "stepped" not in title["output"]

            resumed = self._cmd(daemon, "debugger-resume")
            assert resumed["success"] is True, resumed
            assert resumed["output"].startswith("`eval document.title = 'stepped'` finished:")
            assert self._cmd(daemon, "title")["output"].strip().endswith("stepped")
            assert self._cmd(daemon, "debugger-status")["data"]["state"] == "off"

            # An armed pause nothing has hit can be cancelled.
            self._cmd(daemon, "debugger-pause")
            cancelled = self._cmd(daemon, "debugger-resume")
            assert cancelled["output"] == "Pause request cancelled. Debugger off."
        finally:
            self._cmd(daemon, "close")

    def test_close_while_paused(self, daemon):
        opened = self._cmd(daemon, "open", [FIXTURE_URL], profile=f"debugger-e2e-{daemon}")
        assert opened["success"] is True, opened
        self._cmd(daemon, "debugger-pause")
        held = self._cmd(daemon, "eval", ["1"])
        assert held.get("paused") is True, held
        closed = self._cmd(daemon, "close")
        assert closed["success"] is True, closed
        assert "closed" in closed["output"]


EXTRAS_PAGE = """<!doctype html><html><head><title>extras</title></head><body>
<p id="tip">Deletes the file forever</p>
<button aria-describedby="tip">Delete</button>
<button aria-describedby="tip">Delete</button>
<button title="Save your work">Save</button>
<button>Plain</button>
<div id="host"></div><div id="closed"></div>
<div id="anim" style="width:40px;height:40px;background:red;position:relative"></div>
<script>
const open = document.getElementById("host").attachShadow({mode: "open"});
open.innerHTML = '<span>OPEN</span><div id="inner"></div>';
open.getElementById("inner").attachShadow({mode: "open"}).innerHTML = "<b>NESTED</b>";
document.getElementById("closed").attachShadow({mode: "closed"}).innerHTML = "<i>HIDDEN</i>";
let x = 0;
setInterval(() => { x = (x + 3) % 300; document.getElementById("anim").style.left = x + "px"; }, 16);
</script></body></html>"""


@pytest.fixture
def extras_page(daemon, tmp_path):
    page = tmp_path / "extras.html"
    page.write_text(EXTRAS_PAGE, encoding="utf-8")
    resp = _cmd(daemon, "goto", args=[page.resolve().as_uri()])
    assert resp["success"] is True, resp
    return daemon


class TestFindByRoleHtmlAndVideoFps:
    def test_find_by_role_and_description_returns_refs(self, extras_page):
        resp = _cmd(extras_page, "find", options={"role": "button", "description": "deletes the file"})
        assert resp["success"] is True, resp
        refs = [m["ref"] for m in resp["data"]]
        assert len(refs) == 2 and all(refs) and refs[0] != refs[1]
        # Each ref is its own element: the second Delete button follows the first.
        second = _cmd(extras_page, "eval", args=["el => el.previousElementSibling.textContent", refs[1]])
        assert json.loads(second["output"]) == "Delete"

        titled = _cmd(extras_page, "find", options={"role": "button", "description": "/^save/i"})
        assert [m["name"] for m in titled["data"]] == ["Save"]
        exact = _cmd(extras_page, "find", options={"role": "button", "description": "deletes", "exact": True})
        assert exact["data"] == []

    def test_html_includes_open_shadow_roots_only_with_the_flag(self, extras_page):
        plain = _cmd(extras_page, "html", options={"max-chars": "0"})
        assert plain["success"] is True
        assert "shadowrootmode" not in plain["output"]

        shadow = _cmd(extras_page, "html", options={"max-chars": "0", "include-shadow": True})
        assert '<div id="host"><template shadowrootmode="open"><span>OPEN</span>' in shadow["output"]
        assert '<template shadowrootmode="open"><b>NESTED</b></template>' in shadow["output"]
        assert '<div id="closed"></div>' in shadow["output"]

        scoped = _cmd(extras_page, "html", options={"selector": "#host", "include-shadow": True})
        assert scoped["output"].startswith('<div id="host"><template shadowrootmode="open">')
        assert _cmd(extras_page, "html", options={"selector": "#host"})["output"] == '<div id="host"></div>'

        cut = _cmd(extras_page, "html", options={"max-chars": "50"})
        assert "... (truncated: 50 of" in cut["output"]

    @pytest.mark.parametrize(("options", "rate"), [({}, "25/1"), ({"fps": "10"}, "10/1")])
    def test_video_is_real_time_at_the_fps(self, extras_page, tmp_path, options, rate):
        import shutil
        import subprocess

        if not (shutil.which("ffmpeg") and shutil.which("ffprobe")):
            pytest.skip("ffmpeg/ffprobe not installed")
        assert _cmd(extras_page, "video-start", options=options)["success"] is True
        time.sleep(2)
        out = tmp_path / "fps.webm"
        stopped = _cmd(extras_page, "video-stop", options={"filename": str(out)})
        assert stopped["success"] is True, stopped
        assert "Warning" not in stopped["output"]
        probe = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=avg_frame_rate"]
            + ["-show_entries", "format=duration", "-of", "json", str(out)],
            capture_output=True,
            text=True,
            check=True,
        )
        info = json.loads(probe.stdout)
        assert info["streams"][0]["avg_frame_rate"] == rate
        assert 1.8 <= float(info["format"]["duration"]) <= 3.5


NATIVE_REFS_PAGE = """<!doctype html><html><head><title>refs</title></head><body>
<button id="keep">Keep</button>
<ul id="items"><li><button id="a">Item A</button></li><li><button id="b">Item B</button></li></ul>
<iframe id="frame" title="Inner" srcdoc="<button id='inner' onclick='this.textContent=&quot;done&quot;'>Inner</button>"></iframe>
</body></html>"""


@pytest.fixture
def refs_page(daemon, tmp_path):
    page = tmp_path / "refs.html"
    page.write_text(NATIVE_REFS_PAGE, encoding="utf-8")
    resp = _cmd(daemon, "goto", args=[page.resolve().as_uri()])
    assert resp["success"] is True, resp
    time.sleep(0.5)
    return daemon


@pytest.mark.e2e
class TestNativeRefs:
    """Refs are Playwright's own: stable, iframe-aware, and stale ones fail fast."""

    def test_iframe_elements_get_refs_that_act(self, refs_page):
        snap = _read_snapshot(refs_page)
        inner = re.search(r'button "Inner" \[ref=(f\d+e\d+)\]', snap)
        assert inner, snap
        locator = _cmd(refs_page, "generate-locator", args=[inner.group(1)])
        assert (
            locator["output"]
            == "frameLocator('iframe[title=\"Inner\"]').getByRole('button', { name: 'Inner', exact: true })"
        )
        assert _cmd(refs_page, "click", args=[inner.group(1)])["success"] is True
        # The click renamed the button, and a renamed element gets a new ref.
        renamed = _cmd(refs_page, "text", args=[inner.group(1)])
        assert "a ref goes away when its element is removed or its role or name changes" in renamed["output"]
        done = re.search(r'button "done".*?\[ref=(f\d+e\d+)\]', _read_snapshot(refs_page)).group(1)
        assert _cmd(refs_page, "text", args=[done])["output"] == "done"

    def test_refs_survive_snapshots_and_stale_ones_fail_fast(self, refs_page):
        snap = _read_snapshot(refs_page)
        item_a = re.search(r'button "Item A" \[ref=((?:f\d+)?e\d+)\]', snap).group(1)
        keep = re.search(r'button "Keep" \[ref=((?:f\d+)?e\d+)\]', snap).group(1)
        assert f"[ref={item_a}]" in _read_snapshot(refs_page)  # a second snapshot keeps the number

        _cmd(
            refs_page, "eval", args=["document.getElementById('items').innerHTML = '<li><button>Item A</button></li>'"]
        )
        started = time.monotonic()
        stale = _cmd(refs_page, "click", args=[item_a])
        assert stale["success"] is False
        assert f"Ref {item_a} no longer matches an element" in stale["output"]
        assert time.monotonic() - started < 5
        assert _cmd(refs_page, "click", args=[keep])["success"] is True

    def test_a_malformed_ref_is_a_usage_error(self, refs_page):
        _read_snapshot(refs_page)
        resp = _cmd(refs_page, "click", args=["#keep"])
        assert resp["success"] is False
        assert resp["exit_code"] == 2

    def test_scoped_snapshot_keeps_refs_outside_it(self, refs_page):
        snap = _read_snapshot(refs_page)
        keep = re.search(r'button "Keep" \[ref=((?:f\d+)?e\d+)\]', snap).group(1)
        scoped = _cmd(refs_page, "snapshot", options={"selector": "#items"})
        assert scoped["success"] is True, scoped
        assert "Keep" not in Path(scoped["snapshot_path"]).read_text(encoding="utf-8")
        assert _cmd(refs_page, "click", args=[keep])["success"] is True

    def test_wait_for_detached_is_not_fooled_by_a_concurrent_find(self, daemon, tmp_path):
        # find --role probes every match with a depth-0 snapshot that swaps the
        # frame's ref map for a moment; a wait on the ref must not read that
        # moment as "the element is gone". A session of its own: pick-locator's
        # recorder, left in the default session, makes each probe far slower.
        buttons = "".join(f"<button>b{i}</button>" for i in range(300))
        page = tmp_path / "many.html"
        page.write_text(f"<a href='#' id='t'>target link</a>{buttons}", encoding="utf-8")
        race = {"session": "refs-race"}
        opened = _cmd(
            daemon, "open", args=[page.resolve().as_uri()], options={**race, "profile": f"e2e-{TEST_PORT}-race"}
        )
        assert opened["success"] is True, opened
        try:
            snap = _cmd(daemon, "snapshot", options=race)
            link = _find_ref(Path(snap["snapshot_path"]).read_text(encoding="utf-8"), 'link "target link"')

            done = threading.Event()

            def keep_finding():
                while not done.is_set():
                    _cmd(daemon, "find", options={**race, "role": "button", "limit": "300"})

            finder = threading.Thread(target=keep_finding, daemon=True)
            finder.start()
            try:
                time.sleep(0.3)
                waited = _cmd(
                    daemon, "wait-for", args=[link], options={**race, "state": "detached", "timeout-action": "4000"}
                )
            finally:
                done.set()
                finder.join(timeout=30)
            assert waited["success"] is False, waited
            connected = _cmd(daemon, "eval", args=["document.getElementById('t').isConnected"], options=race)
            assert connected["output"] == "true"
        finally:
            _cmd(daemon, "close", options=race)


TRACES_SESSION = "traces"


@pytest.fixture
def traces(daemon):
    """A session of its own: after a pick, Playwright's recorder stays in every page of the session."""
    opened = _t(daemon, "open", args=[DETECT_FIXTURE_URL])
    assert opened["success"] is True, opened
    yield daemon
    _cmd(daemon, "close", options={"session": TRACES_SESSION})


def _t(port: int, action: str, args=None, **options) -> dict:
    profile = {"profile": f"e2e-{TEST_PORT}-{TRACES_SESSION}"} if action == "open" else {}
    return _cmd(port, action, args, {"session": TRACES_SESSION, **profile, **options})


def _probe(port: int) -> dict:
    """What the page's own main-world script sees (tests/detect_fixture.html)."""
    time.sleep(0.3)  # the page refreshes its probe every 50ms
    resp = _t(port, "eval", args=["document.getElementById('probe').value"])
    assert resp["success"] is True, resp
    return json.loads(json.loads(resp["output"]))


def _target_ref(port: int) -> str:
    snap = _t(port, "snapshot")
    return _find_ref(Path(snap["snapshot_path"]).read_text(encoding="utf-8"), 'button "Target"')


@pytest.mark.e2e
class TestPageVisibleTraces:
    def test_highlight_hide_leaves_no_glass(self, traces):
        ref = _target_ref(traces)
        assert _t(traces, "highlight", args=[ref])["success"] is True
        assert _probe(traces)["glass"] == 1

        assert _t(traces, "highlight", args=[ref], hide=True)["success"] is True
        seen = _probe(traces)
        assert seen["glass"] == 0
        assert seen["mutations"][-1] == "-X-PW-GLASS"
        assert seen["playwright"] == "undefined" and seen["pwGlobals"] == 0

        # Playwright puts the glass back for the next highlight; --hide without a ref clears it again.
        assert _t(traces, "highlight", args=[ref])["success"] is True
        assert _probe(traces)["glass"] == 1
        assert _t(traces, "highlight", hide=True)["output"] == "All highlights cleared."
        time.sleep(1)
        assert _probe(traces)["glass"] == 0

    def test_pick_locator_needs_detectable(self, traces):
        refused = _t(traces, "pick-locator", wait="5")
        assert refused["success"] is False and refused["exit_code"] == 2
        seen = _probe(traces)
        assert seen["playwright"] == "undefined" and seen["glass"] == 0

    def test_pick_locator_cleanup_and_what_stays_until_the_session_closes(self, traces):
        import threading

        box = _t(
            traces,
            "eval",
            args=[
                "(() => { const r = document.getElementById('target').getBoundingClientRect();"
                " return `at ${Math.round(r.x + r.width / 2)},${Math.round(r.y + r.height / 2)}`; })()"
            ],
        )
        x, y = re.search(r"at (\d+),(\d+)", box["output"]).groups()
        result = {}
        thread = threading.Thread(target=lambda: result.update(_t(traces, "pick-locator", wait="20", detectable=True)))
        thread.start()
        time.sleep(1.5)
        _t(traces, "mousemove", args=[x, y])
        _t(traces, "mousedown")
        _t(traces, "mouseup")
        thread.join(25)
        assert result["success"] is True, result
        assert result["output"].splitlines()[-1].startswith("help: run `patchright-cli close`")

        time.sleep(1.5)  # past the recorder's 1s mode poll and its 500ms glass loop
        seen = _probe(traces)
        assert seen["cursor"] is None  # removed from the isolated world, and it stays removed
        assert seen["sheets"] == 0
        assert "@BODY.data-pw-cursor=null" in seen["mutations"]
        # The recorder lives in the page's own world and follows the session to every document.
        assert seen["playwright"] == "object" and seen["pwGlobals"] > 0
        assert _t(traces, "reload")["success"] is True
        assert _probe(traces)["playwright"] == "object"

        # Closing the session is what drops it.
        assert _t(traces, "close")["success"] is True
        assert _t(traces, "open", args=[DETECT_FIXTURE_URL])["success"] is True
        seen = _probe(traces)
        assert (seen["glass"], seen["cursor"], seen["sheets"], seen["playwright"], seen["pwGlobals"]) == (
            0,
            None,
            0,
            "undefined",
            0,
        )


def test_route_mock_headers_reach_the_page(daemon, http_origin):
    tab = {"tab": "route-headers"}
    assert _cmd(daemon, "open", args=[f"{http_origin}/page.html"], options=tab)["success"] is True
    read = (
        "fetch('/mocked').then(r => [r.status, r.headers.get('content-type'), r.headers.get('x-a'), "
        "r.headers.get('x-test'), r.headers.get('x-keep')].join('|'))"
    )
    try:
        mock = {"body": "{}", "header": ["Content-Type:application/json", "X-A:1", "x-a:2", "X-Test:1", "X-Keep:2"]}
        assert _cmd(daemon, "route", args=["**/mocked"], options={**tab, **mock, "remove-header": "x-test"})["success"]
        assert json.loads(_cmd(daemon, "eval", args=[read], options=tab)["output"]) == "200|application/json|1, 2||2"
    finally:
        _cmd(daemon, "unroute", options=tab)
        _cmd(daemon, "close", options=tab)


def test_open_records_its_own_page_load(daemon, http_origin):
    session = {"session": "first-request"}
    opened = _cmd(
        daemon, "open", args=[f"{http_origin}/page.html"], options={**session, "profile": f"e2e-req-{daemon}"}
    )
    try:
        assert opened["success"] is True
        urls = [r["url"] for r in _cmd(daemon, "requests", options=session)["data"]]
        assert f"{http_origin}/page.html" in urls
    finally:
        _cmd(daemon, "close", options=session)


def test_open_and_click_save_a_downloaded_file(daemon, http_origin):
    session = {"session": "downloads"}
    csv = f"{http_origin}/report.csv"
    opened = _cmd(daemon, "open", args=[csv], options={**session, "profile": f"e2e-dl-{daemon}"})
    try:
        paths = [opened["output"]]
        _cmd(daemon, "goto", args=[f"{http_origin}/page.html"], options=session)
        ref = _find_ref(_cmd(daemon, "find", args=["report"], options=session)["output"], "link")
        paths.append(_cmd(daemon, "click", args=[ref], options=session)["output"])
        for output in paths:
            path = re.search(r"^- Saved to (.+report.*\.csv)$", output, re.M)
            assert path, output
            assert Path(path[1]).read_text() == "a,b\n"
            Path(path[1]).unlink()
    finally:
        _cmd(daemon, "close", options=session)


FILE_PAGES = {
    "/": """<title>files</title><a href="/timer" target="_blank">popup</a>
        <button onclick="window.open('/chain')">chain</button>""",
    "/timer": "<title>timer</title><p>x</p><script>setTimeout(() => location.href = '/f.zip', 300)</script>",
    # Its opener is gone by the time the next popup goes to the file.
    "/chain": """<title>chain</title><button onclick="window.open('/late'); window.close()">go</button>""",
    "/late": "<title>late</title><p>x</p><script>setTimeout(() => location.href = '/f.zip', 1500)</script>",
    "/links": """<title>links</title><a href="/slow">slow</a>
        <button onclick="window.open('/timer')">window</button>""",
    # Answers after the click on it has given up.
    "/slow": "<title>slow</title><p>x</p><script>setTimeout(() => location.href = '/f.zip', 300)</script>",
    "/link": "<title>link</title><a href='/f.zip'>file</a>",
}


@pytest.fixture
def files_site():
    """Pages that lead to `/f.zip`, which is a file."""

    class Site(SimpleHTTPRequestHandler):
        def log_message(self, *_args) -> None:
            pass

        def do_GET(self) -> None:
            file = self.path == "/f.zip"
            if self.path == "/slow":
                time.sleep(1.2)
            body = FILE_PAGES.get(self.path, "zip").encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/zip" if file else "text/html")
            if file:
                self.send_header("Content-Disposition", "attachment; filename=f.zip")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with ThreadingHTTPServer(("127.0.0.1", 0), Site) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        yield f"http://127.0.0.1:{server.server_port}"
        server.shutdown()


REFUSED = [{"state": "refused", "suggested_filename": "f.zip"}]


def _driver(port, session):
    """Run commands in `session`, click by role and name, and wait for a reply that lists downloads."""
    listed = []  # by the last click itself, when its tab was at the file before the click returned

    def run(command, *args, **options):
        reply = _cmd(port, command, list(args), {**session, **options})
        assert reply["success"] is True, reply
        return reply

    def press(role, name, *, closes_its_page=False, **options):
        # By text, which also looks into frames; a popup may still be loading.
        deadline = time.monotonic() + 5
        while True:
            hits = run("find", name, **options)["data"]
            ref = next((h["ref"] for h in hits if (h["role"], h["name"]) == (role, name)), None)
            if ref or time.monotonic() > deadline:
                reply = _cmd(port, "click", [ref], {**session, **options})
                # Such a click succeeds, or now and then reports that the page is gone.
                assert reply["success"] or (closes_its_page and reply["code"] == "target_closed"), reply
                listed[:] = reply.get("downloads", [])
                return reply
            time.sleep(0.1)

    def downloads_within(seconds, **options):
        if listed:
            found = listed[:]
            listed.clear()  # a later wait is for a later download
            return found
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if found := run("wait", "200", **options).get("downloads"):
                return found

    return run, press, downloads_within


@pytest.mark.e2e
class TestNoDownloads:
    @pytest.mark.parametrize("context", ["launched", "attached"])
    def test_the_tab_and_its_popups_save_nothing(self, daemon, files_site, running_chrome, context):
        run, press, downloads_within = _driver(daemon, {"session": f"no-downloads-{context}"})

        flag = {"no-downloads": True}
        if context == "attached":
            run("attach", cdp=running_chrome)
            assert run("open", f"{files_site}/f.zip", **flag)["downloads"] == REFUSED
        else:
            profile = f"e2e-nodl-{daemon}"
            assert run("open", f"{files_site}/f.zip", profile=profile, **flag)["downloads"] == REFUSED
        try:
            run("goto", f"{files_site}/")
            press("link", "popup")
            assert downloads_within(5) == REFUSED
            run("tab-select", "0")
            press("button", "chain")
            press("button", "go", closes_its_page=True)
            run("tab-select", "0")
            assert downloads_within(5) == REFUSED

            saved = run("open", f"{files_site}/f.zip", tab="plain")["downloads"]
            assert [d["state"] for d in saved] == ["saved"]
            Path(saved[0]["path"]).unlink()
        finally:
            run("close")

    def test_an_opener_that_closes_at_once_passes_it_on(self, daemon, files_site):
        """That opener is a popup itself, open before any tab refused downloads."""
        run, press, downloads_within = _driver(daemon, {"session": "no-downloads-opener"})
        run("open", f"{files_site}/", profile=f"e2e-nodl-opener-{daemon}")
        try:
            press("button", "chain")
            run("open", **{"no-downloads": True})
            press("button", "go", closes_its_page=True)
            run("tab-select", "0")
            assert downloads_within(6) == REFUSED
        finally:
            run("close")

    def test_popups_and_late_tabs_save_nothing(self, daemon, files_site):
        """A named tab's popup, and a Ctrl+click tab that came after the click gave up. Neither is that tab's page."""
        run, press, downloads_within = _driver(daemon, {"session": "no-downloads-tab"})
        run("open", "about:blank", profile=f"e2e-nodl-tab-{daemon}")
        tab = {"tab": "work"}
        try:
            run("open", f"{files_site}/links", **tab, **{"no-downloads": True})

            press("button", "window", **tab)
            assert downloads_within(5) == REFUSED
            # The popup keeps the flag under the name it is adopted by.
            run("adopt", "2", tab="popup")
            assert run("goto", f"{files_site}/f.zip", tab="popup")["downloads"] == REFUSED

            found = run("find", role="link", name="slow", exact=True, **tab)["data"]
            clicked = _cmd(
                daemon,
                "click",
                [found[0]["ref"]],
                {"session": "no-downloads-tab", **tab, "modifiers": "Control", "timeout-navigation": "200"},
            )
            assert clicked["success"] is False, clicked
            assert downloads_within(6) == REFUSED
        finally:
            run("close")

    def test_a_file_url_in_a_host_context(self, daemon, files_site, running_chrome, tmp_path):
        """That Chrome keeps the file, and the reply says so at once (#94)."""

        def run(command, *args, **options):
            return _cmd(daemon, command, list(args), {"session": "host-file", **options})

        attached = run("attach", cdp=running_chrome, context="host")
        assert attached["success"] is True, attached
        try:

            def timed(command, **options):
                started = time.monotonic()
                reply = run(command, f"{files_site}/f.zip", **options)
                # It does not sit out the 5 s wait for a download that Chrome will not report.
                assert time.monotonic() - started < 5, reply
                return reply

            replies = [timed("goto"), timed("open", tab="own", **{"no-downloads": True})]
            for reply in replies:
                assert reply["success"] is True, reply
                assert reply["downloads"] == [{"state": "left_to_host"}]
            assert replies[1]["output"].startswith("Note: --no-downloads ignored")

            deadline = time.monotonic() + 5
            while len(list((tmp_path / "host-downloads").glob("*.zip"))) < 2 and time.monotonic() < deadline:
                time.sleep(0.1)
            assert len(list((tmp_path / "host-downloads").glob("*.zip"))) == 2

            assert run("goto", f"{files_site}/link")["success"] is True
            ref = run("find", role="link", name="file")["data"][0]["ref"]
            reply = run("click", ref, modifiers="ControlOrMeta")
            assert reply["success"] is True, reply
            assert "- It closed without a page" in reply["output"]
            assert "Look in the browser's download folder" in reply["output"]
            while len(list((tmp_path / "host-downloads").glob("*.zip"))) < 3 and time.monotonic() < deadline + 5:
                time.sleep(0.1)
            assert len(list((tmp_path / "host-downloads").glob("*.zip"))) == 3
        finally:
            run("detach")


LINKS_PAGE = """<title>links</title>
<a href="/plain" onclick="event.preventDefault(); document.title='handled'">handled</a><br>
<a href="/plain" target="_blank" onclick="event.preventDefault(); document.title='kept'">kept</a><br>
<a href="#" onclick="document.title='menu'">menu</a><br>
<a href="javascript:void(document.title='script')">script</a><br>
<a href="/plain" oncontextmenu="document.title='context'">context</a><br>
<a href="/slow">slow</a><br>
<a href="/blank" target="_blank">blank</a><br>
<a href="/plain">plain</a><br>
<a href="/file" target="_blank">file</a><br>
<a href="/slow-file">slow file</a><br>
<a href="/closes">closes</a><br>
<a href="/moved">moved</a><br>
<a href="/renames">renames</a><br>
<a href="/to-renames">to renames</a><br>
<a href="/quick" target="_blank">quick</a><br>
<a href="/blank" target="report">report</a><br>
<a href="/plain" onclick="event.preventDefault(); window.open('/blank')">opener</a><br>
<a href="/plain" onauxclick="event.preventDefault()">middle</a><br>
<a href="/hang" onclick="setTimeout(() => { document.querySelector('iframe').src = '/other' }, 100)">hang</a><br>
<a href="#" onclick="document.querySelector('iframe').src = '/slow'; setTimeout(() => window.open('/quick'), 300)">delayed</a><br>
<a href="/204">nothing</a><br>
<a href="/popup" target="_blank">popup</a><br>
<a href="/plain" onclick="event.preventDefault(); setTimeout(() => window.open('/quick'), 500)">later</a><br>
<a href="file:///secret">secret</a><br>
<a href="/blank" target="_blank"><span id="host"></span></a>
<script>host.attachShadow({mode: "open"}).innerHTML = "<button>shadow</button>"</script>
<svg width="99" height="20"><a xlink:href="/blank" target="_blank"><text y="15">vector</text></a></svg>
<button onclick="history.pushState(0, '', '/state')">push</button>
<button onclick="window.open('/popup')">window</button>
<button onclick="window.open('/popup', '_blank', 'noopener')">detached</button>
<button onclick="window.open('/blank')">lazy</button>
<iframe src="/frame"></iframe>
"""


ADD_AN_AD = """(() => {
  const ad = document.createElement('iframe'), hover = document.createElement('button');
  const select = document.createElement('select');
  hover.textContent = 'ad'; select.ariaLabel = 'ad'; select.innerHTML = '<option>a<option>b';
  hover.onmouseover = select.onchange = () => { ad.src = '/hang' };
  document.body.prepend(hover, select, ad);
})()"""


class Requests(list):
    """The paths a test site was asked for."""

    def wait_for(self, path, timeout=5):
        deadline = time.monotonic() + timeout
        while path not in self and time.monotonic() < deadline:
            time.sleep(0.02)
        return path in self


@pytest.fixture(scope="module")
def _links_requests():
    return Requests()


@pytest.fixture
def links_requests(_links_requests):
    _links_requests.clear()
    return _links_requests


@pytest.fixture(scope="module")
def links_site(_links_requests):
    """A page of links. `/slow` and `/blank` answer after a second, `/slow` loads an image as slow, `/hang` takes 8."""

    class Handler(SimpleHTTPRequestHandler):
        def do_GET(self):
            _links_requests.append(self.path)
            if self.path in ("/slow", "/blank", "/image", "/slow-file"):
                time.sleep(1)
            if self.path == "/hang":
                time.sleep(8)
            body = {
                "/": LINKS_PAGE,
                "/frame": '<a href="/slow">framed</a>',
                "/slow": "<title>slow</title><img src='/image'>",
                "/file": "a,b",
                "/slow-file": "a,b",
                "/closes": "<title>closes</title><script>window.close()</script>",
                "/renames": "<title>renames</title><script>history.replaceState(0, '', '/renamed')</script>",
                "/leads-to-hang": "<title>leads</title><script>location.href = '/hang'</script>",
                "/popup": """<title>popup</title><script>
                    const xhr = new XMLHttpRequest(); xhr.open('GET', '/popup-data', false); xhr.send()</script>""",
            }.get(self.path, f"<title>{self.path[1:]}</title><p>{self.headers.get('Referer')}</p>")
            self.send_response({"/204": 204, "/moved": 302, "/to-renames": 302}.get(self.path, 200))
            self.send_header("Content-Type", "text/html")
            if self.path in ("/moved", "/to-renames"):
                self.send_header("Location", "/plain" if self.path == "/moved" else "/renames")
            if self.path in ("/file", "/slow-file"):
                self.send_header("Content-Disposition", "attachment; filename=links.csv")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            with contextlib.suppress(OSError):  # the browser gave up on /hang
                self.wfile.write(body.encode())

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


class TestLinkClicks:
    @pytest.fixture(autouse=True)
    def _session(self, daemon, links_site):
        self.port, self.site = daemon, links_site
        self.options = {"session": "links"}
        opened = self.run("open", links_site, profile=f"e2e-links-{daemon}")
        assert opened["success"] is True, opened
        yield
        self.run("close")

    def run(self, command, *args, **options):
        return _cmd(self.port, command, args=list(args), options={**self.options, **options})

    def try_click(self, name, *args, **options):
        tab = {"tab": options["tab"]} if "tab" in options else {}
        found = self.run("find", role="link", name=name, exact=True, **tab)
        assert found.get("data"), found
        return self.run("click", found["data"][0]["ref"], *args, **options)

    def click(self, name, *args, **options):
        reply = self.try_click(name, *args, **options)
        assert reply["success"] is True, reply
        return reply["output"]

    def title(self, **options):
        return self.run("title", **options)["output"]

    def tabs(self):
        return [tab["url"].removeprefix(self.site) for tab in self.run("tab-list")["data"]]

    @pytest.mark.parametrize("name", ["handled", "kept", "menu", "script"])
    def test_the_page_handles_its_own_link(self, name):
        started = time.monotonic()
        self.click(name)
        assert time.monotonic() - started < 3
        assert self.title() == name
        assert len(self.tabs()) == 1

    def test_a_right_click_opens_no_page(self):
        self.click("context", "right")
        assert self.title() == "context"

    def test_the_reply_comes_after_the_next_page_loaded(self):
        output = self.click("slow")
        assert f"Page URL: {self.site}/slow" in output
        assert json.loads(self.run("eval", "document.readyState")["output"]) == "complete"

    def test_the_site_sees_a_followed_link(self):
        self.click("plain")
        assert json.loads(self.run("eval", "document.querySelector('p').textContent")["output"]) == f"{self.site}/"

    def test_go_back_returns_from_a_link(self):
        self.click("plain")
        self.run("go-back")
        assert self.title() == "links"

    @pytest.mark.parametrize(("name", "options"), [("blank", {}), ("plain", {"modifiers": "ControlOrMeta"})])
    def test_a_new_tab_becomes_the_default_callers_tab(self, name, options):
        output = self.click(name, **options)
        assert f"- [1] {self.site}/{name}" in output
        assert "tab-select 0" in output
        assert self.title() == name
        assert self.tabs() == ["/", f"/{name}"]

    def test_a_tab_from_a_key_press_with_a_modifier_becomes_the_default_callers_tab(self):
        self.run("open", self.site, tab="inbox")
        assert self.run("eval", "[...document.links].find(a => a.textContent == 'plain').focus()")["success"] is True
        reply = self.run("press", "ControlOrMeta+Enter")
        assert re.search(rf"^- \[\d\] {self.site}/plain$", reply["output"], re.M), reply
        assert self.title() == "plain"
        assert self.title(tab="inbox") == "links"

    def test_a_new_tab_leaves_a_named_tab_and_the_default_tab_where_they_are(self):
        self.run("eval", "document.title = 'mine'")
        self.run("open", self.site, tab="inbox")
        output = self.click("blank", tab="inbox")
        assert f"- [2] {self.site}/blank" in output
        assert self.title() == "mine"
        assert self.title(tab="inbox") == "links"

    @pytest.mark.parametrize(("name", "options"), [("blank", {}), ("slow", {"modifiers": "ControlOrMeta"})])
    def test_the_reply_names_the_links_tab_when_another_caller_opens_one_meanwhile(self, name, options):
        other = threading.Timer(0.5, self.run, ["open", f"{self.site}/other"], {"tab": "other"})
        other.start()
        output = self.click(name, **options)
        other.join()
        assert re.search(rf"^- \[\d\] {self.site}/{name}$", output, re.M), output

    def test_the_default_tab_follows_its_link_while_a_named_tab_waits_for_one(self):
        self.run("open", self.site, tab="inbox")
        ref = self.run("find", role="link", name="blank", exact=True, tab="inbox")["data"][0]["ref"]
        named = threading.Thread(target=self.run, args=("click", ref), kwargs={"tab": "inbox"})
        named.start()
        time.sleep(0.4)
        self.click("quick")
        assert named.is_alive()
        named.join()
        assert self.title() == "quick"
        assert self.title(tab="inbox") == "links"

    @pytest.mark.parametrize("tab", [{}, {"tab": "inbox"}])
    def test_the_log_has_a_new_tabs_requests_from_its_first(self, tab):
        if tab:
            self.run("open", self.site, **tab)
        self.run("network", clear=True)
        self.click("popup", **tab)
        logged = {r["url"].removeprefix(self.site): r["status"] for r in self.run("network")["data"]}
        assert logged == {"/popup": 200, "/popup-data": 200}

    def test_closing_the_default_tab_leaves_a_named_tabs_page_alone(self):
        self.run("open", self.site, tab="inbox")
        refused = self.run("tab-close", "1")
        assert refused["success"] is False and "close --tab inbox" in refused["output"]
        assert self.run("tab-close", "0")["success"] is True
        assert self.run("goto", f"{self.site}/plain")["code"] == "target_closed"
        assert self.title(tab="inbox") == "links"
        self.run("tab-new", f"{self.site}/plain")
        assert self.title() == "plain"

    @pytest.mark.parametrize("name", ["window", "detached"])
    def test_a_window_from_a_button_moves_only_the_tab_that_clicked(self, name):
        self.run("open", f"{self.site}/plain", tab="other")
        self.run("open", self.site, tab="inbox")
        for tab, title in ({"tab": "inbox"}, "links"), ({}, "popup"):
            self.wait_for_tabs(self.press_button(name, **tab) + 1)
            assert self.title() == title

    def button(self, name, **options):
        tab = {"tab": options["tab"]} if "tab" in options else {}
        ref = self.run("find", role="button", name=name, exact=True, **tab)["data"][0]["ref"]
        reply = self.run("click", ref, **options)
        assert reply["success"] is True, reply
        return reply["output"]

    def press_button(self, name, **options):
        """Click a button that opens a window. Returns how many tabs there were before."""
        before = len(self.tabs())
        self.button(name, **options)
        return before

    @pytest.mark.parametrize(("name", "path"), [("window", "popup"), ("detached", "popup"), ("lazy", "blank")])
    def test_the_reply_names_a_window_that_a_button_opens(self, name, path):
        """Only a link's new tab was listed (#86)."""
        output = self.button(name)
        assert f"### New tab\n- [1] {self.site}/{path}\n- You are now on it; run `tab-select 0`" in output
        assert self.title() == path

    def test_a_named_tabs_button_lists_its_window_and_stays(self):
        self.run("open", self.site, tab="inbox")
        output = self.button("window", tab="inbox")
        assert (
            f"- [2] {self.site}/popup\n- This tab stays on its page; run `goto <url>` to open that address here"
            in output
        )
        assert [self.title(), self.title(tab="inbox")] == ["links", "links"]
        assert self.run("adopt", "2", tab="report")["success"] is True
        assert self.title(tab="report") == "popup"
        self.run("close", tab="report")

    def test_a_button_still_lists_its_window_after_the_page_moved_to_another_site(self):
        self.run("goto", self.site.replace("127.0.0.1", "localhost"))
        assert "### New tab" in self.button("window")
        self.run("tab-select", "0")
        self.run("goto", self.site)
        assert f"- [2] {self.site}/popup" in self.button("window")

    def test_a_button_does_not_wait_long_for_a_window_that_never_arrives(self):
        self.run("eval", "document.querySelector('button').onclick = () => window.open('/204')")
        started = time.monotonic()
        output = self.button("push")
        assert "- A new window has not loaded yet; run `tab-list`" in output
        assert 4 < time.monotonic() - started < 9

    def wait_for_tabs(self, count):
        deadline = time.monotonic() + 5
        while len(self.tabs()) != count and time.monotonic() < deadline:
            time.sleep(0.05)
        assert len(self.tabs()) == count

    def test_a_window_that_loads_after_its_named_tab_closed_does_not_move_the_default_tab(self, links_requests):
        self.run("open", self.site, tab="inbox")
        # The click gives up before the window has answered.
        self.press_button("lazy", tab="inbox", **{"timeout-navigation": 200})
        assert links_requests.wait_for("/blank")
        assert self.run("close", tab="inbox")["success"] is True
        assert self.tabs() == ["/"]  # the window has not answered yet
        self.wait_for_tabs(2)
        assert self.title() == "links"

    def test_a_command_stays_on_its_page_while_tab_new_loads(self, links_requests):
        opening = threading.Thread(target=self.run, args=("tab-new", f"{self.site}/slow"))
        opening.start()
        assert links_requests.wait_for("/slow")
        during = self.title()
        opening.join()
        assert [during, self.title()] == ["links", "slow"]

    def test_a_window_that_loads_after_the_default_page_closed_is_the_default_callers(self, links_requests):
        self.run("open", self.site, tab="inbox")
        self.run("tab-new", self.site)
        self.press_button("lazy", **{"timeout-navigation": 200})
        assert links_requests.wait_for("/blank")
        assert self.run("tab-close")["success"] is True
        self.wait_for_tabs(3)
        assert self.title() == "blank"

    def test_closing_the_default_tab_leaves_a_named_tabs_window_alone(self):
        self.run("open", self.site, tab="inbox")
        self.press_button("window", tab="inbox")
        self.wait_for_tabs(3)
        assert self.run("tab-close", "0")["success"] is True
        assert self.run("title")["code"] == "target_closed"
        refused = self.run("tab-select", "0")
        assert refused["success"] is False and "--tab=inbox" in refused["output"]
        assert self.run("tab-select", "1")["success"] is True
        assert self.title() == "popup"

    def test_adopt_works_in_the_tab_a_click_opened_as_it_loaded(self, links_requests):
        self.run("open", self.site, tab="inbox")
        output = self.click("quick", tab="inbox")
        assert "`--tab=<new-name> adopt 2`" in output
        assert self.run("adopt", "2", tab="report")["success"] is True
        referer = self.run("eval", "document.querySelector('p').textContent", tab="report")["output"]
        assert json.loads(referer) == f"{self.site}/"
        assert links_requests.count("/quick") == 1
        assert [self.title(), self.title(tab="inbox")] == ["links", "links"]
        assert self.run("close", tab="report")["success"] is True
        assert self.tabs() == ["/", "/"]

    def ref_in_snapshot(self, name):
        """The ref of a link, also of one in the iframe, where `find` does not look."""
        page = Path(self.run("snapshot")["snapshot_path"]).read_text(encoding="utf-8")
        return re.search(rf'link "{name}" \[ref=(\w+)\]', page)[1]

    @contextlib.contextmanager
    def clicking(self, name, **options):
        """Click a link on another thread. Yields the dict that holds the reply once this block ends."""
        reply = {}
        ref = self.ref_in_snapshot(name)
        worker = threading.Thread(target=lambda: reply.update(self.run("click", ref, **options)))
        worker.start()
        try:
            yield reply
        finally:
            worker.join()

    def test_two_callers_on_one_page_each_get_their_own_links_tab(self, links_requests):
        with self.clicking("blank") as slow:
            assert links_requests.wait_for("/blank")
            quick = self.click("quick")
        assert re.search(rf"^- \[\d\] {self.site}/quick$", quick, re.M), quick
        assert re.search(rf"^- \[\d\] {self.site}/blank$", slow["output"], re.M), slow

    def test_a_tab_that_opens_after_its_click_returned_is_in_no_other_reply(self, links_requests):
        with self.clicking("framed") as waiting:
            assert links_requests.wait_for("/slow")
            self.click("later")
        assert "/quick" in self.tabs()
        assert waiting["success"] is True, waiting
        assert "### New tab" not in waiting["output"]

    @pytest.mark.parametrize("options", [{}, {"modifiers": "ControlOrMeta"}])
    def test_a_covered_link_holds_up_no_other_link(self, options):
        cover = """(() => {
          const link = [...document.links].find(a => a.textContent === 'plain').getBoundingClientRect();
          const cover = document.body.appendChild(document.createElement('div'));
          cover.id = 'cover';
          cover.style = `position:absolute;left:0;width:200px;top:${link.top + scrollY}px;height:${link.height}px`;
        })()"""
        reply = self.run("eval", cover)
        assert reply["success"] is True, reply
        with self.clicking("plain", modifiers="ControlOrMeta") as covered:
            time.sleep(0.5)
            started = time.monotonic()
            self.click("handled", **options)
            took = time.monotonic() - started
            self.run("eval", "document.querySelector('#cover').remove()")
        assert took < 1.8
        assert f"- [1] {self.site}/plain" in covered["output"]

    def test_a_link_on_a_page_behind_another_tab_works(self):
        self.run("open", f"{self.site}/other", tab="front")
        assert f"Page URL: {self.site}/plain" in self.click("plain")

    def test_the_reply_names_a_tab_that_opens_while_the_click_still_waits(self):
        assert f"- [1] {self.site}/quick" in self.click("delayed")

    def test_a_named_tabs_late_link_leaves_the_default_tab_alone(self):
        self.run("eval", "document.title = 'mine'")
        self.run("open", self.site, tab="inbox")
        reply = self.try_click("blank", tab="inbox", **{"timeout-navigation": 200})
        assert reply["success"] is False
        deadline = time.monotonic() + 5
        while "/blank" not in self.tabs() and time.monotonic() < deadline:
            time.sleep(0.1)
        assert "/blank" in self.tabs()
        assert self.title() == "mine"
        assert self.title(tab="inbox") == "links"

    @pytest.mark.parametrize("name", ["shadow", "vector"])
    def test_a_link_around_a_shadow_root_or_in_a_drawing_is_a_link(self, name):
        page = Path(self.run("snapshot")["snapshot_path"]).read_text(encoding="utf-8")
        ref = re.search(rf"{name}.*\[ref=(\w+)\]|\[ref=(\w+)\].*{name}", page)
        assert ref, page
        ref = ref[1] or ref[2]
        assert f"- [1] {self.site}/blank" in self.run("click", ref)["output"]

    def test_a_click_beside_the_links_adds_no_history(self):
        ref = self.run("find", role="button", name="push", exact=True)["data"][0]["ref"]
        assert "/state" in self.run("click", ref)["output"]
        self.click("plain")
        self.run("go-back")
        assert self.tabs() == ["/"]

    def test_the_reply_comes_after_a_frames_next_page_loaded(self):
        reply = self.run("click", self.ref_in_snapshot("framed"))
        assert reply["success"] is True, reply
        frame = "(d => [d.title, d.readyState])(document.querySelector('iframe').contentDocument)"
        assert json.loads(self.run("eval", frame)["output"]) == ["slow", "complete"]

    def test_a_frame_that_comes_back_from_another_site_holds_up_no_click(self):
        """Its loading starts in the process that it leaves, and the click waited 5 s for that."""
        other = self.site.replace("127.0.0.1", "localhost")
        frame = f"<iframe name=other src='{other}/other'></iframe><a href='/plain' target=other>comes back</a>"
        self.run("eval", f"document.body.insertAdjacentHTML('beforeend', `{frame}`), 0")
        deadline = time.monotonic() + 5
        while not re.search(
            r"- iframe .*\n +- paragraph", snapshot := Path(self.run("snapshot")["snapshot_path"]).read_text("utf-8")
        ):
            assert time.monotonic() < deadline, snapshot
        started = time.monotonic()
        self.click("comes back")
        assert time.monotonic() - started < 3
        text = "document.querySelector('[name=other]').contentDocument.title"
        assert json.loads(self.run("eval", text)["output"]) == "plain"

    @pytest.mark.parametrize("path", ["204", "file"])
    def test_an_open_window_that_gets_no_page_holds_up_no_click(self, path):
        """The click waited until its time was up for a server that sends no page (204)."""
        window = (
            f"<button onclick=\"window.open('/other', 'win')\">opens</button><a href='/{path}' target=win>no page</a>"
        )
        self.run("open", self.site, tab="named")
        self.run("eval", f"document.body.insertAdjacentHTML('beforeend', {json.dumps(window)}), 0", tab="named")
        self.button("opens", tab="named")
        started = time.monotonic()
        output = self.click("no page", tab="named")
        assert time.monotonic() - started < 5
        assert f"{self.site}/other" in [tab["url"] for tab in self.run("tab-list")["data"]]
        for saved in re.findall(r"^- Saved to (.+)$", output, re.M):
            Path(saved).unlink()

    @pytest.mark.parametrize("name", ["report", "opener"])
    def test_the_reply_names_a_tab_opened_by_name_or_by_a_script(self, name):
        output = self.click(name)
        assert f"- [1] {self.site}/blank" in output
        assert self.title() == "blank"

    @pytest.mark.parametrize(("name", "button"), [("middle", "middle"), ("nothing", "left")])
    def test_a_click_that_leads_nowhere_returns_at_once(self, name, button):
        started = time.monotonic()
        self.click(name, button)
        assert time.monotonic() - started < 3
        assert self.tabs() == ["/"]

    def test_staying_on_a_page_that_asks_returns_at_once(self):
        self.run("eval", "void addEventListener('beforeunload', e => e.preventDefault())")
        started = time.monotonic()
        self.click("plain")
        assert time.monotonic() - started < 3
        assert self.title() == "links"

    def test_the_navigation_timeout_covers_a_server_that_never_answers(self, links_requests):
        # The link also sends a frame to a page that answers, which is no answer to the click.
        started = time.monotonic()
        reply = self.try_click("hang", **{"timeout-navigation": 1500})
        assert time.monotonic() - started < 4
        assert "/other" in links_requests
        assert reply["success"] is False
        assert "--timeout-navigation" in reply["output"]

    @pytest.mark.parametrize("command", ["hover", "select"])
    def test_an_ad_that_never_answers_fails_no_input(self, links_requests, command):
        self.run("eval", ADD_AN_AD)
        role = {"hover": "button", "select": "combobox"}[command]
        ref = self.run("find", role=role, name="ad", exact=True)["data"][0]["ref"]
        started = time.monotonic()
        reply = self.run(command, ref, *(["b"] if command == "select" else []), **{"timeout-navigation": 7500})
        assert reply["success"] is True, reply
        assert time.monotonic() - started < 7
        assert "/hang" in links_requests

    def test_a_link_in_a_frame_that_never_answers_still_fails(self):
        self.run("eval", "document.querySelector('iframe').contentDocument.querySelector('a').href = '/hang', 0")
        reply = self.run("click", self.ref_in_snapshot("framed"), **{"timeout-navigation": 6000})
        assert reply["success"] is False and "sent no page within 6s" in reply["output"], reply

    def test_a_link_in_a_frame_whose_page_goes_on_to_one_that_never_answers_fails(self):
        link = "document.querySelector('iframe').contentDocument.querySelector('a')"
        self.run("eval", f"{link}.href = '/leads-to-hang', 0")
        reply = self.run("click", self.ref_in_snapshot("framed"), **{"timeout-navigation": 2000})
        assert reply["success"] is False and "sent no page within 2s" in reply["output"], reply

    def test_a_refused_click_leaves_no_listener_on_the_page(self):
        self.run("eval", "window.added = 0, window.addEventListener = () => { window.added++ }, 0")
        assert self.try_click("secret", **{"web-only": True})["success"] is False
        assert self.run("eval", "window.added")["output"] == "0"

    def test_a_link_that_saves_a_file_and_leaves_waits_for_the_next_page(self):
        leaves = "a => { a.download = ''; a.href = '/file'; a.onclick = () => { location.href = '/slow' } }"
        self.run("eval", f"({leaves})([...document.links].find(a => a.textContent == 'plain')), 0")
        reply = self.try_click("plain")
        assert reply["success"] is True and "- Page Title: slow" in reply["output"], reply
        for path in re.findall(r"^- Saved to (.+)$", reply["output"], re.M):
            Path(path).unlink()

    def test_a_link_to_a_file_in_a_new_tab_saves_it(self):
        started = time.monotonic()
        path = re.search(r"^- Saved to (.+links.*\.csv)$", self.click("file"), re.M)
        assert time.monotonic() - started < 5
        Path(path[1]).unlink()
        assert self.title() == "links"
        # The history has no entry for that tab.
        self.click("plain")
        self.run("go-back")
        assert self.title() == "links"

    @pytest.mark.parametrize("modifier", ["ControlOrMeta", "Shift"])
    def test_a_page_that_closes_itself_is_not_taken_for_a_file(self, modifier):
        assert "closed without a page" not in self.click("closes", modifiers=modifier)

    @pytest.mark.parametrize("name", ["file", "slow file"])
    @pytest.mark.parametrize(("args", "options"), [((), {"modifiers": "ControlOrMeta"}), (("middle",), {})])
    def test_a_file_in_a_tab_that_closes_at_once_is_explained(self, name, args, options):
        output = self.click(name, *args, **options)
        assert "### New tab\n- It closed without a page" in output and "No file was saved; to save it" in output
        assert "### Downloads" not in output
        assert self.title() == "links"
        assert self.tabs() == ["/"]
        # The history has no entry for that tab.
        self.click("plain")
        self.run("go-back")
        assert self.title() == "links"


@pytest.mark.e2e
class TestNewTabsInAHostContext:
    """Whose a tab from a Ctrl+click is, when a person clicks in the same Chrome. `detach` must leave theirs open."""

    @pytest.fixture(autouse=True)
    def _session(self, daemon, links_site, links_requests, running_chrome):
        self.port, self.site, self.requests, self.endpoint = daemon, links_site, links_requests, running_chrome
        # The person has their own connection, so the daemon hears of their clicks only what Chrome tells anyone.
        with sync_playwright() as playwright:
            self.person = playwright.chromium.connect_over_cdp(running_chrome).contexts[0].pages[0]
            self.person.goto(f"{links_site}/")
            assert self.run("attach", cdp=running_chrome, context="host")["success"] is True
            try:
                yield
            finally:
                self.run("detach")

    def run(self, command, *args, **options):
        return _cmd(self.port, command, list(args), {"session": "host-tabs", **options})

    def link(self, name, **tab):
        assert self.run("open", f"{self.site}/", **tab)["success"] is True
        return self.run("find", role="link", name=name, exact=True, **tab)["data"][0]["ref"]

    def person_clicks(self, name):
        self.person.get_by_role("link", name=name, exact=True).click(modifiers=["ControlOrMeta"], no_wait_after=True)

    def index_of(self, path):
        return next(str(tab["index"]) for tab in self.run("tab-list")["data"] if tab["url"] == f"{self.site}{path}")

    def left_after_detach(self):
        """The addresses of the tabs that are open after `detach`, once all have one."""
        assert self.run("detach")["success"] is True
        deadline = time.monotonic() + 5
        while True:
            with urlopen(f"{self.endpoint}/json/list", timeout=5) as targets:
                left = sorted(t["url"].removeprefix(self.site) for t in json.load(targets) if t["type"] == "page")
            if all(left) or time.monotonic() > deadline:
                return left
            time.sleep(0.05)

    @pytest.mark.parametrize("name", ["plain", "moved"])
    @pytest.mark.parametrize(
        ("args", "options"), [([], {"modifiers": "ControlOrMeta"}), ([], {"modifiers": "Shift"}), (["middle"], {})]
    )
    def test_our_tab_is_ours_to_use_and_goes_with_us(self, name, args, options):
        reply = self.run("click", self.link(name), *args, **options)
        assert "You are now on it" in reply["output"], reply
        assert self.run("title")["output"] == "plain"
        assert self.left_after_detach() == ["/"]

    def test_a_named_tabs_new_tab_can_be_adopted(self):
        reply = self.run("click", self.link("plain", tab="work"), tab="work", modifiers="ControlOrMeta")
        assert "adopt" in reply["output"], reply
        assert self.run("adopt", self.index_of("/plain"), tab="new")["success"] is True
        assert self.run("title", tab="new")["output"] == "plain"
        assert self.left_after_detach() == ["/"]

    def click_slow_while_the_person_clicks(self, name, before="0"):
        ref = self.link("slow")
        assert self.run("eval", before)["success"] is True
        self.requests.clear()
        with ThreadPoolExecutor() as pool:
            clicked = pool.submit(self.run, "click", ref, modifiers="ControlOrMeta")
            assert self.requests.wait_for("/slow")
            self.person_clicks(name)
        return clicked.result()

    def test_the_persons_new_tab_is_left_alone(self):
        reply = self.click_slow_while_the_person_clicks("plain")
        assert reply["success"] is True and "You are now on it" in reply["output"], reply
        assert self.run("title")["output"] == "slow"
        for refused in (
            self.run("adopt", self.index_of("/plain"), tab="theirs"),
            self.run("tab-close", self.index_of("/plain")),
        ):
            assert refused["success"] is False and "belongs to the Host" in refused["output"], refused
        assert self.left_after_detach() == ["/", "/plain"]

    def test_of_two_tabs_with_the_same_address_neither_is_closed(self):
        """Nothing tells which of them is the person's."""
        self.click_slow_while_the_person_clicks("slow")
        assert self.left_after_detach() == ["/", "/slow", "/slow"]

    @pytest.mark.parametrize(
        ("blocked", "theirs", "address"), [("closes", "plain", "/plain"), ("renames", "to renames", "/renamed")]
    )
    def test_the_persons_tab_is_not_taken_for_one_that_chrome_blocked(self, blocked, theirs, address):
        """The click waits for a tab that never comes, and theirs is the next one that Chrome reports.

        In the second case it even is on the page that the click asked for, by a redirect.
        """
        asks_for_two = """(() => { [...document.links].find(a => a.textContent == 'slow').onclick = event => {
          const [slow, other] = [event.target, [...document.links].find(a => a.textContent == 'BLOCKED')];
          if (event.isTrusted) for (const link of [slow, other])
            link.dispatchEvent(new MouseEvent('click', {bubbles: true, cancelable: true, ctrlKey: true, metaKey: true}));
          if (event.isTrusted) event.preventDefault();
        }})()"""
        reply = self.click_slow_while_the_person_clicks(theirs, before=asks_for_two.replace("BLOCKED", blocked))
        assert self.requests.count(f"/{blocked}") == (theirs == "to renames")
        assert f"{self.site}/slow" in reply["output"], reply
        assert self.left_after_detach() == ["/", address]


@pytest.mark.e2e
class TestBrowserEndedE2E:
    """Chrome quits under a launched session: `open` starts it again."""

    @pytest.mark.asyncio
    async def test_open_starts_the_session_again_after_chrome_quit(self, tmp_path):
        state = DaemonState()
        state.default_headless = True

        async def run(command, *args):
            options = {"profile": str(tmp_path / "profile")}
            return await handle_command(state, {"command": command, "args": list(args), "options": options})

        try:
            assert (await run("open", FIXTURE_URL))["success"] is True
            session = state.sessions["default"]
            ended = asyncio.Event()
            session.context.on("close", lambda *_: ended.set())
            cdp = await session.context.browser.new_browser_cdp_session()
            # The reply may never come: the browser that would send it is leaving.
            with contextlib.suppress(Exception):
                await asyncio.wait_for(cdp.send("Browser.close"), 5)
            await asyncio.wait_for(ended.wait(), 30)

            other = await run("title")
            again = await run("open", FIXTURE_URL)

            assert other["success"] is False and "help: run `open [url]`" in other["output"], other
            assert again["success"] is True, again
            assert "its browser had ended" in again["output"] and "Test Fixture" in again["output"]
        finally:
            await state.shutdown()


@pytest.fixture
def popup_site():
    """`/opener` opens a popup the first time it loads, and its own load waits for a slow image."""
    served = []

    class Site(SimpleHTTPRequestHandler):
        def log_message(self, *_args) -> None:
            pass

        def do_GET(self) -> None:
            body = f"<title>{self.path}</title>"
            if self.path == "/opener" and self.path not in served:
                body += "<script>window.open('/popup')</script><img src=/slow.png>"
            if self.path == "/slow.png":
                time.sleep(2)
            elif self.path == "/slow":
                time.sleep(0.5)
            served.append(self.path)
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body.encode())

    with ThreadingHTTPServer(("127.0.0.1", 0), Site) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        yield f"http://127.0.0.1:{server.server_port}"
        server.shutdown()


@pytest.mark.e2e
class TestSessionLifecycleE2E:
    """Sessions and tabs that go away or arrive while `open` runs."""

    @pytest.fixture
    def session(self, daemon):
        options = {"session": "lifecycle-e2e", "profile": f"lifecycle-e2e-{daemon}"}
        yield options
        _cmd(daemon, "close", options=options)

    def test_two_opens_of_one_new_tab_make_one_page(self, daemon, popup_site, session):
        assert _cmd(daemon, "open", [], session)["success"] is True
        with ThreadPoolExecutor(2) as pool:
            sent = [pool.submit(_cmd, daemon, "open", [], {**session, "tab": "same"}) for _ in range(2)]
            replies = [reply.result() for reply in sent]

        assert [reply["success"] for reply in replies] == [True, True], replies
        assert len(_cmd(daemon, "tab-list", options=session)["data"]) == 2

    def test_closing_a_tab_while_another_opens_keeps_the_session(self, daemon, popup_site, session):
        for attempt in range(5):
            assert _cmd(daemon, "open", [], {**session, "tab": "a"})["success"] is True
            with ThreadPoolExecutor(2) as pool:
                opening = pool.submit(_cmd, daemon, "open", [f"{popup_site}/b"], {**session, "tab": "b"})
                time.sleep(0.005 * attempt)
                closed = _cmd(daemon, "close", options={**session, "tab": "a"})
                opened = opening.result()

            assert opened["success"] is True, (closed, opened)
            assert _cmd(daemon, "title", options={**session, "tab": "b"})["output"] == "/b", closed
            _cmd(daemon, "close", options=session)

    def test_every_open_gets_a_reply_when_the_session_closes_under_it(self, daemon, popup_site, session):
        """`new_page` could stay unanswered, and the daemon then could not stop."""
        for attempt in range(6):
            assert _cmd(daemon, "open", [], {**session, "tab": "a"})["success"] is True
            with ThreadPoolExecutor(2) as pool:
                opening = pool.submit(_cmd, daemon, "open", [], {**session, "tab": "b"})
                time.sleep(0.01 * (attempt % 3))
                assert _cmd(daemon, "close", options=session)["success"] is True
                # _cmd gives up after 30 s, which fails the test.
                opening.result()
            _cmd(daemon, "close", options=session)

    def test_the_first_open_records_the_page_it_loaded_not_its_popup(self, daemon, popup_site, tmp_path):
        profile = tmp_path / "popups"
        (profile / "Default").mkdir(parents=True)
        allowed = {"profile": {"default_content_setting_values": {"popups": 1}}}
        (profile / "Default" / "Preferences").write_text(json.dumps(allowed))
        session = {"session": "popup-e2e", "profile": str(profile)}
        try:
            opened = _cmd(daemon, "open", [f"{popup_site}/opener"], session)
            assert "- Page Title: /popup" in opened["output"], opened
            assert _cmd(daemon, "goto", [f"{popup_site}/next"], session)["success"] is True

            back = _cmd(daemon, "go-back", options=session)

            assert "- Page Title: /opener" in back["output"], back
        finally:
            _cmd(daemon, "close", options=session)

    def test_tab_new_keeps_its_timeout_off_the_page_before(self, daemon, popup_site, session):
        assert _cmd(daemon, "open", [], session)["success"] is True
        assert _cmd(daemon, "tab-new", [], {**session, "timeout-navigation": "50"})["success"] is True
        assert _cmd(daemon, "tab-select", ["0"], session)["success"] is True

        reply = _cmd(daemon, "goto", [f"{popup_site}/slow"], session)

        assert reply["success"] is True, reply

    def test_kill_all_stops_the_daemon_while_a_session_is_still_starting(self, tmp_path):
        """A daemon of its own: this stops it."""
        with socket.socket() as free:
            free.bind(("127.0.0.1", 0))
            port = free.getsockname()[1]
        options = {"session": "starting", "profile": str(tmp_path / "profile"), "timeout-navigation": "0"}
        pid_file = daemon_dir() / f"daemon-{port}.pid"
        ensure_daemon_running(port=port, headless=True)
        try:
            # The kernel takes the connection; nothing ever answers it.
            with socket.create_server(("127.0.0.1", 0)) as silent, ThreadPoolExecutor(1) as pool:
                silent.settimeout(30)
                url = f"http://127.0.0.1:{silent.getsockname()[1]}/"
                opening = pool.submit(_cmd, port, "open", [url], options)
                with silent.accept()[0]:
                    assert _cmd(port, "kill-all")["success"] is True
                    reply = opening.result()
            deadline = time.monotonic() + 15
            while pid_file.exists() and time.monotonic() < deadline:
                time.sleep(0.2)

            assert reply["success"] is False and "daemon is stopping" in reply["output"], reply
            assert not pid_file.exists(), "the daemon is still up"
        finally:
            if pid_file.exists():
                subprocess.run([sys.executable, "-m", "patchright_cli", f"--port={port}", "kill-all", "--force"])


@pytest.mark.e2e
class TestCommandTimeoutsE2E:
    """`--timeout-action` and `--timeout-navigation` stayed on the tab for every later command (#107)."""

    @pytest.fixture
    def run(self, daemon, popup_site):
        session = {"session": "timeouts-e2e", "profile": f"timeouts-e2e-{daemon}"}

        def send(command, *args, **options):
            named = {name.replace("_", "-"): value for name, value in options.items()}
            return _cmd(daemon, command, list(args), {**session, **named})

        assert send("open", f"{popup_site}/start")["success"] is True
        yield send
        _cmd(daemon, "close", options=session)

    def test_a_navigation_timeout_ends_with_its_command(self, run, popup_site):
        assert run("title", timeout_navigation="1")["success"] is True
        assert run("goto", f"{popup_site}/slow")["success"] is True

        too_short = run("goto", f"{popup_site}/slow", timeout_navigation="100")
        assert (too_short["success"], "timed out after 0.1s" in too_short["output"]) == (False, True), too_short
        assert run("goto", f"{popup_site}/slow")["success"] is True
        assert run("reload")["success"] is True

    def test_an_action_timeout_ends_with_its_command(self, run):
        hide_later = "() => { document.body.innerHTML = '<button>go</button>';"
        hide_later += " setTimeout(() => { document.querySelector('button').hidden = true }, 2000) }"
        assert run("eval", hide_later)["success"] is True
        ref = run("find", role="button")["data"][0]["ref"]

        too_short = run("wait-for", ref, state="hidden", timeout_action="100")
        assert (too_short["success"], "timed out after 0.1s" in too_short["output"]) == (False, True), too_short
        waited = run("wait-for", ref, state="hidden")

        assert waited["success"] is True, waited

    def test_callers_on_one_tab_at_once_each_have_their_own_limit(self, run):
        assert run("eval", "() => { setTimeout(() => { location.hash = 'done' }, 3000) }")["success"] is True
        with ThreadPoolExecutor(3) as pool:
            longer = pool.submit(run, "wait", url="**/never", timeout_navigation="1500")
            time.sleep(0.3)
            shorter = pool.submit(run, "wait", url="**/never", timeout_navigation="200")
            time.sleep(0.1)
            default = pool.submit(run, "wait", url="**/*#done")

        assert "timed out after 1.5s" in longer.result()["output"], longer.result()
        assert "timed out after 0.2s" in shorter.result()["output"], shorter.result()
        assert default.result()["success"] is True, default.result()
