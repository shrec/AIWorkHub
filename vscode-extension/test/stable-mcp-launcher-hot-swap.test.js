"use strict";

// NF-2026-01546: the stable launcher is a stdio supervisor. A running client
// keeps one connection while current.json moves to a newer generation.

const assert = require("assert");
const childProcess = require("child_process");
const fs = require("fs");
const os = require("os");
const Module = require("module");
const path = require("path");

const extensionPath = path.resolve(__dirname, "..", "extension.js");
const fakeVscode = {
  workspace: {
    workspaceFolders: [],
    getConfiguration: () => ({ get: () => "", inspect: () => ({}), update: async () => {} }),
    registerWebviewPanelSerializer: () => ({ dispose: () => {} }),
    registerWebviewViewProvider: () => ({ dispose: () => {} }),
  },
  window: {
    createOutputChannel: () => ({ appendLine: () => {}, dispose: () => {} }),
    setStatusBarMessage: () => {},
    showErrorMessage: () => {},
    showInformationMessage: () => {},
    showQuickPick: async () => undefined,
  },
  commands: { registerCommand: () => ({ dispose: () => {} }) },
  Uri: { joinPath: (...parts) => ({ fsPath: parts.map((p) => p.fsPath || p).join("/") }) },
  ViewColumn: { Active: 1 },
  ConfigurationTarget: { Global: 1 },
};
const originalLoad = Module._load;
Module._load = function patchedLoad(request, parent, isMain) {
  if (request === "vscode") return fakeVscode;
  return originalLoad.call(this, request, parent, isMain);
};
let extensionModule;
try {
  delete require.cache[extensionPath];
  extensionModule = require(extensionPath);
} finally {
  Module._load = originalLoad;
}
const { materializeStableMcpLauncher } = extensionModule.__testInternals;

const python = process.env.AIWORKHUB_TEST_PYTHON || (process.platform === "win32" ? "python" : "python3");
const probe = childProcess.spawnSync(python, ["--version"], { stdio: "ignore", timeout: 30000 });
if (probe.error || probe.status !== 0) {
  console.log("stable-mcp-launcher-hot-swap: skipped (no python)");
  process.exit(0);
}

// `lingerFile` makes the fake server keep working after stdin EOF (as a server
// joining an in-flight reviewer preparation does): it heartbeats into that
// file for 60 s and only then writes `<lingerFile>.clean` and exits.
const fakeServer = (generation, lingerFile = "") => [
  "import json, os, sys, time",
  `GEN = ${JSON.stringify(generation)}`,
  `LINGER = ${JSON.stringify(lingerFile)}`,
  "def reply(i, result):",
  "    sys.stdout.write(json.dumps({'jsonrpc': '2.0', 'id': i, 'result': result}) + '\\n')",
  "    sys.stdout.flush()",
  "def beat(eof):",
  "    tmp = LINGER + '.tmp'",
  "    try:",
  "        with open(tmp, 'w', encoding='utf-8') as fh:",
  "            json.dump({'pid': os.getpid(), 'eof': eof, 't': time.time()}, fh)",
  "        os.replace(tmp, LINGER)",
  "    except OSError:",
  "        pass",
  "def linger():",
  "    eof = time.time()",
  "    while time.time() - eof < 60:",
  "        beat(eof)",
  "        time.sleep(0.25)",
  "    with open(LINGER + '.clean', 'w', encoding='utf-8') as fh:",
  "        fh.write('clean')",
  "def main():",
  "    for line in sys.stdin:",
  "        line = line.strip()",
  "        if not line:",
  "            continue",
  "        msg = json.loads(line)",
  "        method = msg.get('method')",
  "        i = msg.get('id')",
  "        if method is None or i is None:",
  "            continue",
  "        if method == 'initialize':",
  "            reply(i, {'protocolVersion': '2024-11-05', 'capabilities': {'tools': {}}, 'serverInfo': {'name': 'fake', 'version': GEN}})",
  "        elif method == 'tools/list':",
  "            reply(i, {'tools': [{'name': 'gen_' + GEN}]})",
  "        elif method == 'tools/call':",
  "            args = (msg.get('params') or {}).get('arguments') or {}",
  "            if args.get('crash'):",
  "                os._exit(3)",
  "            if args.get('silent'):",
  "                continue",
  "            if args.get('slow'):",
  "                time.sleep(float(args['slow']))",
  "            reply(i, {'content': [{'type': 'text', 'text': GEN}]})",
  "        else:",
  "            reply(i, {})",
  "    if LINGER:",
  "        linger()",
  "    return 0",
  "",
].join("\n");

