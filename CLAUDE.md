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

- **Link clicks (`src/patchright_cli/link_click.py`)**: `click` on a link sends a real click, and `LinkClick` waits for what it started. It reads CDP events (`frameRequestedNavigation`, `frameStoppedLoading`, `targetCreated`), not the link's attributes, because a script or a modifier key can change where the click goes. Those events do not name the click, so `Session.link_clicks` keeps one owner per page, and maps a new tab's target id to its click. The tab then goes to the caller who clicked. A link's click fails as `goto` does when it ends on Chrome's error page (`_error_page_watch`, which `_load` uses too). A key press (`press`, `type`, `fill --submit`) is waited for the same way, because Playwright waits after a click but not after a key. Keys for a page or frame that is already leaving go out at once and unwatched (`Session.is_leaving`): Chrome answers nothing about such a page, so setting up the wait would hold the keys back until the next page. Any other click is a `PlainClick`: it waits for the error page when a navigation failed (Playwright's own wait ends just before it), and for a window opened during the click, heard on one CDP session per page that lasts as long as the page (a click that opens nothing costs no round trip), and it leaves the tab's owner to the opener. When that session cannot be set up, the click goes ahead unwatched.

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
