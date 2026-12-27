import asyncio
import itertools
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from patchright_cli import daemon
from patchright_cli.daemon import DaemonState, Session, handle_command


class _Page:
    def __init__(self, url="https://site.example/"):
        self.url = url
        self.handlers: dict[str, list] = {}
        self.title = AsyncMock(return_value="Site")
        self.aria_snapshot = AsyncMock(return_value='- heading "Site" [ref=e1]')
        self.goto = AsyncMock()
        self.wait_for_load_state = AsyncMock()

    def on(self, event, handler):
        self.handlers.setdefault(event, []).append(handler)

    def remove_listener(self, event, handler):
        self.handlers[event].remove(handler)

    def is_closed(self) -> bool:
        return False

    def download(self, name, content=b"a,b\n", error=None, finished=None):
        async def failure():
            if finished is not None:
                await finished.wait()
            return error

        item = MagicMock(page=self, suggested_filename=name, failure=failure, delete=AsyncMock())
        item.save_as = AsyncMock(side_effect=lambda path: Path(path).write_bytes(content))
        for handler in self.handlers.get("download", []):
            handler(item)


async def _open(*pages, uses_host_context=False):
    session = Session("default", MagicMock(), list(pages), uses_host_context=uses_host_context)
    await session.setup_listeners()
    state = MagicMock(spec=DaemonState)
    state.sessions = {"default": session}
    state.shutdown_event = None
    return state, session


async def _run(state, cwd, command, args=None, **options):
    return await handle_command(state, {"command": command, "args": args or [], "options": options, "cwd": str(cwd)})


def _saved(cwd):
    return {p.name: p.read_bytes() for p in (cwd / ".patchright-cli").iterdir() if p.suffix != ".yml"}


@pytest.mark.asyncio
async def test_goto_a_download_saves_the_file_and_stays_on_the_page(tmp_path):
    page = _Page()
    state, _ = await _open(page)

    async def goto(_url, **_options):
        page.download("report.csv")
        raise RuntimeError("Page.goto: Download is starting\nCall log:\n  - navigating")

    page.goto = AsyncMock(side_effect=goto)
    reply = await _run(state, tmp_path, "goto", ["https://site.example/report"])

    assert reply["success"] is True
    assert _saved(tmp_path) == {"report.csv": b"a,b\n"}
    assert str(tmp_path / ".patchright-cli" / "report.csv") in reply["output"]
    assert "Page URL: https://site.example/\n" in reply["output"]


@pytest.mark.asyncio
async def test_the_reply_names_the_file_when_chrome_reports_the_download_after_the_error(tmp_path):
    page = _Page()
    state, _ = await _open(page)

    async def goto(_url, **_options):
        asyncio.get_running_loop().call_later(0.05, page.download, "late.csv")
        raise RuntimeError("Page.goto: Download is starting")

    page.goto = AsyncMock(side_effect=goto)
    reply = await _run(state, tmp_path, "goto", ["https://site.example/late"])
    assert str(tmp_path / ".patchright-cli" / "late.csv") in reply["output"]


@pytest.mark.asyncio
async def test_a_navigation_that_fails_for_another_reason_still_fails(tmp_path):
    page = _Page()
    page.goto = AsyncMock(side_effect=RuntimeError("Page.goto: net::ERR_NAME_NOT_RESOLVED"))
    state, _ = await _open(page)
    assert (await _run(state, tmp_path, "goto", ["https://nope.example/"]))["success"] is False


@pytest.mark.asyncio
async def test_a_download_never_replaces_a_file(tmp_path):
    page = _Page()
    state, _ = await _open(page)
    for content in (b"one", b"two"):
        page.download("report.csv", content)
        await _run(state, tmp_path, "snapshot")
    assert _saved(tmp_path) == {"report.csv": b"one", "report-1.csv": b"two"}


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["../../evil.txt", "/etc/evil.txt", ".."])
async def test_the_name_a_site_suggests_cannot_leave_the_folder(tmp_path, name):
    page = _Page()
    state, _ = await _open(page)
    page.download(name)
    assert (await _run(state, tmp_path, "snapshot"))["success"] is True
    assert len(_saved(tmp_path)) == 1


