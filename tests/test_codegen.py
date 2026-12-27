"""A `codegen` script replays what was typed: bash hands patchright-cli the same words again."""

import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from patchright_cli import cli, daemon
from patchright_cli.daemon import _CODEGEN_RECORDABLE, DaemonState, Session, _record_codegen, handle_command

PAGE_URL = "https://example.com/?a=1&b='$HOME'"

# Stands in for patchright-cli: each call prints its argument count, then the arguments. A native program like the real
# one, because Git Bash rewrites what it hands to those, not what it hands to a shell function.
RECEIVER = r"""
import sys
words = [str(len(sys.argv) - 1), *sys.argv[1:]]
sys.stdout.buffer.write("".join(word + chr(0) for word in words).encode("utf-8"))
"""
STUB = 'patchright-cli() { "$PYTHON" receiver.py "$@"; }\n'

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
    # Git Bash takes these for POSIX paths.
    ["type", "/example/path"],
    ["route", "**/x", "--body=/example/path"],
    ["snapshot", "--filename=/example/path"],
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
    (script.parent / "receiver.py").write_text(RECEIVER, encoding="utf-8")
    # Only the script itself may turn path conversion off.
    env = {key: value for key, value in os.environ.items() if not key.startswith("MSYS")}
    run = subprocess.run(
        [_bash(), "-c", STUB + '. "./$1"', "bash", script.name],
        cwd=script.parent,
        env={**env, "PYTHON": sys.executable},
        capture_output=True,
        timeout=60,
    )
    assert run.returncode == 0, run.stderr
    words = run.stdout.decode("utf-8").split("\0")[:-1]
    calls = []
    while words:
        count = int(words.pop(0))
        calls.append(words[:count])
        del words[:count]
    return calls


def _recording(tmp_path):
    """A daemon with one session whose page is at PAGE_URL, and a message to send it."""
    page = MagicMock()
    page.url = PAGE_URL
    context = MagicMock()
    context.pages = [page]
    session = Session("default", context, [page])
    state = MagicMock(spec=DaemonState)
    state.sessions = {"default": session}
    return state, session, {"cwd": str(tmp_path), "options": {}}


@pytest.mark.skipif(_bash() is None, reason="needs bash")
async def test_the_script_replays_exactly_what_was_typed(tmp_path, monkeypatch):
    state, session, message = _recording(tmp_path)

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


@pytest.mark.parametrize(
    "config",
    [
        {"depth": 3},  # a `snapshot` flag
        {"viewport": {"width": 800.0, "height": 600.0}},
        {"viewport": {"width": "800", "height": "600"}, "raw": True, "port": 9999, "nonsense": "x"},
    ],
)
async def test_a_config_file_puts_nothing_in_a_recorded_line_that_the_cli_refuses(tmp_path, monkeypatch, config):
    state, session, message = _recording(tmp_path)
    await handle_command(state, {**message, "command": "codegen"})
    _record_codegen(session, "click", ["e1"], {**config, "timeout-action": 5000})
    await handle_command(state, {**message, "command": "codegen-stop", "args": [str(tmp_path / "flow.sh")]})

    line = (tmp_path / "flow.sh").read_text(encoding="utf-8").splitlines()[-1]
    command, args, options = _sent(monkeypatch, shlex.split(line)[1:])  # the CLI exits 2 on a line it refuses
    assert (command, args, options["timeout-action"]) == ("click", ["e1"], "5000")
    assert options.get("viewport") == ({"width": "800", "height": "600"} if "viewport" in config else None)


async def test_the_script_writes_a_config_alias_as_its_flag(tmp_path, monkeypatch):
    state, session, message = _recording(tmp_path)
    monkeypatch.setattr(daemon, "_page_info", AsyncMock(return_value={"success": True, "output": ""}))
    state.get_or_create_session = AsyncMock(return_value=session)
    state.opens_headless.return_value = True
    session.goto = session.check_navigation = AsyncMock()
    await handle_command(state, {**message, "command": "codegen"})
    config = {"userAgent": "Agent/42", "grantPermissions": "geolocation"}
    await handle_command(state, {**message, "command": "open", "args": [PAGE_URL], "options": config})
    await handle_command(state, {**message, "command": "codegen-stop", "args": [str(tmp_path / "flow.sh")]})

    line = (tmp_path / "flow.sh").read_text(encoding="utf-8").splitlines()[-1]
    _, _, options = _sent(monkeypatch, shlex.split(line)[1:])
    assert (options["user-agent"], options["grant-permissions"]) == ("Agent/42", "geolocation")
    assert state.get_or_create_session.call_args.kwargs["user_agent"] == "Agent/42"


@pytest.mark.asyncio
async def test_an_empty_flag_clears_what_a_config_alias_sets(tmp_path, monkeypatch):
    state, session, message = _recording(tmp_path)
    monkeypatch.setattr(daemon, "_page_info", AsyncMock(return_value={"success": True, "output": ""}))
    state.get_or_create_session = AsyncMock(return_value=session)
    state.opens_headless.return_value = True
    options = {"userAgent": "Agent/42", "user-agent": "", "grantPermissions": "geolocation", "grant-permissions": ""}
    await handle_command(state, {**message, "command": "open", "options": options})

    asked = state.get_or_create_session.call_args.kwargs
    assert (asked["user_agent"], asked["grant_permissions"]) == ("", "")


def test_every_recorded_command_has_its_flags_listed():
    assert _CODEGEN_RECORDABLE | {"open"} <= cli.COMMAND_SPECS.keys()


def test_codegen_takes_no_file_name_and_says_where_it_goes(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["patchright-cli", "codegen", "flow.sh"])
    with pytest.raises(SystemExit) as stopped:
        cli.main()

    assert stopped.value.code == 2
    assert "codegen-stop <file>" in capsys.readouterr().out
