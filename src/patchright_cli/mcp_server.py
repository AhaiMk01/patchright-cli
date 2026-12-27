import asyncio
import base64
import contextlib
import functools
import hmac
import inspect
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import urlparse

# fastmcp fails to import on an empty FASTMCP_HTTP_HOST_ORIGIN_PROTECTION (which
# `${VAR:-}` in a compose file produces); treat it as unset instead.
if not os.environ.get("FASTMCP_HTTP_HOST_ORIGIN_PROTECTION", "unset").strip():
    del os.environ["FASTMCP_HTTP_HOST_ORIGIN_PROTECTION"]

import anyio
import fastmcp
from fastmcp import FastMCP
from fastmcp.server.auth import AccessToken, TokenVerifier
from fastmcp.tools import ToolResult
from mcp.types import ImageContent
from pydantic import Field

from patchright_cli import values
from patchright_cli.cli import _socket_timeout

CLI = (sys.executable, "-m", "patchright_cli")
DAEMON_PORT = int(os.environ.get("PATCHRIGHT_CLI_MCP_DAEMON_PORT", "9321"))
# File paths given to tools must sit beneath MCP_ROOT, so an MCP client (possibly
# remote, over HTTP) cannot read or write arbitrary host files. Set
# PATCHRIGHT_CLI_MCP_UNRESTRICTED_FILESYSTEM=1 for plain patchright-cli path semantics.
MCP_ROOT = Path(os.environ.get("PATCHRIGHT_CLI_MCP_ROOT") or Path.cwd()).resolve()
UNRESTRICTED_FILESYSTEM = os.environ.get("PATCHRIGHT_CLI_MCP_UNRESTRICTED_FILESYSTEM") == "1"
# The CLI runs from here, so default outputs (screenshots, snapshots, PDFs) land
# where browser_delete_output can remove them.
OUTPUT_ROOT = (MCP_ROOT / "output").resolve()
# Headed by default like the CLI; displayless hosts (containers) set this to 1.
HEADLESS_DEFAULT = os.environ.get("PATCHRIGHT_CLI_MCP_HEADLESS") == "1"
# Address ranges the browser may not reach: `link-local` keeps clients away from
# cloud metadata credentials, `private` also from loopback and LAN services.
BLOCK_NETWORKS = os.environ.get("PATCHRIGHT_CLI_MCP_BLOCK_NETWORKS", "link-local").strip() or "link-local"
CALLOUT_POSITIONS = {"top-left", "top-right", "bottom-left", "bottom-right"}
SAFE_NAME = re.compile(r"^[A-Za-z0-9_.-]+$")

# Clients send `Authorization: Bearer <token>`. Only the HTTP transport checks it.
# Stripped so a trailing newline or CR from an env file cannot become part of the secret.
TOKEN = os.environ.get("PATCHRIGHT_CLI_MCP_TOKEN", "").strip() or None


class _SharedTokenVerifier(TokenVerifier):
    def __init__(self, secret: str) -> None:
        super().__init__()
        self._secret = secret.encode()

    async def verify_token(self, token: str) -> AccessToken | None:
        if not hmac.compare_digest(token.encode(), self._secret):
            return None
        return AccessToken(token=token, client_id="patchright-cli", scopes=[])


server = FastMCP("Patchright", auth=_SharedTokenVerifier(TOKEN) if TOKEN else None)

