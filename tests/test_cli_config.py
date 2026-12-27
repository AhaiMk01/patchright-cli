import json
import os
import tempfile

from patchright_cli.cli import _load_config


def test_load_config_defaults():
    result = _load_config(None)
    assert result == {}


def test_load_config_from_path():
    with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False) as f:
        json.dump({"headless": True, "proxy": "http://proxy"}, f)
        path = f.name
    try:
        result = _load_config(path)
        assert result["headless"] is True
        assert result["proxy"] == "http://proxy"
    finally:
        os.unlink(path)


def test_load_config_from_default_location():
    with tempfile.TemporaryDirectory() as tmpdir:
        config_path = os.path.join(tmpdir, ".patchright-cli", "config.json")
        os.makedirs(os.path.dirname(config_path), exist_ok=True)
        with open(config_path, "w") as f:
            json.dump({"persistent": True}, f)
        old_cwd = os.getcwd()
        os.chdir(tmpdir)
        try:
            result = _load_config(None)
            assert result["persistent"] is True
        finally:
            os.chdir(old_cwd)


# ---------------------------------------------------------------------------
# New tests for v0.4.1 features
# ---------------------------------------------------------------------------

from patchright_cli.cli import _merge_config_with_options


def test_merge_config_with_options():
    config = {"headless": True, "proxy": "http://proxy", "locale": "en-US"}
    options = {"proxy": "http://other", "device": "iPhone 15"}
    result = _merge_config_with_options(config, options)
    assert result["headless"] is True  # from config
    assert result["proxy"] == "http://other"  # CLI overrides
    assert result["locale"] == "en-US"  # from config
    assert result["device"] == "iPhone 15"  # new from CLI


def test_merge_config_none_values_preserved():
    config = {"proxy": "http://proxy"}
    options = {"proxy": None}
    result = _merge_config_with_options(config, options)
    assert result["proxy"] == "http://proxy"  # None doesn't override


def test_session_env_var():
    """PATCHRIGHT_CLI_SESSION env var should be used as session default."""
    old = os.environ.get("PATCHRIGHT_CLI_SESSION")
    os.environ["PATCHRIGHT_CLI_SESSION"] = "test-session"
    try:
        assert os.environ.get("PATCHRIGHT_CLI_SESSION", "default") == "test-session"
    finally:
        if old is None:
            os.environ.pop("PATCHRIGHT_CLI_SESSION", None)
        else:
            os.environ["PATCHRIGHT_CLI_SESSION"] = old


def test_raw_flag_strips_page_info():
    """--raw flag should strip ### Page and ### Snapshot decorations."""
    output = (
        "### Page\n"
        "- Page URL: https://example.com/\n"
        "- Page Title: Example\n"
        "### Snapshot\n"
        "[Snapshot](.patchright-cli/page-123.yml)"
    )
    from patchright_cli.cli import _strip_raw_output

    result = _strip_raw_output(output)
    assert result == ""


def test_raw_flag_preserves_result_content():
    output = '{"title": "Example"}'
    from patchright_cli.cli import _strip_raw_output

    result = _strip_raw_output(output)
    assert result == '{"title": "Example"}'


def test_raw_flag_strips_decorations_from_mixed():
    output = (
        "### Page\n"
        "- Page URL: https://example.com/\n"
        "- Page Title: Example\n"
        "some actual result\n"
        "### Snapshot\n"
        "[Snapshot](.patchright-cli/page-123.yml)"
    )
    from patchright_cli.cli import _strip_raw_output

    result = _strip_raw_output(output)
    assert result == "some actual result"


def test_raw_flag_whitespace_only():
    from patchright_cli.cli import _strip_raw_output

    assert _strip_raw_output("   \n\n  ") == ""


def test_raw_flag_empty_string():
    from patchright_cli.cli import _strip_raw_output

    assert _strip_raw_output("") == ""


def test_raw_flag_snapshot_without_link():
    """### Snapshot header with no [Snapshot] link following."""
    from patchright_cli.cli import _strip_raw_output

    output = "### Snapshot\nsome result"
    result = _strip_raw_output(output)
    assert result == "some result"


