# AIWorkHub Exchange server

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

   The server refuses to start (exit code 2) when the token file is missing,
   unreadable, empty, or the token does not meet the rule above.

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

The dashboard has a top bar with your user name and a **Log out** button. Below it
are summary tiles (known hubs, open problems, summed measured lost time, summed
lost tokens), status filter pills, the ranked problems, and the known hubs with
version and last-seen time. It follows the system light or dark theme, and it
works down to 360 px wide.

## API

All `/api/v1/*` bodies are JSON. The server requires `Content-Length` and caps
bodies at 256 KiB. An API request body must be sent with
`Content-Type: application/json` (a `charset` parameter is fine); any other or
missing type answers 415. Only `POST /login` takes a form
(`application/x-www-form-urlencoded`, at most 8 KiB).

| Method and path | Body / query | Reply |
| --- | --- | --- |
| `POST /api/v1/hello` | `{hub_id, label, version}` | Upserts the hub and its `last_seen`. |
| `POST /api/v1/reports` | see below | `{problem_id, merged}` |
| `GET /api/v1/problems` | optional `?status=new\|pulled\|converted\|rejected\|fixed` | Ranked problems. |
| `GET /api/v1/hubs` | none | Known hubs. |
| `POST /api/v1/problems/<id>/status` | `{status, fixed_in_version?}` | The new status. `fixed_in_version` is accepted only with `fixed`. |
| `POST /api/v1/problems/<id>/confirmations` | `{hub_id, version, verdict}` | `verdict` is `confirmed_fixed`, `still_present` or `not_observed`. Each problem, hub and version keeps one row, and the latest verdict wins. |

The browser pages use the login session instead of the token:

| Method and path | Body / query | Reply |
| --- | --- | --- |
| `GET /login` | none | The login form. |
| `POST /login` | form `username`, `password` | `303` to `/` with the session cookie, `401` on a wrong login, `429` when throttled. |
| `POST /logout` | none | Drops the session, `303` to `/login`. |
| `GET /` | optional `?status=new\|pulled\|converted\|rejected\|fixed\|all` | The dashboard (HTML, no JavaScript). Without a session: `303` to `/login`. |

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
  page shows `unmeasured` rather than `0`.
- `opinion` is stored as an opinion only. Ranking never uses it.

### Errors

`401` means the token is missing or wrong. The reply carries a
`WWW-Authenticate: Bearer` challenge, which never opens a browser login popup.
`400` means the JSON is malformed or a field is invalid. `404` means an unknown
route or problem. `411` means `Content-Length` is missing. `413` means the body is
over 256 KiB. `415` means the wrong `Content-Type`. Every API error body is
`{error, reason, status}`.

## Storage

The server uses sqlite3 in WAL mode under `--data`. Each request opens a
short-lived connection, and every write runs in one `BEGIN IMMEDIATE`
transaction. `exchange_server/data/` is gitignored.

The tables are `hubs`, `problems`, `reports` and `confirmations`. Login accounts
are in `users.json` beside the database; sessions are never written to disk.

## Tests

`tests/test_exchange_server.py` starts the server on `127.0.0.1` with port `0` in
a thread and drives it over loopback only.