TOOL_SPECS = {
    "patchright_open": {
        "description": "CLI command: open Open Chrome and optionally navigate to a URL. Creates or reuses "
        "the named session; on an open one the URL loads in its current tab.",
        "params": [
            ("url", "string", False, "", "Initial URL."),
            ("headless", "boolean", False, HEADLESS_DEFAULT, "Run headless; headed is harder to detect."),
            ("persistent", "boolean", False, False, "Use persistent profile."),
            (
                "profile",
                "string",
                False,
                "",
                r"Profile name, or a profile directory path (any value containing / or \).",
            ),
            ("proxy", "string", False, "", "HTTP, HTTPS or SOCKS proxy URL."),
            ("device", "string", False, "", "Playwright device name."),
            ("viewport", "string", False, "", "Viewport as WIDTHxHEIGHT."),
            ("locale", "string", False, "", "Browser locale, for example en-GB."),
            ("timezone", "string", False, "", "IANA timezone."),
            ("geolocation", "string", False, "", "Latitude and longitude as LAT,LON."),
            ("user_agent", "string", False, "", "Custom user agent."),
            ("permissions", "string", False, "", "Comma-separated browser permissions."),
            (
                "webmcp",
                "boolean",
                False,
                False,
                "Launch Chrome with WebMCP on, for webmcp tools; exposes document.modelContext, "
                "which stock Chrome lacks.",
            ),
            ("session", "string", False, "default", "Named Patchright browser session."),
        ],
    },
    "patchright_attach": {
        "description": "CLI command: attach Attach the named session to an existing Chrome CDP endpoint.",
        "params": [
            ("cdp_url", "string", True, None, "Chrome DevTools Protocol endpoint URL."),
            ("headless", "boolean", False, True, "Treat attached browser as headless."),
            (
                "context",
                "string",
                False,
                "new",
                "Browser context mode. Use 'new' for a fresh isolated context or 'host' to reuse the host browser context.",
            ),
            ("cdp_timeout", "number", False, 30000, "CDP connection timeout in milliseconds."),
            ("session", "string", False, "default", "Named Patchright browser session."),
        ],
    },
    "patchright_goto": {
        "description": "CLI command: goto Navigate the current page to a URL.",
        "params": [
            ("url", "string", True, None, "Destination URL."),
            ("session", "string", False, "default", "Named Patchright browser session."),
        ],
    },
    "patchright_click": {
        "description": "CLI command: click Click an element reference.",
        "params": [
            ("ref", "string", True, None, "Snapshot element reference."),
            ("button", "string", False, "left", "Mouse button: left, right or middle."),
            ("modifiers", "string", False, "", "Comma-separated modifiers such as Alt,Shift."),
            (
                "scroll",
                "string",
                False,
                "auto",
                "auto: scroll the element into view; none: fail if the element is off-screen.",
            ),
            ("session", "string", False, "default", "Named Patchright browser session."),
        ],
    },
    "patchright_dblclick": {
        "description": "CLI command: dblclick Double-click an element reference.",
        "params": [
            ("ref", "string", True, None, "Snapshot element reference."),
            ("button", "string", False, "left", "Mouse button: left, right or middle."),
            ("modifiers", "string", False, "", "Comma-separated modifiers."),
            ("session", "string", False, "default", "Named Patchright browser session."),
        ],
    },
    "patchright_fill": {
        "description": "CLI command: fill Replace the value of an input element.",
        "params": [
            ("ref", "string", True, None, "Snapshot element reference."),
            ("value", "string", True, None, "Value to fill."),
            ("submit", "boolean", False, False, "Press Enter after filling, and wait for the page it leads to."),
            ("session", "string", False, "default", "Named Patchright browser session."),
        ],
    },
    "patchright_type": {
        "description": "CLI command: type Type text through the keyboard.",
        "params": [
            ("text", "string", True, None, "Text to type."),
            ("submit", "boolean", False, False, "Press Enter afterward, and wait for the page it leads to."),
            ("session", "string", False, "default", "Named Patchright browser session."),
        ],
    },
    "patchright_hover": {
        "description": "CLI command: hover Hover an element.",
        "params": [
            ("ref", "string", True, None, "Snapshot element reference."),
            (
                "scroll",
                "string",
                False,
                "auto",
                "auto: scroll the element into view; none: fail if the element is off-screen.",
            ),
            ("session", "string", False, "default", "Named Patchright browser session."),
        ],
    },
    "patchright_check": {
        "description": "CLI command: check Check a checkbox or radio element.",
        "params": [
            ("ref", "string", True, None, "Snapshot element reference."),
            (
                "scroll",
                "string",
                False,
                "auto",
                "auto: scroll the element into view; none: fail if the element is off-screen.",
            ),
            ("session", "string", False, "default", "Named Patchright browser session."),
        ],
    },
    "patchright_uncheck": {
        "description": "CLI command: uncheck Uncheck a checkbox or radio element.",
        "params": [
            ("ref", "string", True, None, "Snapshot element reference."),
            ("session", "string", False, "default", "Named Patchright browser session."),
        ],
    },
    "patchright_scroll_to": {
        "description": "CLI command: scroll-to Scroll an element into view.",
        "params": [
            ("ref", "string", True, None, "Snapshot element reference."),
            ("session", "string", False, "default", "Named Patchright browser session."),
        ],
    },
    "patchright_generate_locator": {
        "description": "CLI command: generate-locator Generate a Playwright locator for an element reference.",
        "params": [
            ("ref", "string", True, None, "Snapshot element reference."),
            ("session", "string", False, "default", "Named Patchright browser session."),
        ],
    },
    "patchright_select": {
        "description": "CLI command: select Select an option from a dropdown.",
        "params": [
            ("ref", "string", True, None, "Snapshot element reference."),
            ("value", "string", True, None, "Option value."),
            ("session", "string", False, "default", "Named Patchright browser session."),
        ],
    },
    "patchright_snapshot": {
        "description": "CLI command: snapshot Capture an accessibility snapshot and refresh element references.",
        "params": [
            ("ref", "string", False, "", "Optional element reference for a subtree."),
            ("selector", "string", False, "", "Optional CSS selector of the one element to print; not with ref."),
            ("filename", "string", False, "", "Optional output file."),
            ("depth", "number", False, 0, "Maximum snapshot depth; zero means unlimited."),
            ("interactive", "boolean", False, False, "Return interactive elements only."),
            ("boxes", "boolean", False, False, "Include bounding boxes."),
            ("session", "string", False, "default", "Named Patchright browser session."),
        ],
    },
    "patchright_eval": {
        "description": "CLI command: eval Evaluate JavaScript in the page.",
        "params": [
            ("code", "string", True, None, "JavaScript source."),
            ("ref", "string", False, "", "Optional element reference."),
            ("session", "string", False, "default", "Named Patchright browser session."),
        ],
    },
    "patchright_run_code": {
        "description": "CLI command: run-code Run JavaScript in the page and return its value. To get a value returned from the code, a return statement must be added",
        "params": [
            ("code", "string", True, None, "JavaScript source."),
            ("session", "string", False, "default", "Named Patchright browser session."),
        ],
    },
    "patchright_html": {
        "description": "CLI command: html Print the page HTML, or one element's outerHTML.",
        "params": [
            ("ref", "string", False, "", "Optional element reference."),
            ("selector", "string", False, "", "Optional CSS selector of the one element to print."),
            ("include_shadow", "boolean", False, False, "Include open shadow roots; closed ones never are."),
            ("filename", "string", False, "", "Save the whole HTML to this file instead of printing it."),
            ("max_chars", "number", False, 8000, "Cut printed HTML after this many characters; zero is no limit."),
            ("session", "string", False, "default", "Named Patchright browser session."),
        ],
    },
    "patchright_text": {
        "description": "CLI command: text Get text content from an element reference or selector.",
        "params": [
            ("target", "string", True, None, "Element reference or CSS selector."),
            ("session", "string", False, "default", "Named Patchright browser session."),
        ],
    },
    "patchright_screenshot": {
        "description": "CLI command: screenshot Save a page or element screenshot and return the saved path.",
        "params": [
            ("ref", "string", False, "", "Optional element reference."),
            ("full_page", "boolean", False, False, "Capture the full scrollable page."),
            ("filename", "string", False, "", "Output PNG path."),
            ("hires", "boolean", False, False, "Capture at device pixel ratio."),
            ("session", "string", False, "default", "Named Patchright browser session."),
        ],
    },
    "patchright_drag": {
        "description": "CLI command: drag Drag one element reference onto another.",
        "params": [
            ("from_ref", "string", True, None, "Source reference."),
            ("to_ref", "string", True, None, "Target reference."),
            (
                "scroll",
                "string",
                False,
                "auto",
                "auto: scroll the element into view; none: fail if the element is off-screen.",
            ),
            ("session", "string", False, "default", "Named Patchright browser session."),
        ],
    },
    "patchright_drop": {
        "description": "CLI command: drop Drop a file or data payload onto an element. Fails when the target does not "
        "accept drops (its dragover handler must call preventDefault()).",
        "params": [
            ("ref", "string", True, None, "Target element reference."),
            ("path", "string", False, "", "File path."),
            ("data", "string", False, "", "Data payload formatted as MIME=value."),
            ("session", "string", False, "default", "Named Patchright browser session."),
        ],
    },
    "patchright_close": {
        "description": "CLI command: close Close the named browser session.",
        "params": [("session", "string", False, "default", "Named Patchright browser session.")],
    },
    "patchright_detach": {
        "description": "CLI command: detach Detach an externally attached browser without closing it.",
        "params": [("session", "string", False, "default", "Named Patchright browser session.")],
    },
    "patchright_go_back": {
        "description": "CLI command: go-back Navigate backward.",
        "params": [("session", "string", False, "default", "Named Patchright browser session.")],
    },
    "patchright_go_forward": {
        "description": "CLI command: go-forward Navigate forward.",
        "params": [("session", "string", False, "default", "Named Patchright browser session.")],
    },
    "patchright_reload": {
        "description": "CLI command: reload Reload the page.",
        "params": [("session", "string", False, "default", "Named Patchright browser session.")],
    },
    "patchright_url": {
        "description": "CLI command: url Return the current page URL.",
        "params": [("session", "string", False, "default", "Named Patchright browser session.")],
    },
    "patchright_title": {
        "description": "CLI command: title Return the current page title.",
        "params": [("session", "string", False, "default", "Named Patchright browser session.")],
    },
    "patchright_tab_list": {
        "description": "CLI command: tab-list List browser tabs.",
        "params": [("session", "string", False, "default", "Named Patchright browser session.")],
    },
    "patchright_dialog_dismiss": {
        "description": "CLI command: dialog-dismiss Dismiss the next browser dialog.",
        "params": [("session", "string", False, "default", "Named Patchright browser session.")],
    },
    "patchright_cookie_clear": {
        "description": "CLI command: cookie-clear Clear all cookies, or only those of one domain.",
        "params": [
            ("domain", "string", False, "", "Exact cookie domain, or /regex/; empty clears every cookie."),
            ("session", "string", False, "default", "Named Patchright browser session."),
        ],
    },
    "patchright_localstorage_list": {
        "description": "CLI command: localstorage-list List localStorage.",
        "params": [("session", "string", False, "default", "Named Patchright browser session.")],
    },
    "patchright_localstorage_clear": {
        "description": "CLI command: localstorage-clear Clear localStorage.",
        "params": [("session", "string", False, "default", "Named Patchright browser session.")],
    },
    "patchright_sessionstorage_list": {
        "description": "CLI command: sessionstorage-list List sessionStorage.",
        "params": [("session", "string", False, "default", "Named Patchright browser session.")],
    },
    "patchright_sessionstorage_clear": {
        "description": "CLI command: sessionstorage-clear Clear sessionStorage.",
        "params": [("session", "string", False, "default", "Named Patchright browser session.")],
    },
    "patchright_route_list": {
        "description": "CLI command: route-list List active request routes.",
        "params": [("session", "string", False, "default", "Named Patchright browser session.")],
    },
    "patchright_tracing_start": {
        "description": "CLI command: tracing-start Start Playwright tracing.",
        "params": [("session", "string", False, "default", "Named Patchright browser session.")],
    },
    "patchright_debugger_pause": {
        "description": "CLI command: debugger-pause Pause before the next page action, navigation or eval (snapshot and other reads run through); that command replies at once and is held.",
        "params": [("session", "string", False, "default", "Named Patchright browser session.")],
    },
    "patchright_debugger_step": {
        "description": "CLI command: debugger-step Run the paused call and pause before the next one; returns the held command's result.",
        "params": [("session", "string", False, "default", "Named Patchright browser session.")],
    },
    "patchright_debugger_resume": {
        "description": "CLI command: debugger-resume Let the held command finish and return its result, or cancel a pause nothing has hit.",
        "params": [("session", "string", False, "default", "Named Patchright browser session.")],
    },
    "patchright_debugger_status": {
        "description": "CLI command: debugger-status Show the debugger state: off, armed, or the paused call and held command.",
        "params": [("session", "string", False, "default", "Named Patchright browser session.")],
    },
    "patchright_video_start": {
        "description": "CLI command: video-start Start video recording.",
        "params": [
            (
                "fps",
                "number",
                False,
                25,
                "Frame rate of the real-time video, 1-60.",
            ),
            ("session", "string", False, "default", "Named Patchright browser session."),
        ],
    },
    "patchright_list_sessions": {
        "description": "CLI command: list List Patchright sessions.",
        "params": [],
    },
    "patchright_close_all": {
        "description": "CLI command: close-all Close every Patchright browser session.",
        "params": [],
    },
    "patchright_kill_all": {
        "description": "CLI command: kill-all Close every Patchright browser session and stop the daemon.",
        "params": [],
    },
    "patchright_delete_data": {
        "description": "CLI command: delete-data Delete the named session's persistent browser profile.",
        "params": [("session", "string", False, "default", "Named Patchright browser session.")],
    },
    "patchright_press": {
        "description": "CLI command: press Press a keyboard key, and wait for the page it leads to.",
        "params": [
            ("key", "string", True, None, "Playwright key name or character."),
            ("session", "string", False, "default", "Named Patchright browser session."),
        ],
    },
    "patchright_keydown": {
        "description": "CLI command: keydown Hold a keyboard key down.",
        "params": [
            ("key", "string", True, None, "Playwright key name or character."),
            ("session", "string", False, "default", "Named Patchright browser session."),
        ],
    },
    "patchright_keyup": {
        "description": "CLI command: keyup Release a keyboard key.",
        "params": [
            ("key", "string", True, None, "Playwright key name or character."),
            ("session", "string", False, "default", "Named Patchright browser session."),
        ],
    },
    "patchright_mousemove": {
        "description": "CLI command: mousemove Move the mouse to coordinates.",
        "params": [
            ("x", "number", True, None, "X coordinate."),
            ("y", "number", True, None, "Y coordinate."),
            ("session", "string", False, "default", "Named Patchright browser session."),
        ],
    },
    "patchright_mousewheel": {
        "description": "CLI command: mousewheel Scroll the mouse wheel by deltas.",
        "params": [
            ("x", "number", True, None, "Horizontal delta."),
            ("y", "number", True, None, "Vertical delta."),
            ("session", "string", False, "default", "Named Patchright browser session."),
        ],
    },
    "patchright_scroll": {
        "description": "CLI command: scroll Scroll the page by pixel deltas.",
        "params": [
            ("x", "number", True, None, "Horizontal delta."),
            ("y", "number", True, None, "Vertical delta."),
            ("session", "string", False, "default", "Named Patchright browser session."),
        ],
    },
    "patchright_mousedown": {
        "description": "CLI command: mousedown Press a mouse button.",
        "params": [
            ("button", "string", False, "left", "Mouse button: left, right or middle."),
            ("session", "string", False, "default", "Named Patchright browser session."),
        ],
    },
    "patchright_mouseup": {
        "description": "CLI command: mouseup Release a mouse button.",
        "params": [
            ("button", "string", False, "left", "Mouse button: left, right or middle."),
            ("session", "string", False, "default", "Named Patchright browser session."),
        ],
    },
    "patchright_wait": {
        "description": "CLI command: wait Wait for a duration or until the URL matches a glob.",
        "params": [
            ("milliseconds", "number", False, 0, "Duration in milliseconds; use zero when waiting for a URL."),
            ("url_pattern", "string", False, "", "Optional URL glob such as **/dashboard."),
            ("session", "string", False, "default", "Named Patchright browser session."),
        ],
    },
    "patchright_wait_for": {
        "description": "CLI command: wait-for Wait for an element to reach a state.",
        "params": [
            ("ref", "string", True, None, "Element reference."),
            ("state", "string", False, "visible", "attached, detached, visible or hidden."),
            ("session", "string", False, "default", "Named Patchright browser session."),
        ],
    },
    "patchright_tab_new": {
        "description": "CLI command: tab-new Open a new browser tab.",
        "params": [
            ("url", "string", False, "", "Optional initial URL."),
            ("session", "string", False, "default", "Named Patchright browser session."),
        ],
    },
    "patchright_tab_close": {
        "description": "CLI command: tab-close Close a tab by index; omit index for the current tab.",
        "params": [
            ("index", "number", False, -1, "Zero-based tab index; -1 closes the current tab."),
            ("session", "string", False, "default", "Named Patchright browser session."),
        ],
    },
    "patchright_tab_select": {
        "description": "CLI command: tab-select Select a browser tab by index.",
        "params": [
            ("index", "number", True, None, "Zero-based tab index."),
            ("session", "string", False, "default", "Named Patchright browser session."),
        ],
    },
    "patchright_dialog_accept": {
        "description": "CLI command: dialog-accept Accept the next dialog, optionally supplying prompt text.",
        "params": [
            ("text", "string", False, "", "Optional prompt response."),
            ("session", "string", False, "default", "Named Patchright browser session."),
        ],
    },
    "patchright_upload": {
        "description": "CLI command: upload Upload a file to a file input.",
        "params": [
            ("path", "string", True, None, "File path."),
            ("ref", "string", False, "", "Optional target element reference."),
            ("session", "string", False, "default", "Named Patchright browser session."),
        ],
    },
    "patchright_resize": {
        "description": "CLI command: resize Resize the browser viewport.",
        "params": [
            ("width", "number", True, None, "Viewport width."),
            ("height", "number", True, None, "Viewport height."),
            ("session", "string", False, "default", "Named Patchright browser session."),
        ],
    },
    "patchright_set_color_scheme": {
        "description": "CLI command: set-color-scheme Emulate the prefers-color-scheme media feature on every tab of the session.",
        "params": [
            ("value", "string", True, None, "Dark, light or no-preference."),
            ("session", "string", False, "default", "Named Patchright browser session."),
        ],
    },
    "patchright_clear_color_scheme": {
        "description": "CLI command: clear-color-scheme Stop emulating the prefers-color-scheme media feature.",
        "params": [("session", "string", False, "default", "Named Patchright browser session.")],
    },
    "patchright_set_reduced_motion": {
        "description": "CLI command: set-reduced-motion Emulate the prefers-reduced-motion media feature on every tab of the session.",
        "params": [
            ("value", "string", True, None, "Reduce or no-preference."),
            ("session", "string", False, "default", "Named Patchright browser session."),
        ],
    },
    "patchright_clear_reduced_motion": {
        "description": "CLI command: clear-reduced-motion Stop emulating the prefers-reduced-motion media feature.",
        "params": [("session", "string", False, "default", "Named Patchright browser session.")],
    },
    "patchright_set_forced_colors": {
        "description": "CLI command: set-forced-colors Emulate the forced-colors media feature on every tab of the session.",
        "params": [
            ("value", "string", True, None, "Active or none."),
            ("session", "string", False, "default", "Named Patchright browser session."),
        ],
    },
    "patchright_clear_forced_colors": {
        "description": "CLI command: clear-forced-colors Stop emulating the forced-colors media feature.",
        "params": [("session", "string", False, "default", "Named Patchright browser session.")],
    },
    "patchright_set_contrast": {
        "description": "CLI command: set-contrast Emulate the prefers-contrast media feature on every tab of the session.",
        "params": [
            ("value", "string", True, None, "More or no-preference."),
            ("session", "string", False, "default", "Named Patchright browser session."),
        ],
    },
    "patchright_clear_contrast": {
        "description": "CLI command: clear-contrast Stop emulating the prefers-contrast media feature.",
        "params": [("session", "string", False, "default", "Named Patchright browser session.")],
    },
    "patchright_set_media": {
        "description": "CLI command: set-media Emulate the CSS media type on every tab of the session.",
        "params": [
            ("value", "string", True, None, "Screen or print."),
            ("session", "string", False, "default", "Named Patchright browser session."),
        ],
    },
    "patchright_clear_media": {
        "description": "CLI command: clear-media Stop emulating the CSS media type.",
        "params": [("session", "string", False, "default", "Named Patchright browser session.")],
    },
    "patchright_state_save": {
        "description": "CLI command: state-save Save cookies and storage state.",
        "params": [
            ("path", "string", False, "", "Output JSON path."),
            ("session", "string", False, "default", "Named Patchright browser session."),
        ],
    },
    "patchright_state_load": {
        "description": "CLI command: state-load Load cookies and storage state.",
        "params": [
            ("path", "string", True, None, "Input JSON path."),
            ("session", "string", False, "default", "Named Patchright browser session."),
        ],
    },
    "patchright_cookie_list": {
        "description": "CLI command: cookie-list List cookies, optionally filtering by domain and path.",
        "params": [
            ("domain", "string", False, "", "Cookie domain filter."),
            ("path", "string", False, "", "Cookie path filter."),
            ("session", "string", False, "default", "Named Patchright browser session."),
        ],
    },
    "patchright_cookie_get": {
        "description": "CLI command: cookie-get Get cookies by name.",
        "params": [
            ("name", "string", True, None, "Cookie name."),
            ("session", "string", False, "default", "Named Patchright browser session."),
        ],
    },
    "patchright_cookie_delete": {
        "description": "CLI command: cookie-delete Delete a cookie by name, on every domain or one.",
        "params": [
            ("name", "string", True, None, "Cookie name."),
            ("domain", "string", False, "", "Exact cookie domain, or /regex/; empty deletes it on every domain."),
            ("session", "string", False, "default", "Named Patchright browser session."),
        ],
    },
    "patchright_cookie_set": {
        "description": "CLI command: cookie-set Create or replace a cookie.",
        "params": [
            ("name", "string", True, None, "Cookie name."),
            ("value", "string", True, None, "Cookie value."),
            ("domain", "string", False, "", "Cookie domain."),
            ("path", "string", False, "/", "Cookie path."),
            ("expires", "number", False, 0, "Unix expiry timestamp; zero means session cookie."),
            ("http_only", "boolean", False, False, "Mark HttpOnly."),
            ("secure", "boolean", False, False, "Mark Secure."),
            ("same_site", "string", False, "Lax", "SameSite policy: Strict, Lax or None."),
            ("session", "string", False, "default", "Named Patchright browser session."),
        ],
    },
    "patchright_cookie_import": {
        "description": "CLI command: cookie-import Import cookies from a JSON file.",
        "params": [
            ("path", "string", True, None, "Input JSON path."),
            ("session", "string", False, "default", "Named Patchright browser session."),
        ],
    },
    "patchright_cookie_export": {
        "description": "CLI command: cookie-export Export cookies to a JSON file.",
        "params": [
            ("path", "string", False, "", "Output JSON path."),
            ("session", "string", False, "default", "Named Patchright browser session."),
        ],
    },
    "patchright_passkey_list": {
        "description": "CLI command: passkey-list List the session's virtual WebAuthn passkeys (installs the virtual authenticator).",
        "params": [
            ("rp_id", "string", False, "", "Relying party id filter."),
            ("id", "string", False, "", "Base64url credential id filter."),
            ("session", "string", False, "default", "Named Patchright browser session."),
        ],
    },
    "patchright_passkey_add": {
        "description": "CLI command: passkey-add Seed a virtual WebAuthn passkey for a relying party.",
        "params": [
            ("rp_id", "string", True, None, "Relying party id, typically the site's domain."),
            ("id", "string", False, "", "Base64url credential id; generated when empty."),
            ("user_handle", "string", False, "", "Base64url user handle; generated when empty."),
            ("private_key", "string", False, "", "Base64url PKCS#8 private key; requires public_key."),
            ("public_key", "string", False, "", "Base64url SPKI public key; requires private_key."),
            ("sign_count", "number", False, 0, "Initial signature counter."),
            ("session", "string", False, "default", "Named Patchright browser session."),
        ],
    },
    "patchright_passkey_delete": {
        "description": "CLI command: passkey-delete Delete a virtual passkey by credential id.",
        "params": [
            ("id", "string", True, None, "Base64url credential id."),
            ("session", "string", False, "default", "Named Patchright browser session."),
        ],
    },
    "patchright_passkey_clear": {
        "description": "CLI command: passkey-clear Delete all virtual passkeys, optionally for one relying party.",
        "params": [
            ("rp_id", "string", False, "", "Relying party id filter."),
            ("session", "string", False, "default", "Named Patchright browser session."),
        ],
    },
    "patchright_passkey_export": {
        "description": "CLI command: passkey-export Export virtual passkeys, including private keys, to a JSON file.",
        "params": [
            ("path", "string", False, "", "Output JSON path."),
            ("rp_id", "string", False, "", "Relying party id filter."),
            ("session", "string", False, "default", "Named Patchright browser session."),
        ],
    },
    "patchright_passkey_import": {
        "description": "CLI command: passkey-import Seed virtual passkeys from a passkey-export JSON file.",
        "params": [
            ("path", "string", True, None, "Input JSON path."),
            ("session", "string", False, "default", "Named Patchright browser session."),
        ],
    },
    "patchright_localstorage_get": {
        "description": "CLI command: localstorage-get Get a localStorage item.",
        "params": [
            ("key", "string", True, None, "Storage key."),
            ("session", "string", False, "default", "Named Patchright browser session."),
        ],
    },
    "patchright_localstorage_set": {
        "description": "CLI command: localstorage-set Set a localStorage item.",
        "params": [
            ("key", "string", True, None, "Storage key."),
            ("value", "string", True, None, "Storage value."),
            ("session", "string", False, "default", "Named Patchright browser session."),
        ],
    },
    "patchright_localstorage_delete": {
        "description": "CLI command: localstorage-delete Delete a localStorage item.",
        "params": [
            ("key", "string", True, None, "Storage key."),
            ("session", "string", False, "default", "Named Patchright browser session."),
        ],
    },
    "patchright_sessionstorage_get": {
        "description": "CLI command: sessionstorage-get Get a sessionStorage item.",
        "params": [
            ("key", "string", True, None, "Storage key."),
            ("session", "string", False, "default", "Named Patchright browser session."),
        ],
    },
    "patchright_sessionstorage_set": {
        "description": "CLI command: sessionstorage-set Set a sessionStorage item.",
        "params": [
            ("key", "string", True, None, "Storage key."),
            ("value", "string", True, None, "Storage value."),
            ("session", "string", False, "default", "Named Patchright browser session."),
        ],
    },
    "patchright_sessionstorage_delete": {
        "description": "CLI command: sessionstorage-delete Delete a sessionStorage item.",
        "params": [
            ("key", "string", True, None, "Storage key."),
            ("session", "string", False, "default", "Named Patchright browser session."),
        ],
    },
    "patchright_grant_permissions": {
        "description": "CLI command: grant-permissions Grant browser permissions.",
        "params": [
            ("permissions", "string", True, None, "Comma-separated permissions."),
            ("origin", "string", False, "", "Optional origin URL."),
            ("session", "string", False, "default", "Named Patchright browser session."),
        ],
    },
    "patchright_route": {
        "description": "CLI command: route Mock requests matching a URL glob.",
        "params": [
            ("pattern", "string", True, None, "URL glob pattern."),
            ("status", "number", False, 200, "Response status."),
            ("body_b64", "string", False, "", "Optional base64 response body."),
            ("content_type", "string", False, "", "Optional Content-Type."),
            ("header", "string", False, "", "Optional header of the mock response as Name:Value."),
            (
                "remove_header",
                "string",
                False,
                "",
                "Optional name to drop from the header given in `header`, any case.",
            ),
            ("session", "string", False, "default", "Named Patchright browser session."),
        ],
    },
    "patchright_unroute": {
        "description": "CLI command: unroute Remove one matching route, or all routes when no pattern is supplied.",
        "params": [
            ("pattern", "string", False, "", "Optional URL glob."),
            ("session", "string", False, "default", "Named Patchright browser session."),
        ],
    },
    "patchright_network_state_set": {
        "description": "CLI command: network-state-set Set browser networking online or offline.",
        "params": [
            ("state", "string", True, None, "online or offline."),
            ("session", "string", False, "default", "Named Patchright browser session."),
        ],
    },
    "patchright_tracing_stop": {
        "description": "CLI command: tracing-stop Stop tracing and save the trace archive.",
        "params": [("session", "string", False, "default", "Named Patchright browser session.")],
    },
    "patchright_video_stop": {
        "description": "CLI command: video-stop Stop recording and save video or frames.",
        "params": [
            ("filename", "string", False, "", "Output path."),
            ("session", "string", False, "default", "Named Patchright browser session."),
        ],
    },
    "patchright_video_chapter": {
        "description": "CLI command: video-chapter Add a chapter marker to the active video.",
        "params": [
            ("title", "string", True, None, "Chapter title."),
            ("session", "string", False, "default", "Named Patchright browser session."),
        ],
    },
    "patchright_pdf": {
        "description": "CLI command: pdf Save the current page as PDF.",
        "params": [
            ("filename", "string", False, "", "Output PDF path."),
            ("session", "string", False, "default", "Named Patchright browser session."),
        ],
    },
    "patchright_console": {
        "description": "CLI command: console Return captured browser console messages. The first call starts "
        "session-wide CDP capture, which pages can detect; messages from before it are unavailable.",
        "params": [
            (
                "level",
                "string",
                False,
                None,
                "Level to filter by, e.g. error, warning, info or log; empty for every level.",
            ),
            ("clear", "boolean", False, False, "Clear messages after reading."),
            ("session", "string", False, "default", "Named Patchright browser session."),
        ],
    },
    "patchright_network": {
        "description": "CLI command: network Return captured network requests.",
        "params": [
            ("include_static", "boolean", False, False, "Include static resources."),
            ("clear", "boolean", False, False, "Clear entries after reading."),
            ("session", "string", False, "default", "Named Patchright browser session."),
        ],
    },
    "patchright_requests": {
        "description": "CLI command: requests Alias for returning captured network requests.",
        "params": [
            ("include_static", "boolean", False, False, "Include static resources."),
            ("clear", "boolean", False, False, "Clear entries after reading."),
            ("session", "string", False, "default", "Named Patchright browser session."),
        ],
    },
    "patchright_request": {
        "description": "CLI command: request Return full details for one captured network request.",
        "params": [
            ("id", "number", True, None, "Request ID."),
            ("include_body", "boolean", False, False, "Include response body."),
            ("session", "string", False, "default", "Named Patchright browser session."),
        ],
    },
    "patchright_pick_locator": {
        "description": (
            "CLI command: pick-locator Wait for a person to click an element in the headed browser and return "
            "its locator, plus its snapshot ref when one matches. Page-detectable: Playwright's recorder stays in "
            "every page of the session (window.playwright, __pw_* globals) until it closes, so it runs only with "
            "detectable=true."
        ),
        "params": [
            ("detectable", "boolean", False, False, "Required to pick: accept the page-visible recorder traces."),
            ("wait", "number", False, 60, "Seconds to wait for the click before cancelling."),
            ("cancel", "boolean", False, False, "Cancel the pick-locator waiting on this tab instead."),
            ("session", "string", False, "default", "Named Patchright browser session."),
        ],
    },
    "patchright_highlight": {
        "description": "CLI command: highlight Show, style or hide a page highlight overlay. The page can detect the "
        "overlay while it is shown; hiding the last highlight removes it.",
        "params": [
            ("ref", "string", False, "", "Element reference; optional with hide=true, which then clears all."),
            ("style", "string", False, "", "Optional CSS style."),
            ("hide", "boolean", False, False, "Hide the highlight of ref, or every highlight without a ref."),
            ("session", "string", False, "default", "Named Patchright browser session."),
        ],
    },
    "patchright_show": {
        "description": "CLI command: show Start or report the Patchright session dashboard.",
        "params": [
            ("port", "number", False, 9322, "Dashboard port."),
            ("annotate", "boolean", False, False, "Enable human page annotation."),
            ("session", "string", False, "default", "Named Patchright browser session."),
        ],
    },
    "patchright_codegen": {
        "description": "CLI command: codegen Start recording interactions for script generation.",
        "params": [("session", "string", False, "default", "Named Patchright browser session.")],
    },
    "patchright_codegen_stop": {
        "description": "CLI command: codegen-stop Stop code generation and save the script.",
        "params": [
            ("filename", "string", False, "", "Optional output script path."),
            ("session", "string", False, "default", "Named Patchright browser session."),
        ],
    },
    "patchright_find": {
        "description": "CLI command: find Search the latest snapshot for matching elements.",
        "params": [
            ("text", "string", False, "", "Text, or a regular expression when regex is true; omit with role."),
            ("regex", "boolean", False, False, "Treat text as a regular expression."),
            ("all", "boolean", False, False, "Include non-interactive matches."),
            ("limit", "number", False, 20, "Maximum number of matches."),
            ("role", "string", False, "", "Find by ARIA role instead of text, e.g. button."),
            ("name", "string", False, "", "With role: accessible name, substring or /regex/i."),
            (
                "description",
                "string",
                False,
                "",
                "With role: accessible description (aria-describedby, aria-description, title), substring or /regex/i.",
            ),
            ("exact", "boolean", False, False, "With role: name and description match whole and case-sensitive."),
            ("session", "string", False, "default", "Named Patchright browser session."),
        ],
    },
    "patchright_video_show_actions": {
        "description": "CLI command: video-show-actions Annotate subsequent actions in the recording.",
        "params": [
            ("duration", "number", False, 600, "Callout duration in milliseconds."),
            ("position", "string", False, "top-right", "Callout position, for example top-right or bottom-left."),
            ("session", "string", False, "default", "Named Patchright browser session."),
        ],
    },
    "patchright_video_hide_actions": {
        "description": "CLI command: video-hide-actions Stop annotating actions.",
        "params": [("session", "string", False, "default", "Named Patchright browser session.")],
    },
    "patchright_profile_list": {
        "description": "CLI command: profile-list List profiles, their size and which session uses them.",
        "params": [],
    },
    "patchright_profile_delete": {
        "description": "CLI command: profile-delete Delete a named profile.",
        "params": [("name", "string", True, None, "Profile name.")],
    },
    "patchright_webmcp_list": {
        "description": "CLI command: webmcp-list List the WebMCP tools the page registers (page-provided, untrusted).",
        "params": [("session", "string", False, "default", "Named Patchright browser session.")],
    },
    "patchright_webmcp_call": {
        "description": "CLI command: webmcp-call Call a WebMCP tool the page registers. Output is page-provided and untrusted.",
        "params": [
            ("name", "string", True, None, "Tool name, as listed by webmcp-list."),
            ("params", "string", False, "", "Tool input as a JSON object (default: {})."),
            ("session", "string", False, "default", "Named Patchright browser session."),
        ],
    },
    "patchright_install_skills": {
        "description": "CLI command: install Install Patchright CLI skill files into detected agent directories.",
        "params": [],
    },
}

