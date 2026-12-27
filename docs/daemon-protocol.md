# Daemon client protocol

The TCP interface is a public interface for third-party clients. The current
protocol version is **1**, defined by `PROTOCOL_VERSION` in `protocol.py`.

## Discovery

`patchright-cli daemon-info --json` prints one JSON object and exits without
starting a daemon or browser, connecting to the daemon, or reading the token.
For example, on a Unix installation with home directory `/home/alice`:

```json
{"version": "0.9.0", "protocol": 1, "port": 9321, "token_path": "/home/alice/.patchright-cli/daemon-9321.token"}
```

`version` is the installed package version. `protocol` describes that installed
version's wire contract, not a handshake with a running daemon. After upgrading,
restart any older daemon before using the new contract. Every reply names the
version of the daemon that sent it in `daemon_version`.

`--port=N` and `--port N`, before or after the command, select the port and its
token path. The default port is 9321. There is currently no port or token-path
environment override. `token_path` is absolute and follows the current user's
home directory. The file need not exist for discovery to succeed. Discovery
reports configuration, not daemon readiness, and never prints the token value.
Older installations without this command do not advertise a protocol version.

## Transport and authentication

Connect to `127.0.0.1` on the discovered port. Each connection carries one
request and one reply, after which the daemon closes the connection. Both
messages use the same framing:

1. Four bytes containing the unsigned payload byte length in big-endian order
   (`struct.pack("!I", length)`).
2. That many bytes of UTF-8 encoded JSON, with an object as the top-level value.

Reads must loop until the entire header and payload arrive. There is no newline
or other delimiter. An incomplete request can close without a reply.

The daemon reads a request before checking its token, so it bounds that read:

- The whole request must arrive within 30 seconds of connecting, or the daemon
  closes the connection without a reply. Commands themselves and replies have
  no time limit.
- A request whose header announces more than 64 MiB (67,108,864 bytes) gets a
  `success: false` reply whose `output` starts with `Daemon error: request of`,
  sent without reading the body, and the connection closes.

The daemon writes a new secret to `~/.patchright-cli/daemon-<port>.token` when
it starts and removes its token on clean shutdown. Read the discovered
`token_path` as UTF-8 text and strip surrounding whitespace before each request.
The token may change when the daemon restarts. Send it in the request's `token`
field. Keep the value private. The client must run as a user who can read this
file. A missing file can indicate that the daemon has not started or has stopped.

## Request fields

| Field | JSON type | Meaning |
| --- | --- | --- |
| `command` | string | Command name, such as `list`, `open`, or `snapshot`. |
| `args` | array of strings | Positional command arguments. Defaults to `[]` if omitted. |
| `options` | object | Command options using CLI option names without leading `--`. Defaults to `{}`. Values are the JSON the CLI sends: a string for `--name=value`, `true` for a bare flag, and an object for a few structured options (for example `viewport` is `{"width": 1280, "height": 720}`). |
| `cwd` | string or null | Absolute caller working directory for relative paths and output files. Omitted or null uses the daemon's working directory. |
| `token` | string | Current authentication token read from `token_path`. Required. |

`options.session` and `options.tab` select a session and named tab; both default
to `default`. Command-specific arguments and options follow CLI help.
`no-snapshot` on `open` and `attach` returns the page without taking or writing a
snapshot.

`timeout-action` and `timeout-navigation` are in milliseconds, and `0` means no
limit. They hold only for the command that carries them. A command can spend one
of them more than once, and `open` and `attach` may first wait up to 60 seconds
for another command to open their session, so a client's own read timeout has to
allow for both. `list` is answered while other commands run, which tells a busy
daemon from a wedged one.

A file the daemon names itself, such as `page-<milliseconds>.yml`, is never
given to a second writer, also by another daemon using the same directory. The
number is the time of writing, moved forward where that name is taken.

## Reply fields

Every reply carries an explicit boolean `success` and a string `output`, on
both success and failure. `success: false` indicates authentication, command,
or daemon errors. `output` contains the result or a human-readable error.
`daemon_version` is the package version the running daemon started with, on
success and failure alike. It differs from the `version` of `daemon-info` after
an upgrade, until the daemon restarts. Daemons before 0.16.2 do not send it.
Additional fields, such as `snapshot_path`, are command-specific. Clients must
ignore unknown fields.

### Error codes