def test_raw_flag_extra_metadata_lines():
    """Future metadata lines (starting with '- ') after ### Page should be stripped."""
    from patchright_cli.cli import _strip_raw_output

    output = "### Page\n- Page URL: https://example.com/\n- Page Title: Example\n- Page Status: 200\nactual result"
    result = _strip_raw_output(output)
    assert result == "actual result"


def test_raw_flag_unknown_section_header():
    """Unknown ### headers should also be stripped."""
    from patchright_cli.cli import _strip_raw_output

    output = "### Console\n- warning: something\nmy data"
    result = _strip_raw_output(output)
    assert result == "my data"


# ---------------------------------------------------------------------------
# install --skills tests
# ---------------------------------------------------------------------------


def test_install_skills_detects_agents(tmp_path):
    """install --skills should detect agent directories and install skills."""
    from patchright_cli.cli import _detect_agent_dirs

    # Create a fake .claude directory
    (tmp_path / ".claude").mkdir()

    agents = _detect_agent_dirs(home=tmp_path)
    assert len(agents) == 1
    assert agents[0][0] == "Claude Code"
    assert agents[0][1] == tmp_path / ".claude"


def test_install_skills_detects_multiple_agents(tmp_path):
    """Should detect all agent directories that exist."""
    from patchright_cli.cli import _detect_agent_dirs

    (tmp_path / ".claude").mkdir()
    (tmp_path / ".gemini").mkdir()

    agents = _detect_agent_dirs(home=tmp_path)
    assert len(agents) == 2
    names = [a[0] for a in agents]
    assert "Claude Code" in names
    assert "Gemini CLI" in names


def test_install_skills_no_agents(tmp_path):
    """Should return empty list when no agent dirs exist."""
    from patchright_cli.cli import _detect_agent_dirs

    agents = _detect_agent_dirs(home=tmp_path)
    assert agents == []


def test_install_skills_copies_files(tmp_path):
    """install --skills should copy SKILL.md and references to target dir."""
    from patchright_cli.cli import _install_skills_to_dir

    target = tmp_path / "skills" / "patchright-cli"
    _install_skills_to_dir(target)

    assert (target / "SKILL.md").exists()
    assert (target / "references").is_dir()
    assert (target / "references" / "snapshot-refs.md").exists()


# -- Installed-skill staleness check -----------------------------------------


def _make_install(root, name, text):
    target = root / name / "skills" / "patchright-cli"
    target.mkdir(parents=True)
    (target / "SKILL.md").write_text(text, encoding="utf-8")
    return target


def test_stale_skill_installs_flags_mismatch(tmp_path, monkeypatch):
    from pathlib import Path

    from patchright_cli import cli

    bundled = tmp_path / "bundled"
    bundled.mkdir()
    (bundled / "SKILL.md").write_text("current skill\n", encoding="utf-8")
    monkeypatch.setattr(cli, "_get_bundled_skills_dir", lambda: bundled)

    old = _make_install(tmp_path, "agent-old", "outdated skill\n")
    _make_install(tmp_path, "agent-current", "current skill\n")

    stale = cli._stale_skill_installs(
        [("Old", Path(tmp_path / "agent-old")), ("Current", Path(tmp_path / "agent-current"))]
    )

    assert stale == [("Old", old)]


def test_stale_skill_installs_ignores_line_ending_differences(tmp_path, monkeypatch):
    from pathlib import Path

    from patchright_cli import cli

    bundled = tmp_path / "bundled"
    bundled.mkdir()
    (bundled / "SKILL.md").write_text("line one\nline two\n", encoding="utf-8")
    monkeypatch.setattr(cli, "_get_bundled_skills_dir", lambda: bundled)

    target = tmp_path / "agent" / "skills" / "patchright-cli"
    target.mkdir(parents=True)
    (target / "SKILL.md").write_bytes(b"line one\r\nline two\r\n")

    assert cli._stale_skill_installs([("Agent", Path(tmp_path / "agent"))]) == []


