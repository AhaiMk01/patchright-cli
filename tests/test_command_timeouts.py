"""`--timeout-action` and `--timeout-navigation` hold for their own command, not for the page (#107)."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from patchright._impl._helper import TimeoutSettings

from patchright_cli.daemon import DaemonState, Session, handle_command

DEFAULTS = (30_000, 30_000)


class _Page:
    """A page with Playwright's own timeout settings. `wait --url` notes the (action, navigation) limits it runs under."""

    def __init__(self):
        settings = TimeoutSettings(None)
        self._impl_obj = SimpleNamespace(_timeout_settings=settings)
        self.set_default_timeout = settings.set_default_timeout
        self.set_default_navigation_timeout = settings.set_default_navigation_timeout
        self.url = "https://site.example/"
        self.title = AsyncMock(return_value="Site")
        self.aria_snapshot = AsyncMock(return_value='- heading "Site" [ref=e1]')
        self.bring_to_front = AsyncMock()
        self.goto = AsyncMock()
        self.on = self.remove_listener = MagicMock()
        self.is_closed = lambda: False
        self.main_frame = object()
        self.limits: dict[str, tuple[float, float]] = {}
        self.while_waiting = {}

    def current_limits(self) -> tuple[float, float]:
        settings = self._impl_obj._timeout_settings
        return settings.timeout(), settings.navigation_timeout()

    async def wait_for_url(self, pattern):
        if pattern in self.while_waiting:
            await self.while_waiting[pattern]()
        self.limits[pattern] = self.current_limits()


@pytest.fixture
def page():
    return _Page()


@pytest.fixture
def run(page):
    context = MagicMock(new_page=AsyncMock(side_effect=_Page))
    state = DaemonState()
    state.sessions["default"] = Session("default", context, [page, _Page()])

    async def send(command, *args, **options):
        options = {name.replace("_", "-"): value for name, value in options.items()}
        return await handle_command(state, {"command": command, "args": list(args), "options": options})

    return send


@pytest.mark.parametrize(
    "options, limits",
    [
        ({}, DEFAULTS),
        ({"timeout_action": "200", "timeout_navigation": "100"}, (200, 100)),
        ({"timeout_navigation": "100"}, (30_000, 100)),
        # As in Playwright, a navigation without a limit of its own has the action's.
        ({"timeout_action": "200"}, (200, 200)),
        # 0 is no limit. A config file can send it as a number.
        ({"timeout_action": 0, "timeout_navigation": "0"}, (0, 0)),
    ],
)
async def test_a_command_runs_under_its_own_limits(page, run, options, limits):
    assert (await run("wait", url="own", **options))["success"] is True

    assert page.limits["own"] == limits


@pytest.mark.parametrize(
    "command, args",
    [
        ("title", []),
        ("goto", ["https://b.example"]),
        ("open", []),
        ("open", ["https://b.example"]),
        ("tab-new", []),
        ("tab-new", ["https://b.example"]),
        ("tab-select", ["1"]),
        ("tab-list", []),
        ("hover", ["e9"]),  # fails: there is no such ref
    ],
)
async def test_the_next_command_has_the_defaults_again(page, run, command, args):
    reply = await run(command, *args, timeout_action="60", timeout_navigation="50")
    assert reply["success"] is (command != "hover"), reply

    assert (await run("tab-select", "0"))["success"] is True
    await run("wait", url="next")

    assert page.limits["next"] == DEFAULTS


async def test_commands_running_at_once_on_one_page_keep_their_own_limits(page, run):
    started, release = [], asyncio.Event()

    async def hold():
        started.append(True)
        await release.wait()

    page.while_waiting = dict.fromkeys(("short", "long", "none"), hold)
    commands = [
        asyncio.create_task(run("wait", url="short", timeout_action="2", timeout_navigation="1")),
        asyncio.create_task(run("wait", url="long", timeout_action="4000", timeout_navigation="3000")),
        asyncio.create_task(run("wait", url="none")),
    ]
    while len(started) < 3:
        await asyncio.sleep(0)
    release.set()
    await asyncio.gather(*commands)

    assert page.limits == {"short": (2, 1), "long": (4000, 3000), "none": DEFAULTS}


async def test_a_task_that_outlives_its_command_has_the_defaults(page, run):
    """`show` starts the dashboard, which takes screenshots of the page long after its command is over."""
    ended = asyncio.Event()
    later = []

    async def leave_a_task():
        async def after_the_command():
            await ended.wait()
            return page.current_limits()

        later.append(asyncio.create_task(after_the_command()))

    page.while_waiting = {"starts": leave_a_task}
    await run("wait", url="starts", timeout_action="2", timeout_navigation="1")
    ended.set()

    assert await later[0] == DEFAULTS