A failed reply in one of these states carries a string `code`. Branch on it
rather than on `output`, whose wording can change in any release:

| `code` | State |
| --- | --- |
| `session_not_open` | The requested session is absent. |
| `tab_not_open` | The requested named tab is absent from the session, including one whose page closed or crashed outside the daemon. `open --tab <name>` opens it again. |
| `target_closed` | The page, context or browser closed under the command. Also the default tab's page closed or crashed outside the daemon (a person, the page, the Host, or a renderer crash), or `tab-close` closed it and no other tab is the default caller's to take: the default tab does not move to another page on its own, so pick one with `tab-select <index>` or open one with `tab-new` or `open <url>`. An `open` or `attach` that fails while starting a new session never carries it. A command whose own action closes its page (a popup's "Done" button) succeeds and says the page closed. |
| `auth_rejected` | The request had no `token`, or not the daemon's. Read the token file again before retrying. |
| `unknown_command` | The daemon has no such command, whether or not the session is open. After an upgrade, a daemon that was started before it answers this for a new command. |
| `no_page` | The session is open but has no pages left, whether they were closed with `tab-close`, closed outside the daemon, or crashed. The session stays open; `tab-new` or `open <url>` opens a page. |

A page closed or crashed outside the daemon leaves the session as soon as Chrome reports it: `tab-list` stops listing it. A new tab gets the default tab only once it has an address, so the tab of a link to a file, which Chrome opens and closes again, never does. A crashed page cannot be reloaded, since Patchright fails every later call on it, so the session closes it (in a Host Context, only a page the session opened). While the default tab has no page, `open <url>` opens one for it, `open` without a URL succeeds and says that there is none, without opening one, and `tab-close <index>` still works; `tab-close` without an index is refused rather than closing a neighbour. When `tab-close` closes the default tab's page, the default tab moves to the nearest page that is not a named tab, was not opened by one, and is not the Host's.

A browser that ended (a person closed it, it crashed, or an attached session's connection dropped) is different from a session without pages. The next `open` starts a launched session again, and its `output` says that the old one was replaced. An attached session is never replaced with a launched browser, which would lack the Host's logins: `open` and `background-open` fail with `target_closed` until an `attach` succeeds. That holds as long as the daemon has the session: after a `detach`, a `close` that ends it, or a restart of the daemon (which stops by itself when idle), `open` launches a browser as for any new name. `tab-list` still succeeds and says in `browser_ended` whether the browser is gone. Until the session is started again, commands keep their codes (`no_page`, `target_closed`, `tab_not_open`), and the help, `tab-list`'s included, names `open`, or `attach --cdp=<endpoint>` for an attached session (with `--context=host` when it used that).

Other failures carry no `code`; more codes can be added later, so treat an
unknown one like a missing one. Successful replies, including the no-ops below,
never carry `code`. Daemons before 0.11.1 send no codes under the same
`protocol`, and those before 0.16.2 no `auth_rejected` or `unknown_command`, so
a client that may meet one keeps the output fragments below as its fallback.

Clients can also detect these states in failed replies by matching these output
fragments. Surrounding context and recovery advice can vary. The fragments in
this table are part of the protocol:

| Output fragment | State |
| --- | --- |
| `Session '<name>' is not open` | The requested session is absent. |
| `Tab '<name>' is not open` | The requested named tab is absent from the session. |
| `requires an auth token` | The request omitted `token`. |
| `rejected the auth token` | The supplied token is invalid or stale. Read the token file fresh before retrying. |
| `Daemon error: request of` | The request exceeded the 64 MiB limit. |

### Idempotent no-ops

A mutation whose target state already holds succeeds instead of failing:
`success` is `true` and `output` ends with ` (no-op)`. This covers `close` and
`detach` of a session that is not open (the output still contains
`Session '<name>' is not open`), `close` of a named tab that is not open,
`video-stop`, `tracing-stop` and `codegen-stop` with nothing running,
`video-start` and `tracing-start` while already running, `video-hide-actions`
when callouts are off, `unroute` of a pattern that is not routed (or with no
routes at all), `cookie-delete`, `localstorage-delete` and
`sessionstorage-delete` of an absent name or key, `cookie-delete` and
`cookie-clear` with a `--domain` that matches no cookie, `highlight --hide` with
nothing highlighted, and `profile-delete` of a profile that does not exist.
`go-back` and `go-forward` at the edge of the history still fail.

### Structured data

Some replies carry an optional `data` field next to `output`, holding the same
result as JSON. `output` stays the human-readable text. When a list reply shows
fewer items than exist, `total` holds the full count. A `tab-list` reply also has
`browser_ended` (since 0.16.5), `true` when the session's browser is gone.

| Command | `data` |
| --- | --- |
| `url` | `{"url"}` |
| `title` | `{"title"}` |
| `list` | `[{"name", "status", "url"}]`, where `status` is `open` or `attached` |
| `tab-list` | `[{"index", "title", "url", "active"}]` |
| `cookie-list` | `[{"name", "domain", "expires"}]` |
| `localstorage-list`, `sessionstorage-list` | `[{"key", "value"}]` |
| `route-list` | `[{"pattern", "status"}]` |
| `console` | `[{"level", "text"}]`, plus `total` when older messages are cut off |
| `network` (alias `requests`) | `[{"id", "method", "status", "url"}]`, plus `total` when older requests are cut off |
| `profile-list` | `[{"name", "size", "session"}]`, where `size` is bytes and `session` is the holding session or `null` |
| `find` | `[{"ref", "role", "name"}]`, plus `total` when `--limit` cut the hits |

### Downloads

A reply whose `output` has a `### Downloads` section also has `downloads`, a
list next to `output` (not inside `data`) with one entry per line of that
section. Other replies have no `downloads`. A download is listed in replies to
commands that print the page, and to `snapshot` and `wait`.

| `state` | Other fields | Meaning |
| --- | --- | --- |
| `saved` | `path`, `suggested_filename` | The file is at `path`. |
| `downloading` | `suggested_filename` | Not settled: still running, or still being refused. A later reply lists it again; send `wait` until it has another state. |
| `failed` | `suggested_filename`, `error` | The download failed, and nothing was saved. Also a refused one whose file may still be on disk. |
| `refused` | `suggested_filename` | The tab was opened with `no-downloads`: cancelled, and no file is left. |
| `left_to_host` | none | Only with `attach` and `context=host`: the URL opened was a file, and the Host's Chrome saves it in its own download folder. |

More states can be added later. `suggested_filename` is the name the site gives
the file; `path` can differ, since a download never replaces a file. A reply
waits up to 5 seconds for its downloads.

A download is listed for the tab whose page started it, and for the default tab
when no named tab's page did. So the default tab lists a popup's downloads,
saved or refused, until the popup is adopted as a named tab.

`open` and `background-open` with `"no-downloads": true` in `options` save no
download of the tab they open or use, nor of its popups, until that tab closes.
The open succeeds also when the URL is a file, and a `refused` entry says that it
was one. With `context=host` the daemon does not handle downloads, so the option
does nothing there and `output` has a `Note:` line saying so: first in a
successful reply, after the error in a failed one. Downloads that a page starts
itself are not listed there either.

Known limits: a popup opened from inside an iframe, on a page that closes before
the popup has arrived, does not inherit `no-downloads`, and its downloads are
saved. A Ctrl+click straight to a file neither saves it here nor lists it, with
or without the option; the browser keeps a temporary copy until it closes.

### Other fields by command

`console` opts the session into CDP Runtime capture on existing and future pages.
Earlier messages are unavailable; the first response explains this and the CDP
detection risk. Capture lasts until the session closes; `--clear` only clears the
buffer. If capture fails on a live page, the response has `success: false` and any
available messages; another `console` call retries pages that failed.

An empty list is `[]`, and its `output` states the zero explicitly, for example
`0 cookies in this session`. Commands not listed here send no `data`. More
fields or commands can gain `data` later, so read only the keys you need.

A command on a page, context or browser that has closed fails with
`code: "target_closed"`. Its `output` is Playwright's own message, usually
containing `has been closed`; that text can change with Playwright's version
without a protocol increment, so match the code instead.

## Compatibility

`protocol` is independent of the package version. Any incompatible change to
framing, request limits, request fields (`command`, `args`, `options`, `cwd`,
`token`), reply fields (`success`, `output`), authentication, the error
codes, or the state-detection fragments in the tables above requires a
protocol increment. Adding an error code does not.
Raising a request limit is not incompatible. Optional additive fields and new
commands do not require an increment. Clients can reject unsupported protocol
versions before sending requests.
