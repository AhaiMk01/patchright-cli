"""`--timeout-action` and `--timeout-navigation`, held by the command that asked for them.

Playwright can only set a default timeout on the page, where it stays, and where every caller on the tab meets it.
"""

from __future__ import annotations

import contextlib
from contextvars import ContextVar
from dataclasses import dataclass

from patchright._impl._helper import TimeoutSettings


@dataclass
class _Limits:
    """In milliseconds. 0 is no limit, None leaves it to the page."""

    action: float | None
    navigation: float | None


# The daemon runs each command in a task of its own, so commands on one page at the same time do not see each other's.
_LIMITS: ContextVar[_Limits | None] = ContextVar("patchright_command_limits", default=None)


class _CommandTimeouts(TimeoutSettings):
    """Stands in front of a page's own settings, and answers with the limits of the command that asks."""

    def timeout(self, timeout: float | None = None) -> float:
        limits = _LIMITS.get()
        if timeout is None and limits is not None:
            timeout = limits.action
        return super().timeout(timeout)

    def navigation_timeout(self, timeout: float | None = None) -> float:
        limits = _LIMITS.get()
        if timeout is None and limits is not None:
            # As with the page's defaults: a navigation without a limit of its own has the action's.
            timeout = limits.action if limits.navigation is None else limits.navigation
        return super().navigation_timeout(timeout)


@contextlib.contextmanager
def command_timeouts(page, options: dict):
    """Run a command's calls on `page` under the limits in its `options`, which have been checked."""
    # `is not None`: a config file or a client can send the number 0.
    action, navigation = (
        None if options.get(flag) is None else float(options[flag]) for flag in ("timeout-action", "timeout-navigation")
    )
    if action is None and navigation is None:
        yield
        return
    impl = page._impl_obj
    if not isinstance(impl._timeout_settings, _CommandTimeouts):
        impl._timeout_settings = _CommandTimeouts(impl._timeout_settings)
    limits = _Limits(action, navigation)
    token = _LIMITS.set(limits)
    try:
        yield
    finally:
        _LIMITS.reset(token)
        # A task that the command started and that outlives it, such as the dashboard of `show`, still holds them.
        limits.action = limits.navigation = None
