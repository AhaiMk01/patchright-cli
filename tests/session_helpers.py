"""Sessions for unit tests, set up the way the daemon does it."""

import asyncio
from unittest.mock import MagicMock

from patchright_cli.daemon import Attached

ENDPOINT = "http://127.0.0.1:9222"


def attached(*, host: bool = False, browser=None) -> Attached:
    """The mode of a session made with `attach`, in the Host Context if `host`. Its browser is still there."""
    return Attached(ENDPOINT, browser or MagicMock(), host_context=host)


async def report_page(session, page) -> None:
    """Chrome reports `page`, and the session finds out who opened it."""
    session._on_page(page)
    for _ in range(10):
        await asyncio.sleep(0)
