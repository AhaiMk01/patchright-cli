# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

patchright-cli is an anti-detect browser automation CLI built on [Patchright](https://github.com/kaliiiiiiiiii/patchright-python) (undetected Playwright fork). Its commands follow Microsoft's playwright-cli, but it bypasses bot detection (Akamai, Cloudflare, etc.) and is not a drop-in replacement: playwright-cli features Patchright cannot support (other browsers, extensions) are left out, and unknown flags are rejected with exit 2 rather than ignored.

## Development Setup

```bash
uv venv && uv pip install -e .
python -m patchright install chromium
pre-commit install
```

## Commands

```bash
# Lint (pre-commit runs ruff --fix + ruff-format)
pre-commit run --all-files

# Run the CLI directly
python -m patchright_cli <command> [args...]
# or after install:
patchright-cli <command> [args...]
```

## Testing

```bash
# Unit tests (no browser required)
pytest tests/ -v --ignore=tests/test_e2e.py

# E2E tests (requires Chrome)
pytest tests/test_e2e.py -v

# Lint
pre-commit run --all-files

# SKILL.md command block in sync with COMMAND_SPECS (rewrite without --check)
python scripts/gen_skill.py --check
```

## Architecture

Three-component client-daemon-browser design:

```
CLI (cli.py) --TCP:9321--> Daemon (daemon.py) --Patchright--> Chrome
```

- **CLI (`src/patchright_cli/cli.py`)**: Stateless thin client, a new process per command, so its import cost is every command's latency: it never imports `daemon.py` (asyncio, aiohttp, Patchright), and a module only one command needs is imported inside that command (`tests/test_cli_import.py` enforces both). It starts the daemon when none is listening (`ensure_daemon_running()` spawns `python -m patchright_cli.daemon`). Parses argv manually, builds a JSON `{command, args, options, cwd}` message, sends it over a length-prefixed TCP socket to the daemon, prints the response, and exits. All commands are defined in the `COMMAND_SPECS` dict (usage, summary, flags, examples; `COMMANDS_HELP` and `ALL_COMMANDS` derive from it) and grouped for the manual in `COMMAND_CATEGORIES`. With no arguments it prints the home view (`_print_home`): live daemon state from an already-running daemon only, never starting one. `--toon` renders a reply's `data` field with `toon.py`. A failed reply, whatever the daemon's wording, prints through `_failure_lines()`: `error: <message>`, detail lines, then `help: <next step>` lines (exit 1, or 2 when the reply carries `exit_code: 2`); `--json` adds `error`/`help` fields.

- **Protocol (`src/patchright_cli/protocol.py`)**: The client-daemon contract both sides import: `PROTOCOL_VERSION`, `DEFAULT_PORT`, `daemon_dir()`, `token_path()`, `read_daemon_token()`, `DEFAULT_PICK_WAIT`, `SESSION_START_WAIT_SECONDS`, `DEFAULT_CDP_TIMEOUT`. Standard library only. Anything the CLI and the daemon must agree on goes here, not in `daemon.py`.

- **Daemon (`src/patchright_cli/daemon.py`)**: Long-running async process managing browser sessions, spawned by the CLI. Uses `DaemonState` → multiple `Session` objects, each owning a Patchright persistent browser context. A session's `mode` is `Launched` or `Attached` and never changes: an ended `Launched` one is started again by `open`, an ended `Attached` one only by `attach`. Command dispatch uses `@register()` decorated handlers in `COMMAND_HANDLERS` dict, dispatched by `handle_command()`. Console capture uses CDP sessions (not Playwright's `page.on('console')`) because Patchright suppresses it.

- **Tabs (`src/patchright_cli/tabs.py`)**: `TabRegistry` is the only record of whose each page is and which page the default tab is on. It is plain Python: nothing in it awaits or asks the browser. Each page has one `TabSlot` with a single `owner` (`PENDING`, `DEFAULT`, `STRAY`, `HOST`, `ARRIVING`, `OPENING`, `Named(name)`, `Loading`), and closed slots stay a while so that a late popup still finds its opener. `Session` reports what happened (`arrive`, `place`, `follow`, `lost`), commands ask for a transition (`opening`, `claim`, `adopt`, `start_loading`, `select`, `release`), and `tests/test_tab_registry.py` covers each one. A new rule about who may touch a page goes there, not into a flag on `Session`.