LONG_TIMEOUT_TOOLS = {
    "patchright_open",
    "patchright_attach",
    "patchright_goto",
    "patchright_wait_for",
    "patchright_screenshot",
    "patchright_pdf",
}


def _validate_session(session: str) -> None:
    if not SAFE_NAME.fullmatch(session):
        raise ValueError("Invalid session name")


def _validate_cli_path(path: str, *, required: bool = False) -> None:
    if not path:
        if required:
            raise ValueError("Path is required")
        return
    if UNRESTRICTED_FILESYSTEM:
        return
    p = Path(path)
    if not p.is_absolute():
        raise ValueError("Path must be absolute")
    try:
        resolved = p.resolve(strict=False)
    except OSError as exc:
        raise ValueError(f"Invalid path: {exc}") from exc
    if resolved == MCP_ROOT or MCP_ROOT not in resolved.parents:
        raise ValueError(f"Path must be beneath the MCP server working directory: {MCP_ROOT}")


def _validate_url(url: str, schemes: tuple[str, ...] = ("http", "https")) -> None:
    """Keep the browser off file://, chrome:// and the like, which reach past MCP_ROOT."""
    if not url or url == "about:blank":
        return
    scheme = urlparse(url).scheme.lower()
    if scheme in schemes or (scheme == "file" and UNRESTRICTED_FILESYSTEM):
        return
    raise ValueError(f"URL scheme must be one of: {', '.join(schemes)}")


