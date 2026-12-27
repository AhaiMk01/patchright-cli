import asyncio
import itertools
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from patchright_cli import daemon
from patchright_cli.daemon import DaemonState, Session, handle_command
from tests.session_helpers import attached
from tests.test_cli_axi import _run_reply


class _Page:
    def __init__(self, url="https://site.example/"):
        self.url = url
        self.handlers: dict[str, list] = {}
        self.title = AsyncMock(return_value="Site")
        self.aria_snapshot = AsyncMock(return_value='- heading "Site" [ref=e1]')
        self.goto = AsyncMock()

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

        item = MagicMock(page=self, suggested_filename=name, failure=failure, delete=AsyncMock(), cancel=AsyncMock())
        item.path = AsyncMock(return_value=Path("no-such-artifact"))
        item.save_as = AsyncMock(side_effect=lambda path: Path(path).write_bytes(content))
        for handler in self.handlers.get("download", []):
            handler(item)
        return item


async def _open(*pages, **session_options):
    session = Session("default", MagicMock(), list(pages), **session_options)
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

    async def goto(_url):
        page.download("report.csv")
        raise RuntimeError("Page.goto: Download is starting\nCall log:\n  - navigating")

    page.goto = AsyncMock(side_effect=goto)
    reply = await _run(state, tmp_path, "goto", ["https://site.example/report"])

    assert reply["success"] is True
    assert _saved(tmp_path) == {"report.csv": b"a,b\n"}
    path = str(tmp_path / ".patchright-cli" / "report.csv")
    assert f"### Downloads\n- Saved to {path}" in reply["output"]
    assert reply["downloads"] == [{"state": "saved", "path": path, "suggested_filename": "report.csv"}]
    assert "Page URL: https://site.example/\n" in reply["output"]


@pytest.mark.asyncio
async def test_the_reply_names_the_file_when_chrome_reports_the_download_after_the_error(tmp_path):
    page = _Page()
    state, _ = await _open(page)

    async def goto(_url):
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
    second = await _run(state, tmp_path, "wait", ["0"])
    assert "report.csv" not in second["output"]
    assert "downloads" not in second


@pytest.mark.asyncio
async def test_an_unfinished_download_is_saved_by_a_later_command(tmp_path, monkeypatch):
    monkeypatch.setattr(daemon, "DOWNLOAD_WAIT_SECONDS", 0.01)
    page = _Page()
    state, _ = await _open(page)
    finished = asyncio.Event()
    page.download("big.zip", finished=finished)

    reply = await _run(state, tmp_path, "snapshot")
    assert "big.zip is still downloading" in reply["output"]
    assert reply["downloads"] == [{"state": "downloading", "suggested_filename": "big.zip"}]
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
    assert reply["downloads"] == [{"state": "failed", "suggested_filename": "report.csv", "error": "canceled"}]
    assert _saved(tmp_path) == {}


@pytest.mark.asyncio
async def test_a_download_is_reported_to_the_tab_it_came_from(tmp_path):
    mine, other = _Page("https://mine.example/"), _Page("https://other.example/")
    state, session = await _open(mine, other)
    session.adopt_page("inbox", other)
    other.download("other.csv")

    assert "other.csv" not in (await _run(state, tmp_path, "snapshot"))["output"]
    mine.download("mine.csv")
    reply = await _run(state, tmp_path, "snapshot", tab="inbox")
    assert "other.csv" in reply["output"]
    assert "mine.csv" not in reply["output"]


@pytest.mark.asyncio
async def test_a_host_pages_download_is_left_to_the_host(tmp_path):
    page = _Page()
    state, _ = await _open(page, mode=attached(host=True))
    page.download("private.pdf")
    assert "private.pdf" not in (await _run(state, tmp_path, "snapshot"))["output"]
    assert _saved(tmp_path) == {}