const root = fs.mkdtempSync(path.join(os.tmpdir(), "aiworkhub-hot-swap-"));
const storage = path.join(root, "storage");
const installGeneration = (name, lingerFile = "") => {
  const runtime = path.join(storage, "runtime", "generations", name, "runtime");
  fs.mkdirSync(path.join(runtime, "aiworkhub"), { recursive: true });
  fs.writeFileSync(path.join(runtime, "aiworkhub", "__init__.py"), "", "utf8");
  fs.writeFileSync(path.join(runtime, "aiworkhub", "server.py"), fakeServer(name, lingerFile), "utf8");
  return runtime;
};
const point = (name, runtime) => {
  fs.writeFileSync(
    path.join(storage, "runtime", "current.json"),
    JSON.stringify({ schema_id: "aiworkhub.stable_runtime.v1", generation: name, runtime_dir: runtime }),
    "utf8",
  );
};

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

// Node pipe stdio hangs inside the validation sandbox, so the NDJSON protocol
// is driven from Python (anonymous pipes) and Node only reads its log file.
const DRIVER = String.raw`import json, os, subprocess, sys, threading, time

launcher, storage = sys.argv[1], sys.argv[2]
messages = []
stderr_chunks = []
lock = threading.Lock()
stage = "start"


def enter(name):
    global stage
    stage = name
    print(f"stage {name}", flush=True)


def point(name):
    runtime = os.path.join(storage, "runtime", "generations", name, "runtime")
    with open(os.path.join(storage, "runtime", "current.json"), "w", encoding="utf-8") as fh:
        json.dump({"schema_id": "aiworkhub.stable_runtime.v1", "generation": name, "runtime_dir": runtime}, fh)


DRAIN = 30.0
KILL_TOKEN = "aiworkhub_mcp_child_drain_deadline_exceeded"
env = dict(os.environ, AIWORKHUB_MCP_RETIRE_DRAIN_SECONDS=str(DRAIN))
proc = subprocess.Popen([sys.executable, launcher], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)


def read_json(path):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def read_stdout():
    for raw in proc.stdout:
        line = raw.decode("utf-8", "replace").strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            msg = {"raw": line}
        with lock:
            messages.append(msg)


def drain_stderr():
    for raw in proc.stderr:
        with lock:
            stderr_chunks.append(raw.decode("utf-8", "replace"))


threading.Thread(target=read_stdout, daemon=True).start()
threading.Thread(target=drain_stderr, daemon=True).start()


def snapshot():
    with lock:
        return list(messages)


def stderr_text():
    with lock:
        return "".join(stderr_chunks)


def send(message):
    proc.stdin.write((json.dumps({"jsonrpc": "2.0", **message}) + "\n").encode("utf-8"))
    proc.stdin.flush()


def wait_for(pred, label, timeout=30):
    deadline = time.time() + timeout
    while True:
        found = pred()
        if found:
            return found
        if time.time() > deadline:
            raise AssertionError(f"timed out waiting for {label}")
        time.sleep(0.02)


def reply(i):
    return wait_for(lambda: next((m for m in snapshot() if m.get("id") == i), None), f"reply {i}")


def is_list_changed(m):
    return m.get("method") == "notifications/tools/list_changed"


def list_changed_count():
    return sum(1 for m in snapshot() if is_list_changed(m))


def index_of(target):
    return next(i for i, m in enumerate(snapshot()) if m is target)


def list_name(response):
    return response["result"]["tools"][0]["name"]


def call_text(response):
    return response["result"]["content"][0]["text"]


def run():
    enter("a:initialize")
    send({"id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "test", "version": "0"}}})
    init = reply(1)
    assert init["result"]["capabilities"]["tools"]["listChanged"] is True, "listChanged capability"
    send({"method": "notifications/initialized"})
    send({"id": 2, "method": "tools/list"})
    assert list_name(reply(2)) == "gen_A", "first list from gen_A"
    assert list_changed_count() == 0, "no list_changed while nothing changed"

    enter("b:flip-B")
    point("B")
    send({"id": 3, "method": "tools/list"})
    third = reply(3)
    assert list_name(third) == "gen_B", "list after flip from gen_B"
    changed_at = next((i for i, m in enumerate(snapshot()) if is_list_changed(m)), -1)
    assert changed_at >= 0, "list_changed was sent"
    assert changed_at < index_of(third), "list_changed precedes the response from the new generation"
    assert list_changed_count() == 1, "exactly one list_changed after first flip"

    # NF-2026-02588: in-flight requests never pin the old generation. B holds
    # one slow call and one call it never answers; the swap to C is immediate.
    enter("c:in-flight")
    send({"id": 4, "method": "tools/call", "params": {"name": "slow", "arguments": {"slow": 4}}})
    send({"id": 15, "method": "tools/call", "params": {"name": "silent", "arguments": {"silent": True}}})
    time.sleep(0.3)
    point("C")
    send({"id": 5, "method": "tools/list"})
    fifth = reply(5)
    assert list_name(fifth) == "gen_C", "swap to gen_C despite requests in flight on B"
    assert list_changed_count() == 2, "second list_changed straight away, not after B goes idle"
    second_at = next(i for i, m in enumerate(snapshot()) if i > changed_at and is_list_changed(m))
    assert second_at < index_of(fifth), "second list_changed precedes the gen_C response"
    assert call_text(reply(4)) == "B", "late slow reply from the retired B child still delivered"
    silent = reply(15)
    assert silent["error"]["code"] == -32603, "abandoned request on B ends with an error code"
    assert silent["error"]["message"] == "aiworkhub_mcp_child_exited", "abandoned request ends when B exits"
    def adopted_generation(ln):
        adopted = ln.split("adopted=", 1)[1].split(" retired=", 1)[0]
        return adopted.replace("\\", "/").split("/")

    swap_line = wait_for(lambda: next((ln for ln in stderr_text().splitlines() if "aiworkhub_mcp_hot_swap adopted=" in ln and "C" in adopted_generation(ln)), None), "hot-swap adopted log naming the C runtime")
    assert "inflight=2" in swap_line, f"adopted log counts the in-flight requests: {swap_line}"
    send({"id": 6, "method": "tools/list"})
    assert list_name(reply(6)) == "gen_C", "abandoned B request does not pin gen_C"
    assert list_changed_count() == 2, "no extra list_changed after B drained"

    enter("d:cancelled")
    send({"id": 9, "method": "tools/call", "params": {"name": "silent", "arguments": {"silent": True}}})
    time.sleep(0.3)
    send({"method": "notifications/cancelled", "params": {"requestId": 9}})
    point("B")
    send({"id": 10, "method": "tools/list"})
    assert list_name(reply(10)) == "gen_B", "a cancelled request does not block the swap"
    assert list_changed_count() == 3, "list_changed after the swap past a cancelled request"
    assert not any(m.get("id") == 9 for m in snapshot()), "the cancelled request was never answered"

    # NF-2026-02581: a retired child that keeps working after stdin close is
    # left to drain; it is killed only at the drain deadline, never at 10 s.
    enter("f:drain")
    linger_l = os.path.join(storage, "linger-L.json")
    point("L")
    send({"id": 11, "method": "tools/list"})
    assert list_name(reply(11)) == "gen_L", "list from the lingering generation"
    point("B")
    swapped_at = time.time()
    send({"id": 12, "method": "tools/list"})
    assert list_name(reply(12)) == "gen_B", "list after swapping away from gen_L"
    swap_seconds = time.time() - swapped_at
    assert swap_seconds < 7.0, f"new child served only after {swap_seconds:.1f}s: the swap waited on the retiring child"
    # The drain clock starts at retire (close_stdin); the child sees EOF later under load.
    eof = wait_for(lambda: read_json(linger_l), "retired gen_L saw stdin EOF")["eof"]
    def pid_alive(pid):
        # os.kill(pid, 0) would terminate the process on Windows, so probe it there via the Win32 API.
        if not isinstance(pid, int) or pid <= 0:
            return None
        if sys.platform == "win32":
            import ctypes
            kernel32 = ctypes.windll.kernel32
            handle = kernel32.OpenProcess(0x1000, False, pid)
            if not handle:
                return False
            try:
                code = ctypes.c_ulong()
                return bool(kernel32.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == 259
            finally:
                kernel32.CloseHandle(handle)
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except OSError:
            return True
        return True

    last_sample = {"value": None}

    def heartbeat_past_15s():
        sample = read_json(linger_l)
        last_sample["value"] = sample
        return sample if sample and sample["t"] >= eof + 15.0 else None

    # Bounded wait for a heartbeat 15 s past EOF; it must end before the drain deadline (about eof + DRAIN).
    liveness_budget = eof + DRAIN - 5.0 - time.time()
    assert liveness_budget > 0, f"no time left to observe the retired child before the drain deadline: budget {liveness_budget:.1f}s"
    try:
        alive = wait_for(heartbeat_past_15s, "heartbeat 15 s past stdin close", timeout=liveness_budget)
    except AssertionError:
        sample = last_sample["value"]
        child_pid = sample.get("pid") if isinstance(sample, dict) else None
        raise AssertionError(f"retired child was killed before 15 s past stdin close or its heartbeat stalled: last heartbeat {sample}, eof {eof}, child pid {child_pid} alive={pid_alive(child_pid)}") from None
    assert KILL_TOKEN not in stderr_text(), "no drain kill before the deadline"
    wait_for(lambda: KILL_TOKEN in stderr_text(), "drain deadline kill", timeout=DRAIN + 15)
    time.sleep(1.0)
    final = read_json(linger_l)
    time.sleep(1.0)
    assert read_json(linger_l) == final, "retired child still running after the drain deadline kill"
    assert final["t"] >= eof + DRAIN - 10.0, f"retired child killed before the drain deadline: {final}"
    assert not os.path.exists(linger_l + ".clean"), "retired child was killed, not finished"

    enter("e:crash")
    send({"id": 7, "method": "tools/call", "params": {"name": "crash", "arguments": {"crash": True}}})
    crashed = reply(7)
    assert crashed["error"]["code"] == -32603, "crash error code"
    assert crashed["error"]["message"] == "aiworkhub_mcp_child_exited", "crash error message"
    send({"id": 8, "method": "tools/list"})
    assert list_name(reply(8)) == "gen_B", "respawned child serves gen_B"

    enter("g:retiring-at-shutdown")
    linger_m = os.path.join(storage, "linger-M.json")
    point("M")
    send({"id": 13, "method": "tools/list"})
    assert list_name(reply(13)) == "gen_M", "list from the second lingering generation"
    point("B")
    send({"id": 14, "method": "tools/list"})
    assert list_name(reply(14)) == "gen_B", "list after swapping away from gen_M"
    wait_for(lambda: read_json(linger_m), "retired gen_M saw stdin EOF")

    enter("e:eof")
    closed_at = time.time()
    proc.stdin.close()
    code = proc.wait(timeout=15)
    assert code == 0, f"supervisor exit code {code}"
    assert time.time() - closed_at < 15, "shutdown kept the short stop timeout"
    final_m = read_json(linger_m)
    time.sleep(1.0)
    assert read_json(linger_m) == final_m, "a still-draining child outlived supervisor shutdown"
    assert not os.path.exists(linger_m + ".clean"), "draining child was stopped at shutdown"


exit_code = 1
try:
    run()
    print("stable-mcp-launcher-hot-swap: PASS", flush=True)
    exit_code = 0
except Exception as exc:
    print(f"FAIL at stage {stage}: {exc!r}", flush=True)
    print("supervisor stderr: " + stderr_text(), flush=True)
finally:
    if proc.poll() is None:
        proc.kill()
sys.exit(exit_code)
`;

