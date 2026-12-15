"use strict";

const assert = require("assert");
const fs = require("fs");
const os = require("os");
const Module = require("module");
const path = require("path");

const extensionPath = path.resolve(__dirname, "..", "extension.js");
const fakeVscode = {
  workspace: {
    workspaceFolders: [],
    // NF-2026-02716: config writes and launches use only a verified
    // interpreter, so the fixture configures one that exists on every host
    // (the running node binary) instead of depending on host Python.
    getConfiguration: () => ({
      get: (key) => (key === "pythonPath" ? process.execPath : ""),
      inspect: () => ({}),
      update: async () => {},
    }),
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

const {
  repairWorkspaceMcpConfigObject,
  repairClaudeMcpConfigObject,
  portableWorkspaceMcpCommand,
  ensureCodexMcpRegistrationTomlText,
  McpStdioClient,
  ensureWorkspaceMcpConfigsRepaired,
} = extensionModule.__testInternals;

{
  const client = new McpStdioClient("/repo", { appendLine: () => {} }, { repoId: "repo_test" }, "episode");
  const child = { pid: 42, killed: false };
  client.child = child;
  client.lifecycleChild = child;
  client.lifecyclePid = child.pid;
  let received;
  client._onMessage = (_child, line) => { received = JSON.parse(line); };
  const expected = { jsonrpc: "2.0", id: 1, result: { payload: `${"x".repeat(70 * 1024)} საქართველო 😀` } };
  const frame = Buffer.from(`${JSON.stringify(expected)}\n`, "utf8");
  const split = frame.indexOf(Buffer.from("საქართველო", "utf8")) + 1;
  client._onStdout(child, frame.subarray(0, split));
  client._onStdout(child, frame.subarray(split, split + 2));
  client._onStdout(child, frame.subarray(split + 2));
  assert.deepStrictEqual(received, expected);
  assert.ok(!JSON.stringify(received).includes("\uFFFD"));
}

{
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "aiworkhub-mcp-repair-"));
  const configPath = path.join(root, ".vscode", "mcp.json");
  fs.mkdirSync(path.dirname(configPath), { recursive: true });
  const valid = '{\n  "custom": true,\n  "servers": { "Other": { "command": "node" } }\n}\n';
  fs.writeFileSync(configPath, valid, "utf8");
  fakeVscode.workspace.workspaceFolders = [{ uri: { fsPath: root } }];
  const normalizeRenameDestination = (target) => {
    let dir;
    try { dir = fs.realpathSync.native(path.dirname(target)); } catch (_err) { dir = path.resolve(path.dirname(target)); }
    const normalized = path.join(dir, path.basename(target));
    return process.platform === "win32" ? normalized.toLowerCase() : normalized;
  };
  const normalizedConfigPath = normalizeRenameDestination(configPath);
  const originalRename = fs.renameSync;
  fs.renameSync = (from, to) => {
    if (normalizeRenameDestination(to) === normalizedConfigPath) throw new Error("interrupted");
    return originalRename(from, to);
  };
  try { ensureWorkspaceMcpConfigsRepaired({ extensionUri: { fsPath: "/extension" } }); } finally { fs.renameSync = originalRename; }
  assert.strictEqual(fs.readFileSync(configPath, "utf8"), valid);
  assert.strictEqual(ensureWorkspaceMcpConfigsRepaired({ extensionUri: { fsPath: "/extension" } }), 1);
  const preserved = JSON.parse(fs.readFileSync(configPath, "utf8"));
  assert.strictEqual(preserved.custom, true);
  assert.deepStrictEqual(preserved.servers.Other, { command: "node" });
  assert.ok(preserved.servers.AIWorkHub);
  fs.writeFileSync(configPath, "{ partial", "utf8");
  ensureWorkspaceMcpConfigsRepaired({ extensionUri: { fsPath: "/extension" } });
  const repaired = JSON.parse(fs.readFileSync(configPath, "utf8"));
  assert.ok(repaired.servers.AIWorkHub);
  for (const invalidRoot of ["[]", "null"]) {
    fs.writeFileSync(configPath, invalidRoot, "utf8");
    assert.strictEqual(ensureWorkspaceMcpConfigsRepaired({ extensionUri: { fsPath: "/extension" } }), 1);
    const normalized = JSON.parse(fs.readFileSync(configPath, "utf8"));
    assert.ok(normalized && typeof normalized === "object" && !Array.isArray(normalized));
    assert.ok(normalized.servers.AIWorkHub);
  }
  fs.writeFileSync(configPath, JSON.stringify(repaired, null, 2) + "\n", "utf8");
  const before = fs.readFileSync(configPath, "utf8");
  assert.strictEqual(ensureWorkspaceMcpConfigsRepaired({ extensionUri: { fsPath: "/extension" } }), 0);
  assert.strictEqual(fs.readFileSync(configPath, "utf8"), before);
  try { fs.rmSync(root, { recursive: true, force: true }); } catch (_err) { /* best-effort cleanup */ }
}