@pytest.mark.asyncio
async def test_go_back_after_a_download_returns_to_the_page_before(tmp_path):
    page = _Page()
    state, _ = await _open(page)

    async def goto(url):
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
@pytest.mark.parametrize("command", ["goto", "reload", "tab-new", "open"])
async def test_a_file_url_in_a_host_context_succeeds_at_once(tmp_path, command):
    """That Chrome saves the file and reports no download, and the command waited 5 s for one (#94)."""
    page = _site("https://site.example/", reports=False)
    page.reload = AsyncMock(side_effect=RuntimeError("Page.reload: Download is starting"))
    state, _, _ = await _browser(page, mode=attached(host=True), own_pages=[page] if command == "reload" else [])
    args = [] if command == "reload" else ["https://site.example/f.csv"]

    reply = await asyncio.wait_for(_run(state, tmp_path, command, args), 1)

    assert reply["success"] is True, reply
    assert reply["downloads"] == [{"state": "left_to_host"}]
    assert "that Chrome saves it in its own download folder" in reply["output"]


@pytest.mark.asyncio
async def test_a_navigation_that_fails_in_a_host_context_still_fails(tmp_path):
    page = _Page()
    page.goto = AsyncMock(side_effect=RuntimeError("Page.goto: net::ERR_NAME_NOT_RESOLVED"))
    state, _ = await _open(page, mode=attached(host=True), own_pages=[page])
    reply = await _run(state, tmp_path, "goto", ["https://nope.example/"])
    assert reply["success"] is False
    assert "downloads" not in reply


def _site(url="about:blank", *, reports=True):
    """A page of a site where a `.zip` URL is a file. A Host Context `reports` no download."""
    page = _Page(url)
    page.files = []

    async def goto(address, **_options):
        if address.endswith((".zip", ".csv")):
            if reports:
                page.files.append(page.download(address.rsplit("/", 1)[1], b"zip"))
            raise RuntimeError("Page.goto: Download is starting")
        page.url = address

    page.goto = AsyncMock(side_effect=goto)
    return page


async def _browser(page, **session_options):
    """A daemon with one running session on `page`; new pages arrive as Chrome's do."""
    state = DaemonState()
    session = Session("default", MagicMock(), [page], **session_options)
    await session.setup_listeners()
    state.sessions["default"] = session
    on = {call.args[0]: call.args[1] for call in session.context.on.call_args_list}

    async def new_page():
        opened = _site(reports=not session.uses_host_context)
        opened.opener = AsyncMock(return_value=None)
        on["page"](opened)
        await asyncio.sleep(0)
        return opened

    session.context.new_page = AsyncMock(side_effect=new_page)
    session.context.new_cdp_session = AsyncMock(side_effect=RuntimeError("no CDP here"))
    return state, session, on["page"]


ZIP = "https://site.example/f.zip"
REFUSED = [{"state": "refused", "suggested_filename": "f.zip"}]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "command, options",
    [("open", {}), ("open", {"tab": "work"}), ("background-open", {})],
    ids=["default-tab", "named-tab", "background-open"],
)
async def test_open_no_downloads_of_a_file_succeeds_and_saves_nothing(tmp_path, command, options):
    state, session, _ = await _browser(_site())

    reply = await _run(state, tmp_path, command, [ZIP], **options, **{"no-downloads": True})

    assert reply["success"] is True, reply
    assert reply["downloads"] == REFUSED
    assert "- f.zip was refused (--no-downloads)" in reply["output"]
    assert _saved(tmp_path) == {}
    download = session.tabs[options.get("tab", "default")].page or session.page
    download.files[0].cancel.assert_awaited()
    download.files[0].delete.assert_awaited()
    download.files[0].save_as.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["open", "background-open"])
async def test_open_no_downloads_without_a_url_holds_for_the_tab_it_is_on(tmp_path, command):
    page = _site()
    state, session, _ = await _browser(page)
    session.background = command == "background-open"

    assert (await _run(state, tmp_path, command, **{"no-downloads": True}))["success"] is True
    reply = await _run(state, tmp_path, "goto", [ZIP])

    assert reply["downloads"] == REFUSED


@pytest.mark.asyncio
async def test_no_downloads_holds_until_the_tab_closes(tmp_path):
    state, _, _ = await _browser(_site())
    await _run(state, tmp_path, "open", tab="work", **{"no-downloads": True})

    again = await _run(state, tmp_path, "open", [ZIP], tab="work")
    assert again["downloads"] == REFUSED

    await _run(state, tmp_path, "close", tab="work")
    reopened = await _run(state, tmp_path, "open", [ZIP], tab="work")
    assert reopened["downloads"][0]["state"] == "saved"