class _V(str):
    """A value from the MCP client. `_run_patchright` passes these after `--`,
    so a value such as `--file=/etc/passwd` stays data and never becomes a CLI option."""

    def __new__(cls, value: Any) -> "_V":
        return super().__new__(cls, str(value))


def _split_values(args: list[str]) -> list[str]:
    """Move client values after `--`, keeping their order and the order of our own flags."""
    values = [a for a in args if isinstance(a, _V)]
    flags = [a for a in args if not isinstance(a, _V)]
    return [*flags, "--", *values] if values else flags


@functools.cache
def _empty_config() -> str:
    """A CLI config file only this server can write.

    The CLI runs from OUTPUT_ROOT and would otherwise load
    `.patchright-cli/config.json` from there, a path clients can write to
    through state-save or cookie-export.
    """
    path = Path(tempfile.mkdtemp(prefix="patchright-mcp-")) / "config.json"
    path.write_text("{}", encoding="utf-8")
    return str(path)


def _block_networks_args() -> list[str]:
    return [] if BLOCK_NETWORKS == "none" else [f"--block-networks={BLOCK_NETWORKS}"]


def _web_only_args() -> list[str]:
    """Tell the daemon, on every call, that its own navigations (a link `click`
    follows, `go-back`, `go-forward`) must stay on the web, not only our URL checks.

    Per call rather than per session: a client can drive any session on the
    daemon by name, including one the user opened with the plain CLI.
    """
    return [] if UNRESTRICTED_FILESYSTEM else ["--web-only"]