{
  const result = repairWorkspaceMcpConfigObject(
    {}, "/extensions/shrec.aiworkhub/runtime", "/repo/fresh",
    { command: "python3", argsPrefix: [] },
  );
  assert.strictEqual(result.changed, true);
  assert.strictEqual(result.document.servers.AIWorkHub.command, "python3");
  assert.strictEqual(result.document.servers.AIWorkHub.env.AIWORKHUB_REPO, "/repo/fresh");
  assert.strictEqual(result.document.servers.AIWorkHub.env.AIWORKHUB_MCP_STDIO_BACKEND, "stdlib");
}

{
  // RM-2026-00078: LLM client configs are repaired to the manager surface;
  // the dashboard child's private `dashboard` profile is drift there.
  const python = { command: "python3", argsPrefix: [] };
  const entry = (surface) => {
    const env = { AIWORKHUB_MCP_STDIO_BACKEND: "stdlib", AIWORKHUB_ALLOW_WRITES: "1", AIWORKHUB_ALLOW_LAUNCH: "1" };
    if (surface !== undefined) env.AIWORKHUB_MCP_SURFACE = surface;
    return { command: "python3", args: ["-m", "aiworkhub.server"], env, type: "stdio" };
  };
  for (const [repair, container] of [[repairWorkspaceMcpConfigObject, "servers"], [repairClaudeMcpConfigObject, "mcpServers"]]) {
    for (const surface of [undefined, "dashboard", "bogus"]) {
      const result = repair({ [container]: { AIWorkHub: entry(surface) } }, "/runtime", "/repo/fresh", python);
      assert.strictEqual(result.changed, true, `${container}: ${surface}`);
      assert.strictEqual(result.document[container].AIWorkHub.env.AIWORKHUB_MCP_SURFACE, "manager", `${container}: ${surface}`);
    }
  }
}

{
  const result = repairClaudeMcpConfigObject(
    {}, "/extensions/shrec.aiworkhub/runtime", "/repo/fresh",
    { command: "python3", argsPrefix: [] },
  );
  assert.strictEqual(result.changed, true);
  assert.deepStrictEqual(result.document.mcpServers.AIWorkHub.args, ["-m", "aiworkhub.server"]);
  assert.strictEqual(result.document.mcpServers.AIWorkHub.env.AIWORKHUB_MCP_STDIO_BACKEND, "stdlib");
}

{
  // NF-2026-00352: command-shape assertions for the ROOT .mcp.json branch,
  // mirroring the .vscode/mcp.json block below. Their ABSENCE from this file is
  // why the regression shipped: only the VS-Code-consumed config had them, so a
  // repo-local absolute interpreter reaching Copilot's .mcp.json went unguarded.
  const untouched = { command: "node", args: ["server.js"], type: "stdio" };
  const document = {
    mcpServers: {
      Perplexity: untouched,
      AIWorkHub: {
        command: "/usr/bin/python3",
        args: ["-m", "aiworkhub.server"],
        env: {
          PYTHONPATH: "/repo/tools/geoai-task-mcp/src",
          AIWORKHUB_REPO: "/wrong/repo",
          AIWORKHUB_ALLOW_WRITES: "1",
        },
        type: "stdio",
      },
    },
  };
  const result = repairClaudeMcpConfigObject(
    document,
    "/extensions/shrec.aiworkhub-0.6.49/runtime",
    "/repo/current",
    { command: "/repo/current/.venv/bin/python", argsPrefix: [] },
  );
  assert.strictEqual(result.changed, true);
  assert.strictEqual(result.document.mcpServers.Perplexity, untouched);
  assert.deepStrictEqual(result.document.mcpServers.AIWorkHub.args, ["-m", "aiworkhub.server"]);
  // Repo-local venv interpreter flattens to its bare name here too.
  assert.strictEqual(result.document.mcpServers.AIWorkHub.command, "python");
  assert.strictEqual(result.document.mcpServers.AIWorkHub.env.PYTHONPATH, "/extensions/shrec.aiworkhub-0.6.49/runtime");
  assert.strictEqual(result.document.mcpServers.AIWorkHub.env.AIWORKHUB_REPO, "/repo/current");
  assert.strictEqual(result.document.mcpServers.AIWorkHub.env.AIWORKHUB_REPO_ROOT, "/repo/current");
  assert.strictEqual(result.document.mcpServers.AIWorkHub.env.AIWORKHUB_ALLOW_WRITES, "1");
  assert.strictEqual(result.document.mcpServers.AIWorkHub.env.AIWORKHUB_ALLOW_LAUNCH, "1");
  assert.strictEqual(result.document.mcpServers.AIWorkHub.env.AIWORKHUB_MCP_STDIO_BACKEND, "stdlib");
}