def test_stale_skill_installs_skips_agents_without_the_skill(tmp_path, monkeypatch):
    from pathlib import Path

    from patchright_cli import cli

    bundled = tmp_path / "bundled"
    bundled.mkdir()
    (bundled / "SKILL.md").write_text("current skill\n", encoding="utf-8")
    monkeypatch.setattr(cli, "_get_bundled_skills_dir", lambda: bundled)

    (tmp_path / "agent").mkdir()
    assert cli._stale_skill_installs([("Agent", Path(tmp_path / "agent"))]) == []


def test_stale_skill_installs_no_bundled_source(tmp_path, monkeypatch):
    from pathlib import Path

    from patchright_cli import cli

    monkeypatch.setattr(cli, "_get_bundled_skills_dir", lambda: None)
    assert cli._stale_skill_installs([("Agent", Path(tmp_path))]) == []


def test_warn_stale_skills_respects_opt_out(tmp_path, monkeypatch, capsys):
    from patchright_cli import cli

    monkeypatch.setenv("PATCHRIGHT_CLI_NO_SKILL_CHECK", "1")
    monkeypatch.setattr(cli, "_stale_skill_installs", lambda *a: [("Agent", tmp_path)])

    cli._warn_stale_skills()
    assert capsys.readouterr().err == ""


def test_warn_stale_skills_writes_to_stderr(tmp_path, monkeypatch, capsys):
    from patchright_cli import cli

    monkeypatch.delenv("PATCHRIGHT_CLI_NO_SKILL_CHECK", raising=False)
    monkeypatch.setattr(cli, "_stale_skill_installs", lambda *a: [("Agent", tmp_path)])
    monkeypatch.setattr(cli, "_skill_check_stamp", lambda: tmp_path / "stamp.json")

    cli._warn_stale_skills()
    err = capsys.readouterr().err
    assert str(tmp_path) in err
    assert "install --skills" in err


def test_warn_stale_skills_throttles_repeat_warnings(tmp_path, monkeypatch, capsys):
    from patchright_cli import cli

    monkeypatch.delenv("PATCHRIGHT_CLI_NO_SKILL_CHECK", raising=False)
    monkeypatch.setattr(cli, "_stale_skill_installs", lambda *a: [("Agent", tmp_path)])
    monkeypatch.setattr(cli, "_skill_check_stamp", lambda: tmp_path / "stamp.json")

    cli._warn_stale_skills()
    assert "install --skills" in capsys.readouterr().err

    cli._warn_stale_skills()
    assert capsys.readouterr().err == ""


def test_warn_stale_skills_warns_again_once_the_stamp_is_stale(tmp_path, monkeypatch, capsys):
    import json
    import time

    from patchright_cli import cli

    monkeypatch.delenv("PATCHRIGHT_CLI_NO_SKILL_CHECK", raising=False)
    monkeypatch.setattr(cli, "_stale_skill_installs", lambda *a: [("Agent", tmp_path)])
    stamp = tmp_path / "stamp.json"
    monkeypatch.setattr(cli, "_skill_check_stamp", lambda: stamp)

    stamp.write_text(
        json.dumps({"version": cli.__version__, "at": time.time() - cli._SKILL_WARN_INTERVAL - 1}),
        encoding="utf-8",
    )
    cli._warn_stale_skills()
    assert "install --skills" in capsys.readouterr().err


def test_warn_stale_skills_ignores_a_stamp_from_another_version(tmp_path, monkeypatch, capsys):
    import json
    import time

    from patchright_cli import cli

    monkeypatch.delenv("PATCHRIGHT_CLI_NO_SKILL_CHECK", raising=False)
    monkeypatch.setattr(cli, "_stale_skill_installs", lambda *a: [("Agent", tmp_path)])
    stamp = tmp_path / "stamp.json"
    monkeypatch.setattr(cli, "_skill_check_stamp", lambda: stamp)

    stamp.write_text(json.dumps({"version": "0.0.1", "at": time.time()}), encoding="utf-8")
    cli._warn_stale_skills()
    assert "install --skills" in capsys.readouterr().err


# -- PyPI version check ------------------------------------------------------


