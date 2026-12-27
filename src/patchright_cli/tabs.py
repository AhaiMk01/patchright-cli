"""Whose each page of a session is, and which page the default tab is on.

Every page has one `TabSlot`, from when Chrome reports it or a command opens it until some time after it has closed.
Its `owner` is a single value, so no page is two callers' at once, and the default tab holds a slot rather than an
index, so it cannot slide onto a neighbour. `Session` says what happened, and each method here is one transition.
Nothing in this module awaits or asks the browser.
"""

from __future__ import annotations

import contextlib
import itertools
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from enum import Enum, auto

# How many closed pages a session remembers, for popups of theirs that have not loaded yet.
MAX_CLOSED_OPENERS = 100


class Kind(Enum):
    # Just arrived. Who opened it is still being looked up, and it is not listed yet.
    PENDING = auto()
    # The default caller's. The only pages the default tab moves to on its own.
    DEFAULT = auto()
    # No tab holds it, and it came from a named tab, or in a session with named tabs from nobody knows where.
    # A caller can take it with `adopt` or `tab-select`.
    STRAY = auto()
    # In a Host Context: the Host's own, which commands leave alone.
    HOST = auto()
    # It arrived while a command was opening a page, with no known opener, so it may be that command's.
    ARRIVING = auto()
    # A command has opened it and is about to give it to its tab.
    OPENING = auto()


@dataclass(frozen=True)
class Named:
    """The page of the named tab `name`."""

    name: str


@dataclass(frozen=True, eq=False)
class Loading:
    """`tab-new` still loads this page, or the page that opened it. One object per `tab-new`, with its page's slot."""

    slot: TabSlot


Owner = Kind | Named | Loading


@dataclass(eq=False)
class TabSlot:
    """One page. Only `TabRegistry` changes it."""

    page: object
    owner: Owner = Kind.PENDING
    closed: bool = False
    # The id of its main frame. A popup still names its opener by it when Patchright no longer knows a closed one.
    frame: str | None = None
    # Set while the default tab waits to move here, which it does once the page has an address. A tab whose link is a
    # file never gets one: Chrome opens it, finds the file and closes it.
    move: int | None = None

    @property
    def listed(self) -> bool:
        return not self.closed and self.owner is not Kind.PENDING