{
  // An interpreter configured OUTSIDE the repository is preserved unchanged in
  // the root .mcp.json branch -- the operator's choice, no relocation hazard.
  const result = repairClaudeMcpConfigObject(
    {}, "/extensions/shrec.aiworkhub/runtime", "/repo/current",
    { command: "/opt/shared/python3", argsPrefix: [] },
  );
  assert.strictEqual(result.changed, true);
  assert.strictEqual(result.document.mcpServers.AIWorkHub.command, "/opt/shared/python3");
}

{
  const result = ensureCodexMcpRegistrationTomlText(
    'model = "gpt-5.5"\n',
    "/extensions/shrec.aiworkhub/runtime",
    { command: "python3", argsPrefix: [] },
  );
  assert.strictEqual(result.changed, true);
  assert.ok(result.text.includes("[mcp_servers.aiworkhub]"));
  assert.ok(result.text.includes('args = ["-m", "aiworkhub.server"]'));
  assert.ok(!result.text.includes("AIWORKHUB_REPO ="));
  assert.strictEqual(
    ensureCodexMcpRegistrationTomlText(result.text, "/other/runtime", { command: "python", argsPrefix: [] }).changed,
    false,
  );
}

{
  const untouched = { command: "node", args: ["server.js"], type: "stdio" };
  const document = {
    servers: {
      Perplexity: untouched,
      AIWorkHub: {
        command: "/usr/bin/python3",
        args: ["-m", "aiworkhub.server"],
        env: {
          PYTHONPATH: "/repo/tools/geoai-task-mcp/src",
          AIWORKHUB_REPO: "/wrong/repo",
          AIWORKHUB_ALLOW_WRITES: "1",
        },
        type: "stdio",
      },
    },
  };
  const result = repairWorkspaceMcpConfigObject(
    document,
    "/extensions/shrec.aiworkhub-0.6.49/runtime",
    "/repo/current",
    { command: "/repo/current/.venv/bin/python", argsPrefix: [] },
  );
  assert.strictEqual(result.changed, true);
  assert.strictEqual(result.document.servers.Perplexity, untouched);
  assert.deepStrictEqual(result.document.servers.AIWorkHub.args, ["-m", "aiworkhub.server"]);
  assert.strictEqual(result.document.servers.AIWorkHub.command, "python");
  assert.strictEqual(result.document.servers.AIWorkHub.env.PYTHONPATH, "/extensions/shrec.aiworkhub-0.6.49/runtime");
  assert.strictEqual(result.document.servers.AIWorkHub.env.AIWORKHUB_REPO, "/repo/current");
  assert.strictEqual(result.document.servers.AIWorkHub.env.AIWORKHUB_REPO_ROOT, "/repo/current");
  assert.strictEqual(result.document.servers.AIWorkHub.env.AIWORKHUB_ALLOW_WRITES, "1");
  assert.strictEqual(result.document.servers.AIWorkHub.env.AIWORKHUB_ALLOW_LAUNCH, "1");
  assert.strictEqual(result.document.servers.AIWorkHub.env.AIWORKHUB_MCP_STDIO_BACKEND, "stdlib");
}

{
  // Repo-local venv interpreter paths flatten to the bare interpreter name:
  // VS Code's remote MCP spawn has been observed failing with ENOENT on
  // repo-local absolute interpreter paths even when the binary exists, while
  // bare names resolve via PATH reliably. External/configured interpreters
  // and literals like ${workspaceFolder}-style placeholders never appear here.
  assert.strictEqual(
    portableWorkspaceMcpCommand("/repo/current/.venv/bin/python3", "/repo/current"),
    "python3",
  );
  assert.strictEqual(
    portableWorkspaceMcpCommand("/opt/shared/python3", "/repo/current"),
    "/opt/shared/python3",
  );
  assert.strictEqual(portableWorkspaceMcpCommand("", "/repo/current"), "");
  assert.strictEqual(portableWorkspaceMcpCommand("python3", "/repo/current"), "python3");
}