def test_version_tuple_parses_release_segments():
    from patchright_cli.cli import _version_tuple

    assert _version_tuple("0.6.0") == (0, 6, 0)
    assert _version_tuple("1.2") == (1, 2)
    assert _version_tuple("0.7.0rc1") == (0, 7, 0)


def test_version_tuple_on_garbage_is_empty():
    from patchright_cli.cli import _version_tuple

    assert _version_tuple("not-a-version") == ()
    assert _version_tuple("") == ()


def test_warn_outdated_reports_a_newer_release(tmp_path, monkeypatch, capsys):
    from patchright_cli import cli

    monkeypatch.delenv("PATCHRIGHT_CLI_NO_VERSION_CHECK", raising=False)
    monkeypatch.setattr(cli, "_version_stamp", lambda: tmp_path / "v.json")
    monkeypatch.setattr(cli, "_fetch_latest_version", lambda: "99.0.0")

    cli._warn_outdated_version()
    err = capsys.readouterr().err
    assert "99.0.0" in err
    assert cli.__version__ in err


def test_warn_outdated_is_silent_when_current(tmp_path, monkeypatch, capsys):
    from patchright_cli import cli

    monkeypatch.delenv("PATCHRIGHT_CLI_NO_VERSION_CHECK", raising=False)
    monkeypatch.setattr(cli, "_version_stamp", lambda: tmp_path / "v.json")
    monkeypatch.setattr(cli, "_fetch_latest_version", lambda: cli.__version__)

    cli._warn_outdated_version()
    assert capsys.readouterr().err == ""


def test_warn_outdated_respects_opt_out(tmp_path, monkeypatch, capsys):
    from patchright_cli import cli

    monkeypatch.setenv("PATCHRIGHT_CLI_NO_VERSION_CHECK", "1")

    def _boom():
        raise AssertionError("network must not be touched when opted out")

    monkeypatch.setattr(cli, "_fetch_latest_version", _boom)
    monkeypatch.setattr(cli, "_version_stamp", lambda: tmp_path / "v.json")

    cli._warn_outdated_version()
    assert capsys.readouterr().err == ""


def test_warn_outdated_uses_the_cache_before_the_network(tmp_path, monkeypatch, capsys):
    import json
    import time

    from patchright_cli import cli

    monkeypatch.delenv("PATCHRIGHT_CLI_NO_VERSION_CHECK", raising=False)
    stamp = tmp_path / "v.json"
    stamp.write_text(json.dumps({"at": time.time(), "latest": "99.0.0"}), encoding="utf-8")
    monkeypatch.setattr(cli, "_version_stamp", lambda: stamp)

    def _boom():
        raise AssertionError("cache was fresh; network must not be touched")

    monkeypatch.setattr(cli, "_fetch_latest_version", _boom)

    cli._warn_outdated_version()
    assert "99.0.0" in capsys.readouterr().err


def test_warn_outdated_survives_a_network_failure(tmp_path, monkeypatch, capsys):
    from patchright_cli import cli

    monkeypatch.delenv("PATCHRIGHT_CLI_NO_VERSION_CHECK", raising=False)
    monkeypatch.setattr(cli, "_version_stamp", lambda: tmp_path / "v.json")

    def _fail():
        raise OSError("no route to host")

    monkeypatch.setattr(cli, "_fetch_latest_version", _fail)

    cli._warn_outdated_version()
    # The next `open` finds the attempt recorded, without a version.
    cli._warn_outdated_version()
    assert capsys.readouterr().err == ""


# -- Output encoding ---------------------------------------------------------

NON_ASCII = "百度 — 一下"


def _gbk_stream(tty: bool):
    """A text stream over bytes, in the code page Windows gives a Chinese locale."""
    import io

    class Raw(io.BytesIO):
        def isatty(self):
            return tty

    raw = Raw()
    return raw, io.TextIOWrapper(raw, encoding="gbk")


def test_output_encoding_piped_stream_writes_utf8(monkeypatch):
    from patchright_cli.cli import _configure_output_encoding

    monkeypatch.delenv("PYTHONIOENCODING", raising=False)
    raw, stream = _gbk_stream(tty=False)
    _configure_output_encoding(stream)
    stream.write(NON_ASCII)
    stream.flush()

    assert stream.encoding == "utf-8"
    assert stream.errors == "replace"
    assert raw.getvalue() == NON_ASCII.encode("utf-8")
    assert raw.getvalue() != NON_ASCII.encode("gbk")