def _decode_b64(value: str, name: str) -> str:
    if not value:
        return ""
    try:
        return base64.b64decode("".join(value.split()), validate=True).decode()
    except Exception as exc:
        raise ValueError(f"Invalid base64 in {name}: {exc}") from exc


async def _run_patchright(
    args: list[str],
    *,
    session: str | None = "default",
    timeout: float | None = 180,
) -> str:
    if session is not None:
        _validate_session(session)

    OUTPUT_ROOT.mkdir(parents=True, exist_ok=True)

    command = [*CLI, f"--port={DAEMON_PORT}", f"--config={_empty_config()}"]
    if session is not None:
        command.append(f"-s={session}")
    # Flags go before `--`, so the CLI reads this one after the command name.
    command.extend(_split_values([*args, *_web_only_args()]))

    process = await asyncio.create_subprocess_exec(
        *command,
        # The CLI must never read the MCP server's stdin, which is the stdio transport.
        stdin=asyncio.subprocess.DEVNULL,
        cwd=OUTPUT_ROOT,
        # The CLI already writes UTF-8 to a pipe (#60); the pin also overrides an inherited PYTHONIOENCODING,
        # which the CLI would respect, so the bytes always match the decode below.
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )

    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=timeout)
    except TimeoutError:
        message = f"Patchright timed out after {timeout:g}s: {' '.join(command)}"
        print(message, file=sys.stderr, flush=True)
        raise RuntimeError(message) from None
    finally:
        # After a timeout or a cancelled call the CLI still runs, maybe with no limit of its own.
        if process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                process.kill()
            # Shielded: a cancelled MCP request cancels every further await in it.
            with anyio.CancelScope(shield=True):
                await process.wait()

    out = stdout.decode("utf-8", errors="replace")
    err = stderr.decode("utf-8", errors="replace")

    if process.returncode != 0:
        message = (
            f"Patchright failed with exit status {process.returncode}\n"
            f"command: {' '.join(command)}\n"
            f"stdout:\n{out}\n"
            f"stderr:\n{err}"
        )
        # This goes to the MCP server/container logs while the raised exception is
        # also returned to the MCP caller.
        print(message, file=sys.stderr, flush=True)
        raise RuntimeError(message)

    if err.strip():
        print(err, file=sys.stderr, end="" if err.endswith("\n") else "\n", flush=True)

    return out


