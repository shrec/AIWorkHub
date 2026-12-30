# AIWorkHub Exchange

A guide for a person who uses AIWorkHub in several repositories and wants them to
share what goes wrong, and what gets fixed, with each other.

## 1. What it is

The Exchange is one small server that you run yourself. Each repository that joins
it is a *hub*.

- A hub reports problems of AIWorkHub itself: a tool that fails, a worker or a gate
  that wastes time, a dashboard that misbehaves. It does not report problems in your
  own code.
- Equal reports from different hubs merge into one problem. Problems are ranked by
  the cost the hubs measured: how often, and how many seconds were lost.
- In the AIWorkHub source repository, problems from other hubs turn into NeedFix
  rows by themselves. The manager triages them like any other row.
- The hub that reported a problem hears which version fixes it. Its manager checks
  the fix on that version and confirms it, or says the problem is still there.

Nothing is sent unless you join a server of your own.

## 2. Start the server, and start it at sign-in

The server lives in this repository, in `exchange_server/`. Starting it, the shared
token, the login for its browser page and starting it automatically when you sign in
(`exchange_server/autostart.py`: install, remove, start, stop, status) are all
described in [exchange_server/README.md](../exchange_server/README.md). They are not
repeated here.

## 3. Join

In VS Code open the AIWorkHub Dashboard, then Settings, then Exchange. Enter the
server address and the key (the token from the server's token file).

The checkbox **Use this server for every repository on this computer** decides where
those two values are kept:

- **Ticked.** The address and key are stored once per computer, in
  `<home>/.aiworkhub/exchange/client.json` as `{"url", "token"}`. Only you can read
  that file. Each repository's own `.aiworkhub/runtime/exchange/client.json` then
  holds only `{"shared": true, "hub_id", "label"}`. A repository you open later
  joins by itself.
- **Not ticked.** The repository keeps its own address and key in its own
  `.aiworkhub/runtime/exchange/client.json`.

A repository that already has its own `client.json` keeps its own settings until the
box is ticked in that repository.

`hub_id` is a random identifier made once; `label` is a short name for the hub. Neither
is taken from a repository name or a path.

**Leaving with one repository:** untick the box there and empty the address. Exchange is
then off in that repository: nothing is read, written or sent. Emptying the address
while the box is ticked turns Exchange off in every repository that shares the server.

**The server was not running:** nothing to do. A repository tries again every minute
until the server answers. After that it sends its counts every 30 seconds and does a
full sync every 10 minutes.

## 4. What is sent, exactly

- **Hello:** the random hub id, the label, the AIWorkHub version, and counts of open
  cards, NeedFix rows and roadmap rows.
- **Problem reports:** the tool, the kind, the severity, the conditions, measured
  numbers, and an optional opinion.
- **Fix confirmations:** the problem, your verdict and the version you checked.
- **Once a day:** the repeated failures of AIWorkHub's own tools, when at least 5
  equal failures happened, as (tool name, error name, number, lost seconds).

**Never sent:** prompts, source code, file paths, arguments or results.

Every outgoing body is checked first against the repository's private-names list. A
body that hits it is not sent.

## 5. When it does not work

The result of the last sync is in `.aiworkhub/runtime/exchange/sync_status.json`
(`ok`, `at`, `error`, `pulled`, `new`). The `error` field holds one of these names:

| Name | Meaning |
| --- | --- |
| `exchange_disabled` | No `client.json`, or its address is empty. Exchange is off here; nothing is sent. |
| `exchange_unreachable` | The server could not be reached: wrong address, server not running, or a network problem. `exchange_timeout` means it did not answer within 5 seconds. |
| `exchange_http_401` | The server answered but refused the key. Check that the key matches the server's token file. |

A malformed `client.json` is refused by name before any connection is opened, for
example `exchange_client_config_invalid` or `exchange_token_invalid`.
