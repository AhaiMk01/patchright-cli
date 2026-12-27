"""The registry's transitions: whose each page is, and where the default tab goes. No browser, no event loop."""

import random

import pytest

from patchright_cli import tabs
from patchright_cli.tabs import TabRegistry


def _arrive(registry, page, opener=None, *, named=None, address=True):
    """Chrome reports `page`, opened by `opener`."""
    registry.arrive(page)
    if registry.place(page, opener, named) and address:
        registry.follow(page)
    return page


def _open(registry, page, name):
    """A command opens `page` for the named tab `name`."""
    with registry.opening(name):
        registry.claim(page)
        registry.adopt(page, name)
    return page


def _tab_new(registry, page):
    """`tab-new` has its page, which still loads. Returns what ends the load."""
    move = registry.ask_move()
    with registry.opening("default"):
        registry.claim(page)
        loading = registry.start_loading(page)
    return lambda: registry.finish_loading(loading, move)


# -- arrival ------------------------------------------------------------------


def test_a_page_is_not_listed_until_its_owner_is_known():
    registry = TabRegistry(["mine"])
    registry.arrive("popup")
    assert registry.pages == ["mine"] and not registry.is_placed("popup")
    registry.place("popup", "mine")
    assert registry.pages == ["mine", "popup"] and registry.is_placed("popup")


def test_pages_are_listed_in_the_order_their_owners_became_known():
    """An index that a caller has read stays right when a slow lookup ends."""
    registry = TabRegistry(["mine"])
    registry.arrive("slow")
    _arrive(registry, "quick", "mine")
    registry.place("slow", "mine")
    assert registry.pages == ["mine", "quick", "slow"]


def test_the_default_tab_follows_a_popup_of_its_own_page_only():
    registry = TabRegistry(["mine"])
    _open(registry, "work", "work")
    stray = _arrive(registry, "stray", "work")
    _arrive(registry, "strays-popup", stray)
    assert registry.default == "mine"
    _arrive(registry, "popup", "mine")
    assert registry.default == "popup"


@pytest.mark.parametrize("shared", [False, True])
def test_a_page_nobody_opened_is_the_default_tabs_only_without_named_tabs(shared):
    registry = TabRegistry(["mine"])
    if shared:
        _open(registry, "work", "work")
        registry.release("work")
    _arrive(registry, "by-hand")
    assert registry.default == ("mine" if shared else "by-hand")


@pytest.mark.parametrize("named, default", [(True, "mine"), (False, "linked")])
def test_a_ctrl_clicks_tab_has_no_opener_and_goes_by_who_clicked(named, default):
    registry = TabRegistry(["mine"])
    _open(registry, "work", "work")
    _arrive(registry, "linked", named=named)
    assert registry.default == default


# -- a tab whose link is a file (#111) ----------------------------------------


def test_the_tab_of_a_file_never_gets_the_default_tab():
    registry = TabRegistry(["mine"])
    _arrive(registry, "file", "mine", address=False)
    assert registry.default == "mine"
    registry.lost("file")
    assert registry.default == "mine" and registry.pages == ["mine"]


def test_the_default_tab_goes_along_once_a_new_tab_has_an_address():
    registry = TabRegistry(["mine"])
    _arrive(registry, "late", "mine", address=False)
    registry.follow("late")
    assert registry.default == "late"


def test_a_late_address_does_not_undo_a_later_move():
    registry = TabRegistry(["mine", "spare"])
    _arrive(registry, "late", "mine", address=False)
    registry.select("spare")
    registry.follow("late")
    assert registry.default == "spare"


def test_a_late_address_still_counts_when_the_opener_has_closed():
    registry = TabRegistry(["mine"])
    _arrive(registry, "late", "mine", address=False)
    registry.lost("mine")
    assert registry.default is None
    registry.follow("late")
    assert registry.default == "late"


def test_the_default_tab_does_not_fall_back_to_the_tab_of_a_file():
    registry = TabRegistry(["mine"])
    _arrive(registry, "file", "mine", address=False)
    registry.release("mine")
    assert registry.default is None


def test_an_adopted_page_no_longer_draws_the_default_tab():
    registry = TabRegistry(["mine"])
    _arrive(registry, "late", "mine", address=False)
    registry.adopt("late", "work")
    registry.follow("late")
    assert registry.default == "mine" and registry.name_of("late") == "work"


# -- Host Context (#81) -------------------------------------------------------


def test_only_pages_that_ours_opened_are_ours_in_a_host_context():
    registry = TabRegistry(["theirs", "ours"], host_context=True, ours=["ours"])
    for page, opener in [("their-popup", "theirs"), ("our-popup", "ours"), ("by-hand", None)]:
        _arrive(registry, page, opener)
    assert [p for p in registry.pages if registry.is_host(p)] == ["theirs", "their-popup", "by-hand"]


def test_the_default_tab_does_not_go_to_a_page_of_the_host_by_itself():
    registry = TabRegistry(["theirs", "ours"], host_context=True, ours=["ours"])
    registry.select("ours")
    _arrive(registry, "by-hand")
    assert registry.default == "ours"
    registry.release("ours")
    assert registry.default is None