class TabRegistry:
    def __init__(self, pages: Iterable = (), *, host_context: bool = False, ours: Iterable = ()) -> None:
        self.host_context = host_context
        # Whether the session has had a named tab. A page nobody knows the opener of may then be one's.
        self.shared = False
        ours = list(ours)
        self._slots: dict[object, TabSlot] = {
            page: TabSlot(page, Kind.HOST if host_context and page not in ours else Kind.DEFAULT) for page in pages
        }
        # The default tab's page. None while it has none: the caller then picks one, and no page takes its place.
        self._default: TabSlot | None = next(iter(self._slots.values()), None)
        # Moves of the default tab are numbered when they are asked for, so a slow one does not undo a later one.
        self._moves = itertools.count(1)
        self._last_move = 0
        # The tabs that commands are opening a page for right now, by name.
        self.opening_names: list[str] = []

    # -- reading ------------------------------------------------------------

    @property
    def pages(self) -> list:
        """The open pages in the order of `tab-list`."""
        return [slot.page for slot in self._slots.values() if slot.listed]

    @property
    def default(self):
        """The default tab's page, or None."""
        return self._default.page if self._default is not None else None

    def _owner(self, page) -> Owner:
        slot = self._slots.get(page)
        return slot.owner if slot is not None else Kind.PENDING

    def is_open(self, page) -> bool:
        slot = self._slots.get(page)
        return slot is not None and not slot.closed

    def is_placed(self, page) -> bool:
        return self._owner(page) is not Kind.PENDING

    def is_host(self, page) -> bool:
        """Whether `page` is the Host's own browsing, or may be: nothing says yet that this session opened it."""
        return self.host_context and self._owner(page) in (Kind.HOST, Kind.PENDING, Kind.ARRIVING)

    def may_be_opening(self, page) -> bool:
        """Whether `page` may belong to a tab that a command is still opening."""
        return self._owner(page) in (Kind.ARRIVING, Kind.OPENING)

    def name_of(self, page) -> str | None:
        """The name of the named tab that has `page`, if one does."""
        owner = self._owner(page)
        return owner.name if isinstance(owner, Named) else None

    @property
    def is_loading(self) -> bool:
        return any(isinstance(slot.owner, Loading) for slot in self._slots.values())

    def opener_with_frame(self, frame: str | None):
        """The page, open or closed, whose main frame has this id."""
        return next((s.page for s in self._slots.values() if frame is not None and s.frame == frame), None)

    # -- a page arrives -----------------------------------------------------

    def arrive(self, page) -> None:
        """Chrome reports `page`. Its owner is settled by `place`, unless a command claims it first."""
        self._slots.setdefault(page, TabSlot(page))

    def name_frame(self, page, frame: str) -> None:
        if (slot := self._slots.get(page)) is not None:
            slot.frame = frame

    def place(self, page, opener, named: bool | None = None) -> bool:
        """Settle whose `page` is, by the page that opened it. Returns whether the default tab waits to `follow` it.

        `named` is known when a click on a link opened it: whether a named tab clicked. A closed page is settled too,
        since its own popups inherit from it.
        """
        slot = self._slots.get(page)
        if slot is None or slot.owner is not Kind.PENDING:
            return False
        self._assign(slot, self._owner_of_arrival(opener, named))
        # While the default tab has no page, a new one came from some other tab.
        if slot.owner is Kind.DEFAULT and self._default is not None:
            slot.move = self.ask_move()
        return slot.move is not None

    def _owner_of_arrival(self, opener, named: bool | None) -> Owner:
        source = self._owner(opener)
        if isinstance(source, Loading) or source in (Kind.ARRIVING, Kind.OPENING):
            return source
        unknown = source is Kind.PENDING
        if unknown and named is None and self.opening_names:
            return Kind.ARRIVING
        if self.host_context and (unknown or source is Kind.HOST):
            return Kind.HOST
        if named is None:
            named = self.shared if unknown else source is not Kind.DEFAULT
        return Kind.STRAY if named else Kind.DEFAULT

    def follow(self, page) -> None:
        """`page` has an address, so the default tab goes there if it was waiting for that."""
        slot = self._slots.get(page)
        if slot is not None and slot.move is not None:
            move, slot.move = slot.move, None
            if slot.owner is Kind.DEFAULT:
                self._move_default(slot, move)

    # -- a command opens a page ---------------------------------------------

    @contextlib.contextmanager
    def opening(self, name: str) -> Iterator[None]:
        """A command opens a page for the tab `name`, and claims it for that tab before the block ends."""
        self.opening_names.append(name)
        try:
            yield
        finally:
            self.opening_names.remove(name)
            if not self.opening_names:
                # What nobody has claimed by now is not a command's, or its command has failed.
                unclaimed = Kind.STRAY if self.shared else Kind.DEFAULT
                for slot in self._slots.values():
                    if slot.owner is Kind.OPENING:
                        slot.owner = unclaimed
                    elif slot.owner is Kind.ARRIVING:
                        slot.owner = Kind.HOST if self.host_context else unclaimed

    def claim(self, page) -> TabSlot:
        """`page` is one that a command has opened, whether or not Chrome has reported it yet."""
        slot = self._slots.setdefault(page, TabSlot(page))
        self._assign(slot, Kind.OPENING)
        return slot

    def adopt(self, page, name: str) -> TabSlot:
        """Give `page` to the named tab `name`. The default tab moves off it."""
        if any(slot.owner == Named(name) and slot.listed and slot.page is not page for slot in self._slots.values()):
            raise ValueError(f"tab {name!r} already has a page")
        slot = self._slots.setdefault(page, TabSlot(page))
        self._assign(slot, Named(name))
        self.shared = True
        if slot is self._default:
            self._default = self._nearest(slot)
        return slot

    def start_loading(self, page) -> Loading:
        """`tab-new` loads `page`. Neither it nor a popup of it gets the default tab until that has ended."""
        slot = self._slots.setdefault(page, TabSlot(page))
        loading = Loading(slot)
        self._assign(slot, loading)
        return loading

    def finish_loading(self, loading: Loading, move: int) -> None:
        """The load has ended, well or not: the default tab goes to that page. `move` is from before it began."""
        for slot in self._slots.values():
            if slot.owner is loading:
                slot.owner = Kind.DEFAULT
        # Unless another caller has taken the page meanwhile.
        if loading.slot.owner is Kind.DEFAULT:
            self._move_default(loading.slot, move)

    def _assign(self, slot: TabSlot, owner: Owner) -> None:
        if slot.owner is Kind.PENDING:
            # It is listed from here on, after those that are listed already: their indexes stay.
            self._slots[slot.page] = self._slots.pop(slot.page, slot)
        slot.owner = owner

    # -- the default tab moves ----------------------------------------------

    def ask_move(self) -> int:
        """A number for a move of the default tab that is asked for now and made later."""
        return next(self._moves)

    def select(self, page) -> None:
        """Move the default tab to `page`."""
        slot = self._slots[page]
        if isinstance(slot.owner, Named):
            raise ValueError(f"the page belongs to the named tab {slot.owner.name!r}")
        self._move_default(slot, self.ask_move())

    def _move_default(self, slot: TabSlot, move: int) -> None:
        # The move asked for last wins, unless the page it went to is gone.
        if slot.closed or (move < self._last_move and self._default is not None):
            return
        self._last_move = max(self._last_move, move)
        self._default = slot
        if slot.owner is Kind.STRAY:
            slot.owner = Kind.DEFAULT

    def _nearest(self, slot: TabSlot) -> TabSlot | None:
        """Where the default tab goes from `slot`: the first page after it that is its own, else the last before it."""
        listed = [s for s in self._slots.values() if s.listed]
        at = listed.index(slot)
        return next(
            (s for s in (*listed[at + 1 :], *reversed(listed[:at])) if s.owner is Kind.DEFAULT and s.move is None), None
        )

    # -- a page goes --------------------------------------------------------

    def release(self, page) -> None:
        """A command closes `page`. The default tab moves on to a page of its own, if there is one."""
        if self.is_open(page):
            slot = self._slots[page]
            if slot is self._default:
                self._default = self._nearest(slot)
            self._close(slot)

    def lost(self, page) -> None:
        """Chrome reports `page` closed or crashed, whoever did it. The default tab does not move to another page."""
        if self.is_open(page):
            slot = self._slots[page]
            if slot is self._default:
                self._default = None
            self._close(slot)

    def _close(self, slot: TabSlot) -> None:
        slot.closed = True
        # Last in line to be forgotten: those that closed first go first.
        self._slots[slot.page] = self._slots.pop(slot.page)
        closed = [s.page for s in self._slots.values() if s.closed]
        for page in closed[:-MAX_CLOSED_OPENERS]:
            del self._slots[page]
