# AIWorkHub Exchange server

For the client side (joining your repositories and what is sent), see the
[Exchange guide](../docs/EXCHANGE.md).

A small, standalone server where several AIWorkHub hubs report the problems they hit.
Reports with the same signature are merged into one problem, problems are ranked by
measured cost, and each hub can confirm per version whether a fix worked.

This is phase 1 of roadmap item RM-2026-00070 plus the merge/confirm core of
RM-2026-00071. The client report schema is NF-2026-02841.

It lives in this repository but is **not** part of the `aiworkhub` Python package
or the VS Code extension. Neither the wheel nor the VSIX ships it. It uses only
the Python standard library (3.12+) and imports nothing from `aiworkhub`.

## Run it

1. Create a token file that holds one shared secret: 16 to 4096 printable ASCII
   characters with no whitespace.

   ```sh
   python -c "import pathlib, secrets; d = pathlib.Path('exchange_server/data'); d.mkdir(parents=True, exist_ok=True); (d / 'token').write_text(secrets.token_urlsafe(32), encoding='ascii')"
   ```

   This works the same on Linux, macOS and Windows. Don't use a shell redirect
   (`>`) here: Windows PowerShell 5.1 writes UTF-16, and the server refuses a
   token file that is not UTF-8. The token file can also live anywhere outside
   the repository. Never commit a token.

2. Start the server:

   ```sh
   python exchange_server/aiworkhub_exchange.py --token-file exchange_server/data/token
   ```

   Options:

   | Option | Default | Meaning |
   | --- | --- | --- |
   | `--host` | `127.0.0.1` | Bind address. The default is loopback only. |
   | `--port` | `8765` | TCP port. |
   | `--data` | `exchange_server/data/` | Directory for the sqlite store and `users.json`. |
   | `--token-file` | required | File with the shared token. |
   | `--quiet` | off | Turn off the access log. |
   | `--max-connections` | 4 per CPU core, at least 8 | Most connections served at once, 1 to 4096. |

   The server refuses to start (exit code 2) when the token file is missing,
   unreadable, empty, or the token does not meet the rule above.

   `--max-connections` caps the request threads. Beyond the cap the server does
   not queue: it answers `503 Service Unavailable` with `Retry-After: 1` within a
   moment and closes the connection. The default is derived from `os.cpu_count()`,
   so a bigger machine takes more connections. Raise the flag only when requests
   are slow because of I/O wait rather than CPU.

3. Create your login account for the browser page:

   ```sh
   python exchange_server/aiworkhub_exchange.py set-password <username> [--data DIR]
   ```

   On a terminal it asks for the password twice (getpass, nothing is echoed). When
   stdin is not a terminal it reads the password from one line of stdin, so a
   script can pipe it in. Passwords need at least 8 characters. Usernames are 1 to
   64 letters, digits, `.`, `_`, `@` or `-`, starting with a letter or digit.
   Pass the same `--data` directory as the
   server. The command creates or replaces that one user and leaves every other
   account alone. It works while the server runs, with no restart needed.

   Accounts live in `<data>/users.json` as `{name: {salt, iterations, hash}}`:
   PBKDF2-HMAC-SHA256 with 600000 iterations and a random salt. The plaintext
   password is never stored. The file is written atomically (temp file, then
   rename).

   The server also starts without `users.json`. The login page then says that no
   account exists yet and shows the `set-password` command.

## Start at sign-in (Windows)

`exchange_server/autostart.py` starts the server by itself, without a window, when
you sign in to Windows, and keeps it up. It uses only the Python standard library
and needs no administrator rights. It writes one registry value, `AIWorkHubExchange`,
under `HKEY_CURRENT_USER\Software\Microsoft\Windows\CurrentVersion\Run`; apart from
that it writes only inside the data directory. Create the token file first (step 1
above); the default token file is `<data>/token`.

For this computer only (`127.0.0.1`), start now and at every sign-in:

```sh
python exchange_server/autostart.py install
```

For the local network, so other hubs can reach it:

```sh
python exchange_server/autostart.py install --host 0.0.0.0
```