- **Input (`src/patchright_cli/interaction.py`)**: Every command that sends input to a page runs it through `_act()` in `daemon.py` (`tests/test_interaction.py` enforces it), because any input can lead to another page: a form, a menu's `change` script, `mouseover`. An `Interaction` does the input, asks Chrome for one reply (by then Chrome has said what the input started), and waits for the pages that come of it. It fails as `goto` does when one is Chrome's error page (`_error_page_watch`, which `_load` uses too). A page that Chrome blocks before it asks for it has no failed request, and only `unreachableUrl` in `frameNavigated` tells of it. An input that starts nothing costs that one round trip, about 2 ms: the CDP session it listens on is made once per page (`Interactions.watch`).
  - *A `Navigation`* is one frame's way to one document, and has one `End` (page, error page, no page, overtaken, gone). `FrameLoad` is one as CDP tells of it, told from the next one in its frame by the loader id of `frameStartedNavigating`; a Chrome without that experimental event falls back to `frameStartedLoading`. `Trip` is one as Playwright tells of it, for the frames and windows whose CDP events do not come here. Playwright gives no loader id to join the two by. `history.pushState` on the way brings no document, so it ends neither. A new way for a navigation to end goes into these, not into a flag on `Interaction`.
  - *Its own page and new tabs* are read from CDP events (`frameRequestedNavigation`, `frameStoppedLoading`, `targetCreated`), not from the link's attributes, because a script or a modifier key can change where a click goes. The events do not name the click, so `Session.interactions` keeps one owner per page, and maps a new tab's target id to its click. The tab then goes to the caller who clicked.
  - *A tab from a modifier key or the middle button* names no opener. In a Host Context the person may have opened it, and `detach` closes what is ours, so a `Claim` has to prove by the address that the click asked for that the tab is the click's (`Claim.is_certain`: the first entry of the tab's history, which outlives a redirect, or its first address, and no other such tab that may be the click's). What is not proven stays `HOST`.
  - *Iframes* that set off during the input are waited for after its own pages, until 5 s have passed (`OTHER_FRAMES_SECONDS`), and cannot fail it: an advertisement's server may never answer. Only the page and the frame that the input acted in can. Chrome gives no id for an iframe that shares its parent's process, so `_trip_of_iframe` tells that one by its `Trip`.
  - *A file* brings no page. `frameStoppedLoading` ends the wait for it, or `downloadWillBegin` when Chrome reported the loading before the request. The latter alone is no end: a page can save a file and go elsewhere at once.
  - *A window that shows a page already* (a tab opened blank and then given an address, a link's `target` that names an open window) is in no such event. A `Trip` follows it from its request to its page. It belongs to the command on that window that is running (`Trip.own`), or else to the last interaction to start whose page can reach the window through its openers. A trip that ends without a page is a file, or Chrome trying an error page's address again.
  - Input for a page or frame that is already leaving goes out at once and unwatched (`Session.is_leaving`): Chrome answers nothing about such a page until the next one is there.
  - Every load the daemon starts (`goto`, `reload`, `go-back`, ...) runs `_load` inside `Interactions.unwatched(page)`, so that its failure is not blamed on an input that runs meanwhile. It counts for the page's next trip, and for those of the page that comes then.
  - `click` on anything but a link is a `PlainClick`. It leaves the page's navigation to Playwright's own wait, waits for the error page when one failed (that wait ends just before it), waits only 5 s for a window, and leaves the tab's owner to the opener. When the CDP session cannot be set up, it goes ahead unwatched.

- **Generated files (`src/patchright_cli/output_files.py`)**: Every file the daemon names itself (`page-<ms>.yml`, `trace-<ms>.zip`, ...) goes through `output_file()`, which claims the name with an exclusive create, so two daemons sharing a directory never write one path, and removes it if the command fails.

- **Screenshots (`src/patchright_cli/capture.py`)**: Chrome stops drawing a tab that is not in front, and a screenshot of it then hangs. `drawn(page)` starts a tiny CDP screencast when a screenshot has not finished after 0.3 s, which makes Chrome draw the tab without bringing it to the front. Take every screenshot inside it.

- **Timeouts (`src/patchright_cli/timeouts.py`)**: `--timeout-action` and `--timeout-navigation` belong to the command, not to its page, which other callers share. `command_timeouts(page, options)` holds them in a ContextVar, and Playwright's calls read them through the page's timeout settings. Never call `page.set_default_timeout` or `page.set_default_navigation_timeout`: both last as long as the page.

- **Snapshot (`src/patchright_cli/snapshot.py`, `snapshot_text.py`)**: One full-page `page.aria_snapshot(mode="ai")` per tab (kept as `Tab.last_raw`) gives Playwright's own refs (`e5`, `f3e5` in iframes and after navigation); `page.get_by_ref` resolves them. Any other `aria_snapshot()` call replaces the page's ref map, so `snapshot.py` is the only caller (a unit test greps for it) and scoping, `--depth`, `-i` and `find` are text operations in `snapshot_text.py`. `scripts/ref_sweep/` is the before/after sweep of every ref-taking command; rerun it on a patchright bump. Snapshots are saved as YAML to `.patchright-cli/` in the caller's cwd.

## Key Design Decisions

- Always uses persistent browser context (`launch_persistent_context`) with real Chrome (`channel="chrome"`), not Chromium
- Headed by default (headless is more detectable)
- Default daemon port: 9321, profiles stored at `~/.patchright-cli/profiles/<profile-name>`; a session's profile defaults to its session name (`--profile=<name>` overrides, a value with `/` or `\` is a directory). One session per profile at a time
- CLI-daemon protocol: length-prefixed (4-byte big-endian `!I`) JSON over TCP; every message carries a `token` field read from `~/.patchright-cli/daemon-<port>.token` (written 0600 by the daemon before it listens), and the daemon rejects messages without the right one
- CLI parses argv manually in `main()` and prints with its own `echo()`; there is no CLI framework. New commands need a `COMMAND_SPECS` entry, a place in `COMMAND_CATEGORIES`, and a `@register("<name>")` handler in daemon.py, then `python scripts/gen_skill.py` to refresh the generated command block in `skills/patchright-cli/SKILL.md` (`--check` exits 1 when stale; `tests/test_skill_sync.py` enforces it); only session and lifecycle commands (open, attach, close, kill-all, ...) live in `handle_command()` itself
- Flag and positional value shapes (numbers, choices, flags that need a value) live in `src/patchright_cli/values.py` (`FLAG_KINDS`, `ARG_KINDS`); the CLI checks them before contacting the daemon (exit 2) and the daemon checks them again for clients that skip the CLI. A new numeric or enum flag needs an entry there (`tests/test_cli_audit.py` enforces it)
- Version must be updated in `pyproject.toml`, `src/patchright_cli/__init__.py` and `.claude-plugin/marketplace.json` (then run `uv lock` to sync the lock file; `tests/test_packaging.py` checks they match)
- `python -m patchright_cli` works via `__main__.py`
- Uses hatchling as build backend, ruff for linting (line-length=120, target py312)
- Ruff rules: E, F, I, W, UP, B, SIM (ignores E501, SIM105, E402)
