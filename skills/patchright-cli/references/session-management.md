# Browser Session Management

## Named sessions

By default, patchright-cli uses a session named `"default"`. Use `-s=name` to create or switch to a named session:

```bash
patchright-cli -s=session1 open https://site-a.com
patchright-cli -s=session2 open https://site-b.com
```

Each named session has its own independent browser context -- separate tabs, cookies, storage, and history.

### Default session via environment variable

Set `PATCHRIGHT_CLI_SESSION` to avoid passing `-s` on every command:

```bash
export PATCHRIGHT_CLI_SESSION=myproject
patchright-cli open https://example.com    # Uses "myproject" session
patchright-cli snapshot                    # Same session
```

## Profiles

Every session you `open` runs on a **profile**: a persistent store of cookies,
storage, logins and history. (Attached sessions use the browser's own data.) Profiles always persist -- close the session, open it
again later, and cookies with an expiry and site storage are still there, so
most logins survive. A login a site keeps in a session cookie does not: see
[storage-state.md](storage-state.md). (`--persistent` is accepted but
changes nothing.)

By default the profile is named after the session. `--profile=<name>` picks a
named profile instead, so any session can use it:

```bash
patchright-cli -s=agent1 open --profile=work https://app.example.com
# ... log in once, then close ...
patchright-cli -s=agent1 close
patchright-cli -s=agent2 open --profile=work https://app.example.com   # still logged in
```

- A value containing `/` or `\` is a directory instead of a name:
  `--profile=/path/to/dir`, `--profile=./browser` (relative to where you run
  the command). Names use letters, digits, `.`, `_`, `-`.
- A session name that isn't a valid profile name (e.g. has spaces) needs an
  explicit `--profile`.
- One session per profile at a time -- Chrome locks it. A second session asking
  for a busy profile is refused; run extra agents as `--tab`s on the session that
  holds it.
- `profile-list` shows every profile, its size, and which session uses it.
- `profile-delete <name>` deletes an idle named profile (never a path).
  `delete-data` deletes only the profile named after the session; for a
  shared profile use `profile-delete`.
- Profiles live at `~/.patchright-cli/profiles/<name>`.

## CDP attach

Connect to an already-running Chrome instance via Chrome DevTools Protocol instead of launching a new one:

```bash
patchright-cli attach --cdp=http://localhost:9222
```

This is useful for debugging or controlling a browser you launched manually with `--remote-debugging-port`.

By default `attach` opens a fresh Isolated Context inside that browser, so it
does not see the browser's existing cookies, localStorage or logins. To work in
the Host Context instead -- the browser's own context, e.g. a Chrome started
with a persistent `--user-data-dir` -- pass `--context=host`:

```bash
patchright-cli attach --cdp=http://localhost:9222 --context=host
```

With `--context=host`:

- Emulation flags (`--device`, `--mobile`, `--viewport-size`, `--locale`,
  `--timezone`, `--geolocation`, `--user-agent`, `--grant-permissions`) are
  rejected -- the Host Context's settings are fixed. The same keys in a config
  file are ignored for this attach.
- Only one session may use a given Host Context, however its endpoint is
  spelled. Run extra agents as `--tab`s on that session, or attach them with
  `--context=new`.
- The session only closes Pages it opened (`--tab`s, `tab-new`, and popups
  they spawn, also with `--modifiers` or the middle button). Chrome does not say
  who opened a tab of the last kind: when its address does not prove that it is
  yours, as when someone opened one at the same moment, it counts as the Host's.
  Plain `close` and `delete-data` are refused, and `tab-close` refuses the
  Host's own tabs: use `detach`. `detach`, `close-all` and `kill-all` close your
  Pages and leave the Host's tabs and state untouched.
- That Chrome saves downloads in its own download folder. Opening a file's URL
  succeeds and says so; `open --no-downloads` cannot refuse it there.
- `open <url>` never replaces one of the Host's tabs. When the default tab is on
  one, it loads the URL in a new tab.
- If the Host closes or restarts Chrome, commands on the session fail, `open`
  included. Re-run the same `attach` to replace the session; the output says so.
  For a browser of patchright-cli's own under that name, run `detach` first.

## Session commands

```bash
patchright-cli list                        # List all active sessions
patchright-cli close                       # Close current session gracefully (all its tabs)
patchright-cli close-all                   # Close all sessions gracefully
patchright-cli kill-all                    # Close all sessions + stop the daemon (force-stops it only if it stops answering)
patchright-cli kill-all --force            # Skip the graceful request and kill the daemon process
patchright-cli delete-data                 # Delete default session's profile data
patchright-cli -s=mysession delete-data    # Delete named session's profile data
```

None of the closing commands waits for an `open` that is still busy. `kill-all`
also gives up a session that is still starting, and that `open` fails and says so.

## Concurrent tabs (shared identity)

`--tab <name>` is the cheaper unit of concurrency: one browser, one login, but
a page, ref registry and navigation history per caller.

```bash
patchright-cli --tab orders-audit open https://app.example.com/a
patchright-cli --tab user-export open https://app.example.com/b
patchright-cli tab-list                      # labelled by owning tab
patchright-cli --tab orders-audit close      # frees one tab only
```

`--tab <name> close` closes that tab only and says how many tabs are still in
use, so concurrent agents clean up without coordinating. The session closes
with it only when it was the last tab in use, and the reply says so. `close`
without `--tab` closes the whole session, every tab included; `--tab=default
close` is the same command.

The callers can start together, too: the first `open` starts the browser, and
the others wait for it and open their tabs in it.

What counts as in use:

- A named tab, until it is closed.
- The default tab, once a plain `open` or a command that works on its page ran
  without `--tab`: `goto`, `click`, `snapshot`, `eval`, `tab-new`, `tab-select`
  and the like. Commands that work on the whole session do not count, so a
  coordinator can run them without `--tab` and not pin the browser: `tab-list`,
  `tab-close`, `console`, `network`, `request`, `route-list`, `cookie-*`
  (except `cookie-set`), `state-save`, `state-load`, `passkey-*`, `tracing-*`,
  `set-*`/`clear-*` emulation, `debugger-*` and `list`. Nor does a command that
  was refused because the default tab had no page.
- In a session opened only through `--tab`, the page Chrome launched with is
  not in use. `tab-list` shows it, and the close reply mentions it separately
  ("1 tab(s) still in use ..., plus 1 unused page(s)"); closing the last named
  tab then closes the session.
- A tab that another command is still opening is in use too: `--tab <name>
  open`, `open <url>` and `tab-new`. If a `close --tab` leaves a session open
  only for such commands and all of them fail, the session closes. Commands that
  open the same new name at once share one tab, as they would an open one.

`tab-close <index>` refuses another caller's named tab, because indexes shift
when anyone opens or closes a tab. Close a named tab by name. When `tab-close`
closes the default tab's page, the default tab moves to the nearest unnamed
page. It does not move to a tab that a named tab opened, or to one of the Host's
tabs. If nothing else is left, it has no page, and commands without `--tab` fail
until `tab-new`, `open <url>` or `tab-select`.

If `tab-close` removes the default tab's last page, only the named tabs keep
the session open, and closing the last of them closes it. If `tab-close`
removes every page, the session stays open with no page until `tab-new`,
`open <url>` or `close`. A command
addressed to a tab that was never opened is an error rather than a silent
fallback to the default tab -- a typo in a tab name should not quietly drive
someone else's page.

If the browser ends (a person closes its window, or Chrome crashes), the next
`open`, in any form, starts the session again with that command's options and
says so; the old tabs are gone. A session whose browser still runs stays open
even with no page. An attached session is not replaced: `open` fails until you
run the `attach` that its help names. `--json tab-list` has `browser_ended`.
Once the session is gone (`detach`, `close`, or a daemon that stopped, which it
does when idle), `open` launches a browser under that name.

Named tabs are pinned to their own page, so `tab-select` and popups cannot move
them; `tab-select` addressed to a named tab is refused rather than silently
moving somebody else's page. The default tab still follows the index-based
`tab-select`, which refuses a named tab, and the popups of its own page. A popup
that came from a named tab stays unnamed and does not move the default tab. Nor
does a tab that a person opens by hand, once the session has had a named tab.

`--tab=<new-name> adopt <index>` gives an open unnamed tab a name, so its caller
can work in it. The page is not loaded again, so what the click sent (the
`Referer`, for example) stays true. It refuses a name in use, another named tab,
the Host's tabs, and the default tab's page while someone works in the default
tab.

```bash
patchright-cli --tab orders click e12          # "### New tab ... [2] https://..."
patchright-cli --tab order-detail adopt 2      # work in it under its own name
patchright-cli --tab order-detail close
```

## Concurrent sessions

You can run multiple sessions simultaneously for parallel workflows:

```bash
patchright-cli -s=scrape1 open https://site1.com
patchright-cli -s=scrape2 open https://site2.com
# Work with both independently
patchright-cli -s=scrape1 snapshot
patchright-cli -s=scrape2 snapshot
```

## Dashboard

The `show` command starts a local web dashboard that streams live screenshots of all active sessions:

```bash
patchright-cli show                        # Open at http://127.0.0.1:9322
patchright-cli show --show-port=9400       # Custom port
```

## Granting permissions

Grant browser permissions (geolocation, camera, etc.) to a running session:

```bash
patchright-cli grant-permissions geolocation,camera
patchright-cli grant-permissions notifications --origin=https://example.com
```

You can also grant permissions at launch with `--grant-permissions=geolocation,camera`.

## Daemon behavior

The daemon auto-starts on the first command and auto-shuts down after 30 minutes of inactivity
(`--timeout=<seconds>` after the command, or `$PATCHRIGHT_CLI_IDLE_TIMEOUT` up front). A command
that is still running does not count as inactivity, so a long `show --annotate` will not be cut
short. If the daemon ever crashes, the next command respawns it automatically.

## Cleanup best practices

- Use `close` when done with a session to free resources
- Use `close-all` at the end of a multi-session workflow
- Use `delete-data` to remove persistent profile data you no longer need
- Use `kill-all` as a last resort if sessions are stuck
- Persistent profiles accumulate data over time -- periodically clean up unused ones