`install` also takes `--port`, `--data` and `--token-file`, and installing again
replaces the value and restarts the server with the new options. The token is
never put on the command line; only the path of the token file is.

```sh
python exchange_server/autostart.py status
python exchange_server/autostart.py stop
python exchange_server/autostart.py start
python exchange_server/autostart.py remove
```

`status` prints the address to open in a browser, the log file, and whether the
server is running; it exits 0 when it runs and 3 when it does not. `remove` stops
the server and deletes the registry value.

The log is `<data>/server.log` (default `exchange_server/data/server.log`). It
keeps the last 256 KiB once it grows past 1 MiB. When the server stops or cannot
start, for example because the token file is missing, the reason is logged and the
server is tried again after 5 seconds, then 10, 20 and so on up to 60 seconds, so
repairing the file is enough.

When the server listens on the network, Windows Firewall may ask once whether to
allow it; allow it on the network you trust.

An update of the server file needs `stop` and then `start`; the running server
keeps the old code until then.

## LAN access

By default the server listens on `127.0.0.1` only, so nothing outside the machine
can reach it. To let other hubs on the LAN reach it, pass the bind address
explicitly:

```sh
python exchange_server/aiworkhub_exchange.py --host 0.0.0.0 --port 8765 --token-file /path/to/token
```

You can also pass one LAN interface address instead of `0.0.0.0`. The server
speaks plain HTTP only. Beyond loopback, the hub token, your password and the
session cookie all cross the network in clear text, so put a TLS reverse proxy in
front of it. Use plain HTTP only on a network you fully trust.

## Authentication

There are two separate kinds of client, and each has its own credential.

**Hubs (the machine API).** Every `/api/v1/*` request needs
`Authorization: Bearer <token>` with the token from `--token-file`. The token is
for hubs only, never for people. A token in the query string is never accepted,
and a login session cookie does not open the API.
Tokens are compared in constant time.

Example for a POSIX shell. In Windows PowerShell 5.1, `curl` is an alias for
`Invoke-WebRequest`, so use `curl.exe` there.

```sh
curl -H "Authorization: Bearer $(cat /path/to/token)" http://127.0.0.1:8765/api/v1/problems
```

**People (the browser page).** Open `http://<host>:<port>/`. Without a session the
server redirects (`303`) to `/login`, which shows an ordinary username and password
form.

- A correct login sets the cookie
  `aiwh_session=<random>; HttpOnly; SameSite=Strict; Path=/; Max-Age=604800`
  (7 days) and redirects to `/`.
- A wrong password and an unknown user both get the same `401` page, which says
  "wrong username or password", and no cookie. An unknown user still costs one
  PBKDF2 run, so the response time does not reveal which names exist.
- **Log out** in the top bar (`POST /logout`) drops the session at once.
- After 5 failed logins from one client address within 15 minutes, `POST /login`
  answers `429` for 15 minutes. Behind a reverse proxy every client shares the
  proxy's address and so shares this limit.
- Sessions are kept in memory only, so **a server restart logs everyone out**.
  This is by design. Restart the server to end every session, for example after
  you change a password.

Every HTML response carries
`Content-Security-Policy: default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'`
and `X-Content-Type-Options: nosniff`. The pages contain no JavaScript and load
nothing from the network, so they work offline.

The pages share one design and need no JavaScript. A sticky header carries the logo,
the Problems and Versions tabs (the current one is marked) and your user name with a
**Log out** button. The dashboard has four summary tiles (known hubs with how many are
online now, open problems, and the measured lost time and lost tokens of those), the
filter pills (Open, New, Received, In work), the ranked open problems and the known hubs
as cards. A problem row has a
severity edge, the lost time with a cost bar relative to the most expensive problem on
the page, the tokens in short form (`84k`, `1.2M`, the exact number in a tooltip), the
reports and hubs behind it, and a four-step status. A problem nobody measured shows
`Not measured` and a dashed bar. Only the dashboard reloads itself, every 30 seconds.
The pages follow the system light or dark theme and work down to 360 px wide.