def test_a_page_counts_as_the_hosts_until_its_owner_is_known():
    registry = TabRegistry(["ours"], host_context=True, ours=["ours"])
    assert registry.is_host("unheard-of")
    registry.arrive("popup")
    assert registry.is_host("popup")
    registry.place("popup", "ours")
    assert not registry.is_host("popup")


@pytest.mark.parametrize("opener, host", [("ours", False), ("theirs", True)])
@pytest.mark.parametrize("closes", ["release", "lost"])
def test_a_popup_still_gets_its_owner_from_an_opener_that_closed(opener, host, closes):
    registry = TabRegistry(["theirs", "ours"], host_context=True, ours=["ours"])
    registry.name_frame(opener, "F1")
    getattr(registry, closes)(opener)
    _arrive(registry, "popup", registry.opener_with_frame("F1"))
    assert registry.is_host("popup") is host


def test_a_popup_inherits_from_an_opener_that_closed_before_it_was_placed():
    registry = TabRegistry(["mine"])
    _open(registry, "work", "work")
    registry.arrive("first")
    registry.lost("first")
    registry.place("first", "work")
    _arrive(registry, "second", "first")
    assert registry.pages == ["mine", "work", "second"] and registry.default == "mine"


def test_only_the_latest_closed_pages_are_remembered(monkeypatch):
    monkeypatch.setattr(tabs, "MAX_CLOSED_OPENERS", 2)
    registry = TabRegistry(["a", "b", "c", "d"])
    for page in "abcd":
        registry.name_frame(page, page)
    for page in "bca":  # by when they closed, not by when they opened
        registry.lost(page)
    assert [f for f in "abcd" if registry.opener_with_frame(f)] == ["a", "c", "d"]
    assert registry.opener_with_frame(None) is None


# -- commands that open pages (#82) -------------------------------------------


def test_a_page_that_arrives_while_a_command_opens_one_is_nobodys_yet():
    registry = TabRegistry(["mine"])
    with registry.opening("default"):
        _arrive(registry, "new")
        assert registry.may_be_opening("new") and registry.default == "mine"
    assert not registry.may_be_opening("new") and registry.default == "mine"


@pytest.mark.parametrize("reported", ["before", "after"])
def test_a_named_tab_gets_its_page_whether_chrome_reports_it_before_or_after(reported):
    registry = TabRegistry(["mine"], host_context=True, ours=["mine"])
    with registry.opening("work"):
        if reported == "before":
            _arrive(registry, "new")
        registry.claim("new")
        assert not registry.is_host("new") and registry.may_be_opening("new")
        registry.adopt("new", "work")
    if reported == "after":
        _arrive(registry, "new")
    assert registry.name_of("new") == "work" and not registry.is_host("new")
    assert registry.pages == ["mine", "new"] and registry.default == "mine"


def test_a_page_that_arrived_by_chance_in_a_host_context_is_the_hosts():
    registry = TabRegistry(["ours"], host_context=True, ours=["ours"])
    with registry.opening("work"):
        _arrive(registry, "by-hand")
    assert registry.is_host("by-hand") and not registry.may_be_opening("by-hand")


def test_a_page_whose_command_failed_is_an_ordinary_one():
    registry = TabRegistry(["mine"])
    with pytest.raises(RuntimeError), registry.opening("work"):
        registry.claim("new")
        raise RuntimeError
    assert registry.name_of("new") is None and not registry.may_be_opening("new")
    registry.release("mine")
    assert registry.default == "new"


def test_two_commands_that_open_at_once_get_their_own_page():
    registry = TabRegistry(["mine"])
    with registry.opening("a"):
        with registry.opening("b"):
            for page in ("pa", "pb"):
                _arrive(registry, page)
            registry.claim("pb")
            registry.adopt("pb", "b")
        assert registry.may_be_opening("pa")
        registry.claim("pa")
        registry.adopt("pa", "a")
    assert (registry.name_of("pa"), registry.name_of("pb"), registry.default) == ("a", "b", "mine")


def test_the_default_tab_goes_to_a_new_page_once_it_has_loaded():
    registry = TabRegistry(["mine"])
    loaded = _tab_new(registry, "new")
    _arrive(registry, "popup", "new")
    assert registry.default == "mine" and registry.is_loading
    loaded()
    assert registry.default == "new" and not registry.is_loading
    # From here on the popup is an ordinary page of the default tab.
    registry.release("new")
    assert registry.default == "popup"


def test_of_two_loads_the_one_asked_for_last_wins():
    registry = TabRegistry(["mine"])
    slow = _tab_new(registry, "slow")
    quick = _tab_new(registry, "quick")
    quick()
    slow()
    assert registry.default == "quick"


def test_a_slow_load_takes_a_default_tab_whose_later_page_is_gone():
    registry = TabRegistry(["mine", "spare"])
    slow = _tab_new(registry, "slow")
    registry.select("spare")
    registry.lost("spare")
    slow()
    assert registry.default == "slow"


