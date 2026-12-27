"""Fakes for handler tests that act on snapshot refs, with no browser."""

from unittest.mock import AsyncMock, MagicMock

# A tab's last full snapshot, as Playwright's AI mode prints it.
DEFAULT_RAW = "\n".join(
    [
        "- generic [active] [ref=e1]:",
        *(f'  - button "Button {n}" [ref=e{n}]' for n in range(2, 10)),
    ]
)


def use_refs(session, locator=None, raw: str = DEFAULT_RAW, count: int = 1):
    """Make `session` resolve refs in `raw` to `locator` through page.get_by_ref.

    Returns the locator, whose count() reports `count` matches.
    """
    locator = locator if locator is not None else MagicMock()
    if not isinstance(getattr(locator, "count", None), AsyncMock):
        locator.count = AsyncMock(return_value=count)
    session.last_raw = raw
    session.page.get_by_ref = MagicMock(return_value=locator)
    return locator


class FakeCdp:
    """A CDP session whose events a test sends with `emit`."""

    def __init__(self):
        self.handlers = {}
        self.send = AsyncMock(return_value={"targetInfo": {"targetId": "opener"}})
        self.detach = AsyncMock()

    def on(self, event, handler):
        self.handlers.setdefault(event, []).append(handler)

    def remove_listener(self, event, handler):
        self.handlers[event].remove(handler)

    def emit(self, event, **params):
        for handler in list(self.handlers.get(event, [])):
            handler(params)


def use_link(page, locator, href):
    """Make `locator` a link to `href` in the main frame of `page`, and return the CDP session its click watches."""
    cdp = FakeCdp()
    page.context.new_cdp_session = AsyncMock(return_value=cdp)
    page.context.pages = [page]
    page.main_frame = MagicMock(page=page, parent_frame=None)
    page.opener = AsyncMock(return_value=None)
    locator.evaluate = AsyncMock(return_value=href)
    locator.element_handle = AsyncMock(
        return_value=MagicMock(owner_frame=AsyncMock(return_value=MagicMock(parent_frame=None)))
    )
    return cdp