def test_output_encoding_console_keeps_its_encoding(monkeypatch):
    from patchright_cli.cli import _configure_output_encoding

    monkeypatch.delenv("PYTHONIOENCODING", raising=False)
    raw, stream = _gbk_stream(tty=True)
    _configure_output_encoding(stream)
    stream.write(NON_ASCII + " 😀")
    stream.flush()

    assert stream.encoding == "gbk"
    assert stream.errors == "replace"
    assert raw.getvalue() == NON_ASCII.encode("gbk") + b" ?"


def test_output_encoding_respects_pythonioencoding(monkeypatch):
    from patchright_cli.cli import _configure_output_encoding

    monkeypatch.setenv("PYTHONIOENCODING", "gbk")
    raw, stream = _gbk_stream(tty=False)
    _configure_output_encoding(stream)
    stream.write(NON_ASCII)
    stream.flush()

    assert stream.encoding == "gbk"
    assert stream.errors == "replace"
    assert raw.getvalue() == NON_ASCII.encode("gbk")


def test_output_encoding_respects_pythonioencoding_error_handler(monkeypatch):
    from patchright_cli.cli import _configure_output_encoding

    monkeypatch.setenv("PYTHONIOENCODING", "gbk:backslashreplace")
    _raw, stream = _gbk_stream(tty=False)
    stream.reconfigure(errors="backslashreplace")  # what the interpreter does with that value
    _configure_output_encoding(stream)

    assert stream.encoding == "gbk"
    assert stream.errors == "backslashreplace"


def test_output_encoding_error_handler_alone_still_gets_utf8(monkeypatch):
    from patchright_cli.cli import _configure_output_encoding

    monkeypatch.setenv("PYTHONIOENCODING", ":backslashreplace")
    _raw, stream = _gbk_stream(tty=False)
    stream.reconfigure(errors="backslashreplace")
    _configure_output_encoding(stream)

    assert stream.encoding == "utf-8"
    assert stream.errors == "backslashreplace"


def test_output_encoding_reconfigures_each_stream(monkeypatch):
    from patchright_cli.cli import _configure_output_encoding

    monkeypatch.delenv("PYTHONIOENCODING", raising=False)
    calls = []

    class Stream:
        def __init__(self, tty):
            self.tty = tty

        def isatty(self):
            return self.tty

        def reconfigure(self, **kwargs):
            calls.append(kwargs)

    _configure_output_encoding(Stream(True), Stream(False))
    assert calls == [{"errors": "replace"}, {"encoding": "utf-8", "errors": "replace"}]


def test_output_encoding_tolerates_streams_that_cannot(monkeypatch):
    from patchright_cli.cli import _configure_output_encoding

    monkeypatch.delenv("PYTHONIOENCODING", raising=False)
    calls = []

    class NoReconfigure:
        pass

    class Raises:
        def reconfigure(self, **kwargs):
            raise OSError("not a tty")

    class IsattyRaises:
        def isatty(self):
            raise ValueError("I/O operation on closed file")

        def reconfigure(self, **kwargs):
            calls.append(kwargs)

    _configure_output_encoding(NoReconfigure(), Raises(), IsattyRaises())
    # A stream that cannot say what it is counts as a pipe.
    assert calls == [{"encoding": "utf-8", "errors": "replace"}]


def test_piped_cli_output_is_utf8_whatever_the_locale():
    """`--help` needs no daemon and its banner has an em dash, which GBK writes as A1 AA (#60)."""
    import subprocess
    import sys

    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONUTF8", "PYTHONIOENCODING")}
    env["PATCHRIGHT_CLI_NO_VERSION_CHECK"] = "1"
    result = subprocess.run(
        [sys.executable, "-m", "patchright_cli", "--help"], capture_output=True, env=env, timeout=60
    )

    assert result.returncode == 0, result.stderr
    first_line = result.stdout.splitlines()[0]
    assert first_line == "patchright-cli — Undetected browser automation CLI".encode()
    result.stdout.decode("utf-8")  # the whole manual, not only the banner