def _scroll_args(p: dict[str, Any]) -> list[str]:
    """`--scroll=none` when asked for; auto is the CLI default, so it adds nothing."""
    if p["scroll"] not in {"auto", "none"}:
        raise ValueError("scroll must be auto or none")
    return ["--scroll=none"] if p["scroll"] == "none" else []


def _build_args(name: str, p: dict[str, Any]) -> list[str]:
    # Session-management / startup
    if name == "patchright_open":
        args: list[str] = []
        if p["headless"]:
            args.append("--headless")
        if p["persistent"]:
            args.append("--persistent")
        if p["profile"]:
            # Same rule as the CLI: a value with a path separator is a directory,
            # anything else names a profile under ~/.patchright-cli/profiles.
            if "/" in p["profile"] or "\\" in p["profile"]:
                _validate_cli_path(p["profile"])
            elif not SAFE_NAME.fullmatch(p["profile"]):
                raise ValueError("Invalid profile name")
            args.append(f"--profile={p['profile']}")
        for key, flag in [
            ("proxy", "proxy"),
            ("device", "device"),
            ("viewport", "viewport-size"),
            ("locale", "locale"),
            ("timezone", "timezone"),
            ("geolocation", "geolocation"),
            ("user_agent", "user-agent"),
            ("permissions", "grant-permissions"),
        ]:
            if p[key]:
                args.append(f"--{flag}={p[key]}")
        # After the command name: the CLI reads a leading unknown flag as the command.
        args.append("open")
        if p["webmcp"]:
            args.append("--webmcp")
        if not p["headless"]:
            # Without it a daemon started headless would open this session headless too.
            args.append("--headed")
        args += _block_networks_args()
        if p["url"]:
            _validate_url(p["url"])
            args.append(_V(p["url"]))
        return args

    if name == "patchright_attach":
        if p["context"] not in {"new", "host"}:
            raise ValueError("context must be 'new' or 'host'")
        _validate_url(p["cdp_url"], ("http", "https", "ws", "wss"))
        args = ["attach"]
        if p["headless"]:
            args.append("--headless")
        args += [f"--cdp={p['cdp_url']}", f"--cdp-timeout={p['cdp_timeout']}", f"--context={p['context']}"]
        args += _block_networks_args()
        return args

    # Straightforward commands
    simple = {
        "patchright_goto": ("goto", ["url"]),
        "patchright_uncheck": ("uncheck", ["ref"]),
        "patchright_scroll_to": ("scroll-to", ["ref"]),
        "patchright_generate_locator": ("generate-locator", ["ref"]),
        "patchright_select": ("select", ["ref", "value"]),
        "patchright_text": ("text", ["target"]),
        "patchright_close": ("close", []),
        "patchright_detach": ("detach", []),
        "patchright_go_back": ("go-back", []),
        "patchright_go_forward": ("go-forward", []),
        "patchright_reload": ("reload", []),
        "patchright_url": ("url", []),
        "patchright_title": ("title", []),
        "patchright_tab_list": ("tab-list", []),
        "patchright_dialog_dismiss": ("dialog-dismiss", []),
        "patchright_cookie_clear": ("cookie-clear", []),
        "patchright_localstorage_list": ("localstorage-list", []),
        "patchright_localstorage_clear": ("localstorage-clear", []),
        "patchright_sessionstorage_list": ("sessionstorage-list", []),
        "patchright_sessionstorage_clear": ("sessionstorage-clear", []),
        "patchright_route_list": ("route-list", []),
        "patchright_tracing_start": ("tracing-start", []),
        "patchright_debugger_pause": ("debugger-pause", []),
        "patchright_debugger_step": ("debugger-step", []),
        "patchright_debugger_resume": ("debugger-resume", []),
        "patchright_debugger_status": ("debugger-status", []),
        "patchright_list_sessions": ("list", []),
        "patchright_close_all": ("close-all", []),
        "patchright_kill_all": ("kill-all", []),
        "patchright_delete_data": ("delete-data", []),
        "patchright_press": ("press", ["key"]),
        "patchright_keydown": ("keydown", ["key"]),
        "patchright_keyup": ("keyup", ["key"]),
        "patchright_mousedown": ("mousedown", ["button"]),
        "patchright_mouseup": ("mouseup", ["button"]),
        "patchright_wait_for": ("wait-for", ["ref"]),
        "patchright_state_load": ("state-load", ["path"]),
        "patchright_cookie_get": ("cookie-get", ["name"]),
        "patchright_cookie_delete": ("cookie-delete", ["name"]),
        "patchright_cookie_import": ("cookie-import", ["path"]),
        "patchright_passkey_delete": ("passkey-delete", ["id"]),
        "patchright_passkey_import": ("passkey-import", ["path"]),
        "patchright_localstorage_get": ("localstorage-get", ["key"]),
        "patchright_localstorage_set": ("localstorage-set", ["key", "value"]),
        "patchright_localstorage_delete": ("localstorage-delete", ["key"]),
        "patchright_sessionstorage_get": ("sessionstorage-get", ["key"]),
        "patchright_sessionstorage_set": ("sessionstorage-set", ["key", "value"]),
        "patchright_sessionstorage_delete": ("sessionstorage-delete", ["key"]),
        "patchright_network_state_set": ("network-state-set", ["state"]),
        "patchright_set_color_scheme": ("set-color-scheme", ["value"]),
        "patchright_clear_color_scheme": ("clear-color-scheme", []),
        "patchright_set_reduced_motion": ("set-reduced-motion", ["value"]),
        "patchright_clear_reduced_motion": ("clear-reduced-motion", []),
        "patchright_set_forced_colors": ("set-forced-colors", ["value"]),
        "patchright_clear_forced_colors": ("clear-forced-colors", []),
        "patchright_set_contrast": ("set-contrast", ["value"]),
        "patchright_clear_contrast": ("clear-contrast", []),
        "patchright_set_media": ("set-media", ["value"]),
        "patchright_clear_media": ("clear-media", []),
        "patchright_tracing_stop": ("tracing-stop", []),
        "patchright_video_chapter": ("video-chapter", ["title"]),
        "patchright_codegen": ("codegen", []),
        "patchright_video_hide_actions": ("video-hide-actions", []),
        "patchright_profile_list": ("profile-list", []),
        "patchright_profile_delete": ("profile-delete", ["name"]),
        "patchright_webmcp_list": ("webmcp-list", []),
    }
    if name in simple:
        cmd, keys = simple[name]
        if name in {"patchright_state_load", "patchright_cookie_import", "patchright_passkey_import"}:
            _validate_cli_path(p["path"], required=True)
        if name == "patchright_goto":
            _validate_url(p["url"])
        args = [cmd, *[_V(p[k]) for k in keys]]
        if name == "patchright_wait_for":
            if p["state"] not in {"attached", "detached", "visible", "hidden"}:
                raise ValueError("state must be attached, detached, visible or hidden")
            args.append(f"--state={p['state']}")
        if name in {"patchright_cookie_clear", "patchright_cookie_delete"} and p["domain"]:
            args.append(f"--domain={p['domain']}")
        return args

    if name in {"patchright_click", "patchright_dblclick"}:
        if p["button"] not in {"left", "right", "middle"}:
            raise ValueError("button must be left, right or middle")
        args = [name.removeprefix("patchright_"), _V(p["ref"]), _V(p["button"])]
        if p["modifiers"]:
            args.append(f"--modifiers={p['modifiers']}")
        if name == "patchright_click":
            args += _scroll_args(p)
        return args

    if name in {"patchright_hover", "patchright_check"}:
        return [name.removeprefix("patchright_"), _V(p["ref"]), *_scroll_args(p)]

    if name == "patchright_drag":
        return ["drag", _V(p["from_ref"]), _V(p["to_ref"]), *_scroll_args(p)]

    if name == "patchright_fill":
        args = ["fill", _V(p["ref"]), _V(p["value"])]
        if p["submit"]:
            args.append("--submit")
        return args

    if name == "patchright_type":
        args = ["type", _V(p["text"])]
        if p["submit"]:
            args.append("--submit")
        return args

    if name == "patchright_webmcp_call":
        args = ["webmcp-call", _V(p["name"])]
        if p["params"]:
            args.append(_V(p["params"]))
        return args

    if name == "patchright_eval":
        args = ["eval", _V(p["code"])]
        if p["ref"]:
            args.append(_V(p["ref"]))
        return args

    if name == "patchright_run_code":
        return ["run-code", _V(p["code"])]

    if name == "patchright_snapshot":
        _validate_cli_path(p["filename"])
        if p["ref"] and p["selector"]:
            raise ValueError("Give either ref or selector, not both")
        args = ["snapshot"]
        if p["ref"]:
            args.append(_V(p["ref"]))
        if p["selector"]:
            args.append(f"--selector={p['selector']}")
        if p["filename"]:
            args.append(f"--filename={p['filename']}")
        if p["depth"] != 0:
            args.append(f"--depth={p['depth']}")
        if p["interactive"]:
            args.append("--interactive")
        if p["boxes"]:
            args.append("--boxes")
        return args

    if name == "patchright_find":
        if p["limit"] < 1:
            raise ValueError("limit must be at least 1")
        if not p["text"] and not p["role"]:
            raise ValueError("Either text or role is required")
        args = ["find", f"--limit={p['limit']}"]
        if p["text"]:
            args.insert(1, _V(p["text"]))
        if p["regex"]:
            args.append("--regex")
        if p["all"]:
            args.append("--all")
        if p["role"]:
            args.append(f"--role={p['role']}")
        for key in ("name", "description"):
            if p[key]:
                args.append(f"--{key}={p[key]}")
        if p["exact"]:
            args.append("--exact")
        return args

    if name == "patchright_html":
        if p["max_chars"] < 0:
            raise ValueError("max_chars must be zero or more")
        if p["filename"]:
            _validate_cli_path(p["filename"])
        args = ["html"]
        if p["ref"]:
            args.append(_V(p["ref"]))
        if p["selector"]:
            args.append(f"--selector={p['selector']}")
        if p["include_shadow"]:
            args.append("--include-shadow")
        if p["filename"]:
            args.append(f"--filename={p['filename']}")
        args.append(f"--max-chars={p['max_chars']}")
        return args

    if name == "patchright_video_start":
        if not 1 <= p["fps"] <= 60:
            raise ValueError("fps must be from 1 to 60")
        return ["video-start", f"--fps={p['fps']}"]

    if name == "patchright_video_show_actions":
        if p["position"] not in CALLOUT_POSITIONS:
            raise ValueError(f"position must be one of {', '.join(sorted(CALLOUT_POSITIONS))}")
        if p["duration"] < 1:
            raise ValueError("duration must be at least 1 millisecond")
        return ["video-show-actions", f"--duration={p['duration']}", f"--position={p['position']}"]

    if name == "patchright_screenshot":
        if p["filename"]:
            _validate_cli_path(p["filename"])
        args = ["screenshot"]
        if p["ref"]:
            args.append(_V(p["ref"]))
        if p["full_page"]:
            args.append("--full-page")
        if p["filename"]:
            args.append(f"--filename={p['filename']}")
        if p["hires"]:
            args.append("--hires")
        return args

    if name == "patchright_drop":
        if not p["path"] and not p["data"]:
            raise ValueError("Either path or data is required")
        args = ["drop", _V(p["ref"])]
        if p["path"]:
            _validate_cli_path(p["path"])
            args.append(f"--path={p['path']}")
        if p["data"]:
            args.append(f"--data={p['data']}")
        return args

    if name in {"patchright_mousemove", "patchright_mousewheel", "patchright_scroll"}:
        return [name.removeprefix("patchright_").replace("_", "-"), _V(p["x"]), _V(p["y"])]

    if name == "patchright_wait":
        args = ["wait"]
        if p["url_pattern"]:
            args.append(f"--url={p['url_pattern']}")
        else:
            args.append(_V(p["milliseconds"]))
        return args

    if name == "patchright_tab_new":
        args = ["tab-new"]
        if p["url"]:
            _validate_url(p["url"])
            args.append(_V(p["url"]))
        return args

    if name in {"patchright_tab_close", "patchright_tab_select"}:
        args = ["tab-close" if name.endswith("close") else "tab-select"]
        if p["index"] >= 0:
            args.append(_V(p["index"]))
        return args

    if name == "patchright_dialog_accept":
        args = ["dialog-accept"]
        if p["text"]:
            args.append(_V(p["text"]))
        return args

    if name == "patchright_upload":
        _validate_cli_path(p["path"], required=True)
        args = ["upload", _V(p["path"])]
        if p["ref"]:
            args.append(_V(p["ref"]))
        return args

    if name == "patchright_resize":
        return ["resize", _V(p["width"]), _V(p["height"])]

    if name == "patchright_state_save":
        args = ["state-save"]
        if p["path"]:
            _validate_cli_path(p["path"])
            args.append(_V(p["path"]))
        return args

    if name == "patchright_cookie_list":
        args = ["cookie-list"]
        if p["domain"]:
            args.append(f"--domain={p['domain']}")
        if p["path"]:
            args.append(f"--path={p['path']}")
        return args

    if name == "patchright_cookie_set":
        if p["same_site"] not in {"Strict", "Lax", "None"}:
            raise ValueError("same_site must be Strict, Lax or None")
        args = ["cookie-set", _V(p["name"]), _V(p["value"])]
        if p["domain"]:
            args.append(f"--domain={p['domain']}")
        if p["path"]:
            args.append(f"--path={p['path']}")
        if p["expires"] != 0:
            args.append(f"--expires={p['expires']}")
        if p["http_only"]:
            args.append("--httpOnly")
        if p["secure"]:
            args.append("--secure")
        args.append(f"--sameSite={p['same_site']}")
        return args

    if name == "patchright_cookie_export":
        args = ["cookie-export"]
        if p["path"]:
            _validate_cli_path(p["path"])
            args.append(_V(p["path"]))
        return args

    if name == "patchright_passkey_list":
        args = ["passkey-list"]
        if p["rp_id"]:
            args.append(f"--rp-id={p['rp_id']}")
        if p["id"]:
            args.append(f"--id={p['id']}")
        return args

    if name == "patchright_passkey_add":
        args = ["passkey-add", _V(p["rp_id"])]
        for key in ("id", "user_handle", "private_key", "public_key"):
            if p[key]:
                args.append(f"--{key.replace('_', '-')}={p[key]}")
        if p["sign_count"]:
            args.append(f"--sign-count={int(p['sign_count'])}")
        return args

    if name in {"patchright_passkey_clear", "patchright_passkey_export"}:
        args = [name.removeprefix("patchright_").replace("_", "-")]
        if p["rp_id"]:
            args.append(f"--rp-id={p['rp_id']}")
        if p.get("path"):
            _validate_cli_path(p["path"])
            args.append(_V(p["path"]))
        return args

    if name == "patchright_grant_permissions":
        args = ["grant-permissions", _V(p["permissions"])]
        if p["origin"]:
            args.append(f"--origin={p['origin']}")
        return args

    if name == "patchright_route":
        if not 100 <= p["status"] <= 599:
            raise ValueError("status must be between 100 and 599")
        args = ["route", _V(p["pattern"]), f"--status={p['status']}"]
        if p["body_b64"]:
            args.append(f"--body={_decode_b64(p['body_b64'], 'body_b64')}")
        if p["content_type"]:
            args.append(f"--content-type={p['content_type']}")
        if p["header"]:
            args.append(f"--header={p['header']}")
        if p["remove_header"]:
            args.append(f"--remove-header={p['remove_header']}")
        return args

    if name == "patchright_unroute":
        args = ["unroute"]
        if p["pattern"]:
            args.append(_V(p["pattern"]))
        return args

    if name == "patchright_video_stop":
        if p["filename"]:
            _validate_cli_path(p["filename"])
        args = ["video-stop"]
        if p["filename"]:
            args.append(f"--filename={p['filename']}")
        return args

    if name == "patchright_pdf":
        if p["filename"]:
            _validate_cli_path(p["filename"])
        args = ["pdf"]
        if p["filename"]:
            args.append(f"--filename={p['filename']}")
        return args

    if name == "patchright_console":
        args = ["console"]
        if p["level"]:
            args.append(_V(p["level"]))
        if p["clear"]:
            args.append("--clear")
        return args

    if name in {"patchright_network", "patchright_requests"}:
        args = ["network" if name.endswith("network") else "requests"]
        if p["include_static"]:
            args.append("--static")
        if p["clear"]:
            args.append("--clear")
        return args

    if name == "patchright_request":
        args = ["request", _V(p["id"])]
        if p["include_body"]:
            args.append("--body")
        return args

    if name == "patchright_highlight":
        if not p["ref"] and not p["hide"]:
            raise ValueError("ref is required unless hide is true")
        args = ["highlight", *([_V(p["ref"])] if p["ref"] else [])]
        if p["style"]:
            args.append(f"--style={p['style']}")
        if p["hide"]:
            args.append("--hide")
        return args

    if name == "patchright_pick_locator":
        if p["cancel"]:
            return ["pick-locator", "--cancel"]
        return ["pick-locator", f"--wait={p['wait']}", *(["--detectable"] if p["detectable"] else [])]

    if name == "patchright_show":
        args = ["show", f"--show-port={p['port']}"]
        if p["annotate"]:
            args.append("--annotate")
        return args

    if name == "patchright_codegen_stop":
        args = ["codegen-stop"]
        if p["filename"]:
            _validate_cli_path(p["filename"])
            args.append(_V(p["filename"]))
        return args

    if name == "patchright_install_skills":
        # Writes skill files into agent directories under the user's home.
        if not UNRESTRICTED_FILESYSTEM:
            raise ValueError(
                "install_skills writes outside the MCP root; set PATCHRIGHT_CLI_MCP_UNRESTRICTED_FILESYSTEM=1"
            )
        return ["install", "--skills"]

    raise RuntimeError(f"No argument builder implemented for {name}")


