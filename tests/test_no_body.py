"""A snapshot of a page without a body. tests/test_e2e.py::TestFileOnLoad checks the same with a real Chrome."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from tests.test_downloads import _open, _Page, _run


async def _snapshot(tmp_path, state_and_body, bodies=0, debugging=False):
    """`bodies`: how many the snapshot's own selector finds."""
    page = _Page()
    page.evaluate = AsyncMock(return_value=state_and_body)
    if isinstance(state_and_body, Exception):
        page.evaluate.side_effect = state_and_body
    page.locator = MagicMock(return_value=MagicMock(count=AsyncMock(return_value=bodies)))
    state, session = await _open(page)
    if debugging:
        session.debugger = MagicMock(armed=True, paused=False)
    reply = await _run(state, tmp_path, "snapshot")
    assert reply["success"] is True, reply
    return page


@pytest.mark.parametrize(
    "answer, bodies",
    [
        (["loading", False], 0),
        (["interactive", False], 0),
        (["complete", True], 1),
        (["complete", False], 1),
        (RuntimeError("the page navigated away"), 0),
    ],
    ids=["still-loading", "still-parsing", "has-a-body", "body-moved-elsewhere", "no-answer"],
)
async def test_a_body_that_is_there_or_may_come_is_waited_for(tmp_path, answer, bodies):
    page = await _snapshot(tmp_path, answer, bodies)
    page.aria_snapshot.assert_awaited_once()


async def test_a_complete_document_without_a_body_is_empty(tmp_path):
    page = await _snapshot(tmp_path, ["complete", False])
    page.aria_snapshot.assert_not_awaited()


async def test_the_debugger_is_not_given_one_more_call_to_pause(tmp_path):
    page = await _snapshot(tmp_path, ["complete", False], debugging=True)
    page.evaluate.assert_not_awaited()
    page.aria_snapshot.assert_awaited_once()