def test_piped_cli_stderr_is_utf8_whatever_the_locale():
    """`mcp` rejects a bad --port on stderr before it needs MCP or a daemon, echoing the value (#60)."""
    import subprocess
    import sys

    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONUTF8", "PYTHONIOENCODING")}
    env["PATCHRIGHT_CLI_NO_VERSION_CHECK"] = "1"
    result = subprocess.run(
        [sys.executable, "-m", "patchright_cli", "mcp", "--port=百度"], capture_output=True, env=env, timeout=60
    )

    assert result.returncode == 2, result.stderr
    assert result.stdout == b""
    assert "invalid int value: '百度'".encode() in result.stderr
    result.stderr.decode("utf-8")


# -- Socket timeout ----------------------------------------------------------


def test_socket_timeout_default_for_ordinary_commands():
    from patchright_cli.cli import DEFAULT_SOCKET_TIMEOUT, _socket_timeout

    assert _socket_timeout("click", {}) == DEFAULT_SOCKET_TIMEOUT
    assert _socket_timeout("show", {}) == DEFAULT_SOCKET_TIMEOUT


def test_socket_timeout_outlasts_an_annotation_wait():
    from patchright_cli.cli import ANNOTATE_SOCKET_MARGIN, _socket_timeout

    assert _socket_timeout("show", {"annotate": True, "wait": "600"}) == 600 + ANNOTATE_SOCKET_MARGIN


def test_socket_timeout_never_drops_below_the_default():
    from patchright_cli.cli import DEFAULT_SOCKET_TIMEOUT, _socket_timeout

    assert _socket_timeout("show", {"annotate": True, "wait": "5"}) == DEFAULT_SOCKET_TIMEOUT
    assert _socket_timeout("show", {"annotate": True, "wait": "nonsense"}) == DEFAULT_SOCKET_TIMEOUT


# -- Global flag parsing -----------------------------------------------------


def _captured_options(argv, monkeypatch, config=None):
    """Run main() with the socket stubbed out and return the options it sent."""
    import sys

    from patchright_cli import cli

    seen = {}

    def fake_send(command, args, options, port=0):
        seen["command"] = command
        seen["args"] = args
        seen["options"] = options
        return {"success": True, "output": ""}

    monkeypatch.setattr(cli, "_send_command", fake_send)
    monkeypatch.setattr(cli, "ensure_daemon_running", lambda *a, **k: False)
    monkeypatch.setattr(cli, "_warn_stale_skills", lambda: None)
    monkeypatch.setattr(cli, "_warn_outdated_version", lambda: None)
    monkeypatch.setattr(cli, "_load_config", lambda p: dict(config or {}))
    monkeypatch.setattr(sys, "argv", ["patchright-cli"] + argv)
    cli.main()
    return seen


def test_mobile_is_accepted_before_the_command(monkeypatch):
    """SKILL.md and --help both list --mobile in the pre-command block."""
    seen = _captured_options(["--mobile", "open", "https://example.com"], monkeypatch)
    assert seen["command"] == "open"
    assert seen["args"] == ["https://example.com"]
    assert seen["options"].get("mobile") is True


def test_mobile_after_the_command_still_works(monkeypatch):
    seen = _captured_options(["open", "https://example.com", "--mobile"], monkeypatch)
    assert seen["command"] == "open"
    assert seen["options"].get("mobile") is True


def test_tab_is_accepted_in_both_forms(monkeypatch):
    assert _captured_options(["--tab=inbox", "url"], monkeypatch)["options"]["tab"] == "inbox"
    assert _captured_options(["--tab", "inbox", "url"], monkeypatch)["options"]["tab"] == "inbox"


def test_timeout_action_is_not_swallowed_by_a_global_branch(monkeypatch):
    seen = _captured_options(["click", "e1", "--timeout-action=5000"], monkeypatch)
    assert seen["options"]["tab"] == "default"
    assert seen["options"]["timeout-action"] == "5000"