def test_a_page_that_closed_while_it_loaded_does_not_get_the_default_tab():
    registry = TabRegistry(["mine"])
    loaded = _tab_new(registry, "new")
    registry.release("new")
    loaded()
    assert registry.default == "mine" and registry.pages == ["mine"]


def test_a_page_that_a_named_tab_took_while_it_loaded_stays_with_that_tab():
    """The daemon refuses that `adopt`. The registry stays right without its help."""
    registry = TabRegistry(["mine"])
    loaded = _tab_new(registry, "new")
    _arrive(registry, "popup", "new")
    registry.adopt("new", "work")
    loaded()
    assert registry.name_of("new") == "work" and registry.default == "mine"
    assert not registry.is_loading
    registry.release("mine")
    assert registry.default == "popup"


# -- named tabs (#79) ---------------------------------------------------------


def test_the_default_tab_cannot_be_put_on_a_named_tabs_page():
    registry = TabRegistry(["mine"])
    _open(registry, "work", "work")
    with pytest.raises(ValueError, match="work"):
        registry.select("work")
    assert registry.default == "mine"


def test_two_open_pages_cannot_have_one_name():
    registry = TabRegistry(["mine", "spare"])
    registry.adopt("spare", "work")
    with pytest.raises(ValueError, match="work"):
        registry.adopt("mine", "work")
    registry.lost("spare")
    registry.adopt("mine", "work")
    assert registry.name_of("mine") == "work"


def test_adopting_the_default_tabs_page_moves_that_tab_to_another_of_its_own():
    registry = TabRegistry(["mine", "spare"])
    registry.adopt("mine", "work")
    assert registry.default == "spare"
    registry.adopt("spare", "more")
    assert registry.default is None


def test_selecting_a_stray_page_makes_it_and_its_later_popups_the_default_tabs():
    registry = TabRegistry(["mine"])
    _open(registry, "work", "work")
    _arrive(registry, "stray", "work")
    registry.select("stray")
    _arrive(registry, "next", "stray")
    assert registry.default == "next"


# -- a page goes --------------------------------------------------------------


@pytest.mark.parametrize("closed, default", [("b", "c"), ("c", "b"), ("a", "c")])
def test_a_command_that_closes_the_default_tabs_page_moves_it_to_the_nearest(closed, default):
    registry = TabRegistry(["a", "b", "c"])
    registry.adopt("b" if closed == "a" else "a", "work")
    registry.select(closed)
    registry.release(closed)
    assert registry.default == default


def test_a_page_closed_outside_leaves_the_default_tab_without_one():
    registry = TabRegistry(["a", "b"])
    registry.lost("a")
    assert registry.default is None and registry.pages == ["b"]
    _arrive(registry, "popup", "b")
    assert registry.default is None
    registry.select("b")
    assert registry.default == "b"


def test_a_page_goes_once_however_often_it_is_reported():
    """`tab-close` releases a page, and then Chrome reports it closed."""
    registry = TabRegistry(["a", "b"])
    for _ in range(2):
        registry.release("a")
        registry.lost("a")
    registry.lost("unheard-of")
    assert registry.default == "b" and registry.pages == ["b"]


def test_no_order_of_events_breaks_what_callers_rely_on():
    """Random transitions, each allowed at its point: the default tab is always on an open page that is its own."""
    for seed in range(300):
        rng = random.Random(seed)
        host = seed % 2 == 1
        registry = TabRegistry(["p0", "p1"], host_context=host, ours=["p1"])
        loads, moved_by_hand = [], False
        for n in range(2, 40):
            page, other = f"p{n}", rng.choice([*registry.pages, None])
            before, listed = registry.default, registry.pages
            step = rng.choice(["popup", "file", "address", "named", "tab-new", "loaded", "select", "release", "lost"])
            if step in ("popup", "file"):
                _arrive(registry, page, other, address=step == "popup")
            elif step == "address" and other:
                registry.follow(other)
            elif step == "named":
                _open(registry, page, page)
                assert registry.default == before
            elif step == "tab-new":
                loads.append(_tab_new(registry, page))
                assert registry.default == before
            elif step == "loaded" and loads:
                loads.pop(rng.randrange(len(loads)))()
            elif step == "select" and other and registry.name_of(other) is None:
                registry.select(other)
                assert registry.default == other
                moved_by_hand = True
            elif step in ("release", "lost") and other:
                getattr(registry, step)(other)
                assert other not in registry.pages
                if before not in (other, None):
                    assert registry.default == before
                elif step == "lost":
                    assert registry.default is None
            if step == "file":
                assert registry.default == before
            default = registry.default
            assert default is None or (default in registry.pages and registry.name_of(default) is None)
            assert [p for p in registry.pages if p in listed] == [p for p in listed if p in registry.pages]
            if host and not moved_by_hand and default not in ("p0", None):
                assert not registry.is_host(default)