async function main() {
  const runtimes = {
    A: installGeneration("A"),
    B: installGeneration("B"),
    C: installGeneration("C"),
    L: installGeneration("L", path.join(storage, "linger-L.json")),
    M: installGeneration("M", path.join(storage, "linger-M.json")),
  };
  point("A", runtimes.A);
  const launcher = materializeStableMcpLauncher({
    globalStorageUri: { fsPath: storage },
    extensionUri: { fsPath: "/extension" },
  });
  // NF-2026-02581: hot-swap retirement drains for 600 s by default, while
  // shutdown (client EOF / deactivate) keeps the short 10 s stop.
  const launcherText = fs.readFileSync(launcher, "utf8");
  assert.ok(launcherText.includes("RETIRE_DRAIN_TIMEOUT_DEFAULT = 600.0"), "600 s default drain deadline");
  assert.ok(launcherText.includes("RETIRE_DRAIN_TIMEOUT_MAX = 86400.0"), "env drain value capped below the Windows wait overflow");
  assert.ok(launcherText.includes("if not (0.0 < value <= RETIRE_DRAIN_TIMEOUT_MAX):"), "values above the cap fall back to the default");
  assert.ok(launcherText.includes("STOP_TIMEOUT = 10.0"), "short shutdown stop timeout kept");
  assert.ok(launcherText.includes("deadline = time.monotonic() + STOP_TIMEOUT"), "shutdown uses STOP_TIMEOUT");
  assert.ok(launcherText.includes("old.retire(self.drain_timeout)"), "hot-swap retires instead of stopping");

  const driverPath = path.join(root, "driver.py");
  fs.writeFileSync(driverPath, DRIVER, "utf8");
  const logPath = path.join(root, "driver.log");
  const fd = fs.openSync(logPath, "w");
  let result;
  try {
    result = childProcess.spawnSync(python, [driverPath, launcher, storage], { stdio: ["ignore", fd, fd], timeout: 240000 });
  } finally {
    fs.closeSync(fd);
  }
  const log = fs.readFileSync(logPath, "utf8");
  process.stdout.write(log);
  assert.strictEqual(result.status, 0, log);
  assert.ok(log.includes("stable-mcp-launcher-hot-swap: PASS"), log);
}

main()
  .then(
    () => 0,
    (err) => {
      console.error(err);
      return 1;
    },
  )
  .then(async (code) => {
    await Promise.race([
      fs.promises.rm(root, { recursive: true, force: true, maxRetries: 2 }).catch(() => {}),
      sleep(5000),
    ]);
    process.exit(code);
  });