@pytest.mark.asyncio
async def test_no_downloads_leaves_other_tabs_alone(tmp_path):
    state, _, _ = await _browser(_site())
    await _run(state, tmp_path, "open", tab="quiet", **{"no-downloads": True})

    reply = await _run(state, tmp_path, "goto", [ZIP])

    assert reply["downloads"][0]["state"] == "saved"
    assert _saved(tmp_path) == {"f.zip": b"zip"}


@pytest.mark.asyncio
async def test_a_download_from_before_no_downloads_is_still_saved(tmp_path, monkeypatch):
    monkeypatch.setattr(daemon, "DOWNLOAD_WAIT_SECONDS", 0.01)
    page = _site()
    state, _, _ = await _browser(page)
    finished = asyncio.Event()
    item = page.download("big.zip", finished=finished)
    await _run(state, tmp_path, "snapshot")

    await _run(state, tmp_path, "open", **{"no-downloads": True})
    finished.set()
    reply = await _run(state, tmp_path, "wait", ["0"])

    assert reply["downloads"][0]["state"] == "saved"
    item.cancel.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("flag", [True, False], ids=["no-downloads", "plain"])
@pytest.mark.parametrize("ticks", [0, 1], ids=["at once", "later"])
async def test_a_popup_takes_downloads_as_its_opener_does(tmp_path, flag, ticks):
    """Also a download that starts before the daemon knows which page opened the popup."""
    page, popup = _site(), _site("https://site.example/popup")
    state, _, arrive = await _browser(page)
    await _run(state, tmp_path, "open", **({"no-downloads": True} if flag else {}))
    known = asyncio.Event()

    async def opener():
        await known.wait()
        return page

    popup.opener = opener
    arrive(popup)
    for _ in range(ticks):
        await asyncio.sleep(0)
    item = popup.download("f.zip", b"zip")
    known.set()
    reply = await _run(state, tmp_path, "snapshot")

    assert [d["state"] for d in reply["downloads"]] == ["refused" if flag else "saved"]
    assert item.cancel.await_count == (1 if flag else 0)


@pytest.mark.asyncio
async def test_no_downloads_cannot_work_in_a_host_context_and_says_so(tmp_path):
    state, _, _ = await _browser(_site(reports=False), mode=attached(host=True))

    reply = await _run(state, tmp_path, "open", [ZIP], **{"no-downloads": True})

    assert reply["success"] is True, reply
    assert reply["output"].startswith(f"Note: {daemon.NO_DOWNLOADS_IGNORED_NOTE}\n")
    assert reply["downloads"] == [{"state": "left_to_host"}]


async def _marked(page=None):
    """A daemon whose default tab, on `page`, takes no downloads."""
    page = page or _site()
    state, session, arrive = await _browser(page)
    return state, session, arrive, page


def _popup_of(opener, arrive, known=None):
    """A popup that arrives as Chrome's do. Its opener is looked up once `known` is set."""
    popup = _site("https://site.example/popup")

    async def look_up():
        if known is not None:
            await known.wait()
        return opener

    popup.opener = look_up
    arrive(popup)
    return popup


@pytest.mark.asyncio
@pytest.mark.parametrize("stalled", ["placement", "cancel", "delete"])
async def test_no_reply_waits_longer_for_a_refusal_than_for_a_download(tmp_path, monkeypatch, stalled):
    monkeypatch.setattr(daemon, "DOWNLOAD_WAIT_SECONDS", 0.05)
    state, _, arrive, page = await _marked()
    await _run(state, tmp_path, "open", **{"no-downloads": True})
    free = asyncio.Event()

    async def stall():
        await free.wait()

    if stalled == "placement":
        page = _popup_of(page, arrive, known=free)
        await asyncio.sleep(0)
    item = page.download("f.zip", b"zip")
    if stalled != "placement":
        getattr(item, stalled).side_effect = stall

    first = await asyncio.wait_for(_run(state, tmp_path, "wait", ["0"]), 1)
    assert first["downloads"] == [{"state": "downloading", "suggested_filename": "f.zip"}]
    free.set()
    then = await asyncio.wait_for(_run(state, tmp_path, "wait", ["0"]), 1)
    assert then["downloads"] == REFUSED
    assert _saved(tmp_path) == {}


def _artifact(item, tmp_path, *, deletable=True):
    """Give `item` the file Chrome wrote for it."""
    artifact = tmp_path / "artifact"
    artifact.write_bytes(b"zip")
    item.path.return_value = artifact
    if deletable:
        item.delete.side_effect = lambda: artifact.unlink(missing_ok=True)
    return artifact