People read these words for the stored statuses: `new` is New, `pulled` is Received,
`converted` is In work, `fixed` is Fixed and `rejected` is Declined. URLs, the API and
the `?status=` filter keep the stored words.

**Closed problems do not pile up.** A fixed or declined problem is not on the dashboard;
its own page `/problems/<id>` and the API still show it. The server deletes it, with its
reports and confirmations, 30 days after its last change or report. A declined problem
that hubs keep reporting stays declined and stores no further report.

A hub card shows Online (last seen within 15 minutes), Idle (within 24 hours) or
Offline (later, or the time cannot be read) as a word beside the dot, the counts the
hub sent and its version. The version is marked as old when it is lower than the
highest `X.Y.Z` version among the listed hubs. The hub id is the tooltip of its name.

## API

All `/api/v1/*` bodies are JSON. The server requires `Content-Length` and caps
bodies at 256 KiB. An API request body must be sent with
`Content-Type: application/json` (a `charset` parameter is fine); any other or
missing type answers 415. Only `POST /login` takes a form
(`application/x-www-form-urlencoded`, at most 8 KiB).

| Method and path | Body / query | Reply |
| --- | --- | --- |
| `POST /api/v1/hello` | `{hub_id, label, version, status?}` | Upserts the hub and its `last_seen`, and stores `status` when it is sent, see [Hub status](#hub-status). |
| `POST /api/v1/reports` | see below | `{problem_id, merged}` |
| `GET /api/v1/problems` | optional `?status=new\|pulled\|converted\|rejected\|fixed`, `limit`, `offset` | One page of ranked problems, see [Paging](#paging). |
| `GET /api/v1/hubs` | none | Known hubs, each with `status` (an object or `null`) and `status_at` (or `null`). |
| `GET /api/v1/problems/<id>` | none | One problem with its evidence cases, opinions and related problems. `404` for an unknown id. |
| `GET /api/v1/versions` | none | Per hub, the problems it reported that are fixed in a newer version. |
| `POST /api/v1/problems/<id>/status` | `{status, fixed_in_version?}` | The new status. `fixed_in_version` is accepted only with `fixed`, and `fixed` needs confirmation evidence (`409` otherwise, see below). |
| `POST /api/v1/problems/<id>/confirmations` | `{hub_id, version, verdict}` | `verdict` is `confirmed_fixed`, `still_present` or `not_observed`. Each problem, hub and version keeps one row, and the latest verdict wins. A `still_present` at or after the fix version reopens a fixed problem. |

### Hub status

A hub says hello every 30 seconds while the server answers, and pulls the problem list
every 10 minutes. The hello may carry an optional `status` object of a few counts, so the
hub table shows more than a version and a last-seen time. **Integers only**: every
value must be a whole number from 0 up, so nothing private (a title, a name, a path)
can leave the hub through it. The allowed keys are one fixed list, and each is
optional:

`workers_running`, `cards_pending`, `cards_processing`, `cards_review`,
`needfix_open`, `roadmap_open`

An unknown key, a string, a float, a boolean, a negative number or a `status` that is
not an object is refused with `400 invalid_request`, and nothing from that hello is
stored. A hello without `status` works as before.

A hello with a `status` replaces that hub's stored counts and their time (`status_at`).
A hello without one leaves them in place, so the dashboard keeps showing the earlier
counts with their own age; a hub that never sent a status shows `No status sent yet`. A key that
was not sent is left out, never shown as 0.

An older server refuses the unknown `status` field with `400 invalid_request`. The
client then sends that one hello again without `status`, and tries `status` again at its
next periodic hello, so an upgraded server is picked up without a restart.

The browser pages use the login session instead of the token:

| Method and path | Body / query | Reply |
| --- | --- | --- |
| `GET /login` | none | The login form. |
| `POST /login` | form `username`, `password` | `303` to `/` with the session cookie, `401` on a wrong login, `429` when throttled. |
| `POST /logout` | none | Drops the session, `303` to `/login`. |
| `GET /` | optional `?status=open\|new\|pulled\|converted` (default `open`), `limit`, `offset` | The dashboard (HTML, no JavaScript): one page of open problems with Previous and Next links. An old bookmark with `all`, `fixed` or `rejected` shows the open problems. Without a session: `303` to `/login`. |
| `GET /problems/<id>` | none | The problem detail page. Without a session: `303` to `/login`. |
| `GET /versions` | none | Per hub, the problems fixed in a newer version. Without a session: `303` to `/login`. |

Report body:

```json
{
  "hub_id": "hub-a",
  "signature": "<64 lowercase hex: sha256(tool id + failure class + normalized trigger)>",
  "title": "short title",
  "tool": "tool id",
  "kind": "failure class",
  "severity": "high",
  "aiworkhub_version": "1.2.3",
  "conditions": {"os": "linux"},
  "measured": {"occurrences": 3, "window_seconds": 3600, "lost_seconds": 120.5, "lost_tokens": 40000},
  "opinion": "the reporting model's suggested fix (stored, never ranked)",
  "related_signatures": []
}
```

Send either `measured` or `"unmeasured": true`, never both. Unknown fields,
wrong types, oversized strings and non-finite numbers are rejected with `400` and
a reason.

### Merging and ranking

- Reports merge only when their signatures are exactly equal. There is no fuzzy
  matching. The first report creates the problem, and later reports attach to it
  as evidence cases.
- Problems that have at least one measured report rank first. Within that, they
  are ordered by summed measured `lost_seconds`, then summed `lost_tokens`, then
  evidence count.
- Unmeasured reports never count toward the sums; `unmeasured_count` counts them
  instead. When a problem has no measured report its sums are `null`, and the
  page shows `Not measured` rather than `0`.
- `opinion` is stored as an opinion only. Ranking never uses it.

### Paging

`GET /api/v1/problems` and the dashboard return one page of the ranked list.

- `limit` is the page size: 1 to 500, default 100.
- `offset` is how many ranked problems to skip: 0 to 1000000000, default 0.
- Each value is a plain decimal integer and may be given once. Anything else
  (`limit=0`, `limit=501`, `offset=-1`, `limit=abc`) answers `400` with a reason.
- The API reply is `{problems, limit, offset, next_offset, truncated}`.
  `truncated` is `true` when more problems follow, and then `next_offset` is the
  `offset` of the next page; otherwise both say the list ends here.
- Ties keep a stable order (oldest problem id first), so walking the pages with
  `next_offset` visits each problem once while no report arrives in between.
- Confirmations are read only for the problems on the returned page.
- The dashboard pages the open problems the same way, with `limit` and `offset` beside
  `status`, and links to the Previous page and the Next page.

### Problem detail

`GET /api/v1/problems/<id>` and the page `GET /problems/<id>` show one problem:
the same fields as the list, then every evidence case (hub, version, conditions,
`occurrences`, `cost` as `{lost_seconds, lost_tokens}` or `null` when unmeasured, and
the `opinion`), then the related problems. The opinion is labelled as the reporting
model's suggestion, not evidence. Related problems are the known problems behind the
`related_signatures` of the shown cases, as links on the page; a signature the server
has never seen is skipped. The reply is bounded: at most 200 evidence cases
(`evidence_truncated`) and 100 related problems (`related_truncated`). Every value on
the page is HTML-escaped and the CSP is the one above. A non-integer or unknown id
answers `404`.

The page shows the status as a four-step stepper (a rejected problem shows Declined
instead), four tiles, the cost bars by version, the confirmations as Works, Still
happens or Not seen, the evidence table with ages (the exact time is the tooltip), the
suggestions and the related problems.

The reply also has `version_history`, one row per reporting AIWorkHub version over
**all** reports of the problem (not only the listed evidence cases), and the page shows
it as the bars "Cost by AIWorkHub version". Each row has
`version`, `reports`, `measured_reports`, `unmeasured_reports`, `occurrences`,
`lost_seconds`, `lost_tokens` and `sample`. `occurrences`, `lost_seconds` and
`lost_tokens` are summed over the measured reports of that version; a version with only
unmeasured reports has them as `null` (`Not measured` on the page), never `0`, and its
reports are counted in `unmeasured_reports`. `sample` is `insufficient` when the summed
`occurrences` are below `MIN_VERSION_OCCURRENCES` (5) or `null`, otherwise
`sufficient`; the page marks an `insufficient` row as a small sample, so compare the
other rows. A bar is relative to the version with the most lost time; the page draws
no trend or arrow. Rows are ordered by version: `X.Y.Z` numerically (`0.13.9` before
`0.13.10`), then any other version string alphabetically. At most 200 rows are returned;
past that the newest versions are kept and `version_history_truncated` is `true`.

### Fixed needs evidence

`fixed` is set only with proof from the confirmations. Versions are compared as
`X.Y.Z` tuples of integers, so `1.10.0` is newer than `1.9.0`.

- `POST .../status` with `fixed` needs `fixed_in_version` as `X.Y.Z`, at least one
  `confirmed_fixed` at or after it, and no `still_present` at or after it. Otherwise
  it answers `409` and the `reason` says why. Nothing is stored.
- A version that is not `X.Y.Z` never counts as a `confirmed_fixed`, and always counts
  as a `still_present` (it cannot be shown to be older).
- A `still_present` at or after `fixed_in_version` on a `fixed` problem reopens it:
  the status becomes `new` and `fixed_in_version` is cleared. Fixing it again needs
  new evidence. Hubs confirm once per problem, hub and version, and the latest verdict
  wins, so a hub that later sees the fix work replaces its own `still_present`.
- Other statuses (`pulled`, `converted`, `rejected`, `new`) need no evidence.

### Versions view

`GET /api/v1/versions` and the page `GET /versions` list every hub with the version
it runs and the problems it reported that are `fixed` in a newer `X.Y.Z` version than
that: for that hub the problem is still open. Each entry has `id`, `title` and
`fixed_in_version`. A hub whose version is not `X.Y.Z` has `comparable: false` and no
problems, so it is never reported as having none by mistake. The reply is capped
(`truncated`).

The page shows each hub as a card with its version, marked as old when a higher
`X.Y.Z` version is in use on another hub. It has no Online, Idle or Offline word,
because the view carries no last-seen time. The problems an update fixes are listed
with the version that fixes them.

### Errors

`401` means the token is missing or wrong. The reply carries a
`WWW-Authenticate: Bearer` challenge, which never opens a browser login popup.
`409` (`fix_not_evidenced`) means a `fixed` status was refused because the
confirmations do not prove the fix; the `reason` names what is missing or which hub
contradicts it.
`400` means the JSON is malformed, a field is invalid, or `limit` or `offset` is
out of range. `404` means an unknown
route or problem. `411` means `Content-Length` is missing. `413` means the body is
over 256 KiB. `415` means the wrong `Content-Type`. `503` means the server is at its
`--max-connections` limit; it carries `Retry-After: 1`, so retry shortly. Every API
error body is `{error, reason, status}`.

## Storage

The server uses sqlite3 in WAL mode under `--data`. Each request opens a
short-lived connection, and every write runs in one `BEGIN IMMEDIATE`
transaction. `exchange_server/data/` is gitignored.

The tables are `hubs`, `problems`, `reports` and `confirmations`. Login accounts
are in `users.json` beside the database; sessions are never written to disk.

### Schema versions

The schema version lives in `PRAGMA user_version`. At start-up the server runs
every migration step newer than the stored version, in order, inside one
`BEGIN IMMEDIATE`. A step that fails rolls the whole run back, and two servers
opening the same file take turns. Each step is idempotent and holds single SQL
statements. A new schema change is a new, higher step in `MIGRATIONS`; a released
step is never edited.

A database created before versioning (tables present, `user_version` 0) counts as
version 1 and opens with all its data. A database whose version is newer than the
server knows is refused at start-up (exit code 1) and left untouched; run a newer
server on it.

## Tests

`tests/test_exchange_server.py` starts the server on `127.0.0.1` with port `0` in
a thread and drives it over loopback only.