@pytest.mark.asyncio
async def test_each_download_is_reported_once(tmp_path):
    page = _Page()
    state, _ = await _open(page)
    page.download("report.csv")
    assert "report.csv" in (await _run(state, tmp_path, "wait", ["0"]))["output"]
    assert "report.csv" not in (await _run(state, tmp_path, "wait", ["0"]))["output"]


@pytest.mark.asyncio
async def test_an_unfinished_download_is_saved_by_a_later_command(tmp_path, monkeypatch):
    monkeypatch.setattr(daemon, "DOWNLOAD_WAIT_SECONDS", 0.01)
    page = _Page()
    state, _ = await _open(page)
    finished = asyncio.Event()
    page.download("big.zip", finished=finished)

    assert "big.zip is still downloading" in (await _run(state, tmp_path, "snapshot"))["output"]
    assert _saved(tmp_path) == {}
    finished.set()
    await _run(state, tmp_path, "wait", ["0"])
    assert _saved(tmp_path) == {"big.zip": b"a,b\n"}


@pytest.mark.asyncio
async def test_a_failed_download_is_reported_and_leaves_no_file(tmp_path):
    page = _Page()
    state, _ = await _open(page)
    page.download("report.csv", error="canceled")
    reply = await _run(state, tmp_path, "snapshot")
    assert "report.csv failed: canceled" in reply["output"]
    assert _saved(tmp_path) == {}


@pytest.mark.asyncio
async def test_a_download_is_reported_to_the_tab_it_came_from(tmp_path):
    mine, other = _Page("https://mine.example/"), _Page("https://other.example/")
    state, session = await _open(mine, other)
    session.tabs["inbox"] = daemon.Tab("inbox", other)
    other.download("other.csv")

    assert "other.csv" not in (await _run(state, tmp_path, "snapshot"))["output"]
    mine.download("mine.csv")
    reply = await _run(state, tmp_path, "snapshot", tab="inbox")
    assert "other.csv" in reply["output"]
    assert "mine.csv" not in reply["output"]


@pytest.mark.asyncio
async def test_a_host_pages_download_is_left_to_the_host(tmp_path):
    page = _Page()
    state, _ = await _open(page, uses_host_context=True)
    page.download("private.pdf")
    assert "private.pdf" not in (await _run(state, tmp_path, "snapshot"))["output"]
    assert _saved(tmp_path) == {}


@pytest.mark.asyncio
async def test_go_back_after_a_download_returns_to_the_page_before(tmp_path):
    page = _Page()
    state, _ = await _open(page)

    async def goto(url, **_options):
        if url.endswith(".csv"):
            page.download("f.csv")
            raise RuntimeError("Page.goto: Download is starting")
        page.url = url

    page.goto = AsyncMock(side_effect=goto)
    for url in ("https://site.example/1", "https://site.example/2", "https://site.example/f.csv"):
        await _run(state, tmp_path, "goto", [url])
    await _run(state, tmp_path, "go-back")
    assert page.url == "https://site.example/1"


@pytest.mark.asyncio
async def test_goto_a_download_the_host_keeps_fails_instead_of_looking_done(tmp_path, monkeypatch):
    monkeypatch.setattr(daemon, "DOWNLOAD_WAIT_SECONDS", 0.01)
    page = _Page()
    page.goto = AsyncMock(side_effect=RuntimeError("Page.goto: Download is starting"))
    state, _ = await _open(page, uses_host_context=True)
    reply = await _run(state, tmp_path, "goto", ["https://site.example/f.csv"])
    assert reply["success"] is False
    assert "download is starting" in reply["output"].lower()


