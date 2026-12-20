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
   | `--data` | `exchange_server/data/` | Directory for the sqlite store. |
   | `--token-file` | required | File with the shared token. |
   | `--quiet` | off | Turn off the access log. |

   The server refuses to start (exit code 2) when the token file is missing,
   unreadable, empty, or the token does not meet the rule above.

## LAN access

By default the server listens on `127.0.0.1` only, so nothing outside the machine
can reach it. To let other hubs on the LAN reach it, pass the bind address
explicitly:

```sh
python exchange_server/aiworkhub_exchange.py --host 0.0.0.0 --port 8765 --token-file /path/to/token
```

You can also pass one LAN interface address instead of `0.0.0.0`. The server
speaks plain HTTP, so the token crosses the network in clear text. Only use it on
a trusted network, or put a TLS reverse proxy in front of it.

## Authentication

Every request needs the token, and that includes the HTML page. You can send it
in either of two ways:

- `Authorization: Bearer <token>`
- HTTP Basic auth with any user name and the token as the password. When a browser
  opens `http://<host>:<port>/` it shows its normal login prompt. Type any user
  name and paste the token as the password.

A token in the query string is never accepted. Tokens are compared in constant
time.

HTTP Basic is accepted for `GET` only, so the browser page keeps working. Every
`POST` (and any other non-GET method) needs `Authorization: Bearer <token>`,
because a browser re-sends cached Basic credentials on cross-site requests.

Example for a POSIX shell. In Windows PowerShell 5.1, `curl` is an alias for
`Invoke-WebRequest`, so use `curl.exe` there.

```sh
curl -H "Authorization: Bearer $(cat /path/to/token)" http://127.0.0.1:8765/api/v1/problems
```

## API

All bodies are JSON. The server requires `Content-Length` and caps bodies at
256 KiB. A request body must be sent with `Content-Type: application/json`
(a `charset` parameter is fine); any other or missing type answers 415.

| Method and path | Body / query | Reply |
| --- | --- | --- |
| `POST /api/v1/hello` | `{hub_id, label, version}` | Upserts the hub and its `last_seen`. |
| `POST /api/v1/reports` | see below | `{problem_id, merged}` |
| `GET /api/v1/problems` | optional `?status=new\|pulled\|converted\|rejected\|fixed` | Ranked problems. |
| `GET /api/v1/hubs` | none | Known hubs. |
| `POST /api/v1/problems/<id>/status` | `{status, fixed_in_version?}` | The new status. `fixed_in_version` is accepted only with `fixed`. |
| `POST /api/v1/problems/<id>/confirmations` | `{hub_id, version, verdict}` | `verdict` is `confirmed_fixed`, `still_present` or `not_observed`. Each problem, hub and version keeps one row, and the latest verdict wins. |
| `GET /` | none | One server-rendered HTML page with no JavaScript. |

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

`401` means the token is missing or wrong, and the reply carries a Basic challenge.
`400` means the JSON is malformed or a field is invalid. `404` means an unknown
route or problem. `411` means `Content-Length` is missing. `413` means the body is
over 256 KiB. Every error body is `{error, reason, status}`.

## Storage

The server uses sqlite3 in WAL mode under `--data`. Each request opens a
short-lived connection, and every write runs in one `BEGIN IMMEDIATE`
transaction. `exchange_server/data/` is gitignored.

The tables are `hubs`, `problems`, `reports` and `confirmations`.

## Tests

`tests/test_exchange_server.py` starts the server on `127.0.0.1` with port `0` in
a thread and drives it over loopback only.