def _cli_wait(name: str, params: dict[str, Any]) -> float | None:
    """How long the CLI waits for a tool whose caller can ask for a long one; None for no limit."""
    if name == "patchright_wait":
        return _socket_timeout("wait", {}, [params["milliseconds"]])
    if name == "patchright_attach":
        return _socket_timeout("attach", {"cdp-timeout": params["cdp_timeout"]})
    if name == "patchright_pick_locator":
        return _socket_timeout("pick-locator", {"wait": params["wait"], "cancel": params["cancel"]})
    if name == "patchright_show":
        return _socket_timeout("show", {"annotate": params["annotate"]})
    return 0


async def _run_registered_tool(name: str, params: dict[str, Any]) -> str:
    session = params.get("session")
    args = _build_args(name, params)
    timeout = 300 if name in LONG_TIMEOUT_TOOLS else 180
    wait = _cli_wait(name, params)
    # The CLI knows how long the request can take; outlast it.
    timeout = None if wait is None else max(timeout, wait + 60)
    return await _run_patchright(args, session=session, timeout=timeout)


async def _snapshot_tool(params: dict[str, Any]) -> str:
    if params["filename"]:
        return await _run_patchright(_build_args("patchright_snapshot", params), session=params["session"])

    # No filename: snapshot to a temp file and return the YAML itself.
    with tempfile.NamedTemporaryFile(prefix="patchright-snapshot-", suffix=".yml", delete=False) as tmp:
        tmp_path = Path(tmp.name)
    try:
        # The temp file is ours, so build args directly instead of through the path check.
        args = _build_args("patchright_snapshot", {**params, "filename": ""})
        args.append(f"--filename={tmp_path}")
        await _run_patchright(args, session=params["session"])
        return tmp_path.read_text(encoding="utf-8", errors="replace")
    finally:
        tmp_path.unlink(missing_ok=True)