def _never_loads(page):
    """The page arrives, but Chrome never reports its `load` event."""

    async def wait(_state, timeout):
        await asyncio.Event().wait()

    page.wait_for_load_state = AsyncMock(side_effect=wait)
    page.evaluate = AsyncMock(return_value="complete")


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["goto", "reload"])
async def test_a_page_that_goes_to_a_file_as_it_loads_has_loaded(tmp_path, monkeypatch, command):
    """Chrome never reports `load` for it, and the command waited for that until it timed out."""
    monkeypatch.setattr(daemon, "LOAD_EVENT_SECONDS", 0.01)
    page = _Page()
    _never_loads(page)
    state, _ = await _open(page)
    page.goto = page.reload = AsyncMock(side_effect=lambda *_args, **_options: page.download("file.zip", b"zip"))

    args = ["https://site.example/"] if command == "goto" else []
    before = len(asyncio.all_tasks())
    reply = await asyncio.wait_for(_run(state, tmp_path, command, args), 2)
    await asyncio.sleep(0)

    assert reply["success"] is True
    assert _saved(tmp_path) == {"file.zip": b"zip"}
    assert len(asyncio.all_tasks()) == before


@pytest.mark.asyncio
async def test_the_page_before_the_navigation_does_not_count_as_loaded(tmp_path, monkeypatch):
    """It is complete, and it can change its own address while the new page is on its way."""
    monkeypatch.setattr(daemon, "LOAD_EVENT_SECONDS", 0.01)
    page = _Page()
    _never_loads(page)
    state, _ = await _open(page)

    async def goto(_url, **_options):
        for handler in list(page.handlers.get("framenavigated", [])):
            handler(MagicMock(parent_frame=None))
        await asyncio.sleep(0.1)
        raise RuntimeError("Page.goto: net::ERR_CONNECTION_REFUSED")

    page.goto = AsyncMock(side_effect=goto)
    reply = await asyncio.wait_for(_run(state, tmp_path, "goto", ["https://site.example/slow"]), 2)

    assert reply["success"] is False
    page.evaluate.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_page_that_is_still_loading_is_waited_for(tmp_path, monkeypatch):
    """Also when a script replaces the page meanwhile."""
    monkeypatch.setattr(daemon, "LOAD_EVENT_SECONDS", 0.01)
    page = _Page()
    state, _ = await _open(page)
    loaded = asyncio.Event()

    async def wait(_state, timeout):
        await loaded.wait()

    page.wait_for_load_state = AsyncMock(side_effect=wait)
    page.evaluate = AsyncMock(
        side_effect=itertools.cycle(["interactive", "complete", RuntimeError("context was destroyed")])
    )
    running = asyncio.create_task(_run(state, tmp_path, "goto", ["https://site.example/slow"]))
    await asyncio.sleep(0.1)
    assert page.evaluate.await_count > 2
    assert not running.done()

    loaded.set()
    assert (await asyncio.wait_for(running, 2))["success"] is True


@pytest.mark.asyncio
async def test_an_armed_debugger_does_not_pause_on_the_check(tmp_path, monkeypatch):
    monkeypatch.setattr(daemon, "LOAD_EVENT_SECONDS", 0.01)
    page = _Page()
    _never_loads(page)
    debugger = MagicMock(armed=True)

    waiting = asyncio.create_task(daemon._load(page, page.goto, debugger))
    await asyncio.sleep(0.1)
    page.evaluate.assert_not_awaited()
    assert not waiting.done()

    debugger.armed = False
    await asyncio.wait_for(waiting, 2)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "options, total", [({}, 30_000), ({"timeout-navigation": "9000"}, 9_000), ({"timeout-action": "8000"}, 8_000)]
)
async def test_arriving_and_loading_share_one_timeout(tmp_path, options, total):
    page = _Page()
    page.set_default_timeout = page.set_default_navigation_timeout = MagicMock()
    state, _ = await _open(page)

    async def goto(_url, **_options):
        await asyncio.sleep(0.05)

    async def wait(_state, timeout):
        assert total - 2_000 < timeout < total - 30
        raise RuntimeError(f"Page.wait_for_load_state: Timeout {timeout}ms exceeded.")

    page.goto = AsyncMock(side_effect=goto)
    page.wait_for_load_state = AsyncMock(side_effect=wait)
    reply = await _run(state, tmp_path, "goto", ["https://site.example/slow"], **options)

    assert reply["output"].startswith(f"Error: goto timed out after {total // 1000}s\n")