@pytest.mark.asyncio
async def test_a_cancel_that_fails_does_not_keep_the_file(tmp_path):
    state, _, _, page = await _marked()
    await _run(state, tmp_path, "open", **{"no-downloads": True})
    item = page.download("f.zip")
    item.cancel.side_effect = RuntimeError("no such download")
    artifact = _artifact(item, tmp_path)

    reply = await _run(state, tmp_path, "wait", ["0"])

    assert reply["downloads"] == REFUSED
    assert not artifact.exists()


@pytest.mark.asyncio
async def test_a_refused_file_that_cannot_be_deleted_is_not_called_refused(tmp_path):
    """Playwright says nothing when its delete fails."""
    state, _, _, page = await _marked()
    await _run(state, tmp_path, "open", **{"no-downloads": True})
    item = page.download("f.zip")
    artifact = _artifact(item, tmp_path, deletable=False)

    reply = await _run(state, tmp_path, "wait", ["0"])

    [entry] = reply["downloads"]
    assert entry["state"] == "failed"
    assert str(artifact) in entry["error"]
    assert "f.zip failed: could not delete" in reply["output"]


@pytest.mark.asyncio
async def test_the_flag_leaves_a_download_that_started_in_the_same_turn(tmp_path):
    state, _, _, page = await _marked()
    opening = asyncio.ensure_future(_run(state, tmp_path, "open", **{"no-downloads": True}))
    # The `open` has not run yet.
    item = page.download("f.zip", b"zip")

    replies = [await opening, await _run(state, tmp_path, "wait", ["0"])]

    assert [d["state"] for reply in replies for d in reply.get("downloads", [])] == ["saved"]
    item.cancel.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("flag", [True, False], ids=["refused", "saved"])
async def test_a_popups_download_is_listed_by_the_page_that_started_it(tmp_path, flag):
    state, session, arrive, _ = await _marked()
    await _run(state, tmp_path, "open", tab="work", **({"no-downloads": True} if flag else {}))
    popup = session.tabs["work"].page
    for _ in range(2):
        popup = _popup_of(popup, arrive)
        await asyncio.sleep(0.01)
    session.context.pages = [*session.context.pages, popup]

    async def listed(**tab):
        reply = await _run(state, tmp_path, "wait", ["0"], **tab)
        return [d["state"] for d in reply.get("downloads", [])]

    expected = ["refused" if flag else "saved"]
    popup.download("f.zip", b"zip")
    assert await listed(tab="work") == []
    assert await listed() == expected

    index = str(session.pages.index(popup))
    assert (await _run(state, tmp_path, "adopt", [index], tab="child"))["success"] is True
    popup.download("g.zip", b"zip")
    assert await listed() == []
    assert await listed(tab="child") == expected


@pytest.mark.asyncio
async def test_a_page_that_does_not_answer_does_not_hold_up_the_open(tmp_path, monkeypatch):
    monkeypatch.setattr(daemon, "PLACING_SECONDS", 0.05)
    state, session, _ = await _browser(_site())

    async def silent(_page):
        await asyncio.Event().wait()

    session.context.new_cdp_session = AsyncMock(side_effect=silent)

    reply = await asyncio.wait_for(_run(state, tmp_path, "open", [ZIP], **{"no-downloads": True}), 1)

    assert reply["downloads"] == REFUSED


@pytest.mark.asyncio
async def test_a_phrase_in_a_call_log_does_not_make_a_failure_a_file(tmp_path):
    page = _Page()
    log = 'Call log:\n  - navigating to "https://site.example/Download is starting"'
    page.goto = AsyncMock(side_effect=RuntimeError(f"Page.goto: net::ERR_EMPTY_RESPONSE\n{log}"))
    state, _ = await _open(page, mode=attached(host=True), own_pages=[page])

    reply = await _run(state, tmp_path, "goto", ["https://site.example/Download is starting"])

    assert reply["success"] is False
    assert "downloads" not in reply


def test_json_output_shows_the_downloads(monkeypatch, capsys):
    downloads = [{"state": "saved", "path": "/work/.patchright-cli/f.zip", "suggested_filename": "f.zip"}]
    reply = {"success": True, "output": "### Downloads", "downloads": downloads}
    code, out = _run_reply(["goto", "https://site.example/f.zip", "--json"], reply, monkeypatch, capsys)
    assert code == 0
    assert json.loads(out)["downloads"] == downloads


