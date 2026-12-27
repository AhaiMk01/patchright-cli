"""A `codegen` script replays what was typed: bash hands patchright-cli the same words again."""

import shutil
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from patchright_cli import cli
from patchright_cli.daemon import DaemonState, Session, _record_codegen, handle_command

PAGE_URL = "https://example.com/?a=1&b='$HOME'"

# Stands in for patchright-cli: each call prints its argument count, then the arguments.
STUB = 'patchright-cli() { printf "%s\\0" "$#" "$@"; }\n'

TYPED = [
    ["open", "https://example.com/?a=1&b=2"],
    ["goto", "https://example.com/a;b?q=$HOME&x=`id`#(1)"],
    ["fill", "e3", "$HOME; echo pwned", "--submit"],
    ["type", "say \"hi\" and 'bye' \\ !"],
    ["type", "two\nlines"],
    ["type", ""],
    ["type", "--", "--force"],
    ["type", "--", "-i"],
    ["route", "**/*.png", "--body={a & b}", "--header=X-A:1", "--header=X-B:2"],
    ["cookie-set", "name", "a value|more", "--domain=example.com"],
    ["mousewheel", "0", "-100"],
    ["click", "e5", "--modifiers=Alt,Shift", "--timeout-action=5000"],
    ["open", "--viewport-size=800x600", "--geolocation=37.77,-122.42", "--user-agent=Mozilla/5.0 (X11)", "--mobile"],
]


def _bash():
    if sys.platform == "win32":
        # Git's bash, not the WSL launcher in System32.
        git = shutil.which("git")
        found = git and next(
            (p / "bin" / "bash.exe" for p in Path(git).parents if (p / "bin" / "bash.exe").exists()), 0
        )
        return str(found) if found else None
    return shutil.which("bash")


def _sent(monkeypatch, argv):
    """The (command, args, options) that the CLI sends the daemon for `argv`."""
    seen = []
    monkeypatch.setattr(cli, "_send_command", lambda *a: seen.append(a[:3]) or {"success": True, "output": ""})
    monkeypatch.setattr(cli, "ensure_daemon_running", lambda *a: False)
    monkeypatch.setattr(cli, "_warn_stale_skills", lambda: None)
    monkeypatch.setattr(cli, "_warn_outdated_version", lambda: None)
    monkeypatch.setattr(cli, "_load_config", lambda _: {})
    monkeypatch.setattr(sys, "argv", ["patchright-cli", *argv])
    cli.main()
    return seen[0]


def _replayed(script: Path) -> list[list[str]]:
    """The argument lists bash calls patchright-cli with when it runs `script`."""
    run = subprocess.run(
        [_bash(), "-c", STUB + '. "./$1"', "bash", script.name], cwd=script.parent, capture_output=True, timeout=60
    )
    assert run.returncode == 0, run.stderr
    words = run.stdout.decode("utf-8").split("\0")[:-1]
    calls = []
    while words:
        count = int(words.pop(0))
        calls.append(words[:count])
        del words[:count]
    return calls


@pytest.mark.skipif(_bash() is None, reason="needs bash")
async def test_the_script_replays_exactly_what_was_typed(tmp_path, monkeypatch):
    page = MagicMock()
    page.url = PAGE_URL
    context = MagicMock()
    context.pages = [page]
    session = Session("default", context, [page])
    state = MagicMock(spec=DaemonState)
    state.sessions = {"default": session}
    message = {"cwd": str(tmp_path), "options": {}}

    await handle_command(state, {**message, "command": "codegen"})
    sent = []
    for typed in TYPED:
        command, args, options = _sent(monkeypatch, typed)
        sent.append((command, args, options))
        options = {k: v for k, v in options.items() if k not in ("session", "tab")}  # the daemon takes these out
        _record_codegen(session, command, args, options)
    stopped = await handle_command(state, {**message, "command": "codegen-stop", "args": [str(tmp_path / "flow.sh")]})

    assert stopped["success"] is True, stopped
    first, *replayed = _replayed(tmp_path / "flow.sh")
    assert first == ["open", PAGE_URL]
    assert [_sent(monkeypatch, argv) for argv in replayed] == sent