def _python_type(type_name: str) -> type:
    return {"string": str, "boolean": bool, "number": int}[type_name]


# Allowed values for each set-* emulation tool, in the daemon's order.
_EMULATION_VALUES = {
    "patchright_set_color_scheme": ("dark", "light", "no-preference"),
    "patchright_set_reduced_motion": ("reduce", "no-preference"),
    "patchright_set_forced_colors": ("active", "none"),
    "patchright_set_contrast": ("more", "no-preference"),
    "patchright_set_media": ("screen", "print"),
}


def _parameter_type(tool_name: str, param_name: str, type_name: str) -> Any:
    if tool_name == "patchright_attach" and param_name == "context":
        return Literal["new", "host"]

    if param_name == "button":
        return Literal["left", "right", "middle"]

    if tool_name == "patchright_wait_for" and param_name == "state":
        return Literal["attached", "detached", "visible", "hidden"]

    if tool_name == "patchright_cookie_set" and param_name == "same_site":
        return Literal["Strict", "Lax", "None"]

    if tool_name == "patchright_video_show_actions" and param_name == "position":
        return Literal["top-left", "top-right", "bottom-left", "bottom-right"]

    if tool_name == "patchright_network_state_set" and param_name == "state":
        return Literal["online", "offline"]

    if tool_name == "patchright_console" and param_name == "level":
        return Literal[("", *values.CONSOLE_LEVELS)] | None

    if tool_name in _EMULATION_VALUES and param_name == "value":
        return Literal[_EMULATION_VALUES[tool_name]]

    return _python_type(type_name)


def _register_generated_tool(name: str, spec: dict[str, Any]) -> None:
    params_spec = spec["params"]

    async def generated(**kwargs: Any) -> str:
        if name == "patchright_snapshot":
            return await _snapshot_tool(kwargs)
        return await _run_registered_tool(name, kwargs)

    parameters = []
    annotations: dict[str, Any] = {"return": str}
    for param_name, type_name, required, default, description in params_spec:
        base_type = _parameter_type(name, param_name, type_name)
        annotation = Annotated[base_type, Field(description=description)]

        annotations[param_name] = annotation
        parameters.append(
            inspect.Parameter(
                param_name,
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
                annotation=annotation,
                default=inspect.Parameter.empty if required else default,
            )
        )

    generated.__name__ = name
    generated.__qualname__ = name
    generated.__doc__ = spec["description"]
    generated.__annotations__ = annotations
    generated.__signature__ = inspect.Signature(parameters, return_annotation=str)
    server.tool(name=name, description=spec["description"])(generated)


for _tool_name, _tool_spec in TOOL_SPECS.items():
    _register_generated_tool(_tool_name, _tool_spec)


@server.tool(description="Capture the current Patchright page and return a displayable image.")
async def browser_screenshot(
    session: Annotated[str, Field(description="Named Patchright browser session.")] = "default",
    full_page: Annotated[
        bool, Field(description="Capture the full scrollable page instead of only the current viewport.")
    ] = False,
) -> ToolResult:
    _validate_session(session)

    with tempfile.TemporaryDirectory() as directory:
        screenshot = Path(directory) / "screenshot.png"
        args = ["screenshot", f"--filename={screenshot}"]
        if full_page:
            args.append("--full-page")

        await _run_patchright(args, session=session, timeout=300)

        return ToolResult(
            content=[
                ImageContent(
                    type="image",
                    data=base64.b64encode(screenshot.read_bytes()).decode("ascii"),
                    mime_type="image/png",
                )
            ]
        )


@server.tool(description="Delete a file or output directory created by Patchright.")
async def browser_delete_output(
    path: Annotated[
        str,
        Field(description="Absolute file or directory path beneath the MCP server's output directory."),
    ],
) -> str:
    requested = Path(path)
    if not requested.is_absolute():
        raise ValueError("Path must be absolute")
    if requested.is_symlink():
        raise ValueError("Symbolic links are not allowed")

    resolved = requested.resolve(strict=True)
    if resolved == OUTPUT_ROOT or OUTPUT_ROOT not in resolved.parents:
        raise ValueError(f"Path must be beneath {OUTPUT_ROOT}")

    if resolved.is_dir():
        shutil.rmtree(resolved)
    else:
        resolved.unlink()

    return f"Deleted {resolved}"


# DNS rebinding lets any web page reach /mcp, even on 127.0.0.1, so HTTP mode needs
# a token or an explicit decision about fastmcp's Host/Origin checks.
HTTP_UNPROTECTED_ERROR = """Error: refusing to start `mcp --http` without protection against DNS rebinding.
Any web page open in a browser on this machine can reach an unauthenticated /mcp
through a hostname it controls, even when bound to 127.0.0.1. Choose one:
  (a) set PATCHRIGHT_CLI_MCP_TOKEN; clients send `Authorization: Bearer <token>`.
  (b) set FASTMCP_HTTP_HOST_ORIGIN_PROTECTION=true, and list hostnames other than
      localhost, 127.0.0.1 and ::1 in FASTMCP_HTTP_ALLOWED_HOSTS as a JSON array,
      e.g. FASTMCP_HTTP_ALLOWED_HOSTS='["patchright-mcp"]'.
  (c) set FASTMCP_HTTP_HOST_ORIGIN_PROTECTION=false on purpose, e.g. behind a
      reverse proxy with auth or an IP allowlist."""


def _host_origin_protection_chosen() -> bool:
    """True when FASTMCP_HTTP_HOST_ORIGIN_PROTECTION was given any value fastmcp accepts."""
    return "http_host_origin_protection" in fastmcp.settings.model_fields_set


def run_mcp_server(*, http: bool = False, host: str = "127.0.0.1", port: int = 8000) -> None:
    """Run the MCP server over stdio or Streamable HTTP."""
    if http:
        if not TOKEN and not _host_origin_protection_chosen():
            print(HTTP_UNPROTECTED_ERROR, file=sys.stderr, flush=True)
            raise SystemExit(1)
        if not TOKEN and host not in {"127.0.0.1", "localhost", "::1"}:
            print(
                f"Warning: /mcp on {host} accepts unauthenticated requests; set PATCHRIGHT_CLI_MCP_TOKEN.",
                file=sys.stderr,
                flush=True,
            )
        server.run(transport="http", host=host, port=port)
    else:
        server.run(transport="stdio")


if __name__ == "__main__":
    run_mcp_server()