{
  const document = {
    servers: {
      AIWorkHub: {
        command: "py",
        args: ["-3", "-m", "aiworkhub.server"],
        env: {
          PYTHONPATH: "C:\\Users\\dev\\.vscode\\extensions\\shrec.aiworkhub-0.6.49\\runtime",
          AIWORKHUB_REPO: "C:\\src\\project",
          AIWORKHUB_REPO_ROOT: "C:\\src\\project",
          AIWORKHUB_ALLOW_WRITES: "1",
          AIWORKHUB_ALLOW_LAUNCH: "1",
          AIWORKHUB_MCP_STDIO_BACKEND: "stdlib",
          AIWORKHUB_MCP_SURFACE: "manager",
        },
        type: "stdio",
      },
    },
  };
  const result = repairWorkspaceMcpConfigObject(
    document,
    "C:\\Users\\dev\\.vscode\\extensions\\shrec.aiworkhub-0.6.49\\runtime",
    "C:\\src\\project",
    { command: "py", argsPrefix: ["-3"] },
  );
  assert.strictEqual(result.changed, false);
}

{
  // NF-2026-01357 / NF-2026-01546: a Claude Code .mcp.json entry pinned to one
  // generation's PYTHONPATH kept serving 0.9.69 after upgrades. With a live
  // host-stable launcher both .mcp.json and .vscode/mcp.json name the launcher,
  // which resolves current.json and hot-swaps; a dead layout keeps the pin.
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "aiworkhub-mcp-launcher-"));
  const repo = path.join(root, "repo");
  const storage = path.join(root, "storage");
  const generation = (name) => {
    const runtime = path.join(storage, "runtime", "generations", name, "runtime");
    fs.mkdirSync(path.join(runtime, "aiworkhub"), { recursive: true });
    fs.writeFileSync(path.join(runtime, "aiworkhub", "__init__.py"), "", "utf8");
    fs.writeFileSync(
      path.join(runtime, "aiworkhub", "server.py"),
      `def main():\n    print("serving ${name}")\n    return 0\n`,
      "utf8",
    );
    fs.writeFileSync(
      path.join(storage, "runtime", "current.json"),
      JSON.stringify({ schema_id: "aiworkhub.stable_runtime.v1", generation: name, runtime_dir: runtime }),
      "utf8",
    );
    return runtime;
  };
  fs.mkdirSync(repo, { recursive: true });
  const claudePath = path.join(repo, ".mcp.json");
  const staleRuntime = path.join(storage, "runtime", "generations", "0.9.69-old", "runtime");
  fs.writeFileSync(claudePath, JSON.stringify({ mcpServers: { AIWorkHub: {
    command: "python", args: ["-m", "aiworkhub.server"],
    env: { PYTHONPATH: staleRuntime, AIWORKHUB_REPO: repo }, type: "stdio",
  } } }), "utf8");
  fakeVscode.workspace.workspaceFolders = [{ uri: { fsPath: repo } }];
  const context = { extensionUri: { fsPath: "/extension" }, globalStorageUri: { fsPath: storage } };
  try {
    // Dead layout (no current.json): the generation pin is kept, nothing breaks.
    ensureWorkspaceMcpConfigsRepaired(context);
    assert.deepStrictEqual(JSON.parse(fs.readFileSync(claudePath, "utf8")).mcpServers.AIWorkHub.args.slice(-2), ["-m", "aiworkhub.server"]);

    generation("0.12.24-new");
    // With a live launcher, both .mcp.json and .vscode/mcp.json are rewritten.
    assert.strictEqual(ensureWorkspaceMcpConfigsRepaired(context), 2);
    const launcher = path.join(storage, "bin", "aiworkhub-mcp-server.py");
    const entry = JSON.parse(fs.readFileSync(claudePath, "utf8")).mcpServers.AIWorkHub;
    assert.deepStrictEqual(entry.args.slice(-1), [launcher]);
    assert.ok(!("PYTHONPATH" in entry.env), "the launcher owns the runtime path");
    const vscodeEntry = JSON.parse(fs.readFileSync(path.join(repo, ".vscode", "mcp.json"), "utf8")).servers.AIWorkHub;
    assert.deepStrictEqual(vscodeEntry.args.slice(-1), [launcher]);
    assert.ok(!("PYTHONPATH" in vscodeEntry.env), "the launcher owns the runtime path");
    assert.ok(entry.env.AIWORKHUB_REPO && entry.env.AIWORKHUB_REPO === vscodeEntry.env.AIWORKHUB_REPO);
    assert.strictEqual(ensureWorkspaceMcpConfigsRepaired(context), 0, "an upgraded entry is stable");

    // The same entry follows current.json across an upgrade, with no rewrite.
    const python = process.env.AIWORKHUB_TEST_PYTHON || (process.platform === "win32" ? "python" : "python3");
    let runs = 0;
    const run = () => {
      runs += 1;
      const outPath = path.join(root, `launcher-${runs}.out`);
      const errPath = path.join(root, `launcher-${runs}.err`);
      const outFd = fs.openSync(outPath, "w");
      const errFd = fs.openSync(errPath, "w");
      let result;
      try {
        result = require("child_process").spawnSync(python, [launcher], {
          stdio: ["ignore", outFd, errFd],
          env: { ...process.env, PYTHONPATH: staleRuntime },
          timeout: 60000,
        });
      } finally {
        fs.closeSync(outFd);
        fs.closeSync(errFd);
      }
      return { ...result, stdout: fs.readFileSync(outPath, "utf8"), stderr: fs.readFileSync(errPath, "utf8") };
    };
    const first = run();
    if (first.error && first.error.code === "ENOENT") {
      console.log("workspace-mcp-runtime-repair: launcher run skipped (no python)");
    } else {
      assert.strictEqual(first.stdout.trim(), "serving 0.12.24-new", first.stderr);
      generation("0.12.25-next");
      // A failure names the launcher's own stderr and exit status, like the first run.
      const second = run();
      assert.strictEqual(
        second.stdout.trim(),
        "serving 0.12.25-next",
        `status=${second.status} signal=${second.signal} error=${second.error ? second.error.code || second.error.message : ""}\n${second.stderr}`,
      );
      assert.strictEqual(ensureWorkspaceMcpConfigsRepaired(context), 0);
    }
  } finally {
    fakeVscode.workspace.workspaceFolders = [];
    try { fs.rmSync(root, { recursive: true, force: true }); } catch (_err) { /* best-effort cleanup */ }
  }
}