def _fire(page, event, value) -> None:
    for handler in list(page.handlers.get(event, [])):
        handler(value)


def _answer(page, status=200) -> None:
    _fire(page, "response", MagicMock(frame=page.main_frame, status=status))


def _change_address(page) -> None:
    _fire(page, "framenavigated", page.main_frame)


@pytest.fixture
def loading(monkeypatch):
    """A page whose document is complete at once, and whose `goto` and `reload` run `loading.steps` and never end."""
    monkeypatch.setattr(daemon, "LOAD_EVENT_SECONDS", 0.01)
    page = _Page()
    page.main_frame = MagicMock()
    page.evaluate = AsyncMock(return_value="complete")
    page.steps = lambda: None
    page.finish = asyncio.Event()

    async def navigate(*_args):
        page.steps()
        await page.finish.wait()

    page.goto = page.reload = AsyncMock(side_effect=navigate)
    return page


def _arrive(page) -> None:
    _answer(page)
    _change_address(page)


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["goto", "reload"])
async def test_a_page_that_goes_to_a_file_as_it_loads_has_loaded(tmp_path, loading, command):
    """Chrome never reports `load` for it, and the command waited for that until it timed out."""
    state, _ = await _open(loading)
    before = len(asyncio.all_tasks()), {event: len(handlers) for event, handlers in loading.handlers.items()}

    def steps():
        _arrive(loading)
        loading.download("file.zip", b"zip")

    loading.steps = steps
    args = ["https://site.example/"] if command == "goto" else []
    reply = await asyncio.wait_for(_run(state, tmp_path, command, args), 2)
    await asyncio.sleep(0)

    assert reply["success"] is True
    assert _saved(tmp_path) == {"file.zip": b"zip"}
    after = len(asyncio.all_tasks()), {event: len(handlers) for event, handlers in loading.handlers.items() if handlers}
    assert after == before


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "steps",
    [
        [_change_address],
        [lambda page: _answer(page, 302), _change_address],
        [lambda page: _fire(page, "response", MagicMock(status=200)), _change_address],
    ],
    ids=["no-answer", "redirect", "answer-for-an-iframe"],
)
async def test_the_page_before_the_navigation_does_not_count_as_loaded(tmp_path, loading, steps):
    """It is complete, and it can change its own address while the new page is on its way."""
    state, _ = await _open(loading)
    loading.steps = lambda: [step(loading) for step in steps]

    running = asyncio.create_task(_run(state, tmp_path, "goto", ["https://site.example/slow"]))
    await asyncio.sleep(0.1)
    loading.evaluate.assert_not_awaited()
    assert not running.done()

    loading.finish.set()
    assert (await asyncio.wait_for(running, 2))["success"] is True


@pytest.mark.asyncio
async def test_a_page_that_is_still_loading_is_waited_for(tmp_path, loading):
    """Also when a script replaces the page meanwhile."""
    state, _ = await _open(loading)
    loading.steps = lambda: _arrive(loading)
    loading.evaluate.side_effect = itertools.cycle(["interactive", "complete", RuntimeError("context was destroyed")])

    running = asyncio.create_task(_run(state, tmp_path, "goto", ["https://site.example/slow"]))
    await asyncio.sleep(0.2)
    assert loading.evaluate.await_count > 2
    assert not running.done()

    loading.finish.set()
    assert (await asyncio.wait_for(running, 2))["success"] is True


@pytest.mark.asyncio
async def test_a_debugger_is_not_met_by_the_check(loading):
    debugging = True
    loading.steps = lambda: _arrive(loading)

    waiting = asyncio.create_task(daemon._load(loading, loading.reload, lambda: debugging))
    await asyncio.sleep(0.05)
    # What arrived while the debugger held the navigation was not this navigation.
    debugging = False
    await asyncio.sleep(0.05)
    assert not waiting.done()
    loading.evaluate.assert_not_awaited()

    _arrive(loading)
    debugging = True
    await asyncio.sleep(0.05)
    assert not waiting.done()
    loading.evaluate.assert_not_awaited()

    debugging = False
    await asyncio.wait_for(waiting, 2)