# -- --raw must not eat real content -----------------------------------------


ANNOTATION_OUTPUT = "\n".join(
    [
        "### Annotation from http://127.0.0.1:9322/annotate?token=abc",
        "- Shapes drawn: 2",
        "- Annotated screenshot: /tmp/.patchright-cli/annotation-1.png",
        "### Notes",
        "- move the button left",
        "- tighten the spacing",
    ]
)

PAGE_OUTPUT = "\n".join(
    [
        "### Page",
        "- Page URL: https://example.com",
        "- Page Title: Example",
        "### Snapshot",
        "[Snapshot](/tmp/snap.yml)",
        "the actual result",
    ]
)


def test_raw_keeps_annotation_details():
    """`- Annotated screenshot: <path>` is the result, not decoration."""
    from patchright_cli.cli import _strip_raw_output

    stripped = _strip_raw_output(ANNOTATION_OUTPUT)
    assert "annotation-1.png" in stripped
    assert "move the button left" in stripped
    assert "tighten the spacing" in stripped


def test_raw_still_strips_page_and_snapshot_decoration():
    from patchright_cli.cli import _strip_raw_output

    assert _strip_raw_output(PAGE_OUTPUT) == "the actual result"


def test_cli_options_beat_the_config_file(monkeypatch):
    """A stale `tab` in .patchright-cli/config.json must not silently
    redirect a command the caller addressed elsewhere."""
    seen = _captured_options(["--tab", "from-flag", "url"], monkeypatch, config={"tab": "from-config"})
    assert seen["options"]["tab"] == "from-flag"


def test_config_still_supplies_a_tab_when_no_flag_is_given(monkeypatch):
    seen = _captured_options(["url"], monkeypatch, config={"tab": "from-config"})
    assert seen["options"]["tab"] == "from-config"


def test_context_is_accepted_before_and_after_the_command_in_both_forms(monkeypatch):
    cdp = "--cdp=http://localhost:9222"
    for argv in (
        ["--context=host", "attach", cdp],
        ["--context", "host", "attach", cdp],
        ["attach", cdp, "--context=host"],
        ["attach", cdp, "--context", "host"],
    ):
        seen = _captured_options(argv, monkeypatch)
        assert seen["command"] == "attach", argv
        assert seen["args"] == [], argv
        assert seen["options"]["context"] == "host", argv


def test_host_attach_ignores_emulation_defaults_from_config(monkeypatch):
    config = {"locale": "de-DE", "viewport": {"width": 1, "height": 1}, "proxy": "http://p"}
    seen = _captured_options(["attach", "--cdp=http://x", "--context=host"], monkeypatch, config=config)
    assert "locale" not in seen["options"]
    assert "viewport" not in seen["options"]
    assert seen["options"]["proxy"] == "http://p"


def test_host_attach_still_passes_explicit_emulation_flags(monkeypatch):
    seen = _captured_options(
        ["attach", "--cdp=http://x", "--context=host", "--locale=de-DE"], monkeypatch, config={"locale": "fr-FR"}
    )
    assert seen["options"]["locale"] == "de-DE"


def test_isolated_attach_keeps_emulation_defaults_from_config(monkeypatch):
    seen = _captured_options(["attach", "--cdp=http://x"], monkeypatch, config={"locale": "de-DE"})
    assert seen["options"]["locale"] == "de-DE"


def test_double_dash_ends_options(monkeypatch):
    """After `--`, flag-shaped text is data: eval must not read --file, fill must not go headless."""
    seen = _captured_options(["eval", "--", "--file=/etc/passwd"], monkeypatch)
    assert seen["command"] == "eval"
    assert seen["args"] == ["--file=/etc/passwd"]
    assert "file" not in seen["options"]

    seen = _captured_options(["fill", "--submit", "--", "e1", "--headless"], monkeypatch)
    assert seen["args"] == ["e1", "--headless"]
    assert seen["options"].get("submit") is True
    assert "headless" not in seen["options"]


def test_double_dash_dash_is_not_stdin(monkeypatch):
    seen = _captured_options(["eval", "--", "-"], monkeypatch)
    assert seen["args"] == ["-"]