async function testDashboardChildSurfaceLeftAlone() {
  // RM-2026-00078: the dashboard child pins `dashboard`; neither repair nor an
  // ambient LLM-surface value may rewrite it to `manager`.
  const childProcess = require("child_process");
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "aiworkhub-mcp-dashboard-child-"));
  const captured = [];
  const originalSpawn = childProcess.spawn;
  const originalExecFile = childProcess.execFile;
  const originalAmbient = process.env.AIWORKHUB_MCP_SURFACE;
  childProcess.spawn = (_command, _args, options) => {
    captured.push(options.env);
    throw new Error("workspace-mcp-runtime-repair: spawn stopped after capture");
  };
  childProcess.execFile = (_command, _args, _options, callback) => { setImmediate(() => callback(null, "", "")); };
  process.env.AIWORKHUB_MCP_SURFACE = "manager";
  try {
    fakeVscode.workspace.workspaceFolders = [{ uri: { fsPath: root } }];
    ensureWorkspaceMcpConfigsRepaired({ extensionUri: { fsPath: "/extension" } });
    const client = new McpStdioClient(root, { appendLine: () => {} }, { repoId: "repo_test" }, "episode");
    try { await client._start(); } catch (_err) { /* spawn is stopped after capture */ }
  } finally {
    childProcess.spawn = originalSpawn;
    childProcess.execFile = originalExecFile;
    if (originalAmbient === undefined) delete process.env.AIWORKHUB_MCP_SURFACE;
    else process.env.AIWORKHUB_MCP_SURFACE = originalAmbient;
    fakeVscode.workspace.workspaceFolders = [];
    try { fs.rmSync(root, { recursive: true, force: true }); } catch (_err) { /* best-effort cleanup */ }
  }
  assert.strictEqual(captured.length, 1, "expected exactly one dashboard child spawn");
  assert.strictEqual(captured[0].AIWORKHUB_MCP_SURFACE, "dashboard");
}

testDashboardChildSurfaceLeftAlone().then(
  () => console.log("workspace-mcp-runtime-repair: PASS"),
  (err) => {
    console.error(err);
    process.exitCode = 1;
  },
);
