"""Files the daemon names itself: no two writers get the same path, and a failed command leaves none."""

import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from patchright_cli import output_files
from patchright_cli.daemon import DaemonState, Session, handle_command
from patchright_cli.snapshot import save_snapshot

NOW = 1_700_000_000.0


@pytest.fixture
def frozen_clock(monkeypatch):
    """Every write happens in the same millisecond."""
    monkeypatch.setattr(output_files.time, "time", lambda: NOW)


def _writes(data):
    async def write(path, **_):
        Path(path).write_bytes(data)

    return AsyncMock(side_effect=write)


@pytest.fixture
def state():
    page = MagicMock()
    page.url = "https://example.com"
    page.title = AsyncMock(return_value="Example")
    page.screenshot = _writes(b"png")
    page.pdf = _writes(b"pdf")
    context = MagicMock()
    context.pages = [page]
    context.cookies = AsyncMock(return_value=[])
    context.tracing.stop = _writes(b"zip")
    session = Session("default", context, [page])
    session._tracing = True
    state = MagicMock(spec=DaemonState)
    state.sessions = {"default": session}
    return state


async def _run(state, cwd, command, *args, **options):
    message = {"command": command, "args": list(args), "options": options, "cwd": str(cwd)}
    return await handle_command(state, message)


def _names(cwd):
    return sorted(p.name for p in (cwd / ".patchright-cli").iterdir())


@pytest.mark.parametrize(
    ("command", "prefix", "suffix"),
    [("screenshot", "page", "png"), ("pdf", "page", "pdf"), ("cookie-export", "cookies", "json")],
)
async def test_two_commands_in_one_millisecond_write_two_files(state, tmp_path, frozen_clock, command, prefix, suffix):
    first = await _run(state, tmp_path, command)
    second = await _run(state, tmp_path, command)

    ms = int(NOW * 1000)
    assert _names(tmp_path) == [f"{prefix}-{ms}.{suffix}", f"{prefix}-{ms + 1}.{suffix}"]
    assert f"{prefix}-{ms}.{suffix}" in first["output"]
    assert f"{prefix}-{ms + 1}.{suffix}" in second["output"]


async def test_tracing_stop_does_not_replace_an_earlier_trace(state, tmp_path, frozen_clock):
    await _run(state, tmp_path, "tracing-stop")
    state.sessions["default"]._tracing = True
    await _run(state, tmp_path, "tracing-stop")

    assert len(_names(tmp_path)) == 2


def test_snapshots_from_several_processes_never_share_a_path(tmp_path):
    writer = (
        "import sys\n"
        "from patchright_cli.snapshot import save_snapshot\n"
        "for i in range(150):\n"
        "    text = f'{sys.argv[2]}-{i}'\n"
        "    print(save_snapshot(text, sys.argv[1]), text, sep='|')\n"
    )
    writers = [
        subprocess.Popen([sys.executable, "-c", writer, str(tmp_path), str(n)], stdout=subprocess.PIPE, text=True)
        for n in range(4)
    ]
    written = [line.split("|") for w in writers for line in w.communicate(timeout=60)[0].splitlines()]

    assert len(written) == 600
    assert len({path for path, _ in written}) == 600
    assert all(Path(path).read_text(encoding="utf-8") == text for path, text in written)


def test_names_sort_in_the_order_they_were_written(tmp_path, frozen_clock):
    paths = [save_snapshot(str(i), str(tmp_path)) for i in range(12)]

    assert paths == sorted(paths)
    assert all(Path(p).match("page-*.yml") for p in paths)


@pytest.mark.parametrize(
    ("command", "call"),
    [("screenshot", "page.screenshot"), ("pdf", "page.pdf"), ("tracing-stop", "context.tracing.stop")],
)
async def test_a_command_that_fails_leaves_no_file(state, tmp_path, command, call):
    session = state.sessions["default"]
    owner, *path = [session, *call.split(".")]
    for name in path[:-1]:
        owner = getattr(owner, name)
    setattr(owner, path[-1], AsyncMock(side_effect=RuntimeError("boom")))

    response = await _run(state, tmp_path, command)

    assert response["success"] is False
    assert _names(tmp_path) == []


async def test_a_name_the_caller_gives_is_used_as_it_is(state, tmp_path):
    for _ in range(2):
        response = await _run(state, tmp_path, "screenshot", filename="shot.png")
        assert response["success"] is True

    assert _names(tmp_path) == ["shot.png"]


async def test_a_failed_command_keeps_the_file_the_caller_named(state, tmp_path, monkeypatch):
    named = tmp_path / "mine.pdf"
    named.write_bytes(b"earlier")
    monkeypatch.setattr(state.sessions["default"].page, "pdf", AsyncMock(side_effect=RuntimeError("boom")))

    await _run(state, tmp_path, "pdf", filename=str(named))

    assert named.read_bytes() == b"earlier"


async def test_video_stop_without_ffmpeg_leaves_only_the_frames(state, tmp_path, frozen_clock, monkeypatch):
    monkeypatch.setattr("shutil.which", lambda _: None)
    session = state.sessions["default"]
    for _ in range(2):
        session._video_recording = True
        session._video_cdp = AsyncMock()
        session._video_frames = [b"jpg"]
        session._video_times = [NOW]
        session._video_chapters = [(0, "start")]
        response = await handle_command(state, {"command": "video-stop", "options": {}, "cwd": str(tmp_path)})
        assert response["success"] is True, response

    ms = int(NOW * 1000)
    assert _names(tmp_path) == [f"video-{ms + n}-{part}" for n in (0, 1) for part in ("chapters.json", "frames")]
