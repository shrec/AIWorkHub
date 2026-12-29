const vscode = require("vscode");
const childProcess = require("child_process");
const crypto = require("crypto");
const fs = require("fs");
const net = require("net");
const os = require("os");
const path = require("path");
const { StringDecoder } = require("string_decoder");
const runtimeRetention = require("./runtime-retention");

const EXT_ID = "aiworkhub";
const DISPLAY_NAME = "AIWorkHub";
const WSP_STATE_KEY_REPO_URI = "aiworkhub.repositoryUri";
const PANEL_VIEW_TYPE = "aiworkhub.dashboard";
const EXPECTED_MCP_PACKAGE_VERSION = "0.13.62";
const WINDOW_SCOPE_ID = `window_${crypto.randomBytes(12).toString("hex")}`;
// NF-2026-00643: this globalStorage trace directory was measured holding 1,102
// files and 2,235,024,325 bytes (2.24 GB), largest single file 44,626,825 bytes
// / 109,375 lines, growing ~44 MB per busy window session, with nothing
// pruning it and an fsync on every single line.  Tracing stays ON by default:
// it is the only post-mortem for a shared extension host that dies, and it is
// what measured this defect in the first place.  What changes is that it is
// now bounded on every axis it was unbounded on.
const DEBUG_TRACE_MAX_FILE_BYTES = 4 * 1024 * 1024;
const DEBUG_TRACE_FLUSH_MS = 2000;
const DEBUG_TRACE_FLUSH_BYTES = 64 * 1024;
const DEBUG_TRACE_MAX_AGE_MS = 3 * 24 * 60 * 60 * 1000;
const DEBUG_TRACE_KEEP_FILES = 24;
const DEBUG_TRACE_MAX_TOTAL_BYTES = 64 * 1024 * 1024;
// A trace file written within this window by a live pid belongs to a window
// that is still running; retention never touches it.
const DEBUG_TRACE_ACTIVE_MS = 60 * 60 * 1000;
const DEBUG_TRACE_NAME_RE = /^(?:extension|mcp)-.+\.jsonl$/;
// Events emitted by a host that is already terminating: the buffered tail
// would die with the process, so these -- and only these -- still flush and
// fsync synchronously.
const DEBUG_TRACE_DURABLE_EVENTS = new Set([
  "host.uncaught_exception",
  "host.unhandled_rejection",
  "host.exit",
  "host.signal",
]);
let extensionDebugTraceFile = "";
let extensionDebugTraceBase = "";
let extensionDebugTracePart = 0;
let extensionDebugTraceBytes = 0;
let mcpDebugTraceFile = "";
let extensionDebugTraceSequence = 0;
let debugTraceBuffer = [];
let debugTraceBufferBytes = 0;
let debugTraceFlushTimer = null;

function initializeDebugTracing(context) {
  try {
    const enabled = vscode.workspace.getConfiguration(EXT_ID).get("debugTracing", true) !== false;
    const storageRoot = context && context.globalStorageUri && context.globalStorageUri.fsPath;
    if (!enabled || !storageRoot) return;
    const traceDir = path.join(storageRoot, "debug");
    fs.mkdirSync(traceDir, { recursive: true });
    const stamp = new Date().toISOString().replace(/[:.]/g, "-");
    const suffix = `${stamp}-${process.pid}-${WINDOW_SCOPE_ID}`;
    extensionDebugTraceBase = path.join(traceDir, `extension-${suffix}`);
    extensionDebugTracePart = 0;
    extensionDebugTraceBytes = 0;
    extensionDebugTraceFile = `${extensionDebugTraceBase}.jsonl`;
    mcpDebugTraceFile = path.join(traceDir, `mcp-${suffix}.jsonl`);
    debugTrace("trace.initialized", { platform: process.platform, arch: process.arch });
    installHostCrashDiagnostics();
    // Retention reads and unlinks; it is deliberately off the activation path.
    scheduleDebugTraceRetention(traceDir);
  } catch (_err) {
    extensionDebugTraceFile = "";
    extensionDebugTraceBase = "";
    mcpDebugTraceFile = "";
  }
}

const TOOL_INPUT_DIAGNOSTIC_MAX_CHARS = 768;
const TOOL_INPUT_TRACE_MAX_ENTRIES = 8;
const TOOL_INPUT_SECRET_KEY_PATTERN = /(authorization|api[_-]?key|token|secret|password|credential|cookie)/i;

function redactToolInputValue(value) {
  if (value === null || value === undefined) return null;
  if (typeof value === "string") {
    const redacted = value
      .replace(/bearer\s+[^\s"']+/gi, "Bearer [redacted]")
      .replace(/\bsk-[A-Za-z0-9_-]{8,}\b/g, "[redacted]");
    return redacted.length > 200 ? `${redacted.slice(0, 200)}…[truncated]` : redacted;
  }
  if (Array.isArray(value)) return value.slice(0, 10).map(redactToolInputValue);
  if (typeof value === "object") {
    const output = {};
    for (const key of Object.keys(value).slice(0, 20)) {
      output[key] = TOOL_INPUT_SECRET_KEY_PATTERN.test(key)
        ? "[redacted]"
        : redactToolInputValue(value[key]);
    }
    return output;
  }
  return value;
}

function buildToolInputInvalidDiagnostic(toolName, parseError, rawInput, recentTurns) {
  const safeToolName = typeof toolName === "string" && toolName.length > 0
    ? toolName.slice(0, 120)
    : "unknown";
  const parserError = sanitizeStderrChunk(
    String((parseError && parseError.message) || parseError || "unknown_parse_error"),
  ).slice(0, 500);
  let protocolPreview = "";
  try {
    protocolPreview = JSON.stringify(redactToolInputValue(rawInput));
  } catch (_err) {
    protocolPreview = "[unserializable_protocol_preview]";
  }
  if (protocolPreview.length > TOOL_INPUT_DIAGNOSTIC_MAX_CHARS) {
    protocolPreview = `${protocolPreview.slice(0, TOOL_INPUT_DIAGNOSTIC_MAX_CHARS)}…[truncated]`;
  }
  const turnTrace = Array.isArray(recentTurns)
    ? recentTurns.slice(-TOOL_INPUT_TRACE_MAX_ENTRIES).map(redactToolInputValue)
    : [];
  return {
    schema_id: "aiworkhub.vscode_lm.tool_input_invalid_diagnostic.v1",
    tool_name: safeToolName,
    parser_error: parserError,
    protocol_preview: protocolPreview,
    turn_trace: turnTrace,
  };
}

// Record HOW this extension host dies. Every extension in a window shares one
// extension-host process, so a single fatal error here takes Codex, Copilot
// and Claude down with the dashboard -- and the post-mortem is otherwise
// empty, because the host is gone before anything can be written. These
// listeners are strictly passive observers: VS Code installs its own
// uncaughtException/unhandledRejection handlers during bootstrap, so Node's
// default terminate-on-uncaught behaviour is already suppressed and adding
// another listener changes no control flow. There is no steady-state cost --
// nothing is written until one of these events actually fires.
let hostCrashDiagnosticsInstalled = false;
function installHostCrashDiagnostics() {
  if (hostCrashDiagnosticsInstalled || !extensionDebugTraceFile) return;
  hostCrashDiagnosticsInstalled = true;
  const stackOf = (value) => String((value && value.stack) || "").slice(0, 2000);
  process.on("uncaughtException", (err, origin) => {
    debugTrace("host.uncaught_exception", {
      origin: String(origin || "").slice(0, 40),
      ...debugErrorFields(err),
      stack: stackOf(err),
    });
  });
  process.on("unhandledRejection", (reason) => {
    debugTrace("host.unhandled_rejection", {
      ...debugErrorFields(reason),
      stack: stackOf(reason),
    });
  });
  // A clean exit still tells us the code; an abrupt external TerminateProcess
  // records nothing at all, and that absence is itself the diagnosis.
  process.on("exit", (code) => debugTrace("host.exit", { code }));
  for (const signal of ["SIGTERM", "SIGINT", "SIGHUP", "SIGBREAK"]) {
    try {
      process.on(signal, () => debugTrace("host.signal", { signal }));
    } catch (_err) {
      // Not every signal name is valid on every platform.
    }
  }
}

function debugTrace(event, fields = {}) {
  if (!extensionDebugTraceFile) return;
  try {
    const memory = process.memoryUsage();
    const payload = {
      schema_id: "aiworkhub.extension_debug_trace.v1",
      timestamp: new Date().toISOString(),
      sequence: ++extensionDebugTraceSequence,
      process: "extension-host",
      pid: process.pid,
      window_id: WINDOW_SCOPE_ID,
      event: String(event || "unknown").slice(0, 120),
      memory: {
        rss: memory.rss,
        heap_used: memory.heapUsed,
        heap_total: memory.heapTotal,
        external: memory.external,
      },
      ...fields,
    };
    debugTraceAppend(`${JSON.stringify(payload)}\n`, DEBUG_TRACE_DURABLE_EVENTS.has(payload.event));
  } catch (_err) {
    // Diagnostics must never alter extension-host behavior.
  }
}

// NF-2026-00643: the steady-state cost of one trace line used to be
// open(O_APPEND) + write + fsync + close.  The fsync dominated -- roughly
// 130 ms of blocking IO per 30 s dashboard tick at the measured line rate --
// and it bought nothing, because a trace line is only ever read after the fact.
// Lines are batched into one write syscall instead; the only events that still
// pay a synchronous flush are the ones written by a host that is already dying,
// where the buffer would die with it.
function debugTraceAppend(line, durable = false) {
  debugTraceBuffer.push(line);
  debugTraceBufferBytes += Buffer.byteLength(line, "utf8");
  if (durable || debugTraceBufferBytes >= DEBUG_TRACE_FLUSH_BYTES) {
    flushDebugTrace(durable);
    return;
  }
  if (debugTraceFlushTimer) return;
  debugTraceFlushTimer = setTimeout(() => {
    debugTraceFlushTimer = null;
    flushDebugTrace(false);
  }, DEBUG_TRACE_FLUSH_MS);
  if (typeof debugTraceFlushTimer.unref === "function") debugTraceFlushTimer.unref();
}

function flushDebugTrace(durable = false) {
  if (debugTraceFlushTimer) {
    clearTimeout(debugTraceFlushTimer);
    debugTraceFlushTimer = null;
  }
  if (!debugTraceBuffer.length) return;
  const chunk = debugTraceBuffer.join("");
  const chunkBytes = debugTraceBufferBytes;
  debugTraceBuffer = [];
  debugTraceBufferBytes = 0;
  if (!extensionDebugTraceFile) return;
  try {
    // Rotation is the one place the steady-state path still fsyncs: the file
    // it seals is the one a post-mortem will read, and it is sealed at most
    // once per DEBUG_TRACE_MAX_FILE_BYTES instead of once per line.
    // A single chunk larger than the cap has nothing to rotate away from, so
    // rotation is conditioned on the current file already holding bytes.
    if (extensionDebugTraceBase && extensionDebugTraceBytes > 0 &&
        extensionDebugTraceBytes + chunkBytes > DEBUG_TRACE_MAX_FILE_BYTES) {
      sealDebugTraceFile();
      extensionDebugTracePart += 1;
      extensionDebugTraceFile = `${extensionDebugTraceBase}.${extensionDebugTracePart}.jsonl`;
      extensionDebugTraceBytes = 0;
    }
    const fd = fs.openSync(extensionDebugTraceFile, "a", 0o600);
    try {
      fs.writeSync(fd, chunk, null, "utf8");
      if (durable) fs.fsyncSync(fd);
    } finally {
      fs.closeSync(fd);
    }
    extensionDebugTraceBytes += chunkBytes;
  } catch (_err) {
    // Diagnostics must never alter extension-host behavior.
  }
}

function sealDebugTraceFile() {
  try {
    const fd = fs.openSync(extensionDebugTraceFile, "a", 0o600);
    try { fs.fsyncSync(fd); } finally { fs.closeSync(fd); }
  } catch (_err) {
    // A rotated trace file is best-effort durable, never a control path.
  }
}

function scheduleDebugTraceRetention(traceDir) {
  const timer = setTimeout(() => {
    try {
      pruneDebugTraces(traceDir);
    } catch (_err) {
      // Retention never blocks or fails activation.
    }
  }, 0);
  if (typeof timer.unref === "function") timer.unref();
}

// Age, count and total-byte retention over this extension's own trace
// directory -- both the extension-host files and the MCP child files it names
// through AIWORKHUB_DEBUG_TRACE_FILE.  Nothing pruned these before: the
// measured directory held 1,102 files and 2,235,024,325 bytes.
// A file whose embedded pid is still alive AND whose mtime is still fresh
// belongs to a window that is still writing it, so it is never a candidate;
// the freshness half of that test is what keeps a recycled pid from pinning a
// dead window's file forever.
function pruneDebugTraces(traceDir, now = Date.now()) {
  const removed = [];
  let entries;
  try {
    entries = fs.readdirSync(traceDir, { withFileTypes: true });
  } catch (_err) {
    return removed;
  }
  const candidates = [];
  for (const entry of entries) {
    if (!entry.isFile() || !DEBUG_TRACE_NAME_RE.test(entry.name)) continue;
    const full = path.join(traceDir, entry.name);
    let info;
    try {
      info = fs.statSync(full);
    } catch (_err) {
      continue;
    }
    const active = now - info.mtimeMs < DEBUG_TRACE_ACTIVE_MS && debugTracePidAlive(entry.name);
    if (active) continue;
    candidates.push({ full, name: entry.name, size: info.size, mtimeMs: info.mtimeMs });
  }
  candidates.sort((a, b) => b.mtimeMs - a.mtimeMs);
  let keptFiles = 0;
  let keptBytes = 0;
  for (const candidate of candidates) {
    const overAge = now - candidate.mtimeMs > DEBUG_TRACE_MAX_AGE_MS;
    const overCount = keptFiles >= DEBUG_TRACE_KEEP_FILES;
    const overBytes = keptBytes + candidate.size > DEBUG_TRACE_MAX_TOTAL_BYTES;
    if (overAge || overCount || overBytes) {
      try {
        fs.unlinkSync(candidate.full);
        removed.push(candidate.name);
      } catch (_err) {
        // Another window raced us to it; that is the same outcome.
      }
      continue;
    }
    keptFiles += 1;
    keptBytes += candidate.size;
  }
  return removed;
}

function debugTracePidAlive(fileName) {
  const match = /-(\d{1,10})-window_[0-9a-f]+(?:\.\d+)?\.jsonl$/.exec(fileName);
  if (!match) return false;
  const pid = Number(match[1]);
  if (!Number.isInteger(pid) || pid <= 0) return false;
  if (pid === process.pid) return true;
  try {
    process.kill(pid, 0);
    return true;
  } catch (err) {
    return Boolean(err && err.code === "EPERM");
  }
}

function debugErrorFields(err) {
  return {
    error_name: String((err && err.name) || "Error").slice(0, 80),
    error_code: String((err && err.code) || "").slice(0, 80),
    error_message: String((err && err.message) || "unknown").slice(0, 500),
  };
}

// ── Webview <-> extension host message contract ────────────────────────────
// The Webview NEVER receives a coordinator token, an environment value, a
// filesystem path, a raw MCP capability, a child-process handle, or an
// arbitrary tool-call primitive. It sends only this fixed, validated message
// enum; the extension host is the only thing that ever calls an MCP tool.
const ALLOWED_INBOUND_MESSAGE_TYPES = new Set([
  "ready",
  "refresh",
  "retry",
  "selectTask",
  "setAutoRefresh",
  "setRefreshInterval",
  "selectCoordinatorTarget",
  "initializeStorage",
  "requestLiveOutput",
  "clearSystemLogs",
  "requestSystemLogs",
  "copySystemLogs",
  "copyText",
  "openRepoFile",
  "managerChatPickReference",
  "requestMemory",
  "requestSessions",
  "requestKb",
  "requestNeedfix",
  "requestNeedfixDetail",
  "requestRoadmap",
  "requestRoadmapDetail",
  "requestHubMail",
  "requestHubMailDetail",
  "hubMailPeers",
  "needfixCapture",
  "needfixUpdate",
  "needfixTransition",
  "needfixArchive",
  "needfixRestore",
  "needfixPurge",
  "needfixConvertPreview",
  "needfixConvertCommit",
  "requestSettings",
  "updateFeatureSetting",
  "updateClaudeAdvisorModel",
  "updateTimeoutSettings",
  "updateManagerChatSettings",
  "updateExchangeSettings",
  "updateCheckoutSettings",
  "exchangeSetToken",
  "updateModelSetting",
  "updateSourceGraphLanguage",
  "requestStorageCleanup",
  "requestStorageRegistrationPrune",
  "requestStorageRestore",
  "requestStoragePurge",
  "requestTerminalLogCleanup",
  "requestTerminalLogRestore",
  "requestTerminalLogPurge",
  "requestTaskArchive",
  "requestTaskRestart",
  "requestTaskRestore",
  "requestTaskCleanup",
  "requestTaskQuarantineRestore",
  "requestTaskQuarantinePurge",
  "requestRuntimeCleanup",
  "requestRuntimeRestore",
  "requestRuntimePurge",
  "managerLoopStart",
  "managerLoopEnsure",
  "managerLoopRestore",
  "managerLoopContinue",
  "managerLoopRename",
  "managerLoopDelete",
  "managerLoopNew",
  "managerLoopSend",
  "managerLoopRotate",
  "managerLoopClose",
  "managerLoopStop",
  "managerLoopStatus",
  "managerLoopEvents",
  "setDashboardView",
]);

// Outbound message types the extension host posts into the Webview.
const OUTBOUND_TYPES = Object.freeze({
  snapshot: "snapshot",
  snapshotSummary: "snapshotSummary",
  snapshotDelayed: "snapshotDelayed",
  taskDetail: "taskDetail",
  offline: "offline",
  error: "error",
  repositoryInfo: "repositoryInfo",
  runtimeInfo: "runtimeInfo",
  coordinatorTargets: "coordinatorTargets",
  liveOutput: "liveOutput",
  systemLogs: "systemLogs",
  notification: "notification",
  memory: "memory",
  sessions: "sessions",
  kb: "kb",
  needfix: "needfix",
  needfixDetail: "needfixDetail",
  needfixAction: "needfixAction",
  roadmap: "roadmap",
  roadmapDetail: "roadmapDetail",
  waveMiniRoadmap: "waveMiniRoadmap",
  waveMiniRoadmapDetail: "waveMiniRoadmapDetail",
  hubMail: "hubMail",
  hubMailDetail: "hubMailDetail",
  hubMailAction: "hubMailAction",
  settings: "settings",
  managerLoopStatus: "managerLoopStatus",
  managerLoopEvents: "managerLoopEvents",
  managerLoopAction: "managerLoopAction",
  managerChatReference: "managerChatReference",
});

const TASK_ID_RE = /^[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}$/;
const STORAGE_BATCH_ID_RE = /^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$/;
const ALLOWED_REFRESH_INTERVALS_MS = new Set([10000, 30000, 60000]);
const DEFAULT_REFRESH_INTERVAL_MS = 30000;
const REPO_ID_RE = /^repo_[a-f0-9]{32}$|^[A-Za-z0-9][A-Za-z0-9_.:-]{7,127}$/;
const REAL_THREAD_ID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const TARGET_PROVIDERS = Object.freeze(["codex", "claude"]);
const TARGET_ROUTE_KEY = "routing/coordinator-targets.json";
const WINDOW_ROUTE_DIR_KEY = "routing/windows";
const WINDOW_ROUTE_LEASE_TTL_MS = 15 * 60 * 1000;
const SHARED_REPO_ROUTE_SCHEMA = "aiworkhub.shared_repo_route.v1";
const SHARED_REPO_ROUTE_TTL_MS = 15 * 60 * 1000;
// B905 lease renewal: substantially shorter than the 15-minute TTL so a
// window's route record never expires while the extension host is alive --
// a slow tick or a single missed renewal still leaves multiple retries
// before the lease would lapse.
const WINDOW_ROUTE_RENEWAL_INTERVAL_MS = 4 * 60 * 1000;
const DISPATCHER_WATCHDOG_INTERVAL_MS = 15 * 1000;
// NF-2026-03133: the ceiling both background timers back off to after consecutive healthy ticks.
const BACKGROUND_SERVICES_MAX_INTERVAL_MS = 60 * 1000;

// VS Code Language Model bridge.  Custom models contributed to Copilot Chat
// (for example customendpoint/glm-5.2) are available only inside the
// extension host -- the standalone `copilot` CLI does not inherit that model
// registration or its editor authorization.  Requests are exchanged through
// an owner-only runtime spool; task state and outputs stay repository-bound.
const VSCODE_LM_REQUEST_SCHEMA = "aiworkhub.vscode_lm.request.v1";
const VSCODE_LM_HOST_SCHEMA = "aiworkhub.vscode_lm.host.v1";
const VSCODE_LM_RESPONSE_SCHEMA = "aiworkhub.vscode_lm.response.v1";
const VSCODE_LM_EDIT_RESPONSE_SCHEMA_V1 = "aiworkhub.vscode_lm.edit_response.v1";
const VSCODE_LM_EDIT_RESPONSE_SCHEMA = "aiworkhub.vscode_lm.semantic_edit_response.v3";
const VSCODE_LM_EDIT_RESPONSE_SCHEMA_V2 = "aiworkhub.vscode_lm.edit_response.v2";
const VSCODE_LM_STAGE_EDIT_TOOL = "aiworkhub_manager_semantic_edit_stage";
const VSCODE_LM_FINALIZE_EDIT_TOOL = "aiworkhub_manager_semantic_edit_finalize";
const VSCODE_LM_TOOL_REQUEST_SCHEMA = "aiworkhub.vscode_lm.tool_request.v1";
const VSCODE_LM_TOOL_RESULT_SCHEMA = "aiworkhub.vscode_lm.tool_result.v1";
const VSCODE_LM_PROGRESS_SCHEMA = "aiworkhub.vscode_lm.progress_receipt.v1";
const VSCODE_LM_CANCEL_DECISION_SCHEMA = "aiworkhub.vscode_lm.response.v1";
const VSCODE_LM_PROGRESS_PHASES = Object.freeze([
  "request_accepted", "provider_response", "tool_turn", "final_edit", "terminal_error",
]);
// Cold-start fallback ONLY. The callable model catalog is DISCOVERED from
// vscode.lm.selectChatModels at runtime (see vscodeLmDiscoverCallableNames);
// this single name is never what a running host publishes -- it is a default
// so a first request before discovery is not dead.
const VSCODE_LM_MODEL = "glm-5.2";
// Request-name NORMALIZATION aliases, NOT a discovery allowlist. They only let
// a requested model match a differently-spelled provider entry; the set of
// callable models is discovered, never intersected with this list.
const VSCODE_LM_SUPPORTED_MODELS = Object.freeze(["glm-5.2", "deepseek-v4-pro", "deepseek-v4-flash", "claude-sonnet-4.6"]);
const VSCODE_LM_MODEL_ALIASES = Object.freeze({
  "glm-5.2": Object.freeze(["glm-5-2", "glm52", "glm-52"]),
  "deepseek-v4-pro": Object.freeze(["deepseek-v4pro", "deepseek-4-pro", "deepseek-v4-pro"]),
  "deepseek-v4-flash": Object.freeze(["deepseek-v4flash", "deepseek-4-flash", "deepseek-v4-flash"]),
  "claude-sonnet-4.6": Object.freeze(["claude-sonnet-46", "sonnet-4-6", "claude-sonnet-4-6"]),
});
// The requested-name regex. Kept identical to
// runtime_adapters.EDITOR_REQUESTED_MODEL_RE; tests/test_lm_model_discovery.py
// fails if the two drift.
const VSCODE_LM_REQUESTED_MODEL_RE = /^[A-Za-z0-9][A-Za-z0-9._:+\/-]{0,127}$/;
const VSCODE_LM_POLL_MS = 500;
const VSCODE_LM_CANCEL_POLL_MS = 50;
const VSCODE_LM_CANCEL_INVALID_READ_LIMIT = 3;
const VSCODE_LM_HEARTBEAT_MS = 10000;
const VSCODE_LM_MAX_PARALLEL_REQUESTS = 3;
const VSCODE_LM_MAX_REQUEST_BYTES = 8 * 1024 * 1024;
// NF-2026-01632: a worker may legitimately need 100 turns, so no turn counter
// ends the agent loops. A provider turn without novel Source Graph evidence or a
// new validated stage is stalled; after this many consecutive stalled turns the
// run is forced into its endgame (VSCODE_LM_NO_ENDGAME_STALL_TURNS ends it when
// nothing can be forced). The value is the old post-source allowance.
const VSCODE_LM_STALL_TURNS = 12;
// Once forced staging starts, a worker may still read declared files, but at
// most this many times in total -- two per target -- so those reads stay
// bounded inside the forced stall window (NF-2026-00023).
const VSCODE_LM_MAX_FORCED_STAGE_READS = 4;
// A stall that can arm no endgame (nothing to stage or finalize) ends the run only
// once it also outlasts the forced-stage read allowance, so it never preempts the
// 16-call Source Graph discovery allowance (VSCODE_LM_MAX_SOURCE_GRAPH_WITHOUT_EDIT).
const VSCODE_LM_NO_ENDGAME_STALL_TURNS = VSCODE_LM_STALL_TURNS + VSCODE_LM_MAX_FORCED_STAGE_READS;
const VSCODE_LM_MAX_FINALIZATION_TURNS = 4;
// A reviewer has one bounded job: submit one authenticated receipt. It is forced
// to submit after this many consecutive turns without novel source evidence; a
// reviewer that keeps reading new evidence is never cut off (it replaces the
// NF-2026-01598 capped read extension).
const VSCODE_LM_QUALITY_REVIEW_STALL_TURNS = 3;
const VSCODE_LM_MAX_EMULATED_RESPONSE_BYTES = 256 * 1024;
const VSCODE_LM_MAX_EMULATED_TOOL_INPUT_BYTES = 16 * 1024;
const VSCODE_LM_REQUEST_ID_RE = /^[a-f0-9]{32}$/;

// ── The exact, narrow, read-only MCP tool allowlist this extension may call.
// Nothing else is ever sent as a tools/call `name`. See
// src/aiworkhub/dashboard_mcp_app.py.
const DASHBOARD_TOOLS = Object.freeze({
  snapshot: "aiworkhub_dashboard_snapshot",
  taskDetail: "aiworkhub_dashboard_task_detail",
  health: "aiworkhub_dashboard_health",
  liveOutput: "aiworkhub_dashboard_task_live_output",
  memory: "aiworkhub_dashboard_memory",
  sessions: "aiworkhub_dashboard_sessions",
  kb: "aiworkhub_dashboard_kb",
  settings: "aiworkhub_dashboard_settings",
});
const SETTINGS_UPDATE_TOOL = "aiworkhub_dashboard_settings_update";
const MODEL_SETTINGS_UPDATE_TOOL = "aiworkhub_dashboard_model_settings_update";
const NEEDFIX_TOOLS = Object.freeze({
  list: "aiworkhub_dashboard_needfix_list",
  detail: "aiworkhub_dashboard_needfix_detail",
  capture: "aiworkhub_dashboard_needfix_capture",
  update: "aiworkhub_dashboard_needfix_update",
  transition: "aiworkhub_dashboard_needfix_transition",
  archive: "aiworkhub_dashboard_needfix_archive",
  restore: "aiworkhub_dashboard_needfix_restore",
  purge: "aiworkhub_dashboard_needfix_purge",
  convertPreview: "aiworkhub_dashboard_needfix_convert_preview",
  convertCommit: "aiworkhub_dashboard_needfix_convert_commit",
});
const NEEDFIX_ID_RE = /^NF-\d{4}-\d{5}$/;
const ROADMAP_TOOLS = Object.freeze({
  list: "aiworkhub_dashboard_roadmap_list",
  detail: "aiworkhub_dashboard_roadmap_detail",
});
const ROADMAP_ID_RE = /^RM-\d{4}-\d{5}$/;
const HUB_MAIL_TOOLS = Object.freeze({
  list: "aiworkhub_dashboard_hub_mail",
  detail: "aiworkhub_dashboard_hub_mail_detail",
  peers: "aiworkhub_dashboard_hub_mail_peers",
});
const MESSAGE_ID_RE = /^[0-9a-f]{32}$/;
const HUB_MAIL_ADDRESS_RE = /^(?:\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9._-]+):\d{1,5}$/;
const SOURCE_GRAPH_SETTINGS_UPDATE_TOOL = "aiworkhub_dashboard_source_graph_settings_update";
const FEATURE_SETTING_KEYS = new Set([
  "source_graph",
  "session_manager",
  "ai_memory",
  "knowledge_base",
  "context_graph",
]);
const STORAGE_RETENTION_TOOLS = Object.freeze({
  preview: "aiworkhub_dashboard_storage_retention_preview",
  quarantine: "aiworkhub_dashboard_storage_quarantine",
  pruneRegistrations: "aiworkhub_dashboard_storage_registration_prune",
  restore: "aiworkhub_dashboard_storage_restore",
  purge: "aiworkhub_dashboard_storage_purge",
});
const TERMINAL_LOG_RETENTION_TOOLS = Object.freeze({
  preview: "aiworkhub_dashboard_terminal_log_retention_preview",
  quarantine: "aiworkhub_dashboard_terminal_log_quarantine",
  restore: "aiworkhub_dashboard_terminal_log_restore",
  purge: "aiworkhub_dashboard_terminal_log_purge",
});
const TASK_RETENTION_TOOLS = Object.freeze({
  preview: "aiworkhub_dashboard_task_retention_preview",
  archive: "aiworkhub_dashboard_task_archive",
  restart: "aiworkhub_dashboard_task_restart",
  restoreTask: "aiworkhub_dashboard_task_restore",
  quarantine: "aiworkhub_dashboard_task_quarantine",
  restoreBatch: "aiworkhub_dashboard_task_quarantine_restore",
  purgeBatch: "aiworkhub_dashboard_task_quarantine_purge",
});
const MANAGER_LOOP_TOOLS = Object.freeze({
  start: "aiworkhub_manager_loop_start",
  ensure: "aiworkhub_manager_loop_ensure",
  restore: "aiworkhub_manager_loop_restore",
  continue: "aiworkhub_manager_loop_continue",
  rename: "aiworkhub_manager_loop_rename",
  discard: "aiworkhub_manager_loop_discard",
  new: "aiworkhub_manager_loop_new",
  send: "aiworkhub_manager_loop_send",
  rotate: "aiworkhub_manager_loop_rotate",
  status: "aiworkhub_manager_loop_status",
  events: "aiworkhub_manager_loop_events",
  close: "aiworkhub_manager_loop_close",
  stop: "aiworkhub_manager_loop_stop",
});
// Host wait for one manager loop action reply (start/send/rotate/close/...).
// Starting a backend or closing a session can outlast the 20 s
// MCP_REQUEST_TIMEOUT_MS while the server still finishes; a host timeout is
// reported as manager_loop_outcome_unknown, never as a plain failure. This
// bounds only the host's wait -- it never stops the manager turn itself.
const MANAGER_LOOP_ACTION_TIMEOUT_MS = 120000;
// The dashboard's Manager chat panel offers exactly these three CLI backends.
// MANAGER_LOOP_TOOLS is deliberately never folded into EXPECTED_DASHBOARD_TOOL_NAMES:
// these tools are mutating and session-scoped, not the read-only dashboard
// contract that check verifies (see pushRuntimeInfo).
const MANAGER_LOOP_BACKENDS = new Set(["claude_cli", "codex_cli", "opencode_cli"]);
// Owner image attachments: manager_loop_service.MANAGER_IMAGE_LIMIT and
// MANAGER_IMAGE_MAX_BYTES (5 MiB) as its base64 length. The server re-checks
// every byte; this refuses a malformed set before any MCP call.
const MANAGER_CHAT_IMAGE_LIMIT = 4;
const MANAGER_CHAT_IMAGE_MAX_BASE64 = Math.ceil((5 * 1024 * 1024) / 3) * 4;
// Matches manager_loop._SESSION_ID_RE -- production ids look like
// "mls-<32 hex>", but the bounded opaque shape is the contract, not the prefix.
const MANAGER_SESSION_ID_RE = /^[A-Za-z0-9][A-Za-z0-9_-]{7,63}$/;

// Callback delivery is a separate background service from Source Graph.
// Both are repo-bound and both must converge after the MCP handshake; neither
// may replace the other in the extension lifecycle.
const DISPATCHER_TOOLS = Object.freeze({
  ensureStarted: "aiworkhub_dispatcher_ensure_started",
  health: "aiworkhub_dispatcher_health",
  stop: "aiworkhub_dispatcher_stop",
});
// 0.6.30: Source Graph automatic indexing lifecycle -- same start/health/stop
// shape as DISPATCHER_TOOLS above, but for the repo-bound background index
// daemon (source_graph_daemon.py) instead of the callback dispatcher. Never
// spawns a shell process or installs anything; only starts/stops/inspects
// the in-process background indexing thread.
const SOURCE_GRAPH_DAEMON_TOOLS = Object.freeze({
  ensureStarted: "aiworkhub_source_graph_ensure_started",
  health: "aiworkhub_source_graph_health",
  stop: "aiworkhub_source_graph_stop",
});
// The one bounded write-capable tool -- kept out of DASHBOARD_TOOLS /
// EXPECTED_DASHBOARD_TOOL_NAMES (the read-only contract check in
// pushRuntimeInfo) since it is intentionally not read-only.
const INITIALIZE_TOOL = "aiworkhub_dashboard_initialize";
const EXPECTED_DASHBOARD_TOOL_NAMES = Object.freeze(Object.values(DASHBOARD_TOOLS));
// Only a repo_id shaped like newRepoId()'s own output is ever sent as an
// identity expectation to the initialize tool -- never one of the
// manifest-missing/manifest-invalid placeholder labels a never-initialized
// repository reports, so a first-time init is never refused by adopting a
// placeholder string as the permanent repo_id.
const REAL_REPO_ID_RE = /^repo_[a-f0-9]{32}$/;

// ── One bounded repo-local Task MCP stdio child + one JSON-RPC session ─────
const MCP_PROTOCOL_VERSION = "2024-11-05";
const MCP_REQUEST_TIMEOUT_MS = 20000;
// Task detail renders a full card (3-7 MB on busy hubs; a cold call measured 11.8 s on 235 KB), so it gets its own longer bound. The global stays at 20 s.
const TASK_DETAIL_REQUEST_TIMEOUT_MS = 60000;
// Initialize waits for the first import of a fresh runtime generation (no __pycache__, measured 19.6s cold vs 3s warm), while a crashed server is still rejected immediately by _onExit.
const MCP_INITIALIZE_TIMEOUT_MS = 120000;
// A full dashboard snapshot aggregates several repository-local data sources
// and is materially heavier than ordinary control-plane RPCs.  Give it its
// own bounded budget without changing worker/provider liveness semantics.
const MCP_DASHBOARD_SNAPSHOT_TIMEOUT_MS = 120000;
// Worker-side Source Graph/context calls can legitimately take longer than a
// lightweight dashboard read.  Keep the budget bounded, but do not force the
// editor model through the dashboard's 20 second latency envelope.
const VSCODE_LM_WORKER_TOOL_TIMEOUT_MS = 90000;
// NF-2026-02223: a request timer that fires later than this was delayed by an
// extension-host stall, not by the server; it re-checks after one grace.
const MCP_TIMER_LAG_TOLERANCE_MS = 1000;
const MCP_TIMER_LAG_GRACE_MS = 5000;
// Event-loop stall probe: tick period and the lateness that is reported.
const HOST_STALL_PROBE_INTERVAL_MS = 1000;
const HOST_STALL_REPORT_MS = 2000;
// Runtime-retention scan results (or failures) are reused for this long.
const RUNTIME_RETENTION_CACHE_MS = 60000;

// A pending request owns at most one live timer or immediate at a time.
function clearPendingRequestTimer(record) {
  if (!record) return;
  if (record.timer) clearTimeout(record.timer);
  if (record.immediate) clearImmediate(record.immediate);
  record.timer = null;
  record.immediate = null;
}
const MCP_MAX_PENDING_REQUESTS = 16;
const MCP_MAX_LINE_BYTES = 8 * 1024 * 1024;
const MCP_MAX_STDERR_LOG_BYTES = 4096;
const MCP_MAX_RESTART_ATTEMPTS = 3;
const MCP_SNAPSHOT_RECOVERY_ATTEMPTS = 3;
const MCP_RECOVERY_BACKOFF_MS = Object.freeze([100, 200, 400]);
// ── NF-2026-02287: the dashboard-only process ─────────────────────────────
// Every dashboard view and action is served by `python -m
// aiworkhub.dashboard_reader` (DashboardProcessClient), never by the MCP
// child: the dashboard reads and writes repository data itself and never
// loads the MCP/dispatcher process. getMcpClient() keeps only routing,
// dispatcher, Source Graph daemon and manager-loop duties.
const DASHBOARD_READER_MODULE = "aiworkhub.dashboard_reader";
// The exact tool set the dashboard process may be asked for; the Python side
// refuses anything outside its own named dashboard tool maps as well.
const DASHBOARD_PROCESS_TOOLS = new Set([
  ...Object.values(DASHBOARD_TOOLS),
  SETTINGS_UPDATE_TOOL,
  MODEL_SETTINGS_UPDATE_TOOL,
  SOURCE_GRAPH_SETTINGS_UPDATE_TOOL,
  ...Object.values(NEEDFIX_TOOLS),
  ...Object.values(ROADMAP_TOOLS),
  ...Object.values(HUB_MAIL_TOOLS),
  ...Object.values(STORAGE_RETENTION_TOOLS),
  ...Object.values(TERMINAL_LOG_RETENTION_TOOLS),
  INITIALIZE_TOOL,
]);
// Stopped once no dashboard surface has been visible for this long; the next
// show respawns it on its first call.
const DASHBOARD_PROCESS_HIDDEN_STOP_MS = 60 * 1000;
// Respawn delay after the Nth consecutive spawn failure/death (last repeats).
// The first respawn is immediate so a single crash heals on the next refresh.
const DASHBOARD_PROCESS_RESPAWN_BACKOFF_MS = Object.freeze([0, 1000, 2000, 5000, 10000, 30000]);
const DASHBOARD_PROCESS_MAX_PENDING_REQUESTS = 64;
// NF-2026-02317: a cold reader's first call takes ~55 s (one-time imports + DB warm-up) vs 20 s MCP default.
const DASHBOARD_PROCESS_COLD_START_TIMEOUT_MS = 90000;
// NF-2026-02323: past its soft budget a dashboard request stays pending so its
// late reply is still delivered (a loaded machine measured a 146 s full
// snapshot against a 120 s budget). A request unanswered this long marks the
// reader hung: it is stopped and the next call respawns it.
const DASHBOARD_LATE_REPLY_CAP_MS = 10 * 60 * 1000;
// Process-control variables only the MCP server/dispatcher reads; the
// dashboard child never receives them.
const DASHBOARD_PROCESS_STRIPPED_ENV = Object.freeze([
  "AIWORKHUB_MCP_SURFACE",
  "AIWORKHUB_MCP_STDIO_BACKEND",
  "AIWORKHUB_ALLOW_WRITES",
  "AIWORKHUB_ALLOW_LAUNCH",
]);
// A dashboard read that exceeds its budget names the dashboard reader, not the
// MCP transport: the reader is its own process, so the banner must not blame MCP.
const DASHBOARD_REQUEST_TIMEOUT_REASON = "dashboard_reader_timeout";
// Both codes classify as a delayed (not offline) snapshot and are not retried.
const SNAPSHOT_TIMEOUT_REASONS = Object.freeze(["mcp_request_timeout", DASHBOARD_REQUEST_TIMEOUT_REASON]);
function isSnapshotTimeoutReason(reason) {
  return SNAPSHOT_TIMEOUT_REASONS.includes(reason);
}
// B893: bounded self-repair budget for a DETECTED runtime version/capability
// mismatch (a stale bundled runtime after a VSIX update or an in-place
// runtime repair). Separate from MCP_MAX_RESTART_ATTEMPTS, which bounds
// restarts after an unexpected child *exit* -- this bounds restarts of a
// still-running, still-healthy child that simply reports the wrong version,
// so a persistently broken runtime degrades visibly instead of respawning
// forever. Repairing means restarting only THIS client's own child; it never
// rebinds to a different repository.
const MCP_MAX_RUNTIME_REPAIR_ATTEMPTS = 3;

// A valid JSON-RPC child that subsequently returns repeated bare -32602
// responses has lost request framing state.  Replace only that exact child;
// detailed validation errors remain ordinary caller errors.
const MCP_POISONED_TRANSPORT_THRESHOLD = 2;

function isPoisonedInvalidParamsError(error) {
  if (!error || error.code !== -32602) return false;
  const detail = error.data;
  const hasDetail = detail !== undefined && detail !== null
    && !(typeof detail === "string" && detail.trim() === "")
    && !(typeof detail === "object" && Object.keys(detail).length === 0);
  if (hasDetail) return false;
  const message = String(error.message || "").trim().toLowerCase();
  return message === "" || message === "invalid request parameters" || message === "invalid params"
    || message === 'invalid request parameters("")';
}

// ── Active repository resolution ──────────────────────────────────────────
// Single-folder workspace: auto-bind to folders[0].
// Multi-root workspace: require an explicit bounded repository selection
// persisted in workspaceState. Never silently falls back to folders[0].
// The returned .fsPath is the host-absolute path used to spawn the MCP child;
// it is NEVER posted into the Webview -- only the folder name is shown.

// Reads ONLY the manifest identity (repo_id/repo_name) for labeling and MCP
// child keying. Never writes, never mkdir's, never calls bootstrapRepository,
// and never computes storageReady from directory existence -- that was the
// cross-repository dashboard authority bug (a fixture repo could show
// "storage ready" from empty durable-layout directories alone, while the
// dashboard actually read a legacy queue). storageReady/storageStatus below
// are always placeholders; the AUTHORITATIVE value is
// ``task_store.storage_readiness()`` on the Python side, delivered in every
// snapshot's ``storage`` field (see pushSnapshot / media/app.js) and updated
// live after a successful "Initialize AIWorkHub" action.
function readRepositoryManifestInfo(root, label) {
  const hubPath = path.join(root, ".aiworkhub");
  const manifestPath = path.join(hubPath, "project.json");
  // NF-2026-02963: a poll with an unchanged manifest costs this one lstat and
  // nothing else -- no manifest read, no realpath. Any stat difference
  // (mtime/ctime/size/inode/type), a failed stat or a different label falls
  // through to the full validation below.
  const manifestCacheKey = manifestPath;
  const cachedIdentity = manifestIdentityCache.get(manifestCacheKey);
  if (cachedIdentity) {
    let currentStat = null;
    try {
      currentStat = fs.lstatSync(manifestPath, { bigint: true });
    } catch (_err) {
      currentStat = null;
    }
    if (
      currentStat
      && cachedIdentity.label === label
      && cachedIdentity.stat === manifestStatSignature(currentStat)
    ) {
      return { ...cachedIdentity.info };
    }
    manifestIdentityCache.delete(manifestCacheKey);
  }
  const missing = { repoId: "manifest-missing", repoName: label, storageReady: false, storageStatus: "uninitialized" };
  const unreadable = { repoId: "manifest-unreadable", repoName: label, storageReady: false, storageStatus: "manifest_unreadable" };
  const invalid = { repoId: "manifest-invalid", repoName: label, storageReady: false, storageStatus: "manifest_invalid" };
  let hubStat;
  try {
    hubStat = fs.lstatSync(hubPath);
  } catch (err) {
    if (err && err.code === "ENOENT") return missing;
    return unreadable;
  }
  if (hubStat.isSymbolicLink() || !hubStat.isDirectory()) return invalid;

  let manifestStat;
  try {
    manifestStat = fs.lstatSync(manifestPath, { bigint: true });
  } catch (err) {
    if (err && err.code === "ENOENT") return missing;
    return unreadable;
  }
  if (manifestStat.isSymbolicLink() || !manifestStat.isFile()) return invalid;

  let rawManifest;
  try {
    const realRoot = canonicalRepositoryRoot(root);
    const realHub = canonicalRepositoryRoot(hubPath);
    const realManifest = canonicalRepositoryRoot(manifestPath);
    const hubRelative = path.relative(realRoot, realHub);
    const manifestRelative = path.relative(realRoot, realManifest);
    const escapesRoot = (relative) => (
      relative === ".."
      || relative.startsWith(`..${path.sep}`)
      || path.isAbsolute(relative)
    );
    if (escapesRoot(hubRelative) || escapesRoot(manifestRelative)) return invalid;

    const noFollow = typeof fs.constants.O_NOFOLLOW === "number" ? fs.constants.O_NOFOLLOW : 0;
    let descriptor;
    let operationFailed = false;
    try {
      descriptor = fs.openSync(manifestPath, fs.constants.O_RDONLY | noFollow);
      // BigInt stats: NTFS file IDs exceed Number.MAX_SAFE_INTEGER, so Number
      // inodes of two different files compare equal after rounding.
      const openedStat = fs.fstatSync(descriptor, { bigint: true });
      // NF-2026-00008: on Windows Node reports lstat().dev as 0 while
      // fstat().dev carries the real volume serial, so comparing the two
      // strictly declared every VALID manifest "manifest-unreadable" and no
      // repository could bind. A dev of 0 means "this platform did not report a
      // device", not "a different volume". The inode -- the NTFS file index
      // here -- must still match exactly, and a zero/absent inode is refused,
      // so the identity binding is never weakened, only stated correctly.
      const devicesComparable = openedStat.dev !== 0n && manifestStat.dev !== 0n;
      if (
        !openedStat.isFile()
        || !openedStat.ino
        || (devicesComparable && openedStat.dev !== manifestStat.dev)
        || openedStat.ino !== manifestStat.ino
      ) {
        operationFailed = true;
      } else {
        rawManifest = fs.readFileSync(descriptor, "utf8");
      }
    } catch (_err) {
      operationFailed = true;
    } finally {
      if (descriptor !== undefined) {
        try {
          fs.closeSync(descriptor);
        } catch (_err) {
          operationFailed = true;
        }
      }
    }
    if (operationFailed) return unreadable;
  } catch (_err) {
    return unreadable;
  }
  try {
    const manifestText = rawManifest.charCodeAt(0) === 0xfeff ? rawManifest.slice(1) : rawManifest;
    const payload = JSON.parse(manifestText);
    const runtime = payload && payload.layout && payload.layout.runtime;
    const durable = payload && payload.layout && payload.layout.durable;
    const expectedDurable = {
      tasking: "tasking",
      source_graph: "source_graph",
      sessions: "sessions",
      memory: "memory",
      kb: "kb",
      config: "config",
    };
    const durableKeys = durable && typeof durable === "object" && !Array.isArray(durable)
      ? Object.keys(durable)
      : [];
    const durableLayoutValid = (
      durableKeys.length === Object.keys(expectedDurable).length
      && durableKeys.every((key) => (
        Object.prototype.hasOwnProperty.call(expectedDurable, key)
        && durable[key] === expectedDurable[key]
      ))
    );
    if (
      !payload
      || payload.schema_id !== "aiworkhub.project_manifest.v1"
      || payload.manifest_version !== 1
      || payload.layout_version !== 1
      || !durableLayoutValid
      || !runtime
      || runtime.path !== "runtime"
      || runtime.durable !== false
      || runtime.ignored !== true
    ) {
      return { repoId: "manifest-invalid", repoName: label, storageReady: false, storageStatus: "manifest_invalid" };
    }
    const repoId = String(payload.repo_id || "");
    if (!REPO_ID_RE.test(repoId)) {
      return { repoId: "manifest-invalid", repoName: label, storageReady: false, storageStatus: "repo_id_invalid" };
    }
    const verified = {
      repoId,
      repoName: String(payload.repo_name || label),
      storageReady: false,
      storageStatus: "pending_verification",
    };
    // Only this fully validated identity is cached; every error state above
    // returns uncached so it is rechecked on the next poll.
    rememberBounded(manifestIdentityCache, manifestCacheKey, {
      stat: manifestStatSignature(manifestStat),
      label,
      info: verified,
    });
    return { ...verified };
  } catch (_err) {
    return { repoId: "manifest-invalid", repoName: label, storageReady: false, storageStatus: "manifest_invalid" };
  }
}

// NF-2026-02963: the 400 ms poll re-resolved the same workspace folder through
// realpath every tick. Both caches are bounded, keyed by path, hold only
// SUCCESSFUL resolutions (a failed realpath or an unreadable/missing/invalid
// manifest is rechecked on the next poll, never cached). A cached realpath is
// re-resolved after REPOSITORY_REALPATH_TTL_MS, so a retargeted junction or
// symlink folder is seen within that window without a folder listener.
const REPOSITORY_IDENTITY_CACHE_MAX = 32;
const REPOSITORY_REALPATH_TTL_MS = 5000;
const activeRootRealpathCache = new Map();
const manifestIdentityCache = new Map();

// File type/mode, device, inode, size, mtime and ctime: a rewrite, a rename
// over the manifest or a swap to a link changes at least one of them.
function manifestStatSignature(stat) {
  return [stat.mode, stat.dev, stat.ino, stat.size, stat.mtimeNs, stat.ctimeNs].join(":");
}

function invalidateRepositoryIdentityCaches() {
  activeRootRealpathCache.clear();
  manifestIdentityCache.clear();
}

function rememberBounded(cache, key, value) {
  if (!cache.has(key) && cache.size >= REPOSITORY_IDENTITY_CACHE_MAX) cache.clear();
  cache.set(key, value);
}

function canonicalRepositoryRoot(root, resolvedCache) {
  const cached = resolvedCache ? resolvedCache.get(root) : undefined;
  if (cached && Date.now() - cached.at < REPOSITORY_REALPATH_TTL_MS) return cached.real;
  try {
    const real = fs.realpathSync.native(root);
    if (resolvedCache) rememberBounded(resolvedCache, root, { real, at: Date.now() });
    return real;
  } catch (_err) {
    return root;
  }
}

function atomicWriteJson(file, payload) {
  fs.mkdirSync(path.dirname(file), { recursive: true });
  // Date.now() alone collides when the dashboard, lease renewal, and startup
  // convergence publish in the same Windows millisecond.
  const nonce = crypto.randomBytes(6).toString("hex");
  const tmp = path.join(path.dirname(file), `.${path.basename(file)}.${process.pid}.${Date.now()}.${nonce}.tmp`);
  try {
    fs.writeFileSync(tmp, `${JSON.stringify(payload, null, 2)}\n`, "utf8");
    fs.renameSync(tmp, file);
  } catch (err) {
    try {
      fs.unlinkSync(tmp);
    } catch (_cleanupErr) {
      // Best-effort cleanup; preserve the original filesystem failure.
    }
    throw err;
  }
}

// Non-blocking twin of atomicWriteJson for debounced background writers. The
// rename is committed only while `shouldCommit()` still holds, so a write that
// was superseded while it was in flight leaves the newer file untouched.
async function atomicWriteJsonAsync(file, payload, shouldCommit = () => true) {
  await fs.promises.mkdir(path.dirname(file), { recursive: true });
  const nonce = crypto.randomBytes(6).toString("hex");
  const tmp = path.join(path.dirname(file), `.${path.basename(file)}.${process.pid}.${Date.now()}.${nonce}.tmp`);
  try {
    await fs.promises.writeFile(tmp, `${JSON.stringify(payload, null, 2)}\n`, "utf8");
    if (!shouldCommit()) {
      await fs.promises.unlink(tmp);
      return false;
    }
    await fs.promises.rename(tmp, file);
    return true;
  } catch (err) {
    try {
      await fs.promises.unlink(tmp);
    } catch (_cleanupErr) {
      // Best-effort cleanup; preserve the original filesystem failure.
    }
    throw err;
  }
}

// NF-2026-02962: route records were rewritten on every dashboard snapshot push,
// each one a synchronous mkdir + write + rename on the extension-host event
// loop. Remember, per path, the stable-content digest (timestamps excluded) and
// the file stat of the last successful write; an identical record is skipped
// only while that exact file is still in place and its lease is far from due.
// A missing/replaced file, a stat error, a failed write, or options.force all
// write (fail closed). Bounded: at most ROUTE_RECORD_WRITE_CACHE_MAX paths,
// oldest evicted first.
const ROUTE_RECORD_WRITE_CACHE_MAX = 32;
const ROUTE_RECORD_REWRITE_AFTER_MS = Math.min(WINDOW_ROUTE_LEASE_TTL_MS, SHARED_REPO_ROUTE_TTL_MS) / 2;
const ROUTE_RECORD_VOLATILE_KEYS = new Set(["updated_at", "lease_expires_at"]);
const routeRecordLastWrite = new Map();
// Measured hit rate: skipped = writes the cache avoided, written = real writes.
const routeRecordWriteStats = { skipped: 0, written: 0 };

function routeRecordDigest(record) {
  const stable = {};
  for (const [key, value] of Object.entries(record || {})) {
    if (!ROUTE_RECORD_VOLATILE_KEYS.has(key)) stable[key] = value;
  }
  return crypto.createHash("sha256").update(JSON.stringify(stable)).digest("hex");
}

function routeRecordFileStat(file) {
  try {
    const stat = fs.statSync(file);
    return { mtimeMs: stat.mtimeMs, size: stat.size };
  } catch (_err) {
    return null;
  }
}

// Returns true when the record was written, false when the unchanged record
// was left in place.
function writeRouteRecordIfChanged(file, record, options) {
  const force = Boolean(options && options.force);
  const digest = routeRecordDigest(record);
  const previous = routeRecordLastWrite.get(file);
  if (
    !force
    && previous
    && previous.digest === digest
    && Date.now() - previous.writtenAt < ROUTE_RECORD_REWRITE_AFTER_MS
  ) {
    const current = routeRecordFileStat(file);
    if (current && current.mtimeMs === previous.mtimeMs && current.size === previous.size) {
      routeRecordWriteStats.skipped += 1;
      return false;
    }
  }
  routeRecordLastWrite.delete(file);
  if (options && options.dirMode !== undefined) {
    fs.mkdirSync(path.dirname(file), { recursive: true, mode: options.dirMode });
  }
  atomicWriteJson(file, record);
  routeRecordWriteStats.written += 1;
  const written = routeRecordFileStat(file);
  if (written) {
    routeRecordLastWrite.set(file, { digest, ...written, writtenAt: Date.now() });
    while (routeRecordLastWrite.size > ROUTE_RECORD_WRITE_CACHE_MAX) {
      routeRecordLastWrite.delete(routeRecordLastWrite.keys().next().value);
    }
  }
  return true;
}

function atomicWriteText(file, text) {
  fs.mkdirSync(path.dirname(file), { recursive: true });
  const nonce = crypto.randomBytes(6).toString("hex");
  const tmp = path.join(path.dirname(file), `.${path.basename(file)}.${process.pid}.${Date.now()}.${nonce}.tmp`);
  try {
    fs.writeFileSync(tmp, String(text), "utf8");
    fs.renameSync(tmp, file);
  } catch (err) {
    try {
      fs.unlinkSync(tmp);
    } catch (_cleanupErr) {
      // Best-effort cleanup; preserve the original filesystem failure.
    }
    throw err;
  }
}

function sharedRepoRouteDir() {
  return path.join(os.homedir(), ".aiworkhub", "router", "repos");
}

function readSharedRepoRouteRecord(repoId) {
  if (!REAL_REPO_ID_RE.test(String(repoId || ""))) {
    return null;
  }
  try {
    const payload = JSON.parse(fs.readFileSync(path.join(sharedRepoRouteDir(), `${repoId}.json`), "utf8"));
    return payload && typeof payload === "object" ? payload : null;
  } catch (_err) {
    return null;
  }
}

function isSharedRouteRecordLeaseFresh(record) {
  const expiresAt = Date.parse((record && record.lease_expires_at) || "");
  return Number.isFinite(expiresAt) && expiresAt > Date.now();
}

function sharedRouteHasVerifiedCodexThread(record) {
  const route = record && record.targets && record.targets.codex && record.targets.codex.route;
  return Boolean(route) && REAL_THREAD_ID_RE.test(String(route.thread_id || ""));
}

// A lease timestamp alone is not liveness. Reloading or crashing a Remote
// extension host can leave a freshly renewed shared route on disk even though
// its owning PID is gone. Preserving that dead record prevents the replacement
// window from publishing its PID; the App Server mux then cannot bind the
// repository and falls through to unobserved Codex after its startup timeout.
// Signal 0 checks existence without terminating the process and is supported
// by Node on Linux, macOS, and Windows.
function isLocalProcessAlive(pid) {
  const numericPid = Number(pid);
  if (!Number.isInteger(numericPid) || numericPid <= 1) return false;
  try {
    process.kill(numericPid, 0);
    return true;
  } catch (_err) {
    return false;
  }
}

// B1008: the shared repo-wide manifest is a single last-writer-wins file --
// without this gate, a second window on the same repository (still
// route_pending, or observing an ambiguous/stale mux) could overwrite a
// different, still-live window's already-verified Codex thread on its own
// next lease-renewal tick, flipping a routable shared manifest back to
// unroutable out from under whichever window is actually connected to Codex.
// Only withhold the write when ALL of: the existing record belongs to a
// DIFFERENT window, that window's lease has not expired, it currently holds
// a verified thread, and THIS window's own targets are not themselves
// verified -- i.e. never downgrade a foreign live verified route with this
// window's pending/ambiguous observation. A window overwriting its own prior
// record, an expired lease, or this window's own fresh verification always
// proceeds.
function writeSharedRepoRouteRecord(repoInfo, targets, options) {
  if (!repoInfo || !REAL_REPO_ID_RE.test(String(repoInfo.repoId || ""))) {
    return null;
  }
  const thisWindowCodexRoute = targets && targets.targets && targets.targets.codex && targets.targets.codex.route;
  const thisWindowVerified = Boolean(thisWindowCodexRoute) && REAL_THREAD_ID_RE.test(String(thisWindowCodexRoute.thread_id || ""));
  const existing = readSharedRepoRouteRecord(repoInfo.repoId);
  if (
    existing
    && existing.window_id
    && existing.window_id !== WINDOW_SCOPE_ID
    && !thisWindowVerified
    && isSharedRouteRecordLeaseFresh(existing)
    && isLocalProcessAlive(existing.extension_host_pid)
    && sharedRouteHasVerifiedCodexThread(existing)
  ) {
    return existing;
  }
  const now = new Date();
  const record = {
    schema_id: SHARED_REPO_ROUTE_SCHEMA,
    repo_id: repoInfo.repoId,
    repo_name: repoInfo.repoName || repoInfo.label || path.basename(repoInfo.root || ""),
    repo_root: repoInfo.root,
    window_id: WINDOW_SCOPE_ID,
    extension_host_pid: process.pid,
    selected_provider: targets.selected_provider,
    targets: targets.targets,
    updated_at: now.toISOString(),
    lease_expires_at: new Date(now.getTime() + SHARED_REPO_ROUTE_TTL_MS).toISOString(),
  };
  const recordPath = path.join(sharedRepoRouteDir(), `${repoInfo.repoId}.json`);
  if (writeRouteRecordIfChanged(recordPath, record, { ...(options || {}), dirMode: 0o700 })) {
    try {
      fs.chmodSync(recordPath, 0o600);
    } catch (_err) {
      // Best-effort on platforms/filesystems that do not support POSIX chmod.
    }
  }
  return record;
}

function removeSharedRepoRouteRecord(repoInfo) {
  if (!repoInfo || !REAL_REPO_ID_RE.test(String(repoInfo.repoId || ""))) {
    return;
  }
  const recordPath = path.join(sharedRepoRouteDir(), `${repoInfo.repoId}.json`);
  try {
    const payload = JSON.parse(fs.readFileSync(recordPath, "utf8"));
    if (payload && payload.window_id === WINDOW_SCOPE_ID) {
      fs.unlinkSync(recordPath);
    }
  } catch (_err) {
    // Missing/unreadable/stale shared discovery record -- nothing to clean.
  }
}

/** Return {root, label, uriStr, repoId, repoName, storageReady} for the active
 *  repository, or throw. Performs NO filesystem write and never calls a
 *  bootstrap/initialize routine -- opening or selecting a repository must
 *  never mutate it. An uninitialized repository is reported as such
 *  (repoId "manifest-missing", storageStatus "uninitialized"); the Webview's
 *  explicit "Initialize AIWorkHub" button is the only initialization
 *  trigger (see INITIALIZE_TOOL / handleInboundMessage).
 */
function getActiveRepositoryRoot(context) {
  const folders = vscode.workspace.workspaceFolders;
  if (!folders || folders.length === 0) {
    throw new Error("no_workspace_folder");
  }
  // Single-folder: auto-bind, persist for consistency.
  if (folders.length === 1) {
    const folder = folders[0];
    const root = canonicalRepositoryRoot(folder.uri.fsPath, activeRootRealpathCache);
    context.workspaceState.update(WSP_STATE_KEY_REPO_URI, folder.uri.toString());
    return {
      root,
      label: folder.name,
      uriStr: folder.uri.toString(),
      ...readRepositoryManifestInfo(root, folder.name),
    };
  }
  // Multi-root: explicit selection required.
  const savedUri = context.workspaceState.get(WSP_STATE_KEY_REPO_URI);
  if (!savedUri) {
    throw new Error("no_repository_selected");
  }
  const match = folders.find((f) => f.uri.toString() === savedUri);
  if (!match) {
    // The saved URI is no longer a valid workspace folder.
    context.workspaceState.update(WSP_STATE_KEY_REPO_URI, undefined);
    throw new Error("invalid_repository_selection");
  }
  const matchRoot = canonicalRepositoryRoot(match.uri.fsPath, activeRootRealpathCache);
  return {
    root: matchRoot,
    label: match.name,
    uriStr: match.uri.toString(),
    ...readRepositoryManifestInfo(matchRoot, match.name),
  };
}

/** Convert a workspace-folder uri.toString() to a short display label that
 *  never exposes the host-absolute path. Single-folder just uses folder name;
 *  multi-root uses folder name suffixed with a distinguishing parent segment
 *  for same-name disambiguation.
 */
function repositoryLabel(folders, uriStr) {
  const match = folders.find((f) => f.uri.toString() === uriStr);
  if (!match) {
    return "Unknown repository";
  }
  // For same-name disambiguation: if another folder shares the same name,
  // append the immediate parent directory segment.
  const sameName = folders.filter((f) => f.name === match.name);
  if (sameName.length > 1) {
    const parent = match.uri.fsPath.replace(/[\\/]+$/, "").split(/[\\/]/).filter(Boolean).slice(-2, -1)[0] || "";
    if (parent) {
      return `${match.name} (${parent})`;
    }
  }
  return match.name;
}

// B916: on Windows, each candidate Python is preflight-validated by actually
// importing and starting the bundled aiworkhub.server runtime before selection.
// A broken or incompatible repo-local .venv/venv Python is skipped and the
// validated fallback chain continues to py -3 then system python. On
// Linux/macOS the existing behaviour (existence check, no preflight) is
// unchanged.  shell=false everywhere; paths with spaces and Windows separators
// are handled without quoting bugs.  If no candidate works, diagnostics
// include attempted candidate names and a bounded stderr tail, never secrets.

// Bounded sanitised stderr for diagnostic inclusion: never secrets, never
// paths, limited to 500 chars.
function _sanitisePreflightStderr(raw) {
  const text = String(raw || "").slice(0, 500);
  return text.replace(/[A-Za-z0-9_-]{24,}/g, "[REDACTED]").trim() || "(no stderr output)";
}

// NF-2026-01986: `import aiworkhub.server` took far longer than 15 s on a
// loaded machine, so a good .venv was rejected as broken. One named deadline
// serves both preflight paths; the env override is validated like run-all.js
// validates its own, and an invalid value is refused in favour of the default.
const PYTHON_PREFLIGHT_TIMEOUT_ENV = "AIWORKHUB_PYTHON_PREFLIGHT_TIMEOUT_MS";
const DEFAULT_PYTHON_PREFLIGHT_TIMEOUT_MS = 120000;

function preflightTimeoutMs(raw = process.env[PYTHON_PREFLIGHT_TIMEOUT_ENV]) {
  if (raw === undefined || raw === "") return DEFAULT_PYTHON_PREFLIGHT_TIMEOUT_MS;
  const value = /^[0-9]+$/.test(String(raw)) ? Number(raw) : NaN;
  if (!Number.isSafeInteger(value) || value <= 0) return DEFAULT_PYTHON_PREFLIGHT_TIMEOUT_MS;
  return value;
}

// NF-2026-03036: Node words a spawn failure "spawnSync <full path> ENOENT", so a plain
// 200-char head cut drops the code on a long path. When the message must be cut, the
// head is shortened and the (bounded) err.code is kept as the tail. Result is <= 200 chars.
const PREFLIGHT_ERROR_MAX_CHARS = 200;
function _boundedPreflightError(err) {
  const message = String((err && err.message) || "spawn_failed");
  if (message.length <= PREFLIGHT_ERROR_MAX_CHARS) return message;
  const code = err && typeof err.code === "string" ? err.code.slice(0, 40) : "";
  if (!code) return message.slice(0, PREFLIGHT_ERROR_MAX_CHARS);
  const tail = `... ${code}`;
  return message.slice(0, PREFLIGHT_ERROR_MAX_CHARS - tail.length) + tail;
}

// Run a single candidate Python through the preflight gate: "import
// aiworkhub.server". Returns {ok, candidate, ...diagnosticFields}. Never
// leaks secrets or host-absolute paths into diagnostic strings.
function _preflightPythonCandidate(command, extraArgs, runtimeDir = extensionRuntimeDir, captureRoot = "") {
  const args = [...(Array.isArray(extraArgs) ? extraArgs : []), "-c", "import aiworkhub.server"];
  const preflightEnv = { ...process.env };
  if (runtimeDir) {
    preflightEnv.PYTHONPATH = [runtimeDir, process.env.PYTHONPATH].filter(Boolean).join(path.delimiter);
  }
  // NF-2026-01644: stderr goes to a file, not a pipe: AppContainer livelocks libuv's named-pipe creation.
  // NF-2026-02018: with a repository root the capture lives inside it (NF-2026-02004).
  const stderrName = `aiworkhub-preflight-${process.pid}-${crypto.randomBytes(8).toString("hex")}.stderr`;
  const repoCapture = typeof captureRoot === "string" && captureRoot.length > 0;
  // NO_REPO: without a repository root there is no in-repo location, so the host temp dir is used.
  const stderrDir = repoCapture ? path.join(captureRoot, ".aiworkhub", "runtime", "tmp") : os.tmpdir();
  const stderrPath = path.join(stderrDir, stderrName);
  let stderrFd;
  try {
    if (repoCapture) fs.mkdirSync(stderrDir, { recursive: true });
    stderrFd = fs.openSync(stderrPath, "wx+", 0o600);
  } catch (_err) {
    // The verdict depends only on the interpreter, so a missing capture file just drops stderr.
    // The open error is never reported: its message names the host temp path.
    stderrFd = "ignore";
  }
  try {
    const timeoutMs = preflightTimeoutMs();
    const result = childProcess.spawnSync(command, args, {
      timeout: timeoutMs,
      stdio: ["ignore", "ignore", stderrFd],
      shell: false,
      cwd: runtimeDir || undefined,
      env: preflightEnv,
    });
    // NF-2026-01986: a slow interpreter is reported as slow, never as broken.
    if (result.error && result.error.code === "ETIMEDOUT") {
      return { ok: false, candidate: command, timedOut: true, error: `preflight_timeout:${timeoutMs}` };
    }
    // spawnSync returns result.error for ENOENT / spawn failures without throwing.
    if (result.error) {
      return {
        ok: false,
        candidate: command,
        error: _boundedPreflightError(result.error),
      };
    }
    if (result.status === 0) {
      return { ok: true, candidate: command };
    }
    // Sanitising keeps a 500-char head, so a bounded prefix of the capture is enough.
    let stderrTail = _sanitisePreflightStderr("");
    if (typeof stderrFd === "number") {
      const head = Buffer.alloc(4096);
      const headBytes = fs.readSync(stderrFd, head, 0, head.length, 0);
      stderrTail = _sanitisePreflightStderr(head.toString("utf8", 0, headBytes));
    }
    return {
      ok: false,
      candidate: command,
      exitCode: result.status,
      stderrTail,
      signal: result.signal || null,
    };
  } catch (err) {
    return {
      ok: false,
      candidate: command,
      error: _boundedPreflightError(err),
    };
  } finally {
    if (typeof stderrFd === "number") {
      try {
        fs.closeSync(stderrFd);
        fs.unlinkSync(stderrPath);
      } catch (_err) {
        // Best effort: capture cleanup must never turn a preflight verdict into a throw.
      }
    }
  }
}

function _preflightPythonCandidateAsync(command, extraArgs, runtimeDir = extensionRuntimeDir) {
  const args = [...(Array.isArray(extraArgs) ? extraArgs : []), "-c", "import aiworkhub.server"];
  const preflightEnv = { ...process.env };
  if (runtimeDir) {
    preflightEnv.PYTHONPATH = [runtimeDir, process.env.PYTHONPATH].filter(Boolean).join(path.delimiter);
  }
  return new Promise((resolve) => {
    const timeoutMs = preflightTimeoutMs();
    childProcess.execFile(command, args, {
      timeout: timeoutMs,
      encoding: "utf8",
      windowsHide: true,
      shell: false,
      cwd: runtimeDir || undefined,
      env: preflightEnv,
      maxBuffer: 64 * 1024,
    }, (err, _stdout, stderr) => {
      if (!err) {
        resolve({ ok: true, candidate: command });
        return;
      }
      // execFile reports its own deadline as killed+signal, not ETIMEDOUT; both mean "slow", not "broken".
      if (err.code === "ETIMEDOUT"
        || (err.killed && err.signal && err.code !== "ERR_CHILD_PROCESS_STDIO_MAXBUFFER")) {
        resolve({ ok: false, candidate: command, timedOut: true, error: `preflight_timeout:${timeoutMs}` });
        return;
      }
      const exitCode = Number.isInteger(err.code) ? err.code : null;
      const stderrTail = _sanitisePreflightStderr(stderr);
      if (exitCode !== null || (stderr && String(stderr).trim())) {
        resolve({
          ok: false,
          candidate: command,
          exitCode,
          stderrTail,
          signal: err.signal || null,
        });
        return;
      }
      resolve({
        ok: false,
        candidate: command,
        error: _boundedPreflightError(err),
      });
    });
  });
}

// Build a bounded human-readable diagnostic string from an ordered list of
// per-candidate preflight results. Only failed candidates appear; successful
// ones are omitted. Limited to 1200 total chars.
function _buildPreflightDiagnostic(diagnostics) {
  if (!diagnostics || diagnostics.length === 0) return "";
  const failed = diagnostics.filter((d) => !d.ok);
  if (failed.length === 0) return "";
  const parts = ["Python interpreter preflight diagnostics:"];
  let total = parts[0].length;
  for (const d of failed) {
    const tail = d.stderrTail || d.error || (d.exitCode != null ? `exit_code=${d.exitCode}` : "unknown");
    const line = `  ${d.candidate}: ${String(tail).slice(0, 200)}`;
    if (total + line.length > 1200) {
      parts.push("  ... (diagnostic truncated)");
      break;
    }
    total += line.length;
    parts.push(line);
  }
  return parts.join("\n");
}

// NF-2026-02716: interpreter resolution is self-sufficient on every host and
// repository-agnostic. ONE ordered candidate producer (_pythonResolutionSteps)
// is driven either synchronously (configuration writes: filesystem checks
// only, never a child process) or asynchronously (MCP launch: version
// preflight, Windows PEP 514 registry, `uv python find`, and as the last
// resort a uv-managed interpreter provisioned into the extension
// globalStorage). Resolution never returns a command it did not verify: with
// nothing usable it returns { command: null, reason: "python_not_found:..." }.
const PYTHON_NOT_FOUND = "python_not_found";
const PYTHON_MEMORY_FILE = "python-interpreter.json";
const PYTHON_MEMORY_SCHEMA = "aiworkhub.python_interpreter_memory.v1";
const MANAGED_PYTHON_DIRNAME = "python";
const MANAGED_PYTHON_REQUEST = "3.12";
const PYTHON_DISCOVERY_EXEC_TIMEOUT_MS = 30000;
const PYTHON_PROVISION_TIMEOUT_MS = 15 * 60 * 1000;
const PYTHON_DISCOVERY_MAX_OUTPUT_BYTES = 256 * 1024;
const PYTHON_REGISTRY_ROOTS = [
  "HKCU\\Software\\Python\\PythonCore",
  "HKLM\\Software\\Python\\PythonCore",
];
const POSIX_PYTHON_PREFIXES = ["/usr/local/bin", "/opt/homebrew/bin", "/opt/local/bin", "/usr/bin"];
// A repository's own declaration (aiworkhub.pythonPath, <root>/.venv, venv).
// Re-found on every resolution and never remembered: a remembered repo venv
// would leak into a different repository's launch.
const DECLARED_PYTHON_SOURCES = new Set(["configured", "venv"]);
// POSIX keeps its existing existence-only selection for these sources; every
// discovered candidate goes through the version preflight.
const POSIX_EXISTENCE_TRUSTED_SOURCES = new Set(["configured", "venv", "path"]);
let pythonDiscoverySeamsOverride = null;

function setPythonDiscoverySeamsForTest(seams) {
  pythonDiscoverySeamsOverride = seams || null;
}

function _looksLikePath(candidate) {
  return path.isAbsolute(candidate) || candidate.includes("/") || candidate.includes("\\");
}

function _execDiscoveryCommand(command, args, options = {}) {
  return new Promise((resolve) => {
    try {
      childProcess.execFile(command, args, {
        encoding: "utf8",
        timeout: options.timeoutMs || PYTHON_DISCOVERY_EXEC_TIMEOUT_MS,
        windowsHide: true,
        shell: false,
        env: options.env ? { ...process.env, ...options.env } : process.env,
        maxBuffer: PYTHON_DISCOVERY_MAX_OUTPUT_BYTES,
      }, (err, stdout) => {
        resolve(err
          ? { ok: false, stdout: "", error: String((err && (err.code || err.message)) || "exec_failed").slice(0, 200) }
          : { ok: true, stdout: String(stdout || "") });
      });
    } catch (err) {
      // A synchronous spawn refusal (e.g. a .cmd/.bat shim without a shell)
      // is a failed lookup, never an exception out of discovery.
      resolve({ ok: false, stdout: "", error: String((err && (err.code || err.message)) || "exec_failed").slice(0, 200) });
    }
  });
}

// Every external input of interpreter discovery, resolved at call time so a
// test injects fs/registry/spawn seams instead of touching the real host.
function pythonDiscoverySeams(overrides) {
  const storageDir = extensionContext && extensionContext.globalStorageUri
    ? String(extensionContext.globalStorageUri.fsPath || "")
    : "";
  return {
    platform: process.platform,
    env: process.env,
    homedir: os.homedir(),
    storageDir,
    configured: vscode.workspace.getConfiguration("aiworkhub").get("pythonPath"),
    workspaceRoots: (vscode.workspace.workspaceFolders || [])
      .map((folder) => String((folder && folder.uri && folder.uri.fsPath) || ""))
      .filter(Boolean),
    existsSync: (candidate) => fs.existsSync(candidate),
    readdirSync: (dir) => fs.readdirSync(dir),
    readText: (file) => fs.readFileSync(file, "utf8"),
    writeText: (file, text) => atomicWriteText(file, text),
    removeFile: (file) => fs.rmSync(file, { force: true }),
    preflightSync: (command, argsPrefix, root) => _preflightPythonCandidate(command, argsPrefix, extensionRuntimeDir, root),
    preflightAsync: (command, argsPrefix) => _preflightPythonCandidateAsync(command, argsPrefix),
    execAsync: _execDiscoveryCommand,
    ...(pythonDiscoverySeamsOverride || {}),
    ...(overrides || {}),
  };
}

// Windows executable extensions in PATHEXT order; .exe/.cmd/.bat are always
// present even when PATHEXT is absent or trimmed.
const WINDOWS_REQUIRED_PATHEXT = [".exe", ".cmd", ".bat"];

function _windowsPathExtensions(env) {
  const declared = String(env.PATHEXT || env.PathExt || env.Pathext || ".COM;.EXE;.BAT;.CMD")
    .split(";")
    .map((ext) => ext.trim().toLowerCase())
    .filter((ext) => /^\.[a-z0-9_-]+$/.test(ext));
  const extensions = [...new Set(declared)];
  for (const ext of WINDOWS_REQUIRED_PATHEXT) if (!extensions.includes(ext)) extensions.push(ext);
  return extensions;
}

// The file names a bare command resolves to: on Windows a name that already
// carries a PATHEXT extension is tried as given, otherwise name + each one.
function _executableFileNames(name, seams) {
  if (seams.platform !== "win32") return [name];
  const extensions = _windowsPathExtensions(seams.env || {});
  const lower = String(name).toLowerCase();
  return extensions.some((ext) => lower.endsWith(ext)) ? [name] : extensions.map((ext) => `${name}${ext}`);
}

function _findExecutableOnPath(name, seams) {
  const env = seams.env || {};
  const fileNames = _executableFileNames(name, seams);
  for (const dir of String(env.PATH || env.Path || "").split(path.delimiter)) {
    if (!dir) continue;
    for (const fileName of fileNames) {
      const full = path.join(dir, fileName);
      if (seams.existsSync(full)) return full;
    }
  }
  return "";
}

function _firstOutputLine(result) {
  return result && result.ok
    ? String(result.stdout || "").split(/\r?\n/).map((line) => line.trim()).find(Boolean) || ""
    : "";
}

function _pathIsWithin(candidate, parent, seams) {
  if (!candidate || !parent) return false;
  const fold = (value) => (seams.platform === "win32" ? path.resolve(value).toLowerCase() : path.resolve(value));
  const relative = path.relative(fold(parent), fold(candidate));
  return relative === "" || (!relative.startsWith("..") && !path.isAbsolute(relative));
}

// A `uv python find` result is usable only as a uv-managed install: beneath
// the directory `uv python dir` reports, not a virtualenv (no pyvenv.cfg next
// to or one level above the executable) and not inside any workspace folder.
// Returns the refusal cause, or "" when the result is acceptable.
function _uvPythonRefusal(executable, uvPythonDir, root, seams) {
  if (!uvPythonDir || !_looksLikePath(uvPythonDir)) return "uv_python_dir_unknown";
  if (!_pathIsWithin(executable, uvPythonDir, seams)) return "uv_result_not_uv_managed";
  const binDir = path.dirname(executable);
  if (seams.existsSync(path.join(binDir, "pyvenv.cfg")) || seams.existsSync(path.join(path.dirname(binDir), "pyvenv.cfg"))) {
    return "uv_result_is_virtualenv";
  }
  const workspaceRoots = [root, ...(Array.isArray(seams.workspaceRoots) ? seams.workspaceRoots : [])];
  if (workspaceRoots.some((folder) => _pathIsWithin(executable, folder, seams))) return "uv_result_in_workspace";
  return "";
}

function _findUvExecutable(seams) {
  // uv runs through execFile without a shell, which cannot start a .cmd/.bat
  // shim: on Windows only uv.exe counts, so a shim earlier on PATH never hides it.
  const onPath = _findExecutableOnPath(seams.platform === "win32" ? "uv.exe" : "uv", seams);
  if (onPath || !seams.homedir) return onPath;
  const suffix = seams.platform === "win32" ? ".exe" : "";
  for (const dir of [path.join(seams.homedir, ".local", "bin"), path.join(seams.homedir, ".cargo", "bin")]) {
    const full = path.join(dir, `uv${suffix}`);
    if (seams.existsSync(full)) return full;
  }
  return "";
}

// PEP 514: <hive>\Software\Python\PythonCore\<tag>\InstallPath carries
// ExecutablePath and/or a default value naming the install directory.
// Newest 3.x first; the value-name match tolerates a localized "(Default)".
function _parseRegistryPythonInstalls(stdout) {
  const installs = new Map();
  let currentKey = "";
  for (const line of String(stdout || "").split(/\r?\n/)) {
    if (/^HKEY_/i.test(line)) {
      currentKey = line.trim();
      continue;
    }
    const tag = /\\PythonCore\\3\.(\d+)[^\\]*\\InstallPath$/i.exec(currentKey);
    const value = /^\s+(.+?)\s{2,}REG_(?:EXPAND_)?SZ\s{2,}(.*\S)\s*$/.exec(line);
    if (!tag || !value) continue;
    const entry = installs.get(currentKey) || { minor: Number(tag[1]), executable: "", installPath: "" };
    if (/^ExecutablePath$/i.test(value[1])) entry.executable = value[2];
    else if (/^\(.*\)$/.test(value[1])) entry.installPath = value[2];
    installs.set(currentKey, entry);
  }
  return [...installs.values()]
    .map((entry) => ({
      minor: entry.minor,
      executable: entry.executable || (entry.installPath ? path.win32.join(entry.installPath, "python.exe") : ""),
    }))
    .filter((entry) => entry.executable)
    .sort((a, b) => b.minor - a.minor)
    .map((entry) => entry.executable);
}

function _listDir(dir, seams) {
  try {
    return seams.readdirSync(dir).map(String);
  } catch (_err) {
    return [];
  }
}

function _localAppDataPythonExecutables(seams) {
  const base = String((seams.env || {}).LOCALAPPDATA || "");
  if (!base) return [];
  const dir = path.win32.join(base, "Programs", "Python");
  return _listDir(dir, seams)
    .map((name) => ({ name, match: /^Python3(\d+)(?:-32|-arm64)?$/i.exec(name) }))
    .filter((entry) => entry.match)
    .sort((a, b) => Number(b.match[1]) - Number(a.match[1]))
    .map((entry) => path.win32.join(dir, entry.name, "python.exe"));
}

function _managedPythonDir(seams) {
  return seams.storageDir ? path.join(seams.storageDir, MANAGED_PYTHON_DIRNAME) : "";
}

function _managedPythonExecutables(managedDir, seams) {
  if (!managedDir) return [];
  const isWindows = seams.platform === "win32";
  return _listDir(managedDir, seams)
    .map((name) => ({ name, match: /^cpython-3\.(\d+)\.(\d+)/i.exec(name) }))
    .filter((entry) => entry.match)
    .sort((a, b) => (Number(b.match[1]) - Number(a.match[1])) || (Number(b.match[2]) - Number(a.match[2])))
    .map((entry) => (isWindows
      ? path.join(managedDir, entry.name, "python.exe")
      : path.join(managedDir, entry.name, "bin", "python3")));
}

// uv writes only beneath globalStorage: interpreters, shims, download cache;
// no PEP 514 registration and no ~/.local/bin links.
function _managedPythonInstallEnv(storageDir, managedDir) {
  return {
    UV_PYTHON_INSTALL_DIR: managedDir,
    UV_PYTHON_BIN_DIR: path.join(managedDir, "bin"),
    UV_CACHE_DIR: path.join(storageDir, "uv-cache"),
    UV_PYTHON_INSTALL_BIN: "0",
    UV_PYTHON_INSTALL_REGISTRY: "0",
  };
}

function _pythonMemoryFile(seams) {
  return seams.storageDir ? path.join(seams.storageDir, PYTHON_MEMORY_FILE) : "";
}

// One bounded record: the last interpreter that launched the MCP server.
function _readRememberedPython(seams) {
  const file = _pythonMemoryFile(seams);
  if (!file) return null;
  try {
    const record = JSON.parse(seams.readText(file));
    if (record && record.schema_id === PYTHON_MEMORY_SCHEMA
        && typeof record.command === "string" && record.command
        && Array.isArray(record.argsPrefix) && record.argsPrefix.every((arg) => typeof arg === "string")) {
      return { command: record.command, argsPrefix: [...record.argsPrefix] };
    }
  } catch (_err) {
    // Absent or unreadable memory is simply not consulted.
  }
  return null;
}

function _forgetRememberedPython(seams) {
  const file = _pythonMemoryFile(seams);
  if (!file) return;
  try {
    seams.removeFile(file);
  } catch (_err) {
    // A stale record that cannot be removed fails its preflight again next time.
  }
}

function rememberWorkingPython(python, overrides) {
  if (!python || !python.command || !python.source || DECLARED_PYTHON_SOURCES.has(python.source)) return false;
  const seams = pythonDiscoverySeams(overrides);
  const file = _pythonMemoryFile(seams);
  if (!file) return false;
  const previous = _readRememberedPython(seams);
  if (previous && previous.command === python.command
      && JSON.stringify(previous.argsPrefix) === JSON.stringify(python.argsPrefix)) {
    return false;
  }
  try {
    seams.writeText(file, `${JSON.stringify({
      schema_id: PYTHON_MEMORY_SCHEMA,
      command: python.command,
      argsPrefix: [...python.argsPrefix],
      recorded_at: new Date().toISOString(),
    })}\n`);
    return true;
  } catch (_err) {
    return false;
  }
}

function _pythonFound(source, command, argsPrefix, withDiagnostic) {
  const found = withDiagnostic
    ? { command, argsPrefix: [...argsPrefix], preflightDiagnostic: null }
    : { command, argsPrefix: [...argsPrefix] };
  Object.defineProperty(found, "source", { value: source, enumerable: false });
  return found;
}

// mode.verify: preflight candidates (launch) instead of filesystem-only checks.
// mode.exec: registry and `uv python find` lookups (async launch only).
// mode.provision: uv-managed install into globalStorage (async launch only).
// Yields { op: "preflight" | "exec", ... } effects; returns the resolution.
function* _pythonResolutionSteps(root, seams, mode) {
  const isWindows = seams.platform === "win32";
  const tried = [];
  const diagnostics = [];
  const seen = new Set();
  let slowCandidate = null;
  const consulted = (source) => {
    if (!tried.includes(source)) tried.push(source);
  };

  function* attempt(source, command, argsPrefix = []) {
    if (!command) return null;
    const key = JSON.stringify([command, argsPrefix]);
    if (seen.has(key)) return null;
    seen.add(key);
    consulted(source);
    const isPath = _looksLikePath(command);
    if (isPath && !seams.existsSync(command)) {
      diagnostics.push({ ok: false, candidate: command, error: "not_found" });
      return null;
    }
    // A Windows launch preflights bare launcher names directly (the spawn
    // resolves PATH); everywhere else a bare name must be visible on PATH.
    if (!isPath && !(mode.verify && isWindows) && !_findExecutableOnPath(command, seams)) {
      diagnostics.push({ ok: false, candidate: command, error: "not_on_path" });
      return null;
    }
    if (mode.verify && (isWindows || !POSIX_EXISTENCE_TRUSTED_SOURCES.has(source))) {
      const result = yield { op: "preflight", command, argsPrefix };
      diagnostics.push(result);
      if (!result.ok) {
        // NF-2026-01986: a timeout means slow, not broken.
        if (result.timedOut && !slowCandidate) slowCandidate = { source, command, argsPrefix };
        if (source === "remembered" && !result.timedOut) _forgetRememberedPython(seams);
        return null;
      }
    }
    return _pythonFound(source, command, argsPrefix, mode.verify && isWindows);
  }

  const configured = typeof seams.configured === "string" ? seams.configured.trim() : "";
  const venvs = isWindows
    ? [path.join(root, ".venv", "Scripts", "python.exe"), path.join(root, "venv", "Scripts", "python.exe")]
    : [
        path.join(root, ".venv", "bin", "python3"),
        path.join(root, ".venv", "bin", "python"),
        path.join(root, "venv", "bin", "python3"),
        path.join(root, "venv", "bin", "python"),
      ];
  // An explicit aiworkhub.pythonPath (bare launcher name included) and a venv
  // present on disk are the repository's own declaration and are tried first;
  // the remembered interpreter is only a fallback behind them, and leads only
  // when the repository declares nothing.
  const declaredPresent = Boolean(configured) || venvs.some((candidate) => seams.existsSync(candidate));
  const remembered = _readRememberedPython(seams);
  const ordered = [];
  if (remembered && !declaredPresent) ordered.push(["remembered", remembered.command, remembered.argsPrefix]);
  if (configured) ordered.push(["configured", configured, []]);
  for (const venv of venvs) ordered.push(["venv", venv, []]);
  if (remembered && declaredPresent) ordered.push(["remembered", remembered.command, remembered.argsPrefix]);
  // PATH launchers are ordinary candidates: each is verified like any other
  // and is never returned unverified as a last resort.
  if (isWindows) ordered.push(["path", "py", ["-3"]], ["path", "python", []]);
  else ordered.push(["path", "python3", []]);
  for (const [source, command, argsPrefix] of ordered) {
    const found = yield* attempt(source, command, argsPrefix);
    if (found) return found;
  }

  if (isWindows) {
    if (mode.exec) {
      consulted("registry");
      const systemRoot = String((seams.env || {}).SystemRoot || (seams.env || {}).SYSTEMROOT || "");
      const regExe = systemRoot ? path.win32.join(systemRoot, "System32", "reg.exe") : "reg.exe";
      for (const hive of PYTHON_REGISTRY_ROOTS) {
        const listing = yield { op: "exec", command: regExe, args: ["query", hive, "/s"], timeoutMs: PYTHON_DISCOVERY_EXEC_TIMEOUT_MS };
        if (!listing || !listing.ok) continue;
        for (const executable of _parseRegistryPythonInstalls(listing.stdout)) {
          const found = yield* attempt("registry", executable);
          if (found) return found;
        }
      }
    }
    consulted("localappdata");
    for (const executable of _localAppDataPythonExecutables(seams)) {
      const found = yield* attempt("localappdata", executable);
      if (found) return found;
    }
  } else {
    consulted("prefix");
    const prefixes = [...POSIX_PYTHON_PREFIXES];
    if (seams.homedir) prefixes.push(path.join(seams.homedir, ".local", "bin"), path.join(seams.homedir, ".pyenv", "shims"));
    for (const prefix of prefixes) {
      const found = yield* attempt("prefix", path.join(prefix, "python3"));
      if (found) return found;
    }
  }

  const uv = _findUvExecutable(seams);
  if (mode.exec) {
    consulted("uv");
    if (uv) {
      const located = yield { op: "exec", command: uv, args: ["python", "find"], timeoutMs: PYTHON_DISCOVERY_EXEC_TIMEOUT_MS };
      const executable = _firstOutputLine(located);
      if (executable && _looksLikePath(executable)) {
        // `uv python find` also reports virtualenvs (another repository's
        // .venv included); only a uv-managed install may be used and later
        // remembered globally, so anything else is refused here.
        const installRoot = yield { op: "exec", command: uv, args: ["python", "dir"], timeoutMs: PYTHON_DISCOVERY_EXEC_TIMEOUT_MS };
        const refusal = _uvPythonRefusal(executable, _firstOutputLine(installRoot), root, seams);
        if (refusal) {
          diagnostics.push({ ok: false, candidate: executable, error: refusal });
        } else {
          const found = yield* attempt("uv", executable);
          if (found) return found;
        }
      }
    }
  }

  const managedDir = _managedPythonDir(seams);
  if (managedDir) {
    consulted("managed");
    for (const executable of _managedPythonExecutables(managedDir, seams)) {
      const found = yield* attempt("managed", executable);
      if (found) return found;
    }
  }

  if (slowCandidate) {
    const found = _pythonFound(slowCandidate.source, slowCandidate.command, slowCandidate.argsPrefix, mode.verify && isWindows);
    if (mode.verify && isWindows) found.preflightDiagnostic = _buildPreflightDiagnostic(diagnostics);
    return found;
  }

  let cause = "no_verified_interpreter";
  if (mode.provision) {
    consulted("provision");
    if (!managedDir) {
      cause = "provision_unavailable_no_storage";
    } else if (!uv) {
      cause = "uv_unavailable";
    } else {
      const install = yield {
        op: "exec",
        label: "provision",
        command: uv,
        args: ["python", "install", MANAGED_PYTHON_REQUEST, "--install-dir", managedDir],
        env: _managedPythonInstallEnv(seams.storageDir, managedDir),
        timeoutMs: PYTHON_PROVISION_TIMEOUT_MS,
      };
      if (!install || !install.ok) {
        cause = "provision_failed";
      } else {
        for (const executable of _managedPythonExecutables(managedDir, seams)) {
          const found = yield* attempt("provision", executable);
          if (found) return found;
        }
        cause = "provisioned_interpreter_failed_preflight";
      }
    }
  }
  return {
    command: null,
    argsPrefix: [],
    reason: `${PYTHON_NOT_FOUND}:${cause}:tried=${tried.join(".")}`,
    tried: [...tried],
    triedCandidates: diagnostics.map((entry) => String(entry.candidate)),
    preflightDiagnostic: _buildPreflightDiagnostic(diagnostics),
  };
}

function _drivePythonResolutionSync(root, seams, mode) {
  const steps = _pythonResolutionSteps(root, seams, mode);
  let next = steps.next();
  while (!next.done) {
    const effect = next.value;
    // The synchronous driver never runs registry/uv/provision commands:
    // mode.exec and mode.provision are false, so only preflights reach here.
    next = steps.next(effect.op === "preflight"
      ? seams.preflightSync(effect.command, effect.argsPrefix, root)
      : { ok: false, stdout: "", error: "exec_unsupported_sync" });
  }
  return next.value;
}

async function _drivePythonResolutionAsync(root, seams, mode) {
  const steps = _pythonResolutionSteps(root, seams, mode);
  let next = steps.next();
  while (!next.done) {
    const effect = next.value;
    let result;
    if (effect.op === "preflight") {
      result = await seams.preflightAsync(effect.command, effect.argsPrefix);
    } else {
      if (effect.label === "provision" && outputChannel) {
        outputChannel.appendLine("[python] no usable interpreter found; provisioning a uv-managed Python into extension storage");
      }
      result = await seams.execAsync(effect.command, effect.args, { env: effect.env, timeoutMs: effect.timeoutMs });
    }
    next = steps.next(result);
  }
  return next.value;
}

// Synchronous resolution. preflight:false is the configuration-write mode: it
// never spawns a child and accepts only candidates verified on disk/PATH.
function findPythonCommand(root, options = {}) {
  const seams = pythonDiscoverySeams(options.seams);
  return _drivePythonResolutionSync(root, seams, { verify: options.preflight !== false, exec: false, provision: false });
}

// One in-flight resolution per (root, configured pythonPath). The entry is
// removed when its promise settles, on success and on failure, so this shares
// concurrent work only and never caches a result: every launch and every
// runtime repair attempt re-runs discovery.
const _inFlightWindowsLaunchPreflights = new Map();

async function findPythonCommandForLaunch(root, options = {}) {
  const seams = pythonDiscoverySeams(options.seams);
  const pythonPathKey = typeof seams.configured === "string" ? seams.configured.trim() : "";
  const key = JSON.stringify([root, pythonPathKey]);
  const inFlight = _inFlightWindowsLaunchPreflights.get(key);
  if (inFlight) return inFlight;
  const pending = _drivePythonResolutionAsync(root, seams, { verify: true, exec: true, provision: true }).finally(() => {
    _inFlightWindowsLaunchPreflights.delete(key);
  });
  _inFlightWindowsLaunchPreflights.set(key, pending);
  return pending;
}

function resolveWorkerWorktreeRootEnv(
  root,
  inheritedEnv = process.env,
  platform = process.platform,
) {
  const explicit = String(inheritedEnv.AIWORKHUB_WORKTREE_ROOT || "").trim();
  if (explicit || platform !== "win32") return explicit;
  // NF-2026-01027: the repository's own sandbox root, which AppContainer
  // children see as a per-logon-session drive letter.
  return path.win32.join(String(root), ".aiworkhub", "runtime", "worktrees");
}

function ensureRepositoryCoordinatorCapability(root) {
  // One capability per repository, never one mutable host-global token shared
  // by every VS Code window.  The latter let opening repo B rotate the token
  // underneath repo A's already-running MCP child, causing deterministic
  // coordinator_capability_denied:token_mismatch on review finalization.
  // Runtime is repo-local and gitignored by the AIWorkHub layout contract.
  const runtimeDir = path.join(root, ".aiworkhub", "runtime");
  fs.mkdirSync(runtimeDir, { recursive: true, mode: 0o700 });
  if (process.platform !== "win32") {
    try {
      fs.chmodSync(runtimeDir, 0o700);
    } catch (_err) {
      // Some Remote-SSH/sandboxed filesystems reject chmod even when mkdir
      // created the directory with the requested private mode. The token file
      // itself is still exclusive-created and content-validated below.
    }
  }
  const tokenFile = path.join(runtimeDir, "coordinator.token");
  try {
    const stat = fs.lstatSync(tokenFile);
    if (!stat.isFile() || stat.isSymbolicLink()) {
      throw new Error("repository coordinator capability is not a regular file");
    }
    if (process.platform !== "win32" && (stat.mode & 0o777) !== 0o600) {
      try {
        fs.chmodSync(tokenFile, 0o600);
      } catch (_err) {
        // Best-effort only; do not rotate or replace an existing repo-local
        // capability just because chmod is unavailable on this filesystem.
      }
    }
    const token = fs.readFileSync(tokenFile, "utf8").trim();
    if (!/^[a-f0-9]{64}$/.test(token)) {
      throw new Error("repository coordinator capability has invalid content");
    }
    return { tokenFile, token };
  } catch (err) {
    if (err && err.code !== "ENOENT") throw err;
  }

  const token = crypto.randomBytes(32).toString("hex");
  try {
    const fd = fs.openSync(tokenFile, "wx", 0o600);
    try {
      fs.writeFileSync(fd, token, { encoding: "utf8" });
      if (process.platform !== "win32") {
        try {
          fs.fchmodSync(fd, 0o600);
        } catch (_err) {
          // The fd was opened with 0600; fchmod is defense in depth.
        }
      }
    } finally {
      fs.closeSync(fd);
    }
    return { tokenFile, token };
  } catch (err) {
    // Another window for the SAME repo may win the exclusive create race.
    // Re-read its owner-controlled result; never rotate/overwrite it.
    if (!err || err.code !== "EEXIST") throw err;
    const existing = fs.readFileSync(tokenFile, "utf8").trim();
    if (!/^[a-f0-9]{64}$/.test(existing)) {
      throw new Error("repository coordinator capability race produced invalid content");
    }
    return { tokenFile, token: existing };
  }
}

function routeStatePath(root) {
  return path.join(root, ".aiworkhub", "config", TARGET_ROUTE_KEY);
}

function windowRouteStatePath(root, windowId) {
  return path.join(root, ".aiworkhub", "config", WINDOW_ROUTE_DIR_KEY, `${windowId}.json`);
}

// B905/isolation: each window owns exactly one routing record file, keyed by
// its own WINDOW_SCOPE_ID, instead of every window in the repo racing to
// overwrite the same coordinator-targets.json ("last writer wins"). Two
// windows on the same repo can never steal each other's active route this
// way -- each reads/refreshes only the file it created. The legacy shared
// file is still written for backward-compatible UI/migration reads, but it
// is never treated as routing authority by manager route discovery.
function writeWindowRouteRecord(repoInfo, targets, options) {
  const now = new Date();
  const record = {
    schema_id: "aiworkhub.window_route.v1",
    repo_id: repoInfo.repoId,
    window_id: WINDOW_SCOPE_ID,
    extension_host_pid: process.pid,
    selected_provider: targets.selected_provider,
    targets: targets.targets,
    updated_at: now.toISOString(),
    lease_expires_at: new Date(now.getTime() + WINDOW_ROUTE_LEASE_TTL_MS).toISOString(),
  };
  const recordPath = windowRouteStatePath(repoInfo.root, WINDOW_SCOPE_ID);
  writeRouteRecordIfChanged(recordPath, record, { ...(options || {}), dirMode: 0o700 });
  writeSharedRepoRouteRecord(repoInfo, targets, options);
  return record;
}

// B905 isolation cleanup: remove ONLY this window's own routing record file
// -- never another window's file, and never the legacy shared
// coordinator-targets.json, which other windows still read for migration.
// Best-effort: a missing file (already cleaned up, never written, or an
// unavailable filesystem) is silently ignored.
function removeWindowRouteRecord(repoInfo) {
  if (!repoInfo || !repoInfo.root) {
    return;
  }
  try {
    fs.unlinkSync(windowRouteStatePath(repoInfo.root, WINDOW_SCOPE_ID));
  } catch (_err) {
    // ENOENT or an unavailable filesystem -- nothing to clean up.
  }
  removeSharedRepoRouteRecord(repoInfo);
}

// One process-wide interval that keeps renewing THIS window's own route
// lease (never another window's) while the extension host is alive. Bounded
// to activeRepoIdentity, so a window with no bound repository yet simply
// skips a tick instead of writing a bogus record.
let windowRouteRenewalTimer = null;
let startupRouteConvergenceTimer = null;
let dispatcherWatchdogInFlight = false;
const STARTUP_ROUTE_CONVERGENCE_INTERVAL_MS = 250;
const STARTUP_ROUTE_CONVERGENCE_MAX_ATTEMPTS = 40;

function renewWindowRouteLease() {
  if (!activeRepoIdentity || !REPO_ID_RE.test(String(activeRepoIdentity.repoId || ""))) {
    return;
  }
  try {
    // Renewal exists to push lease_expires_at forward, so it always rewrites.
    refreshCoordinatorRouteOwnership(activeRepoIdentity, { force: true });
  } catch (_err) {
    // Best-effort -- a failed renewal just lets this tick lapse; the next
    // scheduled tick tries again well before the 15-minute TTL expires.
  }
}

function startWindowRouteRenewalTimer() {
  stopWindowRouteRenewalTimer();
  windowRouteRenewalTimer = setInterval(renewWindowRouteLease, WINDOW_ROUTE_RENEWAL_INTERVAL_MS);
  if (windowRouteRenewalTimer && typeof windowRouteRenewalTimer.unref === "function") {
    windowRouteRenewalTimer.unref();
  }
}

// Route discovery and dispatcher registration are separate asynchronous
// events. A live mux thread may appear after the bounded startup convergence
// window, or the repo-local dispatcher may stop while the verified route stays
// healthy. Reconcile those states independently and idempotently so callbacks
// recover without Reload Window. This watchdog only ever addresses this
// window's active repository and its already-owned MCP child.
async function runDispatcherWatchdogTick() {
  if (
    dispatcherWatchdogInFlight
    || !activeRepoIdentity
    || !REPO_ID_RE.test(String(activeRepoIdentity.repoId || ""))
  ) {
    return null;
  }
  const repoInfo = activeRepoIdentity;
  const verifiedThreadId = findVerifiedMuxThreadId(repoInfo);
  if (!REAL_THREAD_ID_RE.test(String(verifiedThreadId || ""))) {
    return null;
  }
  const persisted = readCoordinatorTargets(repoInfo);
  const persistedThreadId = String(
    persisted && persisted.targets && persisted.targets.codex
      && persisted.targets.codex.route && persisted.targets.codex.route.thread_id || "",
  );
  if (persistedThreadId !== verifiedThreadId) {
    refreshCoordinatorRouteOwnership(repoInfo);
  }
  dispatcherWatchdogInFlight = true;
  try {
    const client = getMcpClient();
    await client.ensureStarted();
    const health = await client.ensureDispatcherStarted(5000);
    if (!health || health.ok !== true) {
      outputChannel.appendLine(
        `[mcp] callback dispatcher watchdog did not converge: ${sanitizeErrorMessage(
          health && (health.reason || health.last_start_error || health.status) || "unknown",
        )}`,
      );
    }
    return health;
  } catch (err) {
    outputChannel.appendLine(`[mcp] callback dispatcher watchdog failed: ${sanitizeErrorMessage(err)}`);
    return null;
  } finally {
    dispatcherWatchdogInFlight = false;
  }
}

// NF-2026-03133: one self re-arming setTimeout chain shared by the dispatcher
// watchdog and the background convergence timer. `tick` resolves to true for a
// healthy run: the next delay doubles from baseMs up to maxMs; anything else
// (false, a throw, nothing to do) returns it to baseMs. One tick runs at a time,
// the timer is unref'd, and a tick that finishes after stop() never re-arms.
function createRearmingTimer(tick, baseMs, maxMs) {
  let timer = null;
  let running = false;
  let generation = 0; // bumped by stop(): a tick still in flight belongs to a dead chain
  let epoch = 0; // bumped by reset(): a tick that began before it cannot extend the delay
  let delayMs = baseMs;
  const arm = (chain) => {
    timer = setTimeout(async () => {
      timer = null;
      const tickEpoch = epoch;
      let healthy = false;
      try {
        healthy = (await tick()) === true;
      } catch (_err) {
        healthy = false;
      }
      if (chain !== generation) return;
      delayMs = healthy && tickEpoch === epoch ? Math.min(delayMs * 2, maxMs) : baseMs;
      arm(chain);
    }, delayMs);
    if (timer && typeof timer.unref === "function") timer.unref();
  };
  return {
    start() {
      if (running) return;
      running = true;
      generation += 1;
      delayMs = baseMs;
      arm(generation);
    },
    stop() {
      running = false;
      generation += 1;
      if (timer) clearTimeout(timer);
      timer = null;
    },
    // Back to baseMs at once; a pending longer wait is re-armed at the short one.
    reset() {
      epoch += 1;
      const backedOff = delayMs > baseMs;
      delayMs = baseMs;
      if (running && timer && backedOff) {
        clearTimeout(timer);
        arm(generation);
      }
    },
    isActive: () => running,
    currentDelayMs: () => delayMs,
  };
}

async function runDispatcherWatchdogTimerTick() {
  try {
    const health = await runDispatcherWatchdogTick();
    return Boolean(health) && health.ok === true;
  } catch (err) {
    outputChannel.appendLine(`[mcp] callback dispatcher watchdog tick failed: ${sanitizeErrorMessage(err)}`);
    return false;
  }
}

const dispatcherWatchdogTimer = createRearmingTimer(
  runDispatcherWatchdogTimerTick,
  DISPATCHER_WATCHDOG_INTERVAL_MS,
  BACKGROUND_SERVICES_MAX_INTERVAL_MS,
);

function startDispatcherWatchdog() {
  stopDispatcherWatchdog();
  dispatcherWatchdogTimer.start();
}

function stopDispatcherWatchdog() {
  dispatcherWatchdogTimer.stop();
}

// The mux descriptor becomes ready before its first thread/start event is
// necessarily observed. A single refresh immediately after MCP startup can
// therefore publish route_pending and then leave the truthful UUID invisible
// until the four-minute lease renewal. Converge only during a bounded startup
// window; stop as soon as the exact mux-owned thread is available.
function startStartupRouteConvergence(repoInfo) {
  stopStartupRouteConvergence();
  let attempts = 0;
  const tick = () => {
    startupRouteConvergenceTimer = null;
    if (!activeRepoIdentity || activeRepoIdentity.root !== repoInfo.root) return;
    attempts += 1;
    let route = null;
    try {
      route = refreshCoordinatorRouteOwnership(repoInfo);
    } catch (_err) {
      // A later bounded tick can recover from a transient filesystem race.
    }
    const threadId = route && route.targets && route.targets.codex
      && route.targets.codex.route && route.targets.codex.route.thread_id;
    if (REAL_THREAD_ID_RE.test(String(threadId || ""))) {
      // The MCP child started conservatively in manager_inbox mode. Now that
      // this exact repo/window owns a live mux thread, re-run the idempotent
      // dispatcher ensure so Python promotes delivery to app_server_sideband
      // immediately instead of waiting for a later dashboard refresh/reload.
      try {
        const client = getMcpClient();
        client.ensureStarted().then(async () => {
          if (client.backgroundConvergencePromise) {
            await client.backgroundConvergencePromise;
          }
          return client.ensureDispatcherStarted(5000);
        }).catch((err) => {
          outputChannel.appendLine(`[mcp] sideband dispatcher promotion failed: ${sanitizeErrorMessage(err)}`);
        });
      } catch (err) {
        outputChannel.appendLine(`[mcp] sideband dispatcher promotion unavailable: ${sanitizeErrorMessage(err)}`);
      }
      return;
    }
    if (attempts >= STARTUP_ROUTE_CONVERGENCE_MAX_ATTEMPTS) {
      return;
    }
    startupRouteConvergenceTimer = setTimeout(tick, STARTUP_ROUTE_CONVERGENCE_INTERVAL_MS);
    if (startupRouteConvergenceTimer && typeof startupRouteConvergenceTimer.unref === "function") {
      startupRouteConvergenceTimer.unref();
    }
  };
  tick();
}

function stopStartupRouteConvergence() {
  if (startupRouteConvergenceTimer) {
    clearTimeout(startupRouteConvergenceTimer);
    startupRouteConvergenceTimer = null;
  }
}

// Safe to call from any state (including when no timer is running) --
// activate()/deactivate() and a reload cycle always route through this
// single stop point so a reload never leaves two live intervals ticking.
function stopWindowRouteRenewalTimer() {
  if (windowRouteRenewalTimer) {
    clearInterval(windowRouteRenewalTimer);
    windowRouteRenewalTimer = null;
  }
}

function defaultCoordinatorTargets(repoInfo) {
  return {
    schema_id: "aiworkhub.coordinator_targets.v1",
    repo_id: repoInfo.repoId,
    window_id: WINDOW_SCOPE_ID,
    claim_episode: activeClaimEpisode,
    extension_host_pid: process.pid,
    updated_at: new Date().toISOString(),
    selected_provider: "codex",
    targets: {
      codex: {
        provider: "codex",
        capability_state: "route_pending",
        route: { repo_id: repoInfo.repoId, window_id: WINDOW_SCOPE_ID, claim_episode: activeClaimEpisode, thread_id: "", session_id: activeClaimEpisode },
        wake: { mode: "direct_api_or_callback_inbox", supported: false, reason: "codex_thread_id_not_observed" },
      },
      claude: {
        provider: "claude",
        capability_state: "callback_required",
        route: { repo_id: repoInfo.repoId, window_id: WINDOW_SCOPE_ID, claim_episode: activeClaimEpisode, thread_id: `claude:${WINDOW_SCOPE_ID}`, session_id: activeClaimEpisode },
        wake: { mode: "durable_callback_inbox", supported: false, action: "notify_and_open_chat" },
      },
    },
  };
}

function readCoordinatorTargets(repoInfo) {
  const fallback = defaultCoordinatorTargets(repoInfo);
  try {
    const parsed = JSON.parse(fs.readFileSync(routeStatePath(repoInfo.root), "utf8"));
    if (!parsed || parsed.repo_id !== repoInfo.repoId || !TARGET_PROVIDERS.includes(parsed.selected_provider)) {
      return fallback;
    }
    return { ...fallback, ...parsed, targets: { ...fallback.targets, ...(parsed.targets || {}) } };
  } catch (_err) {
    // Same per-path gate as every route-record write: a missing or replaced
    // file is always rewritten, an identical one we just wrote is not.
    writeRouteRecordIfChanged(routeStatePath(repoInfo.root), fallback);
    return fallback;
  }
}

// ── Live Codex mux observation (B1008) ─────────────────────────────────────
// Mirrors src/aiworkhub/app_server_mux.py's per-instance registry contract
// and src/aiworkhub/core.py:_live_mux_active_thread exactly, so this
// extension host and the Python coordinator agree on the one live Codex
// thread (if any) that may ever be published as "verified" for a given
// repo/window -- never a different repository, never a different extension
// host, never fabricated from window/repo/claim-episode identifiers alone.
const APP_SERVER_MUX_SIDEBAND_DIR_ENV = "AIWORKHUB_APP_SERVER_MUX_SIDEBAND_DIR";
const APP_SERVER_MUX_INSTANCES_SUBDIR = "instances";
const APP_SERVER_MUX_REGISTRY_MAX_BYTES = 64 * 1024;
const APP_SERVER_MUX_DEFAULT_OWNER_LEASE_SECONDS = 90.0;

function appServerMuxSidebandDir() {
  const override = process.env[APP_SERVER_MUX_SIDEBAND_DIR_ENV];
  return override && override.trim() ? override.trim() : path.join(os.homedir(), ".aiworkhub", "app_server_mux");
}

function appServerMuxInstancesDir() {
  return path.join(appServerMuxSidebandDir(), APP_SERVER_MUX_INSTANCES_SUBDIR);
}

// Parses and ownership-checks one mux registry descriptor file. Returns
// null (never throws) for anything missing, oversized, foreign-owned, or
// corrupt -- callers must treat that identically to "no such instance".
function readMuxInstanceDescriptor(filePath) {
  let stat;
  try {
    stat = fs.lstatSync(filePath);
  } catch (_err) {
    return null;
  }
  if (!stat.isFile() || stat.size > APP_SERVER_MUX_REGISTRY_MAX_BYTES) {
    return null;
  }
  if (process.platform !== "win32") {
    const ownerOnly = (stat.mode & 0o777) === 0o600
      && (typeof process.getuid !== "function" || stat.uid === process.getuid());
    if (!ownerOnly) {
      return null;
    }
  }
  let payload;
  try {
    payload = JSON.parse(fs.readFileSync(filePath, "utf8"));
  } catch (_err) {
    return null;
  }
  if (!payload || typeof payload !== "object") {
    return null;
  }
  const repoId = String(payload.repo_id || "");
  if (!repoId) {
    return null;
  }
  const ownedThreadIds = Array.isArray(payload.owned_thread_ids)
    ? payload.owned_thread_ids.filter((id) => typeof id === "string" && id)
    : [];
  const activeThreadId = typeof payload.active_thread_id === "string" && ownedThreadIds.includes(payload.active_thread_id)
    ? payload.active_thread_id
    : (ownedThreadIds.length ? ownedThreadIds[ownedThreadIds.length - 1] : "");
  const parentPid = Number.isInteger(payload.parent_pid) && payload.parent_pid > 1 ? payload.parent_pid : 0;
  const heartbeatAt = typeof payload.heartbeat_at === "number" ? payload.heartbeat_at : stat.mtimeMs / 1000;
  const ownerLeaseSeconds = typeof payload.owner_lease_seconds === "number" && payload.owner_lease_seconds > 0
    ? payload.owner_lease_seconds
    : APP_SERVER_MUX_DEFAULT_OWNER_LEASE_SECONDS;
  return {
    repoId,
    parentPid,
    activeThreadId,
    heartbeatAt,
    ownerLeaseSeconds,
    ready: Boolean(payload.ready),
  };
}

// Mirrors SidebandInstance.is_owner_fresh: heartbeat age bounded by the
// instance's own declared lease, never a fixed extension-side timeout.
function isMuxInstanceFresh(instance) {
  if (!(instance.heartbeatAt > 0)) {
    return false;
  }
  const ageSeconds = Math.max(0, Date.now() / 1000 - instance.heartbeatAt);
  return ageSeconds <= instance.ownerLeaseSeconds;
}

// Mirrors src/aiworkhub/core.py:_live_mux_active_thread -- the ONE
// repo/window-scoped live Codex thread this extension host may ever publish
// as verified. Matching requires the immutable repo_id and this exact
// extension-host PID; zero or multiple candidates fail closed to "" so an
// empty, wrong-repo, wrong-host, not-ready, stale, or ambiguous observation
// never becomes a route.
function findVerifiedMuxThreadId(repoInfo) {
  let entries;
  try {
    entries = fs.readdirSync(appServerMuxInstancesDir(), { withFileTypes: true });
  } catch (_err) {
    return "";
  }
  const matches = [];
  for (const entry of entries) {
    if (!entry.isFile() || !entry.name.endsWith(".json")) {
      continue;
    }
    const instance = readMuxInstanceDescriptor(path.join(appServerMuxInstancesDir(), entry.name));
    if (
      instance
      && instance.repoId === repoInfo.repoId
      && instance.parentPid === process.pid
      && instance.ready
      && isMuxInstanceFresh(instance)
      && REAL_THREAD_ID_RE.test(instance.activeThreadId)
    ) {
      matches.push(instance);
    }
  }
  if (matches.length !== 1) {
    return "";
  }
  return matches[0].activeThreadId;
}

// Mirrors src/aiworkhub/core.py:read_selected_coordinator_target's codex
// branch exactly (capability_state "available" / wake "app_server_sideband"
// when verified; "route_pending" / "codex_thread_id_not_observed" otherwise)
// so the extension-published route and the Python-side read-time fallback
// never disagree about what "verified" means.
function sanitizeCoordinatorTargetRoute(provider, target, repoInfo) {
  const next = { ...(target || {}) };
  const route = { ...((next.route && typeof next.route === "object") ? next.route : {}) };
  route.repo_id = repoInfo.repoId;
  route.window_id = WINDOW_SCOPE_ID;
  route.claim_episode = activeClaimEpisode;
  if (provider === "codex") {
    const threadId = String(route.thread_id || "");
    if (REAL_THREAD_ID_RE.test(threadId)) {
      route.session_id = threadId;
      next.capability_state = "available";
      next.wake = { mode: "app_server_sideband", supported: true };
    } else {
      route.thread_id = "";
      route.session_id = activeClaimEpisode;
      next.capability_state = "route_pending";
      next.wake = {
        mode: "direct_api_or_callback_inbox",
        supported: false,
        reason: "codex_thread_id_not_observed",
      };
    }
  }
  next.route = route;
  return next;
}

// The single convergence point: activation, reload, restored-tab revival,
// runtime repair, and every lease-renewal tick all call this same function,
// so each one re-derives the codex route's thread_id fresh from the live mux
// registry rather than trusting whatever was last persisted. A thread that
// is no longer observed (mux instance gone, PID mismatch, lease expired)
// converges back to route_pending on the very next call -- no stale
// "verified" state ever lingers past its own live evidence.
// NF-2026-02962: every caller (the snapshot hot path included) recomputes the
// route but only rewrites a record whose stable content changed, whose file was
// replaced or removed, or whose lease is due; options.force (lease renewal)
// always rewrites so the 15-minute leases keep their renewal cadence.
function refreshCoordinatorRouteOwnership(repoInfo, options) {
  const writeOptions = { force: Boolean(options && options.force) };
  const next = readCoordinatorTargets(repoInfo);
  next.repo_id = repoInfo.repoId;
  next.window_id = WINDOW_SCOPE_ID;
  next.claim_episode = activeClaimEpisode;
  next.extension_host_pid = process.pid;
  next.updated_at = new Date().toISOString();
  const defaults = defaultCoordinatorTargets(repoInfo);
  const verifiedCodexThreadId = findVerifiedMuxThreadId(repoInfo);
  for (const provider of ["codex", "claude"]) {
    const target = { ...defaults.targets[provider], ...((next.targets || {})[provider] || {}) };
    const existingRoute = (((next.targets || {})[provider] || {}).route || {});
    target.route = { ...defaults.targets[provider].route, ...existingRoute };
    if (provider === "codex") {
      target.route.thread_id = verifiedCodexThreadId;
    }
    next.targets = { ...(next.targets || {}), [provider]: sanitizeCoordinatorTargetRoute(provider, target, repoInfo) };
  }
  writeRouteRecordIfChanged(routeStatePath(repoInfo.root), next, writeOptions);
  writeWindowRouteRecord(repoInfo, next, writeOptions);
  return next;
}

function setCoordinatorTarget(provider) {
  if (!TARGET_PROVIDERS.includes(provider)) {
    return null;
  }
  const repoInfo = activeRepoIdentity || getActiveRepositoryRoot(extensionContext);
  const next = readCoordinatorTargets(repoInfo);
  next.selected_provider = provider;
  next.repo_id = repoInfo.repoId;
  next.window_id = WINDOW_SCOPE_ID;
  next.claim_episode = activeClaimEpisode;
  next.extension_host_pid = process.pid;
  next.updated_at = new Date().toISOString();
  atomicWriteJson(routeStatePath(repoInfo.root), next);
  writeWindowRouteRecord(repoInfo, next);
  return next;
}

// Bounded, redacted stderr line for the output channel: never surfaces a
// long opaque token/secret verbatim, and never grows past a fixed cap.
function sanitizeStderrChunk(buffer) {
  const text = buffer.toString("utf8").slice(0, MCP_MAX_STDERR_LOG_BYTES);
  return text.replace(/[A-Za-z0-9_-]{24,}/g, "[REDACTED]");
}

function extractToolResult(result) {
  if (!result || typeof result !== "object") {
    return null;
  }
  if (result.structuredContent && typeof result.structuredContent === "object") {
    return result.structuredContent;
  }
  const content = Array.isArray(result.content) ? result.content : [];
  for (const item of content) {
    if (item && item.type === "text" && typeof item.text === "string") {
      try {
        return JSON.parse(item.text);
      } catch (_err) {
        continue;
      }
    }
  }
  return null;
}

// Canonical dashboard rows may contain an absolute Remote-SSH host path in
// old process errors or provider diagnostics. Keep all operational fields,
// including repo-relative task metadata, but redact host-absolute paths at
// the final extension-host -> Webview boundary. A POSIX path counts as
// host-absolute once it has two segments ("/app/x", an MSYS "/d/Dev"), so a
// one-segment slash command ("/help") reaches the Webview intact; a URL path
// ("/api/tasks") cannot be told apart from a host root and is redacted too.
function sanitizeWebviewPayload(value) {
  if (typeof value === "string") {
    return value
      .replace(/(^|[\s("'=])\/[^\s"'<>|)\/]+\/[^\s"'<>|)]*/g, "$1<redacted-host-path>")
      .replace(/(^|[\s("'=])[A-Za-z]:[\\/][^\s"'<>|)]+/g, "$1<redacted-host-path>")
      .replace(/(^|[\s("'=])\\\\[^\\\s"'<>|)]+\\[^\s"'<>|)]+/g, "$1<redacted-host-path>");
  }
  if (Array.isArray(value)) {
    return value.map((item) => sanitizeWebviewPayload(item));
  }
  if (value && typeof value === "object") {
    return Object.fromEntries(
      Object.entries(value).map(([key, item]) => [key, sanitizeWebviewPayload(item)]),
    );
  }
  return value;
}

// Host-path redaction for the Live Output payload's output text only. The three rules run in this
// order. Each stops at the HTML-escaped quote (&quot;) and at a backslash escape, so the JSON line
// keeps its closing quote. ponytail: ceiling -- redaction runs per 8 KiB page, so a host path split
// across two pages can show partially.
function redactLiveOutputHostPaths(text) {
  return text
    .replace(/(^|[\s("'=,\[`]|(?<!&lt);|\\[ntr])\/[^\s"'<>|)&\\/][^\s"'<>|)&\\]*/g, "$1<redacted-host-path>")
    .replace(/(^|[\s("'=,\[`]|(?<!&lt);|\\[ntr])[A-Za-z]:(?:\\\\|\\(?=[^"\\/&])|\/)(?:[^\s"'<>|)&\\]|\\\\|\\(?=[^n"trbfu\\/&]))*/g, "$1<redacted-host-path>")
    .replace(/(^|[\s("'=,\[`]|(?<!&lt);|\\[ntr])\\\\(?:\\\\)?[^\\\s"'<>|)&]+(?:\\\\|\\(?=[^n"trbfu\\/&]))(?:[^\s"'<>|)&\\]|\\\\|\\(?=[^n"trbfu\\/&]))+/g, "$1<redacted-host-path>");
}

function sanitizeLiveOutputPayload(payload) {
  if (!payload || typeof payload !== "object" || Array.isArray(payload)) {
    return sanitizeWebviewPayload(payload);
  }
  const sanitized = {};
  for (const [key, value] of Object.entries(payload)) {
    sanitized[key] = key === "output" && typeof value === "string"
      ? redactLiveOutputHostPaths(value)
      : sanitizeWebviewPayload(value);
  }
  return sanitized;
}

// NF-2026-02113: bounded deactivate budget for the best-effort dispatcher /
// daemon stop requests that precede each owner's child tree kill.
const MCP_DEACTIVATE_STOP_TIMEOUT_MS = 1500;

// Resolve when `promise` settles or after `timeoutMs`, whichever is first.
// Bounds a best-effort owner shutdown from the caller's side; a child that
// outlives the bound is still killed by terminateAllOwnedMcpChildren().
function settleWithin(promise, timeoutMs) {
  let timer = null;
  const deadline = new Promise((resolve) => {
    timer = setTimeout(resolve, timeoutMs);
    if (timer && typeof timer.unref === "function") timer.unref();
  });
  return Promise.race([Promise.resolve(promise).catch(() => {}), deadline])
    .finally(() => clearTimeout(timer));
}

// Every live `-m aiworkhub.server` child this extension host spawned, mapped
// to its owning McpStdioClient. Bounded by the owner count (dashboard, LM
// worker bridge, manager loop) because an owner replaces its child before it
// spawns another; an entry leaves on the child's own exit event.
const liveOwnedMcpChildren = new Map();
let ownedMcpChildExitHookInstalled = false;

function mcpChildIsRunning(candidate) {
  // Loose null check on purpose: a live ChildProcess reports null for both,
  // an exited one reports a number/signal name.
  return Boolean(candidate) && candidate.exitCode == null && candidate.signalCode == null;
}

// Terminate one spawned server child and, on Windows, its whole process tree
// (py.exe -> python.exe, venv redirector -> python.exe).
function treeKillMcpChild(candidate) {
  if (!candidate) return false;
  const ownedPid = candidate.pid;
  // A pid identifies our child ONLY while that child is still running.
  // Once it exits, Windows is free to hand the same pid to any new
  // process, and `taskkill /T` kills the target *plus every descendant* --
  // so a recycled pid would destroy an unrelated process tree. If that
  // stranger happens to sit above this extension host, the host dies with
  // it, taking every other extension in the window along. Node still owns
  // the process handle, so exitCode/signalCode are the authoritative
  // "is this pid still mine" answer; an already-exited child needs no
  // tree kill anyway. Anything that exposes neither field is treated as
  // live, so this never silently skips a termination it used to perform.
  const childStillRunning = mcpChildIsRunning(candidate);
  if (
    process.platform === "win32"
    && childStillRunning
    && Number.isInteger(ownedPid)
    && ownedPid > 1
  ) {
    try {
      // NF-2026-01644: only the exit status is read, so no stdio pipes. Inside
      // a Windows AppContainer libuv's named-pipe creation is denied and retried
      // forever, so a pipe-stdio spawnSync never returns and its timeout never fires.
      const result = childProcess.spawnSync(
        "taskkill",
        ["/PID", String(ownedPid), "/T", "/F"],
        { windowsHide: true, stdio: "ignore", timeout: 5000 },
      );
      if (!result.error && result.status === 0) return true;
    } catch (_err) {
      // Fall through to Node's exact-child termination below.
    }
  }
  if (!candidate.killed) {
    try {
      candidate.kill();
    } catch (_err) {
      return false;
    }
  }
  return true;
}

function registerOwnedMcpChild(child, owner) {
  if (!child || !child.pid) return;
  liveOwnedMcpChildren.set(child, owner);
  child.once("exit", () => liveOwnedMcpChildren.delete(child));
  if (!ownedMcpChildExitHookInstalled) {
    ownedMcpChildExitHookInstalled = true;
    // A host that exits without (or before finishing) deactivate still owns
    // live pipes to these children; tree-kill them synchronously on exit.
    process.once("exit", () => terminateAllOwnedMcpChildren("host_exit"));
  }
}

// Number of spawned server children still running, optionally for one owner.
function liveOwnedMcpChildCount(owner) {
  let count = 0;
  for (const [child, childOwner] of liveOwnedMcpChildren) {
    if (owner && childOwner !== owner) continue;
    if (mcpChildIsRunning(child)) count += 1;
  }
  return count;
}

// Tree-kill every still-running child; returns how many were terminated.
function terminateAllOwnedMcpChildren(reason = "sweep") {
  let terminated = 0;
  for (const [child, owner] of Array.from(liveOwnedMcpChildren)) {
    if (!mcpChildIsRunning(child)) {
      liveOwnedMcpChildren.delete(child);
      continue;
    }
    const owned = owner && typeof owner._ownsChild === "function" && owner._ownsChild(child);
    if (owned ? owner._terminateOwnedChild(child) : treeKillMcpChild(child)) terminated += 1;
  }
  if (terminated > 0) {
    debugTrace("mcp.child.sweep", { reason: String(reason).slice(0, 40), terminated });
  }
  return terminated;
}

// The repository-bound environment every Python child this extension owns
// starts with (MCP server and dashboard process alike). Data authority stays
// in the AIWORKHUB_REPO* variables; imports resolve to the bundled runtime.
function repoBoundPythonChildEnv(root, repositoryIdentity, claimEpisode, runtimeDir) {
  const env = {
    ...process.env,
    PYTHONIOENCODING: "utf-8",
    AIWORKHUB_MCP_STDIO_BACKEND: "stdlib",
    AIWORKHUB_REPO_ROOT: root,
    AIWORKHUB_REPO: root,
    AIWORKHUB_REPO_ID: repositoryIdentity.repoId,
    AIWORKHUB_WINDOW_ID: WINDOW_SCOPE_ID,
    AIWORKHUB_CLAIM_EPISODE: claimEpisode,
    // This workspace extension may run on a Remote-SSH host while Codex
    // runs in the local UI host.  Never claim sideband ownership unless a
    // verified UI-host companion exists; keep durable review delivery in
    // the cooperative manager inbox and report direct wake as unavailable.
    AIWORKHUB_CALLBACK_TRANSPORT: "manager_inbox",
  };
  const workerWorktreeRoot = resolveWorkerWorktreeRootEnv(root);
  if (workerWorktreeRoot) {
    // Keep an explicit worker-root override; otherwise pin Windows
    // AppContainer worktrees to this repository's sandbox root, whatever
    // an ambient runtime root says.
    env.AIWORKHUB_WORKTREE_ROOT = workerWorktreeRoot;
  }
  if (mcpDebugTraceFile) {
    env.AIWORKHUB_DEBUG_TRACE_FILE = mcpDebugTraceFile;
  }
  // Extension-local runtime import path: `import aiworkhub` must always
  // resolve to the package this extension bundled under its own
  // `runtime/` directory (see test/package-vsix.js), never to the
  // selected repository, an editable install, or a fixed host path. Both
  // PYTHONPATH and the child's own cwd point at runtimeDir -- `python -m`
  // prepends cwd to sys.path[0] ahead of PYTHONPATH entries, so cwd is the
  // authoritative one; PYTHONPATH is defense in depth for interpreters
  // that alter that ordering. Data authority (which repository this
  // session is bound to) stays entirely in the AIWORKHUB_REPO* env vars
  // above -- never in cwd or an import path.
  if (runtimeDir) {
    env.PYTHONPATH = [runtimeDir, process.env.PYTHONPATH].filter(Boolean).join(path.delimiter);
  }
  // Never inherit a stale coordinator secret from the extension host.
  // Load the current owner-only file into this private child environment;
  // package init scrubs it before any submodule can copy the environment.
  delete env.BITNN_TASKCTL_COORDINATOR_TOKEN;
  delete env.BITNN_TASKCTL_COORDINATOR_TOKEN_FILE;
  try {
    const capability = ensureRepositoryCoordinatorCapability(root);
    env.BITNN_TASKCTL_COORDINATOR_TOKEN = capability.token;
    env.BITNN_TASKCTL_COORDINATOR_TOKEN_FILE = capability.tokenFile;
  } catch (_err) {
    // Missing/unsafe token leaves coordinator mutations fail-closed.
  }
  return env;
}

// Dashboard children are owned separately from MCP children so the MCP
// child-count accounting is unchanged; a host exit still tree-kills them.
const liveOwnedDashboardChildren = new Set();
let ownedDashboardChildExitHookInstalled = false;

function registerOwnedDashboardChild(child) {
  if (!child || !child.pid) return;
  liveOwnedDashboardChildren.add(child);
  child.once("exit", () => liveOwnedDashboardChildren.delete(child));
  if (!ownedDashboardChildExitHookInstalled) {
    ownedDashboardChildExitHookInstalled = true;
    process.once("exit", () => {
      for (const owned of Array.from(liveOwnedDashboardChildren)) treeKillMcpChild(owned);
    });
  }
}

// NF-2026-02965: at most one dashboard reader child serves a repository in
// this extension host (three were measured alive at once). A spawn first
// retires the reader holding the repository's slot: a superseded client's live
// child is stopped through that client (failing its pending calls), any other
// still-running holder is tree-killed unless its own stop() already did. The
// retirement never waits on the old child's exit: a killed reader is no longer
// this client's child, so its stdout and exit are ignored, and gating the
// respawn on an exit event would stall a hidden->visible respawn behind a
// slow-dying process. A reader that exits releases its own slot.
const dashboardReaderSlots = new Map();

function dashboardReaderSlotKey(root) {
  const resolved = path.resolve(String(root || ""));
  // Windows paths are case-insensitive: one repository, one key.
  return process.platform === "win32" ? resolved.toLowerCase() : resolved;
}

// Returns { retired }: true when a still-running reader held the slot and was
// stopped or killed for this spawn. The slot is always free afterwards.
function retireDashboardReaderFor(root, client) {
  const key = dashboardReaderSlotKey(root);
  const holder = dashboardReaderSlots.get(key);
  if (!holder) return { retired: false };
  dashboardReaderSlots.delete(key);
  if (!mcpChildIsRunning(holder.child)) return { retired: false };
  if (holder.client && holder.client !== client && holder.client.child === holder.child) {
    holder.client.stop("dashboard_process_superseded");
  } else if (!holder.child.killed) {
    treeKillMcpChild(holder.child);
  }
  debugTrace("dashboard_process.retire_previous_reader", { same_client: holder.client === client });
  return { retired: true };
}

function claimDashboardReaderSlot(root, client, child) {
  const key = dashboardReaderSlotKey(root);
  const holder = { client, child };
  dashboardReaderSlots.set(key, holder);
  if (child && typeof child.once === "function") {
    child.once("exit", () => {
      if (dashboardReaderSlots.get(key) === holder) dashboardReaderSlots.delete(key);
    });
  }
  return holder;
}

// NF-2026-02345: the first reader of a fresh stable generation gets one
// bytecode precompile beside it. Gated on a storageRoot (never the test host or
// the bundled fallback), once per runtimeDir, and only when the job count is at
// least two. Its outcome is never awaited and never reaches the reader.
// __pycache__ alone is no signal: the interpreter preflight and the MCP server
// write there before the reader starts. The marker is the reader's own bytecode.
// ponytail: a marker from another interpreter or from an interrupted precompile skips this and leaves the serial compile.
const precompiledStableRuntimeDirs = new Set();
function precompileStableRuntimeGeneration(python, runtimeDir) {
  if (!runtimeDir || !stableRuntimeInfo || !stableRuntimeInfo.storageRoot) return;
  if (stableRuntimeInfo.runtimeDir !== runtimeDir || precompiledStableRuntimeDirs.has(runtimeDir)) return;
  const packageDir = path.join(runtimeDir, "aiworkhub");
  try {
    if (fs.readdirSync(path.join(packageDir, "__pycache__")).some((name) => /^dashboard_reader\..+\.pyc$/.test(name))) return;
  } catch (_err) {
    // No readable bytecode directory: the reader's module is not cached yet.
  }
  let cores = 0;
  try {
    cores = typeof os.availableParallelism === "function" ? os.availableParallelism() : os.cpus().length;
  } catch (_err) {
    cores = 0;
  }
  const jobs = Math.min(61, Math.floor(cores / 2));
  if (!(jobs >= 2)) return;
  precompiledStableRuntimeDirs.add(runtimeDir);
  const env = { ...process.env };
  delete env.BITNN_TASKCTL_COORDINATOR_TOKEN;
  delete env.BITNN_TASKCTL_COORDINATOR_TOKEN_FILE;
  let child;
  try {
    child = childProcess.spawn(
      python.command,
      [...python.argsPrefix, "-I", "-m", "compileall", "-q", "-j", String(jobs), packageDir],
      { cwd: runtimeDir, env, shell: false, windowsHide: true, stdio: "ignore" },
    );
  } catch (_err) {
    return;
  }
  if (!child) return;
  registerOwnedDashboardChild(child);
  trackStableRuntimeChild(child, runtimeDir);
  child.once("exit", () => releaseStableRuntimeChild(child));
  child.on("error", () => { if (!child.pid) releaseStableRuntimeChild(child); });
}

// NF-2026-02629: monotonic first-connect marks for the dashboard. Since
// NF-2026-02287 a dashboard surface is served by the DashboardProcessClient
// child, never by the MCP child (which starts beside it, or only after the
// first paint), so this child's spawn and first answered frame are the "MCP
// child spawn" and "initialize reply" marks (the reader has no initialize
// handshake). The snapshot marks follow the first FULL snapshot: it alone
// takes the Webview off "Connecting"; the summary only fills the counters.
// Each spawn opens one client generation that logs exactly one receipt when
// its first full snapshot is posted, never one per poll. Every generation
// opened before the first receipt since activation carries activation_start;
// the one that logs consumes it, so a child that dies before its first paint
// leaves it to the respawn that connects. A later respawn is timed from its
// own spawn.
const DASHBOARD_FIRST_CONNECT_MARKS = Object.freeze([
  "activation_start",
  "child_spawn",
  "child_first_reply",
  "snapshot_request_sent",
  "snapshot_reply_received",
  "snapshot_posted",
]);
const monotonicNowMs = () => performance.now();
let dashboardFirstConnectClock = monotonicNowMs;
let dashboardActivationStartMs = null;
let lastDashboardFirstConnectReceipt = null;

function noteDashboardActivationStart() {
  dashboardActivationStartMs = dashboardFirstConnectClock();
}

function openDashboardFirstConnect(client) {
  client.firstConnect = {
    generation: client.spawnCount,
    marks: { activation_start: dashboardActivationStartMs },
    logged: false,
  };
  markDashboardFirstConnect(client, "child_spawn");
}

// Keeps the first value of each mark. A client with no open generation (an
// MCP client, a test fake) and a generation that already logged ignore it.
function markDashboardFirstConnect(client, name) {
  const timing = client && client.firstConnect;
  if (!timing || timing.logged || Number.isFinite(timing.marks[name])) return;
  timing.marks[name] = dashboardFirstConnectClock();
  if (name !== "snapshot_posted") return;
  timing.logged = true;
  // Only the generation that logs its receipt consumes the activation anchor: a
  // child that dies before its first paint leaves it to the respawn that connects.
  dashboardActivationStartMs = null;
  lastDashboardFirstConnectReceipt = dashboardFirstConnectTimings(timing);
  client._log(`dashboard_first_connect_timings ${JSON.stringify(lastDashboardFirstConnectReceipt)}`);
}

// Every mark in ms from the generation's first one (null: it never happened),
// the phases between consecutive marks in time order, their total and the
// dominant (longest) phase. A missing mark makes the receipt incomplete and a
// mark out of the canonical order makes it unordered; neither is hidden.
function dashboardFirstConnectTimings(timing) {
  // A generation opened without the activation anchor (a later respawn) can
  // carry only the five later marks: it is judged complete and ordered on
  // those, and marks_ms still reports its activation_start as null.
  const expected = Number.isFinite(timing.marks.activation_start)
    ? DASHBOARD_FIRST_CONNECT_MARKS
    : DASHBOARD_FIRST_CONNECT_MARKS.filter((name) => name !== "activation_start");
  const present = expected.filter((name) => Number.isFinite(timing.marks[name]));
  const timeline = [...present].sort((a, b) => timing.marks[a] - timing.marks[b]);
  const tenths = (ms) => Math.round(ms * 10) / 10;
  const offset = (name) => tenths(timing.marks[name] - timing.marks[timeline[0]]);
  const phases = {};
  let dominant = null;
  for (let index = 1; index < timeline.length; index += 1) {
    const phase = `${timeline[index - 1]}->${timeline[index]}`;
    phases[phase] = tenths(offset(timeline[index]) - offset(timeline[index - 1]));
    if (dominant === null || phases[phase] > phases[dominant]) dominant = phase;
  }
  return {
    generation: timing.generation,
    complete: present.length === expected.length,
    ordered: timeline.every((name, index) => name === present[index]),
    marks_ms: Object.fromEntries(DASHBOARD_FIRST_CONNECT_MARKS.map((name) => [name, present.includes(name) ? offset(name) : null])),
    phases_ms: phases,
    total_ms: offset("snapshot_posted"),
    dominant_phase: dominant,
  };
}

// NF-2026-02287: newline-delimited JSON client for exactly one
// `python -m aiworkhub.dashboard_reader --repo <root>` child. Request
// {id, tool, arguments}; reply {id, result} or {id, error: {code}}. The child
// runs the existing dashboard view callables single-threaded, so requests
// queue FIFO on its stdin. Same interpreter and repository environment as the
// MCP child, minus the MCP/dispatcher process controls. A spawn failure or
// death rejects every pending call with a readable reason the dashboard
// shows; the next call respawns after a bounded backoff. Never falls back to
// the MCP client.
class DashboardProcessClient {
  constructor(repositoryRoot, outputChannel, repositoryIdentity, claimEpisode) {
    this.repositoryRoot = repositoryRoot;
    this.outputChannel = outputChannel;
    this.repositoryIdentity = repositoryIdentity;
    this.claimEpisode = claimEpisode;
    this.child = null;
    this.startPromise = null;
    this.pending = new Map();
    this.nextId = 1;
    this.buffer = "";
    this.stdoutDecoder = new StringDecoder("utf8");
    this.disposed = false;
    this.spawnCount = 0;
    this.consecutiveFailures = 0;
    this.lastFailure = "";
    this.retryNotBefore = 0;
    // Per-child facts an explicit Retry consults (NF-2026-02323): whether the
    // current child has answered, and a process-level failure it recorded
    // without exiting (a stdin write failure). Reset on every spawn.
    this.childAnswered = false;
    this.childFailure = "";
    // The child runs this extension's own bundled runtime, so it always
    // speaks the snapshot delta protocol (see clientSpeaksSnapshotDelta).
    this.runtimePreflight = Object.freeze({ matches: true });
  }

  // pushSnapshotOnce consults recovery.open between attempts. A dashboard
  // failure never opens the MCP recovery circuit; backoff lives here. While a
  // respawn backoff is pending the circuit reads open, so one refresh stops
  // retrying and reports the death; the next refresh after the backoff
  // respawns. Derived from retryNotBefore so it never goes stale.
  get recovery() {
    return { open: this.consecutiveFailures > 0 && Date.now() < this.retryNotBefore };
  }

  get running() {
    return Boolean(this.child) && mcpChildIsRunning(this.child);
  }

  _log(line) {
    if (this.outputChannel) this.outputChannel.appendLine(line);
  }

  async ensureStarted() {
    if (this.disposed) throw new Error("dashboard_process_disposed");
    if (this.child) return;
    if (this.startPromise) return this.startPromise;
    if (Date.now() < this.retryNotBefore) {
      throw new Error(`dashboard_process_backoff:${this.lastFailure || "unavailable"}`);
    }
    const start = this._spawn().finally(() => {
      if (this.startPromise === start) this.startPromise = null;
    });
    this.startPromise = start;
    return start;
  }

  async _resolvePython() {
    // Reuse the interpreter the repo-bound MCP child already preflighted;
    // otherwise run the same bounded launch preflight it uses.
    if (mcpClient && mcpClient.repositoryRoot === this.repositoryRoot && mcpClient._lastPythonResult) {
      return mcpClient._lastPythonResult;
    }
    return findPythonCommandForLaunch(this.repositoryRoot);
  }

  async _spawn() {
    const root = this.repositoryRoot;
    let python;
    try {
      python = await this._resolvePython();
    } catch (err) {
      this._recordFailure("dashboard_process_python_unavailable");
      throw new Error("dashboard_process_python_unavailable");
    }
    if (!python || !python.command) {
      const reason = (python && python.reason) || "dashboard_process_python_unavailable";
      this._recordFailure(reason);
      throw new Error(reason);
    }
    if (this.disposed) throw new Error("dashboard_process_disposed");
    // NF-2026-02965: at most one reader serves this repository. The reader
    // holding its slot is stopped and tree-killed before this one spawns.
    retireDashboardReaderFor(root, this);
    const runtimeDir = extensionRuntimeDir;
    precompileStableRuntimeGeneration(python, runtimeDir);
    const env = repoBoundPythonChildEnv(root, this.repositoryIdentity, this.claimEpisode, runtimeDir);
    for (const key of DASHBOARD_PROCESS_STRIPPED_ENV) delete env[key];
    let child;
    try {
      child = childProcess.spawn(
        python.command,
        [...python.argsPrefix, "-m", DASHBOARD_READER_MODULE, "--repo", root],
        { cwd: runtimeDir || root, env, stdio: ["pipe", "pipe", "pipe"], shell: false, windowsHide: true },
      );
    } catch (_err) {
      this._recordFailure("dashboard_process_spawn_failed");
      throw new Error("dashboard_process_spawn_failed");
    }
    this.child = child;
    claimDashboardReaderSlot(root, this, child);
    this.spawnCount += 1;
    this.buffer = "";
    // A fresh child gets the cold-start budget until it answers once.
    this.childAnswered = false;
    this.childFailure = "";
    this.stdoutDecoder = new StringDecoder("utf8");
    registerOwnedDashboardChild(child);
    trackStableRuntimeChild(child, runtimeDir);
    child.once("exit", () => releaseStableRuntimeChild(child));
    child.once("error", () => { if (!child.pid) releaseStableRuntimeChild(child); });
    for (const stream of [child.stdin, child.stdout, child.stderr]) {
      // A pipe error is followed by exit/error on the child itself.
      if (stream && typeof stream.on === "function") stream.on("error", () => {});
    }
    child.stdout.on("data", (chunk) => this._onStdout(child, chunk));
    child.stderr.on("data", (chunk) => this._log(`[dashboard stderr] ${sanitizeStderrChunk(chunk)}`));
    child.on("exit", (code, signal) => this._onExit(child, code == null ? `signal_${signal || "unknown"}` : `code_${code}`));
    child.on("error", () => this._onExit(child, "spawn_error"));
    debugTrace("dashboard_process.spawn", { child_pid: child.pid || null, spawn_count: this.spawnCount });
    openDashboardFirstConnect(this);
  }

  _onStdout(child, chunk) {
    if (child !== this.child) return;
    this.buffer += this.stdoutDecoder.write(chunk);
    let newline;
    while ((newline = this.buffer.indexOf("\n")) >= 0) {
      const line = this.buffer.slice(0, newline).trim();
      this.buffer = this.buffer.slice(newline + 1);
      if (!line) continue;
      let message;
      try {
        message = JSON.parse(line);
      } catch (_err) {
        this._abandonChild(child, "dashboard_process_protocol_error");
        return;
      }
      // Any well-formed reply proves the child is serving again.
      this.consecutiveFailures = 0;
      this.lastFailure = "";
      this.retryNotBefore = 0;
      const record = message && this.pending.get(message.id);
      if (!record) continue;
      // The child has answered once: later calls keep the caller's own timeout.
      // A reply past the soft budget settles that request's err.lateReply.
      if (!this.childAnswered) markDashboardFirstConnect(this, "child_first_reply");
      this.childAnswered = true;
      this.pending.delete(message.id);
      this._clearRecordTimers(record);
      if (message.error) {
        const code = String((message.error && message.error.code) || "unknown").slice(0, 80);
        record.reject(new Error(`dashboard_${code}`));
      } else {
        if (record.fullSnapshot) markDashboardFirstConnect(this, "snapshot_reply_received");
        record.resolve(message.result);
      }
    }
    if (this.buffer.length > MCP_MAX_LINE_BYTES) {
      this._abandonChild(child, "dashboard_process_reply_too_large");
    }
  }

  _recordFailure(reason) {
    this.consecutiveFailures += 1;
    this.lastFailure = reason;
    const schedule = DASHBOARD_PROCESS_RESPAWN_BACKOFF_MS;
    this.retryNotBefore = Date.now() + schedule[Math.min(this.consecutiveFailures, schedule.length) - 1];
    this._log(`[dashboard] ${reason}; respawn after ${this.retryNotBefore - Date.now()} ms`);
    debugTrace("dashboard_process.failure", { reason, consecutive_failures: this.consecutiveFailures });
  }

  _failPending(err) {
    const records = Array.from(this.pending.values());
    this.pending.clear();
    for (const record of records) {
      this._clearRecordTimers(record);
      record.reject(err);
    }
  }

  _onExit(child, detail) {
    if (child !== this.child) return;
    this.child = null;
    this.buffer = "";
    const reason = `dashboard_process_exited:${detail}`;
    this._recordFailure(reason);
    this._failPending(new Error(reason));
  }

  // A child that broke the protocol is replaced, never trusted again.
  _abandonChild(child, reason) {
    if (child !== this.child) return;
    this.child = null;
    this.buffer = "";
    this._recordFailure(reason);
    this._failPending(new Error(reason));
    treeKillMcpChild(child);
  }

  // NF-2026-02323: the soft budget only answers the caller. When it fires the
  // caller gets DASHBOARD_REQUEST_TIMEOUT_REASON, but the request stays pending
  // so the reader's late reply is still delivered through err.lateReply. A
  // request still unanswered at DASHBOARD_LATE_REPLY_CAP_MS marks the reader
  // hung: it is stopped and the next call respawns it. A live, merely slow
  // reader is never killed by the soft budget.
  async callTool(name, args = {}, timeoutMs = MCP_REQUEST_TIMEOUT_MS) {
    if (!DASHBOARD_PROCESS_TOOLS.has(name)) {
      throw new Error("dashboard_tool_not_allowed");
    }
    await this.ensureStarted();
    const child = this.child;
    if (!child) {
      throw new Error(`dashboard_process_unavailable:${this.lastFailure || "unknown"}`);
    }
    if (this.pending.size >= DASHBOARD_PROCESS_MAX_PENDING_REQUESTS) {
      throw new Error("dashboard_process_busy");
    }
    // NF-2026-02629: a full snapshot frame and its reply are first-connect marks.
    const fullSnapshot = name === DASHBOARD_TOOLS.snapshot && Boolean(args) && args.full === true;
    if (fullSnapshot) markDashboardFirstConnect(this, "snapshot_request_sent");
    const id = this.nextId++;
    const frame = `${JSON.stringify({ id, tool: name, arguments: args || {} })}\n`;
    return new Promise((resolve, reject) => {
      const coldBudgetMs = this.childAnswered ? timeoutMs : Math.max(timeoutMs, DASHBOARD_PROCESS_COLD_START_TIMEOUT_MS);
      const capMs = Math.max(coldBudgetMs, DASHBOARD_LATE_REPLY_CAP_MS);
      const record = { resolve, reject, timer: null, capTimer: null, deadline: Date.now() + capMs, fullSnapshot };
      const fail = (err) => {
        if (this.pending.get(id) !== record) return;
        this.pending.delete(id);
        this._clearRecordTimers(record);
        record.reject(err);
      };
      record.timer = setTimeout(() => {
        record.timer = null;
        if (this.pending.get(id) !== record) return;
        const err = new Error(DASHBOARD_REQUEST_TIMEOUT_REASON);
        // From here on the reply (or its abandonment) settles err.lateReply.
        err.lateReply = new Promise((lateResolve, lateReject) => {
          record.resolve = lateResolve;
          record.reject = lateReject;
        });
        err.lateReply.catch(() => {});
        reject(err);
      }, coldBudgetMs);
      record.capTimer = setTimeout(() => {
        record.capTimer = null;
        if (this.pending.get(id) !== record || this.child !== child) return;
        this._log(`[dashboard] request ${id} unanswered after ${capMs} ms; reader hung`);
        this.stop("dashboard_process_hung");
      }, capMs);
      this.pending.set(id, record);
      const writeFailed = () => {
        if (this.child === child) this.childFailure = "dashboard_process_write_failed";
        fail(new Error("dashboard_process_write_failed"));
      };
      try {
        child.stdin.write(frame, (err) => { if (err) writeFailed(); });
      } catch (_err) {
        writeFailed();
      }
    });
  }

  _clearRecordTimers(record) {
    clearTimeout(record.timer);
    clearTimeout(record.capTimer);
    record.timer = null;
    record.capTimer = null;
  }

  // Once the dashboard has painted, routing services may converge on the
  // MCP child exactly as before -- never carrying a dashboard tool.
  _convergeBackgroundServices() {
    return convergeRoutingServicesInBackground();
  }

  // A live child that has answered before, recorded no process-level failure
  // and holds no request past the hard cap is serving: keep it.
  _childServing() {
    if (!this.running || !this.childAnswered || this.childFailure) return false;
    const now = Date.now();
    for (const record of this.pending.values()) {
      if (now >= record.deadline) return false;
    }
    return true;
  }

  // An explicit Retry clears the respawn backoff. It keeps a serving child and
  // its pending requests (the caller then joins or re-sends the snapshot);
  // only a missing, failed or hung child is stopped so the next call respawns.
  // Returns true when the child was replaced.
  resetForExplicitRetry() {
    const keep = this._childServing();
    this.consecutiveFailures = 0;
    this.lastFailure = "";
    this.retryNotBefore = 0;
    debugTrace("dashboard_process.retry", { keep_child: keep, pending: this.pending.size });
    if (keep) return false;
    this.stop("dashboard_process_retry");
    return true;
  }

  stop(reason = "dashboard_process_stopped") {
    const child = this.child;
    this.child = null;
    this.buffer = "";
    this._failPending(new Error(reason));
    if (child) {
      debugTrace("dashboard_process.stop", { reason });
      treeKillMcpChild(child);
    }
  }

  dispose() {
    this.disposed = true;
    this.stop("dashboard_process_disposed");
  }
}

// Real out-of-process stdio JSON-RPC client for exactly one
// `python3 -m aiworkhub.server` child. Mirrors the initialize ->
// notifications/initialized -> tools/call handshake the repo's own
// mcp_stdio_client_smoke.py drives, hand-implemented here (newline-delimited
// JSON-RPC 2.0 over stdio) so this extension has no npm dependency to bundle
// or install offline.
class McpStdioClient {
  constructor(repositoryRoot, outputChannel, repositoryIdentity, claimEpisode, options = {}) {
    this.repositoryRoot = repositoryRoot;
    this.outputChannel = outputChannel;
    this.repositoryIdentity = repositoryIdentity;
    this.claimEpisode = claimEpisode;
    // Explicit private gates never change the dashboard's read-only default.
    this.grantManagerLoopGates = Boolean(options.grantManagerLoopGates);
    this.grantWorkerBridgeWrites = Boolean(options.grantWorkerBridgeWrites);
    this.child = null;
    this.lifecycleChild = null;
    this.lifecyclePid = null;
    // Bumped by every terminal stop(); a startup captured under an older
    // epoch aborts before it spawns (see _assertStartEpoch).
    this._stopEpoch = 0;
    this.buffer = "";
    this.stdoutDecoder = new StringDecoder("utf8");
    this.nextId = 1;
    this.pending = new Map();
    this.pendingChildren = new Map();
    this.initialized = false;
    this.startingPromise = null;
    // A repository-identity replacement can hand this client the previous
    // client's shutdown promise. The next Windows launcher must not start
    // until the old py.exe -> python.exe process tree has released the repo.
    this.startupBarrier = null;
    // Exact version/capability evidence established during this child's
    // post-initialize preflight. Dashboard runtimeInfo reuses this immutable
    // lifecycle fact instead of issuing a redundant tools/list + health pair
    // while dispatcher/Source Graph startup calls are already in flight.
    this.runtimePreflight = null;
    // Evidence captured from the handshake's own initialize reply; a match
    // against EXPECTED_MCP_PACKAGE_VERSION skips the dashboard_health probe.
    this.handshakeServerVersion = null;
    this.dispatcherEnsurePromise = null;
    this.backgroundConvergencePromise = null;
    this.restartAttempts = 0;
    this.intentionalStop = false;
    // B893: how many bounded runtime-repair restarts this client has spent
    // on the CURRENT mismatch episode. Reset to 0 whenever a health check
    // finds the runtime healthy (see pushRuntimeInfo), so a later, distinct
    // mismatch (e.g. a subsequent runtime repair) gets its own fresh budget.
    this.runtimeRepairAttempts = 0;
    this.runtimeRepairBlockedReason = "";
    this._hadValidResponse = false;
    this._consecutiveInvalidParams = 0;
    this._poisonReplacementInFlight = false;
    // One writer owns the child stdin. Concurrent requests keep independent
    // ids/promises, while complete newline-delimited JSON-RPC frames are
    // emitted FIFO. The epoch fences callbacks from a replaced child.
    this._outbound = [];
    this._outboundWriting = false;
    this._outboundEpoch = 0;
    this.recovery = {
      category: "",
      reason: "",
      attempts: 0,
      maxAttempts: MCP_MAX_RESTART_ATTEMPTS,
      open: false,
      inProgress: false,
      episode: 0,
    };
    this.recoveryTimer = null;
  }

  recoveryStatus() {
    const state = this.recovery;
    return {
      category: String(state.category || "").slice(0, 80),
      reason: String(state.reason || "").slice(0, 240),
      attempts: state.attempts,
      maxAttempts: state.maxAttempts,
      open: state.open,
    };
  }

  beginExplicitRecovery() {
    this._clearRecoveryTimer();
    this.recovery = {
      category: "manual_retry",
      reason: "",
      attempts: 0,
      maxAttempts: MCP_MAX_RESTART_ATTEMPTS,
      open: false,
      inProgress: false,
      episode: this.recovery.episode + 1,
    };
    // Preserve a partially-spent runtime-repair episode so the dashboard's
    // explicit Retry action advances 1/3 -> 2/3 -> 3/3 instead of lying at
    // 0/3 forever. Once an episode is genuinely exhausted/blocked, a user
    // retry starts one fresh bounded episode.
    if (
      this.runtimeRepairAttempts >= MCP_MAX_RUNTIME_REPAIR_ATTEMPTS
      || this.runtimeRepairBlockedReason
    ) {
      this.runtimeRepairAttempts = 0;
      this.runtimeRepairBlockedReason = "";
    }
  }

  async replaceForExplicitRecovery() {
    this.beginExplicitRecovery();
    const priorStartup = this.startingPromise;
    const priorPid = this.lifecyclePid;
    this.outputChannel.appendLine(
      `[mcp] explicit retry replacing window-owned child phase=child_replacement pid=${priorPid || 0}`,
    );
    this.stop({ restart: true });
    // stop() rejects every request owned by the prior child. Join the prior
    // startup promise before spawning so a late Python preflight/handshake
    // cannot publish a second child after the explicit replacement.
    if (priorStartup) {
      try { await priorStartup; } catch (_err) { /* replacement owns recovery */ }
    }
    await this.ensureStarted();
    return {
      replaced: true,
      prior_pid: priorPid || 0,
      child_pid: this.lifecyclePid || 0,
      phase: "ready",
    };
  }

  _clearRecoveryTimer() {
    if (this.recoveryTimer) {
      clearTimeout(this.recoveryTimer);
      this.recoveryTimer = null;
    }
    this.recovery.inProgress = false;
  }

  _ownsChild(candidate) {
    return Boolean(
      candidate
      && candidate === this.lifecycleChild
      && candidate.pid === this.lifecyclePid
    );
  }

  _clearLifecycleOwnership(candidate) {
    if (candidate === this.lifecycleChild) {
      this.lifecycleChild = null;
      this.lifecyclePid = null;
    }
  }

  _terminateOwnedChild(candidate) {
    if (!this._ownsChild(candidate)) return false;
    this._clearLifecycleOwnership(candidate);
    return treeKillMcpChild(candidate);
  }

  get running() {
    return Boolean(this.child && !this.child.killed);
  }

  // Never spawns a second child while one is starting/running -- callers
  // always go through this single bounded entry point.
  ensureStarted() {
    // Startup is not complete until the post-handshake runtime-version
    // preflight and any bounded repair restart have finished. Check the
    // shared starting promise BEFORE accepting a handshaken child as ready;
    // otherwise dashboard refresh can race a stale-child repair and observe
    // transient mcp_not_running / degraded state that incorrectly asks the
    // user to intervene manually.
    if (this.startingPromise) {
      return this.startingPromise;
    }
    if (this.recovery.open) {
      return Promise.reject(new Error("mcp_recovery_circuit_open"));
    }
    if (!this.running && this.runtimeRepairBlockedReason) {
      return Promise.reject(new Error(this.runtimeRepairBlockedReason));
    }
    if (this.running && this.initialized) {
      return Promise.resolve();
    }
    const barrier = this.startupBarrier;
    this.startupBarrier = null;
    // Captured before the barrier: a terminal stop() while waiting on the
    // previous owner's shutdown cancels this start instead of racing it.
    const stopEpoch = this._stopEpoch;
    const startOperation = barrier
      ? Promise.resolve(barrier).catch(() => {}).then(() => this._startWithVersionRepair(stopEpoch))
      : this._startWithVersionRepair(stopEpoch);
    // Clear only this start's own promise: a terminal stop() may already have
    // dropped it and a fresh start may own the slot by the time this settles.
    const pending = startOperation.finally(() => {
      if (this.startingPromise === pending) this.startingPromise = null;
    });
    this.startingPromise = pending;
    return pending;
  }

  _assertStartEpoch(stopEpoch) {
    if (stopEpoch !== this._stopEpoch) {
      throw new Error("mcp_stopped_during_startup");
    }
  }

  async _startWithVersionRepair(stopEpoch = this._stopEpoch) {
    for (;;) {
      try {
        await this._start(stopEpoch);
        return;
      } catch (err) {
        const message = sanitizeErrorMessage(err);
        if (
          !message.includes("mcp_version_mismatch_pre_service")
          && !message.includes("mcp_capability_mismatch_pre_service")
        ) throw err;
        if (this.runtimeRepairAttempts >= MCP_MAX_RUNTIME_REPAIR_ATTEMPTS) {
          this.runtimeRepairBlockedReason = `runtime_repair_budget_exhausted:${message}`;
          this.recovery.category = "runtime_mismatch";
          this.recovery.reason = this.runtimeRepairBlockedReason;
          this.recovery.attempts = MCP_MAX_RUNTIME_REPAIR_ATTEMPTS;
          this.recovery.open = true;
          throw err;
        }
        const delay = MCP_RECOVERY_BACKOFF_MS[this.runtimeRepairAttempts];
        this.runtimeRepairAttempts += 1;
        this.outputChannel.appendLine(`[mcp] runtime mismatch (${message}) -- bounded recovery ${this.runtimeRepairAttempts}/${MCP_MAX_RUNTIME_REPAIR_ATTEMPTS}`);
        this.stop({ restart: true });
        await new Promise((resolve) => setTimeout(resolve, delay));
      }
    }
  }

  async _start(stopEpoch = this._stopEpoch) {
    // A VSIX can be reinstalled in place without reactivating this extension
    // host. Converge its packaged bytes and current pointer before any owned
    // MCP child starts; the existing materializer publishes atomically.
    if (extensionContext && extensionContext.globalStorageUri && extensionContext.globalStorageUri.fsPath) {
      const sourceRuntime = resolveExtensionRuntimeDir(extensionContext.extensionUri.fsPath);
      const packagedFingerprint = _runtimeTreeFingerprint(sourceRuntime);
      const currentPath = path.join(extensionContext.globalStorageUri.fsPath, "runtime", "current.json");
      let currentRuntime = null;
      try {
        currentRuntime = JSON.parse(fs.readFileSync(currentPath, "utf8"));
      } catch (_err) {
        // A missing or incomplete pointer is repaired by materialization.
      }
      if (
        !stableRuntimeInfo
        || stableRuntimeInfo.fingerprint !== packagedFingerprint
        || !currentRuntime
        || currentRuntime.fingerprint !== packagedFingerprint
        || currentRuntime.runtime_dir !== stableRuntimeInfo.runtimeDir
      ) {
        const stableRuntime = materializeStableRuntimeGeneration(extensionContext);
        extensionRuntimeDir = stableRuntime.runtimeDir;
        startStableRuntimeLease(stableRuntime);
        this.outputChannel.appendLine(`[runtime] using immutable generation ${path.basename(stableRuntime.generationRoot)}`);
      }
    }
    this._assertStartEpoch(stopEpoch);
    const previousChild = this.child;
    const previouslyOwnedChild = this.lifecycleChild;
    // NF-2026-02113: a still-owned child is replaced even when `this.child`
    // was already cleared, so a reconnect never leaves the prior server alive.
    if ((previousChild && !previousChild.killed) || previouslyOwnedChild) {
      this.outputChannel.appendLine("[mcp] replacing non-ready child before reconnect");
      this._failPendingForChild(previousChild || previouslyOwnedChild, new Error("mcp_reconnect_replaced_non_ready_child"));
      this.child = null;
      this._terminateOwnedChild(previouslyOwnedChild);
    }
    const root = this.repositoryRoot;
    const python = await findPythonCommandForLaunch(root);
    // The interpreter preflight can take many seconds on Windows. A terminal
    // stop() during that wait (deactivate, repository switch, dispose) must
    // win: spawning now would create a server no owner would ever reap.
    this._assertStartEpoch(stopEpoch);
    if (!python || !python.command) {
      // NF-2026-02716: a named python_not_found reason, never spawn ENOENT.
      // Each start (and so each runtime repair attempt) re-runs discovery.
      this._lastPythonResult = null;
      const reason = (python && python.reason) || `${PYTHON_NOT_FOUND}:unresolved`;
      this.outputChannel.appendLine(`[mcp] ${reason}`);
      if (python && python.preflightDiagnostic) this.outputChannel.appendLine(python.preflightDiagnostic);
      throw new Error(reason);
    }
    this._lastPythonResult = python;
    const runtimeDir = extensionRuntimeDir;
    const env = repoBoundPythonChildEnv(root, this.repositoryIdentity, this.claimEpisode, runtimeDir);
    // Ambient gates never authorize the dashboard. The private worker child
    // explicitly enables writes only; Python still validates every task claim.
    if (this.grantManagerLoopGates || this.grantWorkerBridgeWrites) {
      env.AIWORKHUB_ALLOW_WRITES = "1";
    } else {
      delete env.AIWORKHUB_ALLOW_WRITES;
    }
    if (this.grantManagerLoopGates) {
      env.AIWORKHUB_ALLOW_LAUNCH = "1";
    } else {
      delete env.AIWORKHUB_ALLOW_LAUNCH;
    }
    // The MCP child pins the `dashboard` tool profile instead of relying on the
    // server default or inheriting an ambient value. The dashboard webview
    // itself never talks to this child (NF-2026-02287: DashboardProcessClient).
    env.AIWORKHUB_MCP_SURFACE = "dashboard";

    this.intentionalStop = false;
    this.initialized = false;
    this.runtimePreflight = null;
    this.dispatcherEnsurePromise = null;
    this.backgroundConvergencePromise = null;
    this.buffer = "";
    this._resetStdoutDecoder();
    this.nextId = 1;
    this.pending.clear();
    this.pendingChildren.clear();
    this._resetOutbound();

    debugTrace("mcp.spawn.begin", {
      command: path.basename(python.command),
      args_prefix: python.argsPrefix,
    });
    const child = childProcess.spawn(python.command, [...python.argsPrefix, "-m", "aiworkhub.server"], {
      cwd: runtimeDir || root,
      env,
      stdio: ["pipe", "pipe", "pipe"],
      shell: false,
      windowsHide: true,
    });
    this.child = child;
    this.lifecycleChild = child;
    registerOwnedMcpChild(child, this);
    trackStableRuntimeChild(child, runtimeDir);
    child.once("exit", () => releaseStableRuntimeChild(child));
    // A failed spawn has no process to protect and may emit error without exit.
    child.once("error", () => { if (!child.pid) releaseStableRuntimeChild(child); });
    this.lifecyclePid = child.pid;
    debugTrace("mcp.spawn.end", { child_pid: child.pid || null });

    this._attachChildStreamErrorGuards(child);
    child.stdout.on("data", (chunk) => this._onStdout(child, chunk));
    child.stderr.on("data", (chunk) => {
      this.outputChannel.appendLine(`[mcp stderr] ${sanitizeStderrChunk(chunk)}`);
    });
    child.on("exit", (code, signal) => this._onExit(child, code, signal, null));
    child.on("error", (err) => this._onExit(child, null, null, err));

    try {
      await this._handshake();
    } catch (err) {
      if (this.child === child) {
        this.child = null;
        this.initialized = false;
      }
      this._failPendingForChild(child, err);
      this._terminateOwnedChild(child);
      throw err;
    }
    // NF-2026-02716: the interpreter that just launched this server is tried
    // first next time (globalStorage only; a repo's own venv is never kept).
    rememberWorkingPython(python);
  }

  _attachChildStreamErrorGuards(child) {
    for (const [name, stream] of [["stdin", child.stdin], ["stdout", child.stdout], ["stderr", child.stderr]]) {
      if (!stream || typeof stream.on !== "function") continue;
      stream.on("error", (err) => {
        if (!this._ownsChild(child) || this.intentionalStop) return;
        this.outputChannel.appendLine(`[mcp] child ${name} stream error: ${sanitizeErrorMessage(err)}`);
      });
    }
  }

  async _handshake() {
    this.handshakeServerVersion = null;
    let initializeResult;
    try {
      initializeResult = await this.request("initialize", {
        protocolVersion: MCP_PROTOCOL_VERSION,
        capabilities: {},
        clientInfo: { name: "aiworkhub-vscode", version: installedExtensionVersion() },
      }, MCP_INITIALIZE_TIMEOUT_MS);
    } catch (err) {
      throw new Error(`mcp_initialize_failed:${sanitizeErrorMessage(err)}`);
    }
    const handshakeVersion = initializeResult && initializeResult.serverInfo && initializeResult.serverInfo.version;
    if (typeof handshakeVersion === "string" && handshakeVersion.length > 0) {
      this.handshakeServerVersion = handshakeVersion;
    }
    this.notify("notifications/initialized", {});
    this.initialized = true;
    // Version/capability convergence is checked by _startWithVersionRepair()
    // immediately after this handshake returns and before callers treat the
    // child as ready. A mismatch triggers a bounded restart of only this
    // repo/window child, so users never need to manually kill stale runtimes.
    await this._assertRuntimeVersionBeforeServices();
    // Do not enqueue Dispatcher / Source Graph work here. On Windows the MCP
    // server can serialize those comparatively slow calls ahead of the first
    // dashboard snapshot, leaving the Webview stuck at "Connecting" even
    // though the handshake succeeded. The first successful snapshot starts
    // background convergence explicitly (see pushSnapshot* below).
  }


  async _assertRuntimeVersionBeforeServices() {
    const startedAt = Date.now();
    let tools;
    try {
      const listed = await this.request("tools/list", {});
      tools = Array.isArray(listed && listed.tools) ? listed.tools : [];
    } catch (err) {
      this.outputChannel.appendLine(
        `[mcp] preflight failed phase=tools_list error=${sanitizeErrorMessage(err)} duration_ms=${Date.now() - startedAt}`,
      );
      throw new Error(`mcp_tools_list_failed:${sanitizeErrorMessage(err)}`);
    }
    let runtimeVersion;
    if (this.handshakeServerVersion === EXPECTED_MCP_PACKAGE_VERSION) {
      runtimeVersion = this.handshakeServerVersion;
    } else {
      let health;
      try {
        health = extractToolResult(await this.request(
          "tools/call", { name: DASHBOARD_TOOLS.health, arguments: {} },
        ));
      } catch (err) {
        this.outputChannel.appendLine(
          `[mcp] preflight failed phase=dashboard_health error=${sanitizeErrorMessage(err)} duration_ms=${Date.now() - startedAt}`,
        );
        throw new Error(`mcp_dashboard_health_failed:${sanitizeErrorMessage(err)}`);
      }
      runtimeVersion = String((health && (health.server_version || health.version || health.package_version)) || "unavailable");
    }
    const names = new Set(tools.map((tool) => String((tool && tool.name) || "")));
    const missing = EXPECTED_DASHBOARD_TOOL_NAMES.filter((name) => !names.has(name));
    this.runtimePreflight = {
      matches: missing.length === 0 && runtimeVersion === EXPECTED_MCP_PACKAGE_VERSION,
      missing: [...missing],
      runtimeVersion,
    };
    if (missing.length) {
      throw new Error(`mcp_capability_mismatch_pre_service:${missing.join(",")}`);
    }
    if (runtimeVersion !== EXPECTED_MCP_PACKAGE_VERSION) {
      throw new Error(`mcp_version_mismatch_pre_service:${runtimeVersion}`);
    }
    this.outputChannel.appendLine(
      `[mcp] preflight completed version=${runtimeVersion} tools=${tools.length} duration_ms=${Date.now() - startedAt}`,
    );
  }

  async _callToolRaw(name, args, timeoutMs = MCP_REQUEST_TIMEOUT_MS) {
    return extractToolResult(await this.request("tools/call", { name, arguments: args || {} }, timeoutMs));
  }

  ensureDispatcherStarted(timeoutMs = 5000) {
    if (this.dispatcherEnsurePromise) return this.dispatcherEnsurePromise;
    const operation = this._callToolRaw(DISPATCHER_TOOLS.ensureStarted, {}, timeoutMs);
    this.dispatcherEnsurePromise = operation;
    operation.finally(() => {
      if (this.dispatcherEnsurePromise === operation) {
        this.dispatcherEnsurePromise = null;
      }
    }).catch(() => {});
    return operation;
  }

  // Resolves true only when BOTH services replied ok === true; false on a throw
  // or any other reply. It never rejects because of a service.
  _convergeBackgroundServices() {
    if (this.backgroundConvergencePromise) return this.backgroundConvergencePromise;
    const run = async () => {
      let dispatcherOk = false;
      let sourceGraphOk = false;
      try {
        const reply = await this.ensureDispatcherStarted(5000);
        dispatcherOk = Boolean(reply) && reply.ok === true;
      } catch (err) {
        this.outputChannel.appendLine(`[mcp] callback dispatcher background convergence failed: ${sanitizeErrorMessage(err)}`);
      }
      try {
        const reply = await this._callToolRaw(SOURCE_GRAPH_DAEMON_TOOLS.ensureStarted, {}, 5000);
        sourceGraphOk = Boolean(reply) && reply.ok === true;
      } catch (err) {
        this.outputChannel.appendLine(`[mcp] source graph background convergence failed: ${sanitizeErrorMessage(err)}`);
      }
      return dispatcherOk && sourceGraphOk;
    };
    const operation = run();
    this.backgroundConvergencePromise = operation;
    operation.catch((err) => {
      this.outputChannel.appendLine(`[mcp] background service convergence failed: ${sanitizeErrorMessage(err)}`);
    }).finally(() => {
      if (this.backgroundConvergencePromise === operation) {
        this.backgroundConvergencePromise = null;
      }
    });
    return operation;
  }

  _onStdout(emittingChild, chunk) {
    if (emittingChild !== this.child || !this._ownsChild(emittingChild)) return;
    this.buffer += this.stdoutDecoder.write(chunk);
    if (Buffer.byteLength(this.buffer, "utf8") > MCP_MAX_LINE_BYTES) {
      this.outputChannel.appendLine("[mcp] unterminated stdout exceeded the response-size cap -- restarting");
      this._failPending(new Error("mcp_response_too_large"));
      this.stop({ restart: true });
      this.ensureStarted().catch((err) => {
        this.outputChannel.appendLine(`[mcp] restart after oversize failed: ${err.message}`);
      });
      return;
    }
    let newlineIndex;
    while ((newlineIndex = this.buffer.indexOf("\n")) !== -1) {
      const line = this.buffer.slice(0, newlineIndex);
      this.buffer = this.buffer.slice(newlineIndex + 1);
      if (!line.trim()) {
        continue;
      }
      if (Buffer.byteLength(line, "utf8") > MCP_MAX_LINE_BYTES) {
        this.outputChannel.appendLine("[mcp] dropped one oversized response line");
        continue;
      }
      this._onMessage(emittingChild, line);
    }
  }

  _onMessage(emittingChild, line) {
    let message;
    try {
      message = JSON.parse(line);
    } catch (_err) {
      return;
    }
    if (!message || typeof message !== "object" || message.id === undefined || message.id === null) {
      return;
    }
    const pending = this.pending.get(message.id);
    debugTrace("mcp.response.received", {
      child_pid: emittingChild && emittingChild.pid,
      id: message.id,
      line_bytes: Buffer.byteLength(line, "utf8"),
      has_error: Boolean(message.error),
      pending: Boolean(pending),
    });
    if (!pending || this.pendingChildren.get(message.id) !== emittingChild) {
      return;
    }
    this.pending.delete(message.id);
    this.pendingChildren.delete(message.id);
    clearPendingRequestTimer(pending);
    if (message.error) {
      if (this._hadValidResponse && isPoisonedInvalidParamsError(message.error)) {
        this._consecutiveInvalidParams += 1;
        if (this._consecutiveInvalidParams >= MCP_POISONED_TRANSPORT_THRESHOLD) {
          this._notePoisonedTransport(emittingChild);
        }
      } else {
        this._consecutiveInvalidParams = 0;
      }
      pending.reject(new Error((message.error && message.error.message) || "mcp_error"));
    } else {
      this._hadValidResponse = true;
      this._consecutiveInvalidParams = 0;
      pending.resolve(message.result);
    }
  }

  _notePoisonedTransport(child) {
    if (!this._ownsChild(child) || this._poisonReplacementInFlight) return;
    this._poisonReplacementInFlight = true;
    this._consecutiveInvalidParams = 0;
    this.outputChannel.appendLine(
      `[mcp] poisoned exact-child transport -- reloadless replacement pid=${this.lifecyclePid || 0}`,
    );
    Promise.resolve()
      .then(() => this.replaceForExplicitRecovery())
      .catch((err) => {
        this.outputChannel.appendLine(
          `[mcp] poisoned-transport replacement failed: ${sanitizeErrorMessage(err)}`,
        );
      })
      .finally(() => { this._poisonReplacementInFlight = false; });
  }

  _onExit(exitedChild, code, signal, spawnError) {
    debugTrace("mcp.child.exit", {
      child_pid: exitedChild && exitedChild.pid,
      code,
      signal,
      intentional: this.intentionalStop,
      ...debugErrorFields(spawnError),
    });
    // An intentionally replaced child can emit its exit after the new MCP
    // singleton has already started. Ignore that stale event so it cannot
    // tear down the replacement or consume the bounded restart budget.
    if (this.child !== exitedChild) {
      return;
    }
    this.child = null;
    this._clearLifecycleOwnership(exitedChild);
    this.buffer = "";
    this._resetStdoutDecoder();
    this.initialized = false;
    this.runtimePreflight = null;
    this.dispatcherEnsurePromise = null;
    this.backgroundConvergencePromise = null;
    this._hadValidResponse = false;
    this._consecutiveInvalidParams = 0;
    const failure = spawnError || new Error(`mcp_child_exited code=${code} signal=${signal}`);
    this._failPendingForChild(exitedChild, failure);

    // B916: when a Windows child exits non-zero, include the interpreter
    // preflight diagnostic (if any) so the user can see WHY the selected
    // Python failed -- bounded, sanitised, never secrets or paths.
    if (code !== 0 && this._lastPythonResult && this._lastPythonResult.preflightDiagnostic) {
      this.outputChannel.appendLine(this._lastPythonResult.preflightDiagnostic);
    }

    if (this.intentionalStop) {
      return;
    }
    this._scheduleAutomaticRecovery("child_exit", failure);
  }

  _scheduleAutomaticRecovery(category, error) {
    const state = this.recovery;
    if (state.open || state.inProgress) return;
    state.category = category;
    state.reason = sanitizeErrorMessage(error);
    if (state.attempts >= state.maxAttempts) {
      state.open = true;
      return;
    }
    const delay = MCP_RECOVERY_BACKOFF_MS[state.attempts];
    state.attempts += 1;
    state.inProgress = true;
    this.recoveryTimer = setTimeout(() => {
      this.recoveryTimer = null;
      this.ensureStarted().then(() => {
        state.open = false;
        state.reason = "";
      }).catch((restartErr) => {
        state.reason = sanitizeErrorMessage(restartErr);
        if (state.attempts >= state.maxAttempts) state.open = true;
        else this._scheduleAutomaticRecovery(category, restartErr);
      }).finally(() => {
        state.inProgress = false;
        if (!state.open && !this.running) this._scheduleAutomaticRecovery(category, state.reason);
      });
    }, delay);
    if (this.recoveryTimer && typeof this.recoveryTimer.unref === "function") {
      this.recoveryTimer.unref();
    }
  }

  _failPending(err) {
    for (const pending of this.pending.values()) {
      clearPendingRequestTimer(pending);
      pending.reject(err);
    }
    this.pending.clear();
    this.pendingChildren.clear();
  }

  _failPendingForChild(child, err) {
    for (const [id, pendingChild] of this.pendingChildren.entries()) {
      if (pendingChild !== child) {
        continue;
      }
      const pending = this.pending.get(id);
      if (pending) {
        clearPendingRequestTimer(pending);
        pending.reject(err);
        this.pending.delete(id);
      }
      this.pendingChildren.delete(id);
    }
  }

  _resetOutbound() {
    this._outbound = [];
    this._outboundWriting = false;
    this._outboundEpoch += 1;
  }

  _resetStdoutDecoder() {
    // Flush and discard an unfinished frame before another child can own the
    // stream. A partial UTF-8 sequence must never be joined to a new child.
    if (this.stdoutDecoder) this.stdoutDecoder.end();
    this.stdoutDecoder = new StringDecoder("utf8");
  }

  _enqueueWrite(child, payload, callback, request = null) {
    this._outbound.push({
      child,
      payload,
      callback: typeof callback === "function" ? callback : null,
      // Request frames carry their id and pending record; notify() frames
      // carry none and are always written.
      request: request && request.record ? request : null,
    });
    this._drainOutbound();
  }

  _drainOutbound() {
    if (this._outboundWriting) return;
    while (this._outbound.length > 0) {
      const frame = this._outbound.shift();
      if (frame.child !== this.child) continue;
      // NF-2026-02223: a request that already timed out (or was failed) while
      // queued behind a slow write must never reach the child: the server
      // would spend time on work nobody awaits any more.
      if (frame.request && this.pending.get(frame.request.id) !== frame.request.record) {
        debugTrace("mcp.request.dropped_unwritten", {
          child_pid: frame.child && frame.child.pid,
          id: frame.request.id,
          method: frame.request.method,
          tool: frame.request.tool,
        });
        continue;
      }
      this._outboundWriting = true;
      const epoch = this._outboundEpoch;
      let settled = false;
      const done = (err) => {
        if (settled) return;
        settled = true;
        if (epoch !== this._outboundEpoch) return;
        this._outboundWriting = false;
        if (frame.callback) {
          try { frame.callback(err || null); } catch (_err) { /* caller-owned */ }
        }
        this._drainOutbound();
      };
      const stream = frame.child && frame.child.stdin;
      if (!stream || typeof stream.write !== "function") {
        done(new Error("mcp_stdin_unavailable"));
        return;
      }
      try {
        stream.write(frame.payload, done);
      } catch (err) {
        done(err);
      }
      return;
    }
  }

  request(method, params, timeoutMs = MCP_REQUEST_TIMEOUT_MS) {
    if (!this.child) {
      return Promise.reject(new Error("mcp_not_running"));
    }
    if (this.pending.size >= MCP_MAX_PENDING_REQUESTS) {
      return Promise.reject(new Error("mcp_too_many_pending_requests"));
    }
    const id = this.nextId;
    this.nextId += 1;
    const requestChild = this.child;
    const payload = `${JSON.stringify({ jsonrpc: "2.0", id, method, params: params || {} })}\n`;
    const tool = method === "tools/call" ? String((params && params.name) || "") : "";
    debugTrace("mcp.request.begin", {
      child_pid: requestChild.pid,
      id,
      method,
      tool,
      timeout_ms: timeoutMs,
      payload_bytes: Buffer.byteLength(payload, "utf8"),
    });
    return new Promise((resolve, reject) => {
      // NF-2026-02223: after a host stall Node runs expired timers before it
      // reads stdout, so a reply already in the pipe would lose to its own
      // timeout. A timer that fires more than MCP_TIMER_LAG_TOLERANCE_MS late
      // waits one grace plus one setImmediate (at least one poll phase) and
      // rejects only if the request is still unanswered. `record.timer` /
      // `record.immediate` always hold the CURRENT handle so every settle
      // path clears the right one.
      let settled = false;
      const record = {
        resolve: (value) => { settled = true; resolve(value); },
        reject: (err) => { settled = true; reject(err); },
        timer: null,
        immediate: null,
        method,
        tool,
      };
      const dueAt = Date.now() + timeoutMs;
      const owned = () => this.pending.get(id) === record;
      const rejectTimeout = (lagMs) => {
        if (settled) return;
        record.timer = null;
        record.immediate = null;
        if (owned()) {
          this.pending.delete(id);
          this.pendingChildren.delete(id);
        }
        if (this.child === requestChild && !this.initialized) {
          this.child = null;
          this._terminateOwnedChild(requestChild);
        }
        debugTrace("mcp.request.timeout", { child_pid: requestChild.pid, id, method, tool, lag_ms: lagMs });
        const error = new Error("mcp_request_timeout");
        error.mcpDiagnostics = {
          phase: "request_wait",
          request_id: id,
          method,
          tool,
          child_pid: requestChild.pid || 0,
          timeout_ms: timeoutMs,
          lag_ms: lagMs,
        };
        record.reject(error);
      };
      record.timer = setTimeout(() => {
        record.timer = null;
        if (settled) return;
        const lagMs = Math.max(0, Date.now() - dueAt);
        if (lagMs <= MCP_TIMER_LAG_TOLERANCE_MS || !owned()) {
          rejectTimeout(lagMs);
          return;
        }
        debugTrace("mcp.request.timeout_deferred", { child_pid: requestChild.pid, id, method, tool, lag_ms: lagMs });
        record.timer = setTimeout(() => {
          record.timer = null;
          if (settled) return;
          record.immediate = setImmediate(() => {
            record.immediate = null;
            rejectTimeout(lagMs);
          });
        }, MCP_TIMER_LAG_GRACE_MS);
      }, timeoutMs);
      this.pending.set(id, record);
      this.pendingChildren.set(id, requestChild);
      this._enqueueWrite(requestChild, payload, (err) => {
        if (err) {
          if (owned()) {
            this.pending.delete(id);
            this.pendingChildren.delete(id);
          }
          clearPendingRequestTimer(record);
          debugTrace("mcp.request.write_error", {
            child_pid: requestChild.pid,
            id,
            method,
            tool,
            ...debugErrorFields(err),
          });
          record.reject(err);
        } else {
          debugTrace("mcp.request.written", { child_pid: requestChild.pid, id, method, tool });
        }
      }, { id, record, method, tool });
    });
  }

  notify(method, params) {
    if (!this.child) {
      return;
    }
    const payload = `${JSON.stringify({ jsonrpc: "2.0", method, params: params || {} })}\n`;
    this._enqueueWrite(this.child, payload, () => {});
  }

  async callTool(name, args, timeoutMs = MCP_REQUEST_TIMEOUT_MS) {
    const startedAt = Date.now();
    try {
      await this.ensureStarted();
      const result = extractToolResult(
        await this.request("tools/call", { name, arguments: args || {} }, timeoutMs),
      );
      const status = result && result.ok === false
        ? `failed error=${sanitizeErrorMessage(result.message || result.error || "tool_reported_failure")}`
        : `completed ok=${result && result.ok === true ? "true" : "unspecified"}`;
      this.outputChannel.appendLine(`[mcp] tool=${name} ${status} duration_ms=${Date.now() - startedAt}`);
      return result;
    } catch (err) {
      this.outputChannel.appendLine(
        `[mcp] tool=${name} failed error=${sanitizeErrorMessage(err)} duration_ms=${Date.now() - startedAt}`,
      );
      throw err;
    }
  }

  async listTools() {
    await this.ensureStarted();
    const result = await this.request("tools/list", {});
    return Array.isArray(result && result.tools) ? result.tools : [];
  }

  stop({ restart = false } = {}) {
    this._clearRecoveryTimer();
    this.intentionalStop = !restart;
    // NF-2026-02113: a terminal stop fences every startup already past
    // ensureStarted(): it must not spawn a server after its owner let go.
    // The doomed start keeps running until it observes the new epoch; drop
    // its promise now so a later ensureStarted() begins a fresh start instead
    // of joining one that will reject with mcp_stopped_during_startup.
    if (!restart) {
      this._stopEpoch += 1;
      this.startingPromise = null;
    }
    const child = this.lifecycleChild;
    this.child = null;
    this.initialized = false;
    this.runtimePreflight = null;
    this.dispatcherEnsurePromise = null;
    this.backgroundConvergencePromise = null;
    this.buffer = "";
    this._resetStdoutDecoder();
    this._resetOutbound();
    this._failPendingForChild(child, new Error(restart ? "mcp_restarting" : "mcp_stopped"));
    this._terminateOwnedChild(child);
  }

  // Best-effort service shutdown followed by exact-object child termination.
  async stopDispatcherThenTerminate({ restart = false, timeoutMs = MCP_REQUEST_TIMEOUT_MS } = {}) {
    this._clearRecoveryTimer();
    const ownedChild = this.lifecycleChild;
    this.intentionalStop = !restart;
    if (this.running && this.initialized && this.child === ownedChild) {
      try {
        await this.request(
          "tools/call",
          { name: DISPATCHER_TOOLS.stop, arguments: {} },
          timeoutMs,
        );
      } catch (_err) {
        // Best-effort -- proceed to terminate the child regardless.
      }
      try {
        await this.request(
          "tools/call",
          { name: SOURCE_GRAPH_DAEMON_TOOLS.stop, arguments: {} },
          timeoutMs,
        );
      } catch (_err) {
        // Best-effort -- proceed to terminate the child regardless.
      }
    }
    this.stop({ restart });
  }

  // B893: the ONE reloadless repair path. A detected runtime version or
  // capability mismatch is fixed in place -- one bounded restart of THIS
  // repository's own child, spawned with the exact same
  // repositoryRoot/repositoryIdentity/claimEpisode this client was
  // constructed with (see getMcpClient/_start) -- never a different
  // repository, never a host-global runtime, never a manual "Developer:
  // Reload Window" instruction. Bounded by MCP_MAX_RUNTIME_REPAIR_ATTEMPTS
  // so a persistently broken runtime degrades visibly instead of respawning
  // forever; the caller (pushRuntimeInfo) resets the budget once a
  // subsequent health check reports a genuine match.
  async attemptRuntimeRepair(reason) {
    if (this.runtimeRepairAttempts >= MCP_MAX_RUNTIME_REPAIR_ATTEMPTS) {
      return { attempted: false, repaired: false, reason: "runtime_repair_budget_exhausted" };
    }
    this.runtimeRepairAttempts += 1;
    this.outputChannel.appendLine(`[mcp] runtime mismatch (${reason}) -- attempting one bounded child restart`);
    this.stop({ restart: true });
    try {
      await this.ensureStarted();
    } catch (err) {
      return { attempted: true, repaired: false, reason: sanitizeErrorMessage(err) };
    }
    return { attempted: true, repaired: true, reason };
  }
}

let outputChannel = null;
let mcpClient = null;
let activeRepoIdentity = null;
let sidebarView = null;
let panel = null;
let extensionContext = null;
let activeRepoLabel = "No repository";
let activeClaimEpisode = `episode_${crypto.randomBytes(12).toString("hex")}`;
// The extension-local directory the bundled aiworkhub Python package lives
// under (see vscode-extension/test/package-vsix.js). Set once in activate()
// from context.extensionUri, which VS Code resolves to this extension's own
// install location -- on the remote/workspace host for Remote-SSH, since
// this extension's extensionKind is "workspace". Never derived from the
// selected repository, an editable install, or a fixed host path.
let extensionRuntimeDir = null;
let vscodeLmBridgeHost = null;
let stableRuntimeInfo = null;
const stableRuntimeLeases = new Map();
let runtimeRetentionCache = null;
let runtimeRetentionScanPromise = null;
let runtimeRetentionEpoch = 0;

function retireUnusedStableRuntimeLeases() {
  for (const [generationRoot, record] of stableRuntimeLeases) {
    if (generationRoot === (stableRuntimeInfo && stableRuntimeInfo.generationRoot) || record.children.size) continue;
    clearInterval(record.timer);
    record.lease.dispose();
    stableRuntimeLeases.delete(generationRoot);
  }
}

function stopStableRuntimeLease() {
  stableRuntimeInfo = null;
  retireUnusedStableRuntimeLeases();
}

function startStableRuntimeLease(runtimeInfo) {
  if (runtimeInfo && runtimeInfo.storageRoot && runtimeInfo.generationRoot
      && !stableRuntimeLeases.has(runtimeInfo.generationRoot)) {
    const lease = runtimeRetention.acquireLease({
      generationRoot: runtimeInfo.generationRoot,
      windowId: WINDOW_SCOPE_ID,
      pid: process.pid,
    });
    const timer = setInterval(() => {
      try {
        lease.heartbeat();
      } catch (err) {
        if (outputChannel) outputChannel.appendLine(`[runtime] lease heartbeat failed: ${sanitizeErrorMessage(err)}`);
      }
    }, 2 * 60 * 1000);
    if (typeof timer.unref === "function") timer.unref();
    stableRuntimeLeases.set(runtimeInfo.generationRoot, { lease, timer, children: new Set() });
  }
  stableRuntimeInfo = runtimeInfo;
  invalidateRuntimeRetentionCache();
  retireUnusedStableRuntimeLeases();
}

function trackStableRuntimeChild(child, runtimeDir) {
  if (!stableRuntimeInfo || stableRuntimeInfo.runtimeDir !== runtimeDir) return;
  const record = stableRuntimeLeases.get(stableRuntimeInfo.generationRoot);
  if (record) record.children.add(child);
}

function releaseStableRuntimeChild(child) {
  for (const record of stableRuntimeLeases.values()) record.children.delete(child);
  retireUnusedStableRuntimeLeases();
}

function runtimeRetentionUnavailable() {
  return { ok: false, error: "runtime_global_storage_unavailable", candidates: [], quarantine_batches: [] };
}

function invalidateRuntimeRetentionCache() {
  runtimeRetentionCache = null;
  // A scan that started before a quarantine/restore/purge describes the old
  // tree: its result is still returned to whoever awaits it, never cached,
  // and the next snapshot starts its own scan instead of joining it.
  runtimeRetentionEpoch += 1;
  runtimeRetentionScanPromise = null;
}

// NF-2026-02223: the retention scan walks every runtime generation and must
// never run on the extension-host thread. scanAsync runs it in a worker; the
// result -- or a named failure -- is cached for RUNTIME_RETENTION_CACHE_MS
// counted from the moment the scan finished.
function scanRuntimeRetentionOffThread() {
  const storageRoot = stableRuntimeInfo.storageRoot;
  const epoch = runtimeRetentionEpoch;
  let started;
  try {
    // Started synchronously so a second caller in the same tick joins it.
    started = Promise.resolve(runtimeRetention.scanAsync({ storageRoot, nowMs: Date.now() }));
  } catch (err) {
    started = Promise.reject(err);
  }
  return started
    .catch((err) => ({ ok: false, error: sanitizeErrorMessage(err), candidates: [], quarantine_batches: [] }))
    .then((payload) => {
      if (epoch === runtimeRetentionEpoch && stableRuntimeInfo && stableRuntimeInfo.storageRoot === storageRoot) {
        runtimeRetentionCache = { cached_at: Date.now(), payload };
      }
      return payload;
    });
}

// Generations accumulate with no unattended cleanup, so each activation schedules
// one autoPrune, at least 60 s after activation, unref'd and cleared on dispose.
// It runs on a worker thread (NF-2026-02223), logs to the output channel, shows
// no modal and no prompt. The manual Runtime Cache button is unchanged.
const RUNTIME_AUTO_PRUNE_DELAY_MS = 60 * 1000;

function scheduleRuntimeAutoPrune(context, stableRuntime) {
  const storageRoot = stableRuntime && stableRuntime.storageRoot;
  if (!storageRoot) return;
  const timer = setTimeout(() => {
    runRuntimeAutoPrune(storageRoot);
  }, RUNTIME_AUTO_PRUNE_DELAY_MS);
  if (typeof timer.unref === "function") timer.unref();
  context.subscriptions.push({ dispose: () => clearTimeout(timer) });
}

async function runRuntimeAutoPrune(storageRoot) {
  try {
    const result = await runtimeRetention.autoPruneAsync({ storageRoot, nowMs: Date.now() });
    outputChannel.appendLine(
      `[runtime] auto-prune: quarantined ${Number(result.quarantined || 0)} generation(s), purged ${Number(result.purged_batches || 0)} expired batch(es) (${Number(result.purged_bytes || 0)} bytes), ${result.errors.length} error(s)`,
    );
    for (const message of result.errors) {
      outputChannel.appendLine(`[runtime] auto-prune error: ${message}`);
    }
  } catch (err) {
    outputChannel.appendLine(`[runtime] auto-prune failed: ${sanitizeErrorMessage(err)}`);
  } finally {
    invalidateRuntimeRetentionCache();
  }
}

function startRuntimeRetentionScan() {
  if (runtimeRetentionScanPromise) return runtimeRetentionScanPromise;
  const run = scanRuntimeRetentionOffThread().finally(() => {
    if (runtimeRetentionScanPromise === run) runtimeRetentionScanPromise = null;
  });
  runtimeRetentionScanPromise = run;
  return run;
}

// Never scans on the host thread: returns the last cached payload (undefined
// before the first background scan finishes) and starts at most one
// background scan when the cache is missing or stale.
function runtimeRetentionSnapshot() {
  if (!stableRuntimeInfo || !stableRuntimeInfo.storageRoot) return runtimeRetentionUnavailable();
  const cache = runtimeRetentionCache;
  if (!cache || Date.now() - cache.cached_at >= RUNTIME_RETENTION_CACHE_MS) {
    startRuntimeRetentionScan();
  }
  return cache ? cache.payload : undefined;
}

// Snapshot posts omit the field until a payload exists, so the Webview keeps
// the runtime-storage section hidden instead of rendering an empty one.
function runtimeRetentionSnapshotFields() {
  const payload = runtimeRetentionSnapshot();
  return payload === undefined ? {} : { extension_runtime_storage: payload };
}

// An explicit cleanup needs a preview that is fresh now: await one dedicated
// off-thread scan instead of serving the cache.
async function refreshRuntimeRetentionSnapshot() {
  if (!stableRuntimeInfo || !stableRuntimeInfo.storageRoot) return runtimeRetentionUnavailable();
  return scanRuntimeRetentionOffThread();
}

let hostStallProbeTimer = null;

// One unref'd interval measures how late it fires. A tick at least
// HOST_STALL_REPORT_MS late writes one host.event_loop.stall line with the
// process CPU spent since the previous tick; healthy ticks write nothing.
// ponytail: cpu close to stall_ms means JS ran in this host (ours or another
// extension), cpu near 0 means the host thread was blocked or starved.
function startHostStallProbe() {
  stopHostStallProbe();
  let dueAt = Date.now() + HOST_STALL_PROBE_INTERVAL_MS;
  let lastCpu = process.cpuUsage();
  hostStallProbeTimer = setInterval(() => {
    const now = Date.now();
    const cpu = process.cpuUsage();
    const stallMs = now - dueAt;
    if (stallMs >= HOST_STALL_REPORT_MS) {
      debugTrace("host.event_loop.stall", {
        stall_ms: stallMs,
        cpu_user_ms: Math.round((cpu.user - lastCpu.user) / 1000),
        cpu_system_ms: Math.round((cpu.system - lastCpu.system) / 1000),
      });
    }
    lastCpu = cpu;
    dueAt = now + HOST_STALL_PROBE_INTERVAL_MS;
  }, HOST_STALL_PROBE_INTERVAL_MS);
  if (typeof hostStallProbeTimer.unref === "function") hostStallProbeTimer.unref();
}

function stopHostStallProbe() {
  if (hostStallProbeTimer) clearInterval(hostStallProbeTimer);
  hostStallProbeTimer = null;
}

function vscodeLmBridgeRoot() {
  const override = String(process.env.AIWORKHUB_VSCODE_LM_BRIDGE_ROOT || "").trim();
  return path.resolve(override || path.join(os.homedir(), ".aiworkhub", "vscode_lm_bridge"));
}

function atomicWriteOwnerJson(filePath, payload) {
  const parent = path.dirname(filePath);
  fs.mkdirSync(parent, { recursive: true, mode: 0o700 });
  try { fs.chmodSync(parent, 0o700); } catch (_err) { /* Windows/filesystem */ }
  const nonce = crypto.randomBytes(6).toString("hex");
  const tmp = path.join(parent, `.${path.basename(filePath)}.${process.pid}.${Date.now()}.${nonce}.tmp`);
  try {
    fs.writeFileSync(tmp, `${JSON.stringify(payload, null, 2)}\n`, {
      encoding: "utf8",
      flag: "wx",
      mode: 0o600,
    });
    // The temp file must already be owner-private when rename publishes it.
    // A chmod only after rename leaves a real read-side TOCTOU window.
    try { fs.chmodSync(tmp, 0o600); } catch (_err) { /* Windows/filesystem */ }
    fs.renameSync(tmp, filePath);
    try { fs.chmodSync(filePath, 0o600); } catch (_err) { /* Windows/filesystem */ }
  } catch (err) {
    try {
      fs.unlinkSync(tmp);
    } catch (_cleanupErr) {
      // Best-effort cleanup; preserve the original filesystem failure.
    }
    throw err;
  }
}

function vscodeLmModelFields(model) {
  return [model && model.id, model && model.family, model && model.name, model && model.vendor, model && model.version]
    .filter((value) => typeof value === "string" && value.trim())
    .map((value) => value.trim());
}

function isCallableVscodeLmProvider(model) {
  // `copilotcli` and the first-party `claude-code` extension contribute
  // internal agent/picker entries to model
  // discovery, but those entries return empty streams when invoked through
  // the public VS Code Language Model API. The latter was verified with a
  // stream-first live canary: both text and tool-part populations were zero.
  // Copilot also contributes
  // `copilot-utility*` picker entries whose display name mirrors the selected
  // model but whose request metadata has no tokenizer. Calling one through
  // sendRequest fails with `Unknown tokenizer: undefined`. The public
  // Copilot provider uses vendor=`copilot` with a concrete model id/family;
  // custom endpoints such as GLM use their own vendor.
  const id = normalizedVscodeLmModelName(model && model.id);
  const family = normalizedVscodeLmModelName(model && model.family);
  const vendor = normalizedVscodeLmModelName(model && model.vendor);
  return Boolean(
    model &&
    typeof model === "object" &&
    vendor !== "copilotcli" &&
    vendor !== "claude-code" &&
    !id.startsWith("copilot-utility") &&
    !family.startsWith("copilot-utility")
  );
}

function normalizedVscodeLmModelName(value) {
  return String(value || "").toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, "");
}

// Built once from the deep-frozen supported names and aliases. Normalized key ->
// canonical name, in supported-model order; a key is set only if absent, so the
// first supported entry to claim it wins, as the former per-call find() did.
const VSCODE_LM_CANONICAL_BY_NORMALIZED = new Map();
for (const name of VSCODE_LM_SUPPORTED_MODELS) {
  for (const key of [name, ...(VSCODE_LM_MODEL_ALIASES[name] || [])]) {
    const normalizedKey = normalizedVscodeLmModelName(key);
    if (!VSCODE_LM_CANONICAL_BY_NORMALIZED.has(normalizedKey)) {
      VSCODE_LM_CANONICAL_BY_NORMALIZED.set(normalizedKey, name);
    }
  }
}

// Discovery is the ONLY source of the callable model catalog. Given the raw
// vscode.lm.selectChatModels result, exclude the measured non-callable
// providers (isCallableVscodeLmProvider) and surface every remaining model
// id/family that passes the requested-name regex. No hardcoded list of model
// names participates: a model newly exposed by the endpoint appears the moment
// VS Code reports it, so the published catalog and the config populated from it
// stay truthful without a hand edit.
function vscodeLmDiscoverCallableNames(models) {
  const seen = new Set();
  const names = [];
  for (const model of Array.isArray(models) ? models : []) {
    if (!isCallableVscodeLmProvider(model)) continue;
    for (const value of [model && model.id, model && model.family]) {
      if (typeof value !== "string") continue;
      const name = value.trim();
      if (name && VSCODE_LM_REQUESTED_MODEL_RE.test(name) && !seen.has(name)) {
        seen.add(name);
        names.push(name);
      }
    }
  }
  return names.slice(0, 128);
}

function canonicalVscodeLmModelName(value) {
  const normalized = normalizedVscodeLmModelName(value);
  const known = VSCODE_LM_CANONICAL_BY_NORMALIZED.get(normalized);
  if (known) return known;
  const raw = String(value || "").trim();
  return VSCODE_LM_REQUESTED_MODEL_RE.test(raw) ? raw : "";
}

function isVscodeLanguageModel(model, requestedModel) {
  const requestedCanonical = canonicalVscodeLmModelName(requestedModel);
  if (!requestedCanonical) return false;
  return vscodeLmModelFields(model).some((value) =>
    canonicalVscodeLmModelName(value) === requestedCanonical
  );
}

function vscodeLmModelSelectionRank(model, requestedModel) {
  const requestedCanonical = canonicalVscodeLmModelName(requestedModel);
  if (!requestedCanonical) return Number.MAX_SAFE_INTEGER;
  const requested = normalizedVscodeLmModelName(requestedCanonical);
  // Stable provider identities outrank mutable display names. This prevents
  // an internal picker named after the requested model from beating the real
  // model entry merely because its id sorts first alphabetically.
  const fields = [
    [model && model.id, 0],
    [model && model.family, 10],
    [model && model.name, 20],
    [model && model.version, 30],
    [model && model.vendor, 40],
  ];
  let best = Number.MAX_SAFE_INTEGER;
  for (const [value, base] of fields) {
    if (typeof value !== "string" || !value.trim()) continue;
    if (normalizedVscodeLmModelName(value) === requested) best = Math.min(best, base);
    else if (canonicalVscodeLmModelName(value) === requestedCanonical) best = Math.min(best, base + 1);
  }
  return best;
}

function selectVscodeLanguageModel(models, requestedModel) {
  const requestedCanonical = canonicalVscodeLmModelName(requestedModel);
  if (!requestedCanonical) return null;
  const matches = (Array.isArray(models) ? models : []).filter(
    (model) => isCallableVscodeLmProvider(model) && isVscodeLanguageModel(model, requestedCanonical),
  );
  return matches.sort((left, right) => {
    const leftRank = vscodeLmModelSelectionRank(left, requestedCanonical);
    const rightRank = vscodeLmModelSelectionRank(right, requestedCanonical);
    return leftRank - rightRank || String(left.id || "").localeCompare(String(right.id || ""));
  })[0] || null;
}

function vscodeLmAccessState(model) {
  try {
    const accessInformation = vscode.lm && vscode.lm.accessInformation;
    if (!accessInformation || typeof accessInformation.canSendRequest !== "function") return "unknown";
    const allowed = accessInformation.canSendRequest(model);
    if (allowed === true) return "granted";
    if (allowed === false) return "not_granted";
  } catch (_err) {
    // A contributed provider may disappear between discovery and the access
    // check. Treat that as unknown and let the bounded user-gesture path
    // produce the authoritative sendRequest error.
  }
  return "unknown";
}

// NF-2026-00678: bounds of the per-host-session consent cache.
const VSCODE_LM_SESSION_PERMISSION_MAX_ENTRIES = 64;
const VSCODE_LM_SESSION_PERMISSION_DECLINE_RETRY_MS = 10 * 60 * 1000;

function vscodeLmPermissionStorageKey(model) {
  const identity = [model && model.vendor, model && model.id, model && model.family]
    .map((value) => String(value || "").trim().toLowerCase())
    .join("\u0000");
  return `aiworkhub.vscodeLmWorkerPermission.v2.${crypto.createHash("sha256").update(identity).digest("hex").slice(0, 24)}`;
}

function isGlm52LanguageModel(model) { return isVscodeLanguageModel(model, VSCODE_LM_MODEL); }
function selectGlm52LanguageModel(models) { return selectVscodeLanguageModel(models, VSCODE_LM_MODEL); }

function ownerOnlyRegularFile(filePath, maxBytes = VSCODE_LM_MAX_REQUEST_BYTES) {
  try {
    const stat = fs.lstatSync(filePath);
    if (!stat.isFile() || stat.isSymbolicLink() || stat.size > maxBytes) return false;
    if (process.platform !== "win32") {
      if ((stat.mode & 0o077) !== 0) return false;
      if (typeof process.getuid === "function" && stat.uid !== process.getuid()) return false;
    }
    return true;
  } catch (_err) {
    return false;
  }
}

function vscodeLmRequestPathFromClaim(claimPath) {
  const suffix = `.claim-${WINDOW_SCOPE_ID}`;
  const resolvedClaim = path.resolve(String(claimPath || ""));
  if (!resolvedClaim.endsWith(suffix)) throw new Error("vscode_lm_claim_path_invalid");
  const requestPath = resolvedClaim.slice(0, -suffix.length);
  if (!requestPath.endsWith(".json") ||
      !VSCODE_LM_REQUEST_ID_RE.test(path.basename(requestPath, ".json"))) {
    throw new Error("vscode_lm_claim_path_invalid");
  }
  return requestPath;
}

function vscodeLmRequestClaimableByThisWindow(requestPath) {
  try {
    if (!ownerOnlyRegularFile(requestPath)) return true;
    const payload = JSON.parse(fs.readFileSync(requestPath, "utf8"));
    const targetWindowId = String(payload && payload.target_window_id || "").trim();
    // Missing is retained only for backwards-compatible request fixtures and
    // requests published by an older coordinator during a rolling upgrade.
    return !targetWindowId || targetWindowId === WINDOW_SCOPE_ID;
  } catch (_err) {
    // Let one host claim malformed input so processClaim can emit the existing
    // bounded validation error instead of leaving poison work queued forever.
    return true;
  }
}

function readVscodeLmCancelDecision(request, retryState = null) {
  const identity = (metadata) => [
    ...(process.platform === "win32" ? [] : [String(metadata.dev)]),
    String(metadata.ino), String(metadata.size),
  ].join(":");
  const snapshotIdentity = (metadata) => [identity(metadata), String(metadata.mtimeNs)].join(":");
  const validateMetadata = (metadata) => {
    if (!metadata.isFile() || metadata.isSymbolicLink() || metadata.size > BigInt(VSCODE_LM_MAX_REQUEST_BYTES) ||
        (process.platform !== "win32" && ((metadata.mode & 0o077n) !== 0n ||
          (typeof process.getuid === "function" && metadata.uid !== BigInt(process.getuid()))))) {
      throw new Error("vscode_lm_cancel_decision_not_owner_only");
    }
  };
  let initialMetadata;
  try {
    initialMetadata = fs.lstatSync(request.cancelPath, { bigint: true });
  } catch (err) {
    if (err && err.code === "ENOENT") return null;
    throw err;
  }
  validateMetadata(initialMetadata);
  let flags = fs.constants.O_RDONLY;
  if (typeof fs.constants.O_NOFOLLOW === "number") flags |= fs.constants.O_NOFOLLOW;
  let fd;
  try {
    fd = fs.openSync(request.cancelPath, flags);
  } catch (err) {
    if (err && err.code === "ENOENT") return null;
    throw err;
  }
  try {
    const openedMetadata = fs.fstatSync(fd, { bigint: true });
    validateMetadata(openedMetadata);
    if (snapshotIdentity(openedMetadata) !== snapshotIdentity(initialMetadata)) throw new Error("vscode_lm_cancel_decision_identity_changed");
    const raw = fs.readFileSync(fd, "utf8");
    const validatedMetadata = fs.fstatSync(fd, { bigint: true });
    validateMetadata(validatedMetadata);
    if (snapshotIdentity(validatedMetadata) !== snapshotIdentity(openedMetadata)) throw new Error("vscode_lm_cancel_decision_identity_changed");
    const pathMetadata = fs.lstatSync(request.cancelPath, { bigint: true });
    validateMetadata(pathMetadata);
    if (snapshotIdentity(pathMetadata) !== snapshotIdentity(validatedMetadata)) throw new Error("vscode_lm_cancel_decision_identity_changed");
    let receipt;
    try {
      receipt = JSON.parse(raw);
    } catch (_err) {
      if (retryState && typeof retryState === "object") {
        retryState.invalidReads = Number(retryState.invalidReads || 0) + 1;
        if (retryState.invalidReads < VSCODE_LM_CANCEL_INVALID_READ_LIMIT) {
          return { action: "pending" };
        }
      }
      throw new Error("vscode_lm_cancel_decision_persistent_invalid_json");
    }
    if (!receipt || receipt.schema_id !== VSCODE_LM_RESPONSE_SCHEMA ||
        receipt.request_id !== request.requestId || receipt.repo_id !== request.repo_id) {
      throw new Error("vscode_lm_cancel_decision_identity_mismatch");
    }
    const decision = receipt.decision;
    if (!decision || !["cancel", "response"].includes(decision.action) ||
        decision.cancel_token !== request.cancelToken) {
      throw new Error("vscode_lm_cancel_decision_contract_mismatch");
    }
    if (decision.action === "cancel" && receipt.error !== "vscode_lm_request_cancelled") {
      throw new Error("vscode_lm_cancel_decision_contract_mismatch");
    }
    if (retryState && typeof retryState === "object") retryState.invalidReads = 0;
    return { action: decision.action, receipt };
  } finally {
    fs.closeSync(fd);
  }
}

function vscodeLmCancelPayload(request, repoId, reason = "host_cancelled") {
  return {
    schema_id: VSCODE_LM_RESPONSE_SCHEMA,
    request_id: request.requestId,
    repo_id: repoId,
    model: {},
    text: "",
    error: "vscode_lm_request_cancelled",
    diagnostics: { phase: "cancelled", action: "cancel", reason: String(reason).slice(0, 120) },
    decision: { action: "cancel", cancel_token: request.cancelToken },
    completed_at: new Date().toISOString(),
  };
}

function atomicWriteOwnerJsonExclusive(filePath, payload) {
  const parent = path.dirname(filePath);
  fs.mkdirSync(parent, { recursive: true, mode: 0o700 });
  const encoded = Buffer.from(`${JSON.stringify(payload, null, 2)}\n`, "utf8");
  if (encoded.length > VSCODE_LM_MAX_REQUEST_BYTES) throw new Error("vscode_lm_response_too_large");
  const nonce = crypto.randomBytes(8).toString("hex");
  const tempPath = path.join(parent, `.${path.basename(filePath)}.${process.pid}.${nonce}.tmp`);
  try {
    fs.writeFileSync(tempPath, encoded, { flag: "wx", mode: 0o600 });
    try { fs.chmodSync(tempPath, 0o600); } catch (_err) { /* Windows/filesystem */ }
    const fd = fs.openSync(tempPath, fs.constants.O_RDWR);
    try { fs.fsyncSync(fd); } finally { fs.closeSync(fd); }
    fs.linkSync(tempPath, filePath);
    return true;
  } catch (err) {
    if (err && err.code === "EEXIST") return false;
    throw err;
  } finally {
    try { fs.unlinkSync(tempPath); } catch (_err) { /* exact temp only */ }
  }
}

const VSCODE_LM_ACTIVITY_MAX_BYTES = 1024 * 1024;
const VSCODE_LM_ACTIVITY_PREVIEW_BYTES = 4096;

// NF1275: recognized credential coverage, not a claim to detect arbitrary secrets.
// This is request-owned activity, NEVER raw params in a global debug/lifecycle trace.
function vscodeLmActivityRedactText(value) {
  const text = String(value).replace(/\b(?:Bearer|Basic)\s+[^\s"']+/gi, "Bearer [redacted]")
    .replace(/\bsk-[A-Za-z0-9_-]{8,}\b/g, "[redacted]")
    .replace(/([A-Za-z][A-Za-z0-9+.-]*:\/\/)[^/\s@]+@/g, "$1[redacted]@")
    .replace(/(--(?:authorization|api[_-]?key|token|secret|password|credential|cookie)(?:\s+|=))(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[^\s]+)/gi, "$1[redacted]")
    .replace(/((?:authorization|api[_-]?key|token|secret|password|credential|cookie|prompt|model_context)[\w-]*["']?\s*[:=]\s*)(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[^\s&,}]+)/gi, "$1[redacted]");
  return Buffer.from(text, "utf8").toString("utf8");
}

function vscodeLmActivityPreview(value) {
  let truncated = false, visited = 0;
  const seen = new Set();
  const redact = (item, depth = 0) => {
    if (++visited > 256 || depth > 8) { truncated = true; return "[truncated]"; }
    if (typeof item === "string") {
      if (/^\s*[\[{]/.test(item)) {
        try { return redact(JSON.parse(item), depth + 1); } catch (_err) { /* non-JSON tool text */ }
      }
      // Redaction is superlinear on long unbroken runs; text past twice the preview budget is never shown.
      if (item.length > 2 * VSCODE_LM_ACTIVITY_PREVIEW_BYTES) { truncated = true; item = item.slice(0, 2 * VSCODE_LM_ACTIVITY_PREVIEW_BYTES); }
      return vscodeLmActivityRedactText(item);
    }
    if (!item || typeof item !== "object") return item;
    if (seen.has(item)) { truncated = true; return "[circular]"; }
    seen.add(item);
    const entries = Array.isArray(item) ? item : Object.keys(item);
    if (entries.length > 40) truncated = true;
    const result = Array.isArray(item)
      ? item.slice(0, 40).map(child => redact(child, depth + 1))
      : Object.fromEntries(entries.slice(0, 40).map(key => [key,
        TOOL_INPUT_SECRET_KEY_PATTERN.test(key) || /prompt|model_context/i.test(key)
          ? "[redacted]" : redact(item[key], depth + 1)]));
    seen.delete(item);
    return result;
  };
  let text = typeof value === "string" ? redact(value) : JSON.stringify(redact(value));
  if (typeof text !== "string") text = JSON.stringify(text) || "";
  const bytes = Buffer.from(text, "utf8");
  text = bytes.toString("utf8"); // Normalize short previews too, before JSON serialization.
  if (bytes.length > VSCODE_LM_ACTIVITY_PREVIEW_BYTES) {
    truncated = true;
    // Decode only complete UTF-8 codepoints; never split a surrogate/codepoint.
    let end = VSCODE_LM_ACTIVITY_PREVIEW_BYTES;
    while (end && (bytes[end] & 0xc0) === 0x80) end -= 1;
    text = bytes.subarray(0, end).toString("utf8");
  }
  return { text, truncated };
}

function createVscodeLmActivityJournal(request) {
  const home = path.resolve(request.workspaceHome);
  const file = path.join(home, ".aiworkhub_vscode_lm_activity.jsonl");
  if (request.activity_path !== undefined && path.resolve(String(request.activity_path)) !== file) {
    throw new Error("vscode_lm_activity_path_invalid");
  }
  if (path.basename(home) !== "home" || path.basename(path.dirname(home)) !== request.requestId ||
      !VSCODE_LM_REQUEST_ID_RE.test(request.requestId)) throw new Error("vscode_lm_activity_path_identity_invalid");
  if (request.activity_capture !== true) return { record() {}, recordText() {}, finish() {}, status: () => "unknown" };
  let sequence = 0, bytes = 0, dropped = 0, ended = false, failed = false, identity = null;
  let pendingKind = null, pendingText = "", pendingStarted = null;
  const status = () => failed ? "unavailable" : dropped ? "limited" : "available";
  const samePath = (left, right) => process.platform === "win32"
    ? path.resolve(left).toLowerCase() === path.resolve(right).toLowerCase() : path.resolve(left) === path.resolve(right);
  const metadataSafe = metadata => metadata.isFile() && !metadata.isSymbolicLink() && metadata.nlink === 1n &&
    (process.platform === "win32" || ((metadata.mode & 0o077n) === 0n &&
      (typeof process.getuid !== "function" || metadata.uid === BigInt(process.getuid()))));
  // Windows named and opened snapshots expose different dev values (NF1270); inode is stable.
  const key = metadata => (process.platform === "win32" ? "" : String(metadata.dev) + ":") + String(metadata.ino);
  // The AppContainer lane denies realpath of some ancestors (EPERM/EACCES); fall back to the resolved path
  // there, the same way vscode-extension/test/isolated-test-env.js does.
  const realpathOrResolved = value => {
    try { return fs.realpathSync.native(value); } catch (error) {
      if (!error || (error.code !== "EPERM" && error.code !== "EACCES")) throw error;
      return path.resolve(value);
    }
  };
  const append = fields => {
    // No mkdir/chmod of host directories; only this already-owned request home.
    for (let ancestor = home; ; ancestor = path.dirname(ancestor)) {
      let meta;
      try { meta = fs.lstatSync(ancestor); } catch (error) {
        // ponytail: host runs inspect all ancestors; the sandbox lane denies lstat of the drive root, so stop there.
        if (ancestor !== home && error && (error.code === "EPERM" || error.code === "EACCES")) break;
        throw error;
      }
      if (meta.isSymbolicLink() || !samePath(realpathOrResolved(ancestor), ancestor)) throw new Error("vscode_lm_activity_path_escape");
      if (path.dirname(ancestor) === ancestor) break;
    }
    const parent = fs.lstatSync(home, { bigint: true });
    if (!parent.isDirectory() || (process.platform !== "win32" && ((parent.mode & 0o077n) ||
        (typeof process.getuid === "function" && parent.uid !== BigInt(process.getuid()))))) throw new Error("vscode_lm_activity_owner_invalid");
    const row = Buffer.from(JSON.stringify({
      schema_id:"aiworkhub.vscode_lm.activity.v1", request_id:request.requestId, repo_id:request.repo_id,
      sequence:sequence + 1, updated_at:new Date().toISOString(), ...fields,
    }) + "\n", "utf8");
    if (bytes + row.length > VSCODE_LM_ACTIVITY_MAX_BYTES) throw new Error("vscode_lm_activity_journal_limit");
    let flags = fs.constants.O_WRONLY | fs.constants.O_APPEND;
    if (typeof fs.constants.O_NOFOLLOW === "number") flags |= fs.constants.O_NOFOLLOW;
    if (identity === null) flags |= fs.constants.O_CREAT | fs.constants.O_EXCL;
    else {
      const named = fs.lstatSync(file, { bigint: true });
      if (!metadataSafe(named) || key(named) !== identity || named.size !== BigInt(bytes)) throw new Error("vscode_lm_activity_identity_changed");
    }
    const fd = fs.openSync(file, flags, 0o600);
    try {
      const opened = fs.fstatSync(fd, { bigint: true }), named = fs.lstatSync(file, { bigint: true });
      const parentNow = fs.lstatSync(home, { bigint: true });
      if (parentNow.isSymbolicLink() || key(parentNow) !== key(parent) ||
          !samePath(realpathOrResolved(home), home) || !samePath(realpathOrResolved(file), file)) {
        throw new Error("vscode_lm_activity_path_escape");
      }
      if (!metadataSafe(opened) || !metadataSafe(named) || key(opened) !== key(named) ||
          (identity !== null && key(opened) !== identity) || opened.size !== BigInt(bytes)) throw new Error("vscode_lm_activity_identity_changed");
      // Ordered, synchronous single-request append: no per-event thread/race or snapshot overwrite.
      let written = 0;
      while (written < row.length) {
        const count = fs.writeSync(fd, row, written, row.length - written);
        if (count <= 0) throw new Error("vscode_lm_activity_short_write");
        written += count;
      }
      fs.fsyncSync(fd);
      identity = key(opened); bytes += row.length; sequence += 1;
    } finally { fs.closeSync(fd); }
  };
  const marker = end => ({kind:"status", capture_status:status(), dropped_events:dropped, capture_end:end,
    redaction_coverage:"recognized credential keys/assignments, bearer/API tokens, URL credentials; arbitrary secrets unknown"});
  const flushTextRow = () => {
    if (ended || failed || pendingKind === null) return;
    if (bytes > VSCODE_LM_ACTIVITY_MAX_BYTES - 16 * 1024) { dropped += 1; pendingKind = null; pendingText = ""; pendingStarted = null; return; }
    try {
      const preview = vscodeLmActivityPreview(pendingText);
      const kind = pendingKind;
      pendingKind = null; pendingText = ""; pendingStarted = null;
      append({kind, text: preview.text, preview_truncated: preview.truncated});
    } catch (_err) { failed = true; }
  };
  try { append(marker(false)); } catch (_err) { failed = true; }
  return {
    status,
    record(toolName, details = {}) {
      if (ended || failed) return;
      // Reserve the final loss/status row rather than silently dropping its evidence.
      if (bytes > VSCODE_LM_ACTIVITY_MAX_BYTES - 16 * 1024) { dropped += 1; return; }
      flushTextRow();
      if (ended || failed) return;
      try {
        const input = details.tool_input === undefined ? null : vscodeLmActivityPreview(details.tool_input);
        const output = details.tool_result === undefined ? null : vscodeLmActivityPreview(details.tool_result);
        append({kind:"tool", call_id:Buffer.from(vscodeLmActivityRedactText(details.call_id || "").slice(0,200), "utf8").toString("utf8"),
          tool_name:Buffer.from(vscodeLmActivityRedactText(toolName || "").slice(0,200), "utf8").toString("utf8"),
          tool_transport:["native","emulated"].includes(details.activity_transport) ? details.activity_transport : "unknown",
          tool_state:["started","completed","failed"].includes(details.tool_state) ? details.tool_state : "started",
          elapsed_ms:Math.max(0,Math.min(Math.floor(Number(details.elapsed_ms) || 0),86_400_000)),
          error_code:vscodeLmActivityRedactText(details.error_code || "").slice(0,256),
          ...(input ? {input_preview:input.text} : {}), ...(output ? {output_preview:output.text} : {}),
          preview_truncated:Boolean(input && input.truncated || output && output.truncated)});
      } catch (_err) { failed = true; }
    },
    recordText(kind, text) {
      if (ended || failed || (kind !== "assistant_text" && kind !== "reasoning")) return;
      const piece = typeof text === "string" ? text : Array.isArray(text) ? text.join("") : "";
      if (!piece) return;
      if (pendingKind !== kind) flushTextRow();
      if (ended || failed) return;
      // Reserve the final loss/status row rather than silently dropping its evidence.
      if (bytes > VSCODE_LM_ACTIVITY_MAX_BYTES - 16 * 1024) { dropped += 1; return; }
      if (pendingKind === null) { pendingKind = kind; pendingText = ""; pendingStarted = Date.now(); }
      pendingText += piece;
      if (Date.now() - pendingStarted >= 1500 ||
          pendingText.length >= VSCODE_LM_ACTIVITY_PREVIEW_BYTES) {
        flushTextRow();
      }
    },
    finish() {
      if (ended) return;
      flushTextRow();
      ended = true;
      if (!failed) { try { append(marker(true)); } catch (_err) { failed = true; } }
    },
  };
}

function validateVscodeLmRequest(payload, repoInfo, expectedRequestPath = null) {
  if (!payload || typeof payload !== "object" || payload.schema_id !== VSCODE_LM_REQUEST_SCHEMA) {
    throw new Error("vscode_lm_request_schema_mismatch");
  }
  const requestId = String(payload.request_id || "");
  if (!VSCODE_LM_REQUEST_ID_RE.test(requestId)) throw new Error("vscode_lm_request_id_invalid");
  if (!repoInfo || payload.repo_id !== repoInfo.repoId) throw new Error("vscode_lm_repo_id_mismatch");
  const targetWindowId = String(payload.target_window_id || "").trim();
  if (targetWindowId && !/^window_[A-Za-z0-9_-]{1,64}$/.test(targetWindowId)) {
    throw new Error("vscode_lm_target_window_id_invalid");
  }
  if (targetWindowId && targetWindowId !== WINDOW_SCOPE_ID) {
    throw new Error("vscode_lm_target_window_mismatch");
  }
  if (canonicalRepositoryRoot(String(payload.repo_root || "")) !== canonicalRepositoryRoot(repoInfo.root)) {
    throw new Error("vscode_lm_repo_root_mismatch");
  }
  const requestedModel = canonicalVscodeLmModelName(payload.model);
  if (!requestedModel) {
    throw new Error("vscode_lm_model_mismatch");
  }
  if (typeof payload.prompt !== "string" || !payload.prompt.trim()) throw new Error("vscode_lm_prompt_missing");
  const requestKind = String(payload.request_kind || "worker");
  if (!["worker", "quality_review"].includes(requestKind)) {
    throw new Error("vscode_lm_request_kind_invalid");
  }
  const workspacePath = path.resolve(String(payload.workspace_path || ""));
  const workspaceHome = path.resolve(String(payload.workspace_home || ""));
  const responsePath = path.resolve(String(payload.response_path || ""));
  const progressPath = payload.progress_path
    ? path.resolve(String(payload.progress_path))
    : path.join(workspaceHome, ".aiworkhub_vscode_lm_progress.json");
  if (path.basename(workspacePath) !== "worktree" || path.basename(workspaceHome) !== "home") {
    throw new Error("vscode_lm_workspace_shape_invalid");
  }
  if (path.dirname(workspacePath) !== path.dirname(workspaceHome) || path.basename(path.dirname(workspacePath)) !== requestId) {
    throw new Error("vscode_lm_workspace_request_mismatch");
  }
  if (responsePath !== path.join(workspaceHome, ".aiworkhub_vscode_lm_response.json")) {
    throw new Error("vscode_lm_response_path_invalid");
  }
  if (progressPath !== path.join(workspaceHome, ".aiworkhub_vscode_lm_progress.json")) {
    throw new Error("vscode_lm_progress_path_invalid");
  }
  let cancelPath = null;
  let cancelToken = "";
  if (expectedRequestPath !== null || payload.cancel_path !== undefined || payload.cancel_token !== undefined) {
    cancelPath = path.resolve(String(payload.cancel_path || ""));
    cancelToken = String(payload.cancel_token || "");
    if (!/^[a-f0-9]{64}$/.test(cancelToken)) throw new Error("vscode_lm_cancel_token_invalid");
    if (expectedRequestPath !== null && cancelPath !== responsePath) {
      throw new Error("vscode_lm_cancel_path_invalid");
    }
  }
  const allowedWrites = payload.allowed_writes;
  if (!Array.isArray(allowedWrites) || allowedWrites.some((value) => typeof value !== "string" || value.length > 512)) {
    throw new Error("vscode_lm_allowed_writes_invalid");
  }
  const initialSourceGraphRequest = payload.initial_source_graph_request;
  if (initialSourceGraphRequest !== null && initialSourceGraphRequest !== undefined) {
    if (!initialSourceGraphRequest || typeof initialSourceGraphRequest !== "object" || Array.isArray(initialSourceGraphRequest)) {
      throw new Error("vscode_lm_initial_source_graph_request_invalid");
    }
    const permittedKeys = new Set(["mode", "query", "budget", "target", "bundle_type", "workflow_stage"]);
    if (Object.keys(initialSourceGraphRequest).some((key) => !permittedKeys.has(key)) ||
        !["focus", "slice", "context", "file", "function", "class", "body", "bodygrep", "impact", "trace", "deps", "bundle", "tags", "hotspots", "coverage", "churn", "reviewqueue", "ownership", "testmap", "calls", "symbols", "bottlenecks", "auditmap", "complexity", "stats", "summarize", "pipeline", "todo", "leaks", "nullrisks", "rawptrs", "casts", "crashes", "looprisks", "deadmethods", "duplicates", "gaps"].includes(initialSourceGraphRequest.mode) ||
        typeof initialSourceGraphRequest.query !== "string" || !initialSourceGraphRequest.query.trim() ||
        initialSourceGraphRequest.query.length > 512 ||
        !["orientation", "implementation", "validation", "review", "rework", "unspecified"].includes(initialSourceGraphRequest.workflow_stage || "orientation")) {
      throw new Error("vscode_lm_initial_source_graph_request_invalid");
    }
  }
  const initialSourceGraphResult = payload.initial_source_graph_result;
  if (initialSourceGraphResult !== null && initialSourceGraphResult !== undefined) {
    if (!initialSourceGraphRequest || !initialSourceGraphResult ||
        typeof initialSourceGraphResult !== "object" || Array.isArray(initialSourceGraphResult) ||
        initialSourceGraphResult.ok !== true) {
      throw new Error("vscode_lm_initial_source_graph_result_invalid");
    }
  }
  const deadline = Date.parse(String(payload.deadline || ""));
  if (!Number.isFinite(deadline) || deadline <= Date.now()) throw new Error("vscode_lm_request_expired");
  return { ...payload, request_kind: requestKind, model: requestedModel, requestId, workspacePath, workspaceHome, responsePath, progressPath, cancelPath, cancelToken, allowedWrites };
}

const VSCODE_LM_PRIVATE_TOOLS = Object.freeze([
  {
    name: "aiworkhub_manager_source_graph_query",
    description: "Mandatory repository-bound Source Graph query. Use instead of grep, rg, find, tree, or broad file reads.",
    inputSchema: {
      type: "object",
      additionalProperties: false,
      required: ["mode", "query"],
      properties: {
        mode: { type: "string", enum: ["focus", "slice", "context", "file", "function", "class", "body", "bodygrep", "impact", "trace", "deps", "bundle", "tags", "hotspots", "coverage", "churn", "reviewqueue", "ownership", "testmap", "calls", "symbols", "bottlenecks", "auditmap", "complexity", "stats", "summarize", "pipeline", "todo", "leaks", "nullrisks", "rawptrs", "casts", "crashes", "looprisks", "deadmethods", "duplicates", "gaps"] },
        query: { type: "string", minLength: 1, maxLength: 512 },
        budget: { type: "integer", minimum: 8, maximum: 160 },
        target: { type: ["string", "null"], maxLength: 256 },
        bundle_type: { type: "string", enum: ["bugfix", "feature", "refactor", "audit", "optimize", "explore"] },
        workflow_stage: { type: "string", enum: ["orientation", "implementation", "validation", "review", "rework", "unspecified"] },
      },
    },
  },
  {
    name: "aiworkhub_worker_source_graph_query",
    description: "Mandatory repository-bound Source Graph query. Use instead of grep, rg, find, tree, or broad file reads.",
    inputSchema: {
      type: "object",
      additionalProperties: false,
      required: ["mode", "query"],
      properties: {
        mode: { type: "string", enum: ["focus", "slice", "context", "file", "function", "class", "body", "bodygrep", "impact", "trace", "deps", "bundle", "tags", "hotspots", "coverage", "churn", "reviewqueue", "ownership", "testmap", "calls", "symbols", "bottlenecks", "auditmap", "complexity", "stats", "summarize", "pipeline", "todo", "leaks", "nullrisks", "rawptrs", "casts", "crashes", "looprisks", "deadmethods", "duplicates", "gaps"] },
        query: { type: "string", minLength: 1, maxLength: 512 },
        budget: { type: "integer", minimum: 8, maximum: 160 },
        target: { type: ["string", "null"], maxLength: 256 },
        bundle_type: { type: "string", enum: ["bugfix", "feature", "refactor", "audit", "optimize", "explore"] },
        workflow_stage: { type: "string", enum: ["orientation", "implementation", "validation", "review", "rework", "unspecified"] },
      },
    },
  },
  {
    name: "aiworkhub_manager_semantic_edit_prepare",
    description: "Bind one Source Graph-selected line range in the isolated worktree. Returns only that old fragment plus full-file/fragment hashes for replacement-only output.",
    inputSchema: {
      type: "object",
      additionalProperties: false,
      required: ["file_path", "start_line", "end_line"],
      properties: {
        file_path: { type: "string", minLength: 1, maxLength: 512 },
        start_line: { type: "integer", minimum: 1 },
        end_line: { type: "integer", minimum: 1 },
      },
    },
  },
  {
    name: "aiworkhub_worker_semantic_edit_prepare",
    description: "Worker editor: bind one Source Graph-selected line range. Do not use the manager semantic-edit tools.",
    inputSchema: {
      type: "object",
      additionalProperties: false,
      required: ["file_path", "start_line", "end_line"],
      properties: {
        file_path: { type: "string", minLength: 1, maxLength: 512 },
        start_line: { type: "integer", minimum: 1 },
        end_line: { type: "integer", minimum: 1 },
        include_fragment: { type: "boolean" },
      },
    },
  },
  {
    name: "aiworkhub_worker_semantic_edit_apply",
    description: "Worker editor: apply replacement-only code to one prepared target.",
    inputSchema: {
      type: "object",
      additionalProperties: false,
      required: ["target_id", "new", "idempotency_key"],
      properties: {
        target_id: { type: "string", minLength: 1, maxLength: 128 },
        new: { type: "string" },
        idempotency_key: { type: "string", minLength: 1, maxLength: 256 },
      },
    },
  },
  {
    name: VSCODE_LM_STAGE_EDIT_TOOL,
    description: "Stage one small hash-bound line replacement or one complete new file. The bridge validates and retains it; no workspace write occurs until the final envelope is accepted.",
    inputSchema: {
      type: "object",
      oneOf: [
        {
          type: "object",
          additionalProperties: false,
          required: ["operation", "file_path", "start_line", "end_line", "expected_first_line", "expected_last_line", "new"],
          properties: {
            operation: { const: "replace_range" },
            file_path: { type: "string", minLength: 1, maxLength: 512 },
            start_line: { type: "integer", minimum: 1 },
            end_line: { type: "integer", minimum: 1 },
            expected_first_line: { type: "string" },
            expected_last_line: { type: "string" },
            new: { type: "string" },
            preserve_trailing_newline: { type: "boolean" },
          },
        },
        {
          type: "object",
          additionalProperties: false,
          required: ["operation", "file_path", "content"],
          properties: {
            operation: { const: "create" },
            file_path: { type: "string", minLength: 1, maxLength: 512 },
            content: { type: "string" },
          },
        },
      ],
    },
  },
  {
    name: VSCODE_LM_FINALIZE_EDIT_TOOL,
    description: "Finalize all previously staged edits with a short truthful summary. The bridge assembles the full edit envelope offline; do not resend staged code.",
    inputSchema: {
      type: "object",
      additionalProperties: false,
      required: ["summary"],
      properties: {
        summary: { type: "string", minLength: 1, maxLength: 2048 },
      },
    },
  },
  {
    name: "aiworkhub_manager_session_current_state",
    description: "Recover bounded current project session state before non-trivial assumptions.",
    inputSchema: { type: "object", additionalProperties: false, properties: { topic: { type: "string", maxLength: 128 }, limit: { type: "integer", minimum: 1, maximum: 20 } } },
  },
  {
    name: "aiworkhub_worker_session_current_state",
    description: "Recover bounded current project session state before non-trivial assumptions.",
    inputSchema: { type: "object", additionalProperties: false, properties: { topic: { type: "string", maxLength: 128 }, limit: { type: "integer", minimum: 1, maximum: 20 } } },
  },
  {
    name: "aiworkhub_manager_ai_memory_search",
    description: "Search durable repository AI Memory for task-specific decisions and lessons.",
    inputSchema: { type: "object", additionalProperties: false, required: ["query"], properties: { query: { type: "string", minLength: 1, maxLength: 512 }, limit: { type: "integer", minimum: 1, maximum: 20 } } },
  },
  {
    name: "aiworkhub_worker_ai_memory_search",
    description: "Search durable repository AI Memory for task-specific decisions and lessons.",
    inputSchema: { type: "object", additionalProperties: false, required: ["query"], properties: { query: { type: "string", minLength: 1, maxLength: 512 }, limit: { type: "integer", minimum: 1, maximum: 20 } } },
  },
  {
    name: "aiworkhub_manager_kb_search",
    description: "Search authoritative repository knowledge-base contracts and documentation.",
    inputSchema: { type: "object", additionalProperties: false, required: ["query"], properties: { query: { type: "string", minLength: 1, maxLength: 512 }, limit: { type: "integer", minimum: 1, maximum: 20 } } },
  },
  {
    name: "aiworkhub_worker_kb_search",
    description: "Search authoritative repository knowledge-base contracts and documentation.",
    inputSchema: { type: "object", additionalProperties: false, required: ["query"], properties: { query: { type: "string", minLength: 1, maxLength: 512 }, limit: { type: "integer", minimum: 1, maximum: 20 } } },
  },
  {
    name: "aiworkhub_manager_kb_get",
    description: "Fetch one exact authoritative KB entry after search.",
    inputSchema: { type: "object", additionalProperties: false, required: ["key"], properties: { key: { type: "string", minLength: 1, maxLength: 256 } } },
  },
  {
    name: "aiworkhub_worker_kb_get",
    description: "Fetch one exact authoritative KB entry after search.",
    inputSchema: { type: "object", additionalProperties: false, required: ["key"], properties: { key: { type: "string", minLength: 1, maxLength: 256 } } },
  },
  {
    name: "aiworkhub_manager_kb_related",
    description: "Fetch bounded related authoritative KB entries.",
    inputSchema: { type: "object", additionalProperties: false, required: ["key"], properties: { key: { type: "string", minLength: 1, maxLength: 256 } } },
  },
  {
    name: "aiworkhub_worker_kb_related",
    description: "Fetch bounded related authoritative KB entries.",
    inputSchema: { type: "object", additionalProperties: false, required: ["key"], properties: { key: { type: "string", minLength: 1, maxLength: 256 } } },
  },
  {
    name: "aiworkhub_manager_session_write_intent",
    description: "Propose a bounded Session event for explicit verified-manager disposition; never writes canonical context directly.",
    inputSchema: {
      type: "object", additionalProperties: false,
      required: ["action", "content", "idempotency_key", "provenance"],
      properties: {
        action: { type: "string", enum: ["start", "event", "checkpoint", "state", "handoff", "close"] },
        content: { type: "string", minLength: 1, maxLength: 32768 },
        idempotency_key: { type: "string", minLength: 8, maxLength: 192 },
        provenance: { type: "string", minLength: 1, maxLength: 2048 },
      },
    },
  },
  {
    name: "aiworkhub_worker_session_write_intent",
    description: "Propose a bounded Session event for explicit verified-manager disposition; never writes canonical context directly.",
    inputSchema: {
      type: "object", additionalProperties: false,
      required: ["action", "content", "idempotency_key", "provenance"],
      properties: {
        action: { type: "string", enum: ["start", "event", "checkpoint", "state", "handoff", "close"] },
        content: { type: "string", minLength: 1, maxLength: 32768 },
        idempotency_key: { type: "string", minLength: 8, maxLength: 192 },
        provenance: { type: "string", minLength: 1, maxLength: 2048 },
      },
    },
  },
  {
    name: "aiworkhub_manager_ai_memory_write_intent",
    description: "Propose a bounded AI Memory mutation for explicit verified-manager disposition.",
    inputSchema: {
      type: "object", additionalProperties: false,
      required: ["action", "key", "idempotency_key", "provenance"],
      properties: {
        action: { type: "string", enum: ["remember", "update", "supersede", "archive"] },
        key: { type: "string", minLength: 1, maxLength: 256 },
        value: { type: "string", maxLength: 32768 },
        tags: { type: "string", maxLength: 1024 },
        scope: { type: "string", maxLength: 64 },
        idempotency_key: { type: "string", minLength: 8, maxLength: 192 },
        provenance: { type: "string", minLength: 1, maxLength: 2048 },
      },
    },
  },
  {
    name: "aiworkhub_worker_ai_memory_write_intent",
    description: "Propose a bounded AI Memory mutation for explicit verified-manager disposition.",
    inputSchema: {
      type: "object", additionalProperties: false,
      required: ["action", "key", "idempotency_key", "provenance"],
      properties: {
        action: { type: "string", enum: ["remember", "update", "supersede", "archive"] },
        key: { type: "string", minLength: 1, maxLength: 256 },
        value: { type: "string", maxLength: 32768 },
        tags: { type: "string", maxLength: 1024 },
        scope: { type: "string", maxLength: 64 },
        idempotency_key: { type: "string", minLength: 8, maxLength: 192 },
        provenance: { type: "string", minLength: 1, maxLength: 2048 },
      },
    },
  },
  {
    name: "aiworkhub_manager_kb_write_intent",
    description: "Propose a bounded KB mutation for explicit verified-manager disposition.",
    inputSchema: {
      type: "object", additionalProperties: false,
      required: ["action", "key", "idempotency_key", "provenance"],
      properties: {
        action: { type: "string", enum: ["upsert", "ingest", "supersede", "archive"] },
        key: { type: "string", minLength: 1, maxLength: 256 },
        title: { type: "string", maxLength: 1024 },
        body: { type: "string", maxLength: 32768 },
        category: { type: "string", maxLength: 128 },
        tags: { type: "string", maxLength: 1024 },
        source_refs: { type: "string", maxLength: 2048 },
        replacement_key: { type: "string", maxLength: 256 },
        idempotency_key: { type: "string", minLength: 8, maxLength: 192 },
        provenance: { type: "string", minLength: 1, maxLength: 2048 },
      },
    },
  },
  {
    name: "aiworkhub_worker_kb_write_intent",
    description: "Propose a bounded KB mutation for explicit verified-manager disposition.",
    inputSchema: {
      type: "object", additionalProperties: false,
      required: ["action", "key", "idempotency_key", "provenance"],
      properties: {
        action: { type: "string", enum: ["upsert", "ingest", "supersede", "archive"] },
        key: { type: "string", minLength: 1, maxLength: 256 },
        title: { type: "string", maxLength: 1024 },
        body: { type: "string", maxLength: 32768 },
        category: { type: "string", maxLength: 128 },
        tags: { type: "string", maxLength: 1024 },
        source_refs: { type: "string", maxLength: 2048 },
        replacement_key: { type: "string", maxLength: 256 },
        idempotency_key: { type: "string", minLength: 8, maxLength: 192 },
        provenance: { type: "string", minLength: 1, maxLength: 2048 },
      },
    },
  },
  {
    name: "aiworkhub_worker_quality_review_submit",
    description: "Submit findings for the exact bounded anti-anchored packet.",
    inputSchema: {
      type: "object", additionalProperties: false,
      required: ["packet_sha256", "lens", "findings"],
      properties: {
        packet_sha256: { type: "string", pattern: "^[0-9a-f]{64}$" },
        lens: { type: "string", enum: ["correctness", "security", "code_quality"] },
        findings: {
          type: "array", maxItems: 50,
          items: {
            type: "object", additionalProperties: false,
            required: ["id", "severity", "summary", "evidence"],
            properties: {
              id: { type: "string", minLength: 1, maxLength: 200 },
              severity: { type: "string", enum: ["critical", "high", "medium", "low"] },
              summary: { type: "string", minLength: 1, maxLength: 2000 },
              evidence: { type: "string", minLength: 1, maxLength: 2000 },
            },
          },
        },
      },
    },
  },
]);

const VSCODE_LM_QUALITY_REVIEW_TOOL_NAMES = Object.freeze(new Set([
  "aiworkhub_worker_source_graph_query",
  "aiworkhub_worker_quality_review_submit",
]));

const VSCODE_LM_INTERNAL_ONLY_TOOL_NAMES = Object.freeze(new Set([
  "aiworkhub_manager_semantic_edit_prepare",
]));

// NF134 worker/manager tool authority boundary: worker-scoped tool names are
// exact `aiworkhub_worker_` prefixed aliases; manager-scoped use `aiworkhub_manager_`.
const VSCODE_LM_MANAGER_PREFIX = "aiworkhub_manager_";
const VSCODE_LM_WORKER_PREFIX = "aiworkhub_worker_";

function _vscodeLmToolScopedName(toolName, requestKind) {
  if (requestKind === "worker" || requestKind === "quality_review") {
    if (toolName.startsWith(VSCODE_LM_MANAGER_PREFIX) &&
        !toolName.startsWith(VSCODE_LM_MANAGER_PREFIX + "semantic_edit_")) {
      return VSCODE_LM_WORKER_PREFIX + toolName.slice(VSCODE_LM_MANAGER_PREFIX.length);
    }
  }
  return toolName;
}

function vscodeLmToolsForRequest(request, sourceGraphAcknowledged, stageOnly = false, recoveryTools = []) {
  const requestKind = request && request.request_kind ? String(request.request_kind) : "manager";
  const all = sourceGraphAcknowledged
    ? VSCODE_LM_PRIVATE_TOOLS
    : [VSCODE_LM_PRIVATE_TOOLS[0], VSCODE_LM_PRIVATE_TOOLS[1]];
  if (stageOnly) {
    return all.filter(tool => tool.name === VSCODE_LM_STAGE_EDIT_TOOL ||
      (requestKind === "worker" && recoveryTools.includes(tool.name)));
  }
  if (requestKind === "quality_review") {
    return all.filter((tool) => VSCODE_LM_QUALITY_REVIEW_TOOL_NAMES.has(tool.name));
  }
  // Worker routes: expose only worker-scoped MCP tools plus bridge-internal
  // stage/finalize (which are offline). Manager routes: expose manager-scoped.
  if (requestKind === "worker") {
    return all.filter((tool) => {
      const name = tool.name;
      if (name === VSCODE_LM_STAGE_EDIT_TOOL || name === VSCODE_LM_FINALIZE_EDIT_TOOL) return true;
      if (name === "aiworkhub_worker_quality_review_submit") return false;
      return name.startsWith(VSCODE_LM_WORKER_PREFIX);
    });
  }
  // Manager route: expose manager-scoped MCP tools plus bridge-internal tools.
  return all.filter((tool) => {
    const name = tool.name;
    if (name === VSCODE_LM_STAGE_EDIT_TOOL || name === VSCODE_LM_FINALIZE_EDIT_TOOL) return true;
    if (name === "aiworkhub_worker_quality_review_submit") return false;
    if (VSCODE_LM_INTERNAL_ONLY_TOOL_NAMES.has(name)) return false;
    return !name.startsWith(VSCODE_LM_WORKER_PREFIX) || name === "aiworkhub_worker_quality_review_submit";
  });
}

function completedQualityReviewResponse(request, toolName, result) {
  if (!request || request.request_kind !== "quality_review" ||
      toolName !== "aiworkhub_worker_quality_review_submit" ||
      !result || result.ok !== true || result.durable !== true ||
      typeof result.submission_id !== "string" || !/^[0-9a-f]{64}$/.test(result.submission_id)) {
    return null;
  }
  return JSON.stringify({
    schema_id: VSCODE_LM_EDIT_RESPONSE_SCHEMA,
    summary: `quality review submitted:${result.submission_id}`,
    edits: [],
    creates: [],
  });
}

function isQualityReviewSubmitTool(toolName) {
  return String(toolName || "") === "aiworkhub_worker_quality_review_submit";
}

function qualityReviewSubmitErrorMessage(err) {
  const message = sanitizeErrorMessage(err);
  if (!message || message === "mcp_unavailable" || message === "vscode_lm_mcp_unavailable") {
    return "vscode_lm_quality_review_submit_runtime_unavailable";
  }
  return message;
}

function normalizeQualityReviewSubmitResult(toolName, result) {
  if (!isQualityReviewSubmitTool(toolName) || !result || result.ok === true) return result;
  const errText = String(result.error || result.reason || result.message || "");
  if (!errText || errText === "mcp_unavailable" || errText === "vscode_lm_mcp_unavailable") {
    return { ...result, ok: false, error: "vscode_lm_quality_review_submit_runtime_unavailable" };
  }
  return result;
}

function qualityReviewSubmitIncomplete(request, toolName, result) {
  return Boolean(
    request && request.request_kind === "quality_review" &&
    isQualityReviewSubmitTool(toolName) &&
    completedQualityReviewResponse(request, toolName, result) === null,
  );
}

function languageModelTextPart(value) {
  return typeof vscode.LanguageModelTextPart === "function" ? new vscode.LanguageModelTextPart(String(value)) : { value: String(value) };
}

function languageModelResponseText(part) {
  if (typeof part === "string") return part;
  if (!part || typeof part.value !== "string") return "";
  const isText = typeof vscode.LanguageModelTextPart === "function"
    ? part instanceof vscode.LanguageModelTextPart
    : part.constructor === Object;
  return isText ? part.value : "";
}

function vscodeLmThinkingPartText(part) {
  if (typeof vscode.LanguageModelThinkingPart !== "function" || !(part instanceof vscode.LanguageModelThinkingPart)) return "";
  const value = part && part.value;
  if (typeof value === "string") return value;
  if (Array.isArray(value)) return value.join("");
  return "";
}

function languageModelToolResultPart(callId, value) {
  const content = [languageModelTextPart(JSON.stringify(value))];
  return new vscode.LanguageModelToolResultPart(callId, content);
}

function isLanguageModelToolCallPart(part) {
  return Boolean(part && typeof part.callId === "string" && typeof part.name === "string" && part.input && typeof part.input === "object");
}

// NF-2026-02288: a provider data part (mimeType + bytes, e.g. a stateful/cache marker)
// carries neither model text nor a tool call.
function vscodeLmIsDataPart(part) {
  if (!part || typeof part !== "object" || isLanguageModelToolCallPart(part)) return false;
  if (typeof vscode.LanguageModelDataPart === "function" && part instanceof vscode.LanguageModelDataPart) return true;
  return typeof part.mimeType === "string" && part.data instanceof Uint8Array;
}

// A turn whose stream carried only data parts did no work: it is a no-progress turn
// for the progress watchdog, never a work turn and never a forced-stage violation.
function vscodeLmIsDataOnlyTurn(parts) {
  return Array.isArray(parts) && parts.length > 0 && parts.every(vscodeLmIsDataPart);
}

// NF-2026-00168: strip tool-call parts from corrective retry assistant messages so
// GLM/OpenAI-style provider history never contains unmatched tool-call parts that
// would cause a 400 validation error.
function filterOutToolCallParts(parts) {
  if (!Array.isArray(parts)) return parts;
  const filtered = parts.filter((part) => !isLanguageModelToolCallPart(part));
  return filtered.length > 0 ? filtered : [languageModelTextPart("")];
}

// NF-2026-00168: strict fake-provider history validation. Verify that no assistant
// message in the history has an unmatched tool-call part — every assistant tool-call
// must be immediately followed by a user message with matching LanguageModelToolResultPart
// results. Enforces exact toolCallId set equality; does not accept arbitrary user parts
// sharing an ID. Returns an array of unmatched-index strings or empty if valid.
function validateProviderHistory(messages) {
  if (!Array.isArray(messages)) return ["messages_must_be_array"];
  const unmatched = [];
  for (let i = 0; i < messages.length; i += 1) {
    const msg = messages[i];
    if (msg.role !== "assistant") continue;
    const parts = Array.isArray(msg.content) ? msg.content : [];
    const toolCallParts = parts.filter((p) => isLanguageModelToolCallPart(p));
    if (toolCallParts.length === 0) continue;
    const next = messages[i + 1];
    if (!next || next.role !== "user" || !Array.isArray(next.content)) {
      unmatched.push(`assistant[${i}]:no_user_result`);
      continue;
    }
    // NF-2026-00168: recognize actual LanguageModelToolResultPart-compatible
    // result parts (must have both callId and content). Do not accept arbitrary
    // user text parts that happen to share a callId.
    const resultParts = next.content.filter(
      (p) => p && typeof p.callId === "string" && p.content !== undefined,
    );
    const toolCallIds = new Set(toolCallParts.map((tc) => tc.callId));
    const resultCallIds = new Set(resultParts.map((rp) => rp.callId));
    // Exact callId set equality: every tool-call must have a result and every
    // result must match a tool-call (no orphaned results).
    for (const cid of toolCallIds) {
      if (!resultCallIds.has(cid)) {
        unmatched.push(`assistant[${i}].callId=${String(cid || "").slice(0, 32)}:unmatched`);
      }
    }
    for (const cid of resultCallIds) {
      if (!toolCallIds.has(cid)) {
        unmatched.push(`assistant[${i}].callId=${String(cid || "").slice(0, 32)}:orphaned_result`);
      }
    }
  }
  // NF-2026-00168: secondary pass — detect standalone orphan result-only
  // histories. When the history has zero assistant tool-call parts but
  // contains user messages with result-part-shaped objects (callId +
  // content), those results are orphaned — no tool-call could have
  // produced them.
  let hasAnyToolCall = false;
  for (let i = 0; i < messages.length; i += 1) {
    const msg = messages[i];
    if (msg.role !== "assistant" || !Array.isArray(msg.content)) continue;
    for (const part of msg.content) {
      if (isLanguageModelToolCallPart(part)) {
        hasAnyToolCall = true;
        break;
      }
    }
    if (hasAnyToolCall) break;
  }
  if (!hasAnyToolCall) {
    for (let i = 0; i < messages.length; i += 1) {
      const msg = messages[i];
      if (msg.role !== "user" || !Array.isArray(msg.content)) continue;
      for (const part of msg.content) {
        if (part && typeof part.callId === "string" && part.content !== undefined) {
          unmatched.push(`user[${i}].callId=${String(part.callId).slice(0, 32)}:orphaned_no_tool_call`);
        }
      }
    }
  }
  // NF-2026-00168: third pass — reject orphan result parts in user messages
  // whose immediately preceding assistant turn has zero tool-call parts. The
  // primary pass already covers assistant→user pairing when the assistant has
  // tool calls; this pass catches orphan results preceded by non-assistant
  // roles or assistants with text-only content.
  for (let i = 0; i < messages.length; i += 1) {
    const msg = messages[i];
    if (msg.role !== "user" || !Array.isArray(msg.content)) continue;
    const prevMsg = i > 0 ? messages[i - 1] : null;
    if (!prevMsg || prevMsg.role !== "assistant" || !Array.isArray(prevMsg.content)) continue;
    const prevToolCallParts = prevMsg.content.filter((p) => isLanguageModelToolCallPart(p));
    if (prevToolCallParts.length > 0) continue;
    for (const part of msg.content) {
      if (part && typeof part.callId === "string" && part.content !== undefined) {
        unmatched.push(`user[${i}].callId=${String(part.callId).slice(0, 32)}:orphaned_result`);
      }
    }
  }
  return unmatched;
}

async function invokeVscodeLmPrivateTool(call, requestId = "", providerCallId = "") {
  const toolName = String(call && call.name || "");
  const permitted = VSCODE_LM_PRIVATE_TOOLS.find((tool) => tool.name === toolName);
  if (!permitted) throw new Error(`vscode_lm_tool_not_allowed:${String(call.name || "")}`);
  if (isQualityReviewSubmitTool(toolName)) {
    try {
      await awaitVscodeLmWorkerSourceGraphReadinessOnce();
    } catch (_err) {
      throw new Error("vscode_lm_quality_review_submit_runtime_unavailable");
    }
  }
  if (!mcpClient || !activeRepoIdentity) {
    throw new Error(
      isQualityReviewSubmitTool(toolName)
        ? "vscode_lm_quality_review_submit_runtime_unavailable"
        : "vscode_lm_mcp_unavailable",
    );
  }
  if (mcpClient.repositoryRoot !== activeRepoIdentity.root
      || !activeRepoIdentity.repoId
      || !mcpClient.repositoryIdentity
      || mcpClient.repositoryIdentity.repoId !== activeRepoIdentity.repoId) {
    throw new Error("vscode_lm_mcp_repo_mismatch");
  }
  if (!VSCODE_LM_REQUEST_ID_RE.test(String(requestId || ""))) {
    throw new Error("vscode_lm_worker_request_id_invalid");
  }
  // Keep all private worker tools on one explicitly gated server session.
  // Do not refresh the dashboard route here or follow a repository switch.
  const privateClient = getVscodeLmWorkerMcpClient(mcpClient);
  if (privateClient.repositoryRoot !== activeRepoIdentity.root
      || !privateClient.repositoryIdentity
      || privateClient.repositoryIdentity.repoId !== activeRepoIdentity.repoId) {
    throw new Error("vscode_lm_mcp_repo_mismatch");
  }
  // NF134 rewrites worker tool names onto the manager namespace. Semantic edit
  // is the exception: workers have their own prepare/apply and must not be
  // redirected onto the manager editor.
  const workerSemanticEdit = toolName.startsWith("aiworkhub_worker_semantic_edit_");
  const normalizedName = toolName.startsWith(VSCODE_LM_WORKER_PREFIX)
      && toolName !== "aiworkhub_worker_quality_review_submit"
      && !workerSemanticEdit
    ? VSCODE_LM_MANAGER_PREFIX + toolName.slice(VSCODE_LM_WORKER_PREFIX.length)
    : toolName;
  const toolInput = { ...(call.input || {}) };
  // NF389: forward the deterministic bounded provider-call id into the
  // authenticated worker audit identity. It is consumed from the synthesized
  // single-flight entry, not left as an unused Promise property.
  if (providerCallId) toolInput.provider_call_id = providerCallId;
  return privateClient.callTool("aiworkhub_vscode_lm_worker_tool", {
    request_id: requestId,
    tool_name: normalizedName,
    tool_input: toolInput,
  }, VSCODE_LM_WORKER_TOOL_TIMEOUT_MS);
}

function glmAgentProtocolPrompt(prompt, allowedWrites, pathContracts = {}) {
  return `${prompt}\n\nAIWorkHub VS Code GLM worker contract:\n` +
    `- Source Graph is mandatory throughout code discovery; never request or simulate grep/rg/find/tree.\n` +
    `- Set workflow_stage on every Source Graph call: orientation, implementation, validation, review, or rework.\n` +
    `- Source Graph file lookup: mode=file with query and target both equal to one declared repo-relative path returns source_hash for that file.\n` +
    `- Source Graph body lookup: mode=body with query equal to the exact indexed symbol name and target equal to that file path returns bounded source.\n` +
    `- Use the supplied AIWorkHub Session Manager, AI Memory and KB tools when relevant.\n` +
    `- Call only advertised tools. This editor adapter does not expose aiworkhub_worker_validation_run or aiworkhub_worker_exit_preflight; never call them or fabricate their results. After the final envelope, the supervisor performs the exact card validation and exit gates before review.\n` +
    `- Complete through ${VSCODE_LM_FINALIZE_EDIT_TOOL}; only the compatibility fallback emits a direct ${VSCODE_LM_EDIT_RESPONSE_SCHEMA} object.\n` +
    `- Never read or emit a complete existing file. Use Source Graph body mode for the smallest exact symbol, then return only its replacement in a line range.\n` +
    `- Preferred delivery: after body discovery call ${VSCODE_LM_STAGE_EDIT_TOOL} once per smallest replacement or complete new file. For an existing file the bridge executes authenticated worker prepare/apply and retains the durable receipt.\n` +
    `- After every intended fragment is staged, call ${VSCODE_LM_FINALIZE_EDIT_TOOL} with only a short truthful summary. Do not resend already-applied code; final edits are empty for authenticated applies, while new-file creates remain pending.\n` +
    `- Canonical offline create stage request: {"schema_id":"${VSCODE_LM_TOOL_REQUEST_SCHEMA}","name":"${VSCODE_LM_STAGE_EDIT_TOOL}","input":{"operation":"create","file_path":"<allowed-path>","content":"<full file content>"}}\n` +
    `- Canonical authenticated replace-range stage request uses the exact Source Graph range plus the exact text of that range's first and last line. A one-line pin of line 1 is not a complete replacement: {"schema_id":"${VSCODE_LM_TOOL_REQUEST_SCHEMA}","name":"${VSCODE_LM_STAGE_EDIT_TOOL}","input":{"operation":"replace_range","file_path":"<allowed-path>","start_line":"<source-graph-start>","end_line":"<source-graph-end>","expected_first_line":"<exact text of the first line of that range>","expected_last_line":"<exact text of the last line of that range>","new":"<complete replacement for that range>"}}\n` +
    `- Edit an existing file by calling ${VSCODE_LM_STAGE_EDIT_TOOL} replace_range directly with the exact start_line/end_line, the exact text of that range's first and last line as expected_first_line/expected_last_line, and the complete replacement; it needs no prior prepare; one turn may carry several stage calls. If a stage is refused with semantic_edit_anchor_mismatch, restage using start_line/end_line from the returned candidates or numbered_context. Do not call manager semantic-edit prepare/apply.\n` +
    `- Canonical offline finalize request: {"schema_id":"${VSCODE_LM_TOOL_REQUEST_SCHEMA}","name":"${VSCODE_LM_FINALIZE_EDIT_TOOL}","input":{"summary":"<short applied summary>"}}\n` +
    `- Canonical final response: {"schema_id":"${VSCODE_LM_EDIT_RESPONSE_SCHEMA}","summary":"<truthful summary>","edits":[{"path":"<allowed-path>","current_sha256":"<path-contract-sha256>","ranges":[{"start_line":"<source-graph-start>","end_line":"<source-graph-end>","new":"<complete replacement>","preserve_trailing_newline":true}]}],"creates":[{"path":"<new-allowed-path>","content":"<complete new file>"}]}. Use empty edits/creates arrays when that operation is not needed. Stage input operation/file_path fields are not final-response path/ranges fields.\n` +
    `- Worker semantic-edit prepare/apply are provider-callable, but each pair costs two turns; prefer one stage call per range, which executes the same authenticated pair. Never submit an offline existing-file replacement.\n` +
    `- Semantic edits must name an allowed path and use non-overlapping 1-based inclusive start_line/end_line values from Source Graph evidence.\n` +
    `- Each new value must contain the complete, substantive replacement for its declared range; it may be empty only for an intentional deletion. Do not echo old code. preserve_trailing_newline defaults true.\n` +
    `- creates must name an allowed path and contain complete, nonempty UTF-8 content. Every path_contract whose action is create MUST appear exactly once in creates.\n` +
    `- The final object is executable edit data, not a template. Sentinel-only values, prose placeholder labels, TODO/FIXME-only text, and omitted-code notices are rejected.\n` +
    `- For action=edit, the bridge copies current_sha256 from the exact path contract during staging; do not infer or recompute it.\n` +
    `- allowed_writes=${JSON.stringify(allowedWrites)}\n` +
    `- path_contracts=${JSON.stringify(pathContracts || {})}\n` +
    `- Required fields are schema_id=${VSCODE_LM_EDIT_RESPONSE_SCHEMA}, an actual summary, an edits array of hash-bound line ranges, and a creates array of complete new files. Do not copy instructional metasyntax into any field.`;
}

function vscodeLmNormalizedPath(rawPath) {
  return String(rawPath || "").replace(/\\/g, "/");
}

function vscodeLmContractMap(pathContracts) {
  const result = new Map();
  for (const [rawPath, contract] of Object.entries(pathContracts || {})) {
    result.set(vscodeLmNormalizedPath(rawPath), contract);
  }
  return result;
}

function vscodeLmPathMatchesPattern(rawPath, rawPattern) {
  const value = vscodeLmNormalizedPath(rawPath);
  const pattern = vscodeLmNormalizedPath(rawPattern);
  if (!value || value.startsWith("/") || value.split("/").includes("..")) return false;
  let expression = "^";
  for (let index = 0; index < pattern.length; index += 1) {
    const char = pattern[index];
    if (char === "*" && pattern[index + 1] === "*") {
      expression += ".*";
      index += 1;
    } else if (char === "*") expression += "[^/]*";
    else if (char === "?") expression += "[^/]";
    else expression += char.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  }
  return new RegExp(`${expression}$`).test(value);
}

function vscodeLmTrimOuterBlankLines(value) {
  const lines = String(value).split(/\r\n?|\n/);
  let start = 0;
  let end = lines.length;
  while (start < end && !lines[start].trim()) start += 1;
  while (end > start && !lines[end - 1].trim()) end -= 1;
  return lines.slice(start, end).join("\n");
}

function vscodeLmMarkdownFenceBody(value) {
  const lines = String(value).split(/\r?\n/);
  if (lines.length < 2) return null;
  const opening = lines[0].match(/^ {0,3}(`{3,}|~{3,}).*$/);
  if (!opening) return null;
  const fence = opening[1];
  const closing = new RegExp(`^ {0,3}${fence[0]}{${fence.length},}[ \\t]*$`);
  if (!closing.test(lines[lines.length - 1])) return null;
  return vscodeLmTrimOuterBlankLines(lines.slice(1, -1).join("\n"));
}

function vscodeLmClassificationPayload(rawValue) {
  const marker = "\uE000";
  const prepared = String(rawValue).replace(/…/g, marker);
  const normalizedPrepared = prepared.normalize("NFKC");
  const compatibilityChanged = normalizedPrepared !== prepared;
  let value = vscodeLmTrimOuterBlankLines(normalizedPrepared);
  let wrapped = false;
  let remainingUnwrapBudget = value.length;
  while (remainingUnwrapBudget > 0) {
    let nextValue = null;
    const fenceBody = vscodeLmMarkdownFenceBody(value);
    if (fenceBody !== null) {
      nextValue = fenceBody;
    }
    const stripped = value.trim();
    const cBlock = stripped.match(/^\/\*([\s\S]*?)\*\/$/);
    if (cBlock) {
      nextValue = vscodeLmTrimOuterBlankLines(
        cBlock[1].split(/\r\n?|\n/).map((line) => line.replace(/^\s*\*+\s?/, "")).join("\n"),
      );
    }
    const htmlBlock = stripped.match(/^<!--([\s\S]*?)-->$/);
    if (htmlBlock) {
      nextValue = vscodeLmTrimOuterBlankLines(htmlBlock[1]);
    }
    const lines = value.split(/\r?\n/).map((line) => line.trim()).filter(Boolean);
    const comments = lines.map((line) => line.match(/^(?:\/{2,}|#+|--+|;+)[ \t]?(.*)$/));
    if (lines.length && comments.every(Boolean)) {
      nextValue = vscodeLmTrimOuterBlankLines(comments.map((match) => match[1]).join("\n"));
    }
    if (nextValue === null) break;
    const reduction = value.length - nextValue.length;
    if (reduction <= 0) break;
    value = nextValue;
    remainingUnwrapBudget -= reduction;
    wrapped = true;
  }
  const unicodeEllipsis = value.trim() === marker;
  const candidate = value.replace(new RegExp(marker, "g"), "...").normalize("NFKC")
    .trim().replace(/\s+/g, " ").toLowerCase();
  return { candidate, wrapped, unicodeEllipsis, compatibilityChanged };
}

function vscodeLmPlaceholderReason(rawValue, rawPath, { create = false } = {}) {
  if (typeof rawValue !== "string") return "";
  const stripped = rawValue.trim();
  if (create && !stripped) return "empty_required_create";
  if (!stripped) return "";
  const { candidate, wrapped, unicodeEllipsis, compatibilityChanged } = vscodeLmClassificationPayload(rawValue);
  if (wrapped && !candidate) return create ? "empty_required_create" : "placeholder_phrase";
  const pythonPath = /\.pyi?$/i.test(String(rawPath || ""));
  if (candidate === "..." && (unicodeEllipsis || compatibilityChanged || wrapped || create || !pythonPath)) {
    return "ellipsis_only";
  }
  const placeholder = /^(?:(?:todo|fixme|xxx)(?:\s*[:\-].*)?|placeholder|replacement\s+code\s+only|(?:test\s+)?file\s+content|(?:implementation|code)\s+omitted(?:\s+for\s+brevity)?|omitted\s+(?:code|for\s+brevity)|(?:the\s+)?rest\s+of\s+(?:the\s+)?code(?:\s+unchanged)?|rest\s+unchanged|remainder\s+unchanged|unchanged\s+code|insert\s+code\s+here|your\s+code\s+here)[.!;,\-:]*$/i;
  const anglePlaceholder = /^\s*<\s*(?:new\s+[\w.:-]+\s+code|test\s+file\s+content|(?:full|complete)\s+file\s+content|insert\s+[^>]+\s+here)\s*>\s*$/i;
  return placeholder.test(candidate) || anglePlaceholder.test(candidate) ? "placeholder_phrase" : "";
}

function vscodeLmFidelityError(value, pathValue, operation, options = {}) {
  const reason = vscodeLmPlaceholderReason(value, pathValue, options);
  return reason ? `final_edit_fidelity_rejected:${reason}:${pathValue}:${operation}` : "";
}

function vscodeLmRequiredCreateError(items, contractByPath, contentKey, operation, requiredCreatePaths) {
  const byPath = new Map((items || []).filter((item) => item && typeof item.path === "string")
    .map((item) => [vscodeLmNormalizedPath(item.path), item]));
  // When the request published explicit required-create metadata, only
  // those exact new-file obligations block finalization; an untouched
  // optional new-file scope may be omitted. Legacy requests without that
  // metadata keep the fail-closed contract: every create contract is
  // mandatory.
  // A chosen optional create is still checked for non-empty content.
  const requiredPaths = Array.isArray(requiredCreatePaths)
    ? [...requiredCreatePaths, ...byPath.keys()]
    : [...contractByPath.entries()]
        .filter(([, contract]) => contract && contract.action === "create")
        .map(([filePath]) => filePath);
  for (const rawPath of requiredPaths) {
    const requiredPath = vscodeLmNormalizedPath(String(rawPath));
    const contract = contractByPath.get(requiredPath);
    if (!contract || contract.action !== "create") continue;
    const item = byPath.get(requiredPath);
    if (!item) return `final_edit_fidelity_rejected:missing_required_create:${requiredPath}:${operation}`;
    if (typeof item[contentKey] !== "string" || !item[contentKey].trim()) {
      return `final_edit_fidelity_rejected:empty_required_create:${requiredPath}:${operation}`;
    }
  }
  return "";
}

// NF651: the finalize path allows exactly one bounded corrective stage when a
// required create is missing/empty before failing structurally with the
// current normalized missing path -- never the generic unbounded retry loop.
function vscodeLmMissingRequiredCreateRejection(finalError, contractByPath) {
  const match = /^final_edit_fidelity_rejected:((?:missing|empty)_required_create):(.+):(v1_file|v2_create|v3_create)$/
    .exec(String(finalError || ""));
  if (!match) return null;
  const normalizedPath = vscodeLmNormalizedPath(match[2]);
  const contract = contractByPath instanceof Map ? contractByPath.get(normalizedPath) : undefined;
  if (!contract || contract.action !== "create") return null;
  const reason = match[1];
  const action = match[3];
  return Object.freeze({
    reason,
    path: normalizedPath,
    action,
    identity: `${reason}:${normalizedPath}:${action}`,
  });
}

function vscodeLmMissingRequiredCreateInstruction(rejection, allowedWrites) {
  return `The previous final envelope was rejected (${rejection.reason}). ` +
    `Output ONLY one corrected ${VSCODE_LM_EDIT_RESPONSE_SCHEMA} JSON object with required create path ` +
    `${JSON.stringify(rejection.path)} using action v3_create and complete non-empty content. ` +
    `Every file path must match allowed_writes=${JSON.stringify(allowedWrites)}.`;
}

function validateVscodeLmFinalEnvelope(envelope, allowedWrites, pathContracts = {}, requiredCreatePaths) {
  if (!envelope || typeof envelope.summary !== "string") {
    return "final_shape_invalid";
  }
  const summaryFidelity = vscodeLmFidelityError(envelope.summary, "summary", "summary");
  if (summaryFidelity) return summaryFidelity;
  const contractByPath = vscodeLmContractMap(pathContracts);
  if (envelope.schema_id === VSCODE_LM_EDIT_RESPONSE_SCHEMA_V1) {
    if (!Array.isArray(envelope.files)) return "final_files_invalid";
    const requiredCreateError = vscodeLmRequiredCreateError(envelope.files, contractByPath, "content", "v1_file", requiredCreatePaths);
    for (const file of envelope.files) {
      if (!file || typeof file.path !== "string" || typeof file.content !== "string") {
        return "final_file_invalid";
      }
      if (!allowedWrites.some((pattern) => vscodeLmPathMatchesPattern(file.path, pattern))) {
        return `final_path_not_allowed:${file.path}`;
      }
      const contract = contractByPath.get(vscodeLmNormalizedPath(file.path));
      const fidelity = vscodeLmFidelityError(file.content, file.path, "v1_file", {
        create: contract && contract.action === "create",
      });
      if (fidelity) return fidelity;
    }
    if (requiredCreateError) return requiredCreateError;
    return "";
  }
  if (envelope.schema_id === VSCODE_LM_EDIT_RESPONSE_SCHEMA_V2) {
    if (!Array.isArray(envelope.edits) || !Array.isArray(envelope.creates)) return "final_v2_shape_invalid";
    const requiredCreateError = vscodeLmRequiredCreateError(envelope.creates, contractByPath, "content", "v2_create", requiredCreatePaths);
    for (const edit of envelope.edits) {
      if (!edit || typeof edit.path !== "string" || typeof edit.current_sha256 !== "string" || !Array.isArray(edit.replacements)) return "final_edit_invalid";
      if (!/^[0-9a-f]{64}$/.test(edit.current_sha256)) return `final_hash_invalid:${edit.path}`;
      const contract = contractByPath.get(vscodeLmNormalizedPath(edit.path));
      if (contract && contract.action === "edit" && /^[0-9a-f]{64}$/.test(contract.current_sha256 || "") &&
          edit.current_sha256 !== contract.current_sha256) return `final_hash_stale:${edit.path}`;
      if (!allowedWrites.some((pattern) => vscodeLmPathMatchesPattern(edit.path, pattern))) return `final_path_not_allowed:${edit.path}`;
      for (const replacement of edit.replacements) {
        if (!replacement || typeof replacement.old !== "string" || !replacement.old ||
            typeof replacement.new !== "string" || !replacement.new ||
            !Number.isSafeInteger(replacement.expected_count) || replacement.expected_count < 1) return `final_replacement_invalid:${edit.path}`;
        const fidelity = vscodeLmFidelityError(replacement.new, edit.path, "v2_replacement");
        if (fidelity) return fidelity;
      }
    }
    for (const create of envelope.creates) {
      if (!create || typeof create.path !== "string" || typeof create.content !== "string") return "final_create_invalid";
      const contract = contractByPath.get(vscodeLmNormalizedPath(create.path));
      if (contract && contract.action === "edit") return `final_action_mismatch:${create.path}:create_on_edit`;
      if (!allowedWrites.some((pattern) => vscodeLmPathMatchesPattern(create.path, pattern))) return `final_path_not_allowed:${create.path}`;
      const fidelity = vscodeLmFidelityError(create.content, create.path, "v2_create", { create: true });
      if (fidelity) return fidelity;
    }
    if (requiredCreateError) return requiredCreateError;
    return "";
  }
  if (envelope.schema_id !== VSCODE_LM_EDIT_RESPONSE_SCHEMA) return "final_schema_invalid";
  if (!Array.isArray(envelope.edits) || !Array.isArray(envelope.creates)) {
    return "final_v2_shape_invalid";
  }
  const requiredCreateError = vscodeLmRequiredCreateError(envelope.creates, contractByPath, "content", "v3_create", requiredCreatePaths);
  for (const edit of envelope.edits) {
    if (!edit || typeof edit.path !== "string" || !Array.isArray(edit.ranges)) {
      return "final_edit_invalid:expected_edits_path_and_ranges";
    }
    const contract = contractByPath.get(vscodeLmNormalizedPath(edit.path));
    if (typeof edit.current_sha256 !== "string" || !/^[0-9a-f]{64}$/.test(edit.current_sha256)) {
      if (contract && contract.action === "edit" && /^[0-9a-f]{64}$/.test(contract.current_sha256 || "")) {
        edit.current_sha256 = contract.current_sha256;
      } else {
        return `final_hash_invalid:${edit.path}`;
      }
    }
    if (contract && contract.action === "edit" && /^[0-9a-f]{64}$/.test(contract.current_sha256 || "") &&
        edit.current_sha256 !== contract.current_sha256) {
      return `final_hash_stale:${edit.path}`;
    }
    if (contract && contract.action === "create") {
      return `final_action_mismatch:${edit.path}:edit_on_create`;
    }
    if (!allowedWrites.some((pattern) => vscodeLmPathMatchesPattern(edit.path, pattern))) {
      return `final_path_not_allowed:${edit.path}`;
    }
    for (const range of edit.ranges) {
      if (!range || !Number.isSafeInteger(range.start_line) || range.start_line < 1 ||
          !Number.isSafeInteger(range.end_line) || range.end_line < range.start_line ||
          typeof range.new !== "string" ||
          (range.preserve_trailing_newline !== undefined && typeof range.preserve_trailing_newline !== "boolean")) {
        return `final_range_invalid:${edit.path}`;
      }
      if (contract && Number.isSafeInteger(contract.line_count) && range.end_line > contract.line_count) {
        return `final_range_out_of_bounds:${edit.path}:start=${range.start_line}:end=${range.end_line}:lines=${contract.line_count}`;
      }
      const fidelity = vscodeLmFidelityError(range.new, edit.path, "v3_range");
      if (fidelity) return fidelity;
    }
  }
  for (const create of envelope.creates) {
    if (!create || typeof create.path !== "string" || typeof create.content !== "string") {
      return "final_create_invalid";
    }
    const contract = contractByPath.get(vscodeLmNormalizedPath(create.path));
    if (contract && contract.action === "edit") {
      return `final_action_mismatch:${create.path}:create_on_edit`;
    }
    if (!allowedWrites.some((pattern) => vscodeLmPathMatchesPattern(create.path, pattern))) {
      return `final_path_not_allowed:${create.path}`;
    }
    const fidelity = vscodeLmFidelityError(create.content, create.path, "v3_create", { create: true });
    if (fidelity) return fidelity;
  }
  if (requiredCreateError) return requiredCreateError;
  return "";
}

function createVscodeLmStagedEditCollector(request) {
  const allowedWrites = Array.isArray(request && request.allowedWrites) ? request.allowedWrites : [];
  const pathContracts = request && request.path_contracts || {};
  const contractByPath = vscodeLmContractMap(pathContracts);
  const edits = new Map();
  const creates = new Map();
  const preparedTargets = new Map();
  let recoveryPath = "";
  let recoveryTarget = "";
  let recoveryEvidence = [];
  // NF-2026-02288: stale-coordinate retries per path; never reset when the recovery switches
  // paths, so alternating refusals stay bounded by the cap for each path.
  const staleRetriesByPath = new Map();
  const staleRetriesFor = filePath => staleRetriesByPath.get(filePath) ?? 0;
  let recoveryRange = null;
  let recoveryReadsTotal = 0;
  const recoveryReads = new Map();
  const replacementLineCount = value => value === "" ? 0
    : String(value).replace(/\r\n$|\r$|\n$/, "").split(/\r\n|\r|\n/).length;
  const recoveryToolNames = () => recoveryPath && request.request_kind === "worker"
    ? [VSCODE_LM_WORKER_SOURCE_GRAPH_TOOL, "aiworkhub_worker_semantic_edit_prepare", "aiworkhub_worker_semantic_edit_apply"]
    : [];
  const allowsRecoveryCall = call => {
    if (!recoveryToolNames().length) return false;
    const input = call.input || {};
    if (call.name === VSCODE_LM_WORKER_SOURCE_GRAPH_TOOL) {
      return input.mode === "body" && vscodeLmNormalizedPath(input.target) === recoveryPath &&
        typeof input.query === "string" && input.query.trim() && input.query.length <= 512 &&
        (input.budget === undefined || (Number.isInteger(input.budget) && input.budget > 0 && input.budget <= 160)) &&
        (recoveryReads.get(recoveryPath) || 0) < 2 && recoveryReadsTotal < VSCODE_LM_MAX_FORCED_STAGE_READS;
    }
    if (call.name === "aiworkhub_worker_semantic_edit_prepare") {
      const entry = edits.get(recoveryPath);
      return vscodeLmNormalizedPath(input.file_path || input.path) === recoveryPath &&
        recoveryEvidence.some(row => row.source_hash === entry.last_sha256 &&
          row.line_start <= input.start_line && row.line_end >= input.end_line);
    }
    return call.name === "aiworkhub_worker_semantic_edit_apply" &&
      Boolean(recoveryTarget) && input.target_id === recoveryTarget;
  };
  const noteRecoverySourceGraph = (call, result) => {
    if (!recoveryPath || call.name !== VSCODE_LM_WORKER_SOURCE_GRAPH_TOOL ||
        vscodeLmNormalizedPath(call.input?.target) !== recoveryPath || call.input.mode !== "body") return;
    recoveryReadsTotal += 1;
    recoveryReads.set(recoveryPath, (recoveryReads.get(recoveryPath) || 0) + 1);
    recoveryEvidence = [];
    if (!result || result.ok !== true || result.tool !== "source_graph" || result.mode !== "body" ||
        !["canonical", "rework_overlay", "candidate_overlay"].includes(result.authority_source) ||
        !result.authority_repo) return;
    // A fresh bounded body is required. Partial pages never authorize a range.
    let payload;
    try {
      if (vscodeLmIsPagedSourceGraphReply(result)) {
        const bytes = vscodeLmSourceGraphPageBytes(result);
        if (!bytes || result.page_count !== 1) return;
        payload = JSON.parse(bytes.toString("utf8"));
      } else payload = vscodeLmSourceGraphReplyPayload(result);
    } catch (_err) { return; }
    recoveryEvidence = (Array.isArray(payload?.matches) ? payload.matches : []).filter(row =>
      vscodeLmNormalizedPath(row.file_path) === recoveryPath && typeof row.source === "string" &&
      row.source.length > 0 && row.freshness?.state === "fresh" &&
      /^[a-f0-9]{64}$/i.test(String(row.freshness.disk_source_hash || "")) &&
      Number.isInteger(row.line_start) && row.line_start > 0 &&
      Number.isInteger(row.line_end) && row.line_end >= row.line_start &&
      row.source.split("\n").length === row.line_end - row.line_start + 1
    ).map(row => ({ ...row, source_hash: row.freshness.disk_source_hash }));
  };
  const trackRequired = Array.isArray(request && request.required_outputs);
  const requiredOutputs = [];
  if (trackRequired) {
    const seen = new Set();
    for (const item of request.required_outputs) {
      const filePath = vscodeLmNormalizedPath(item);
      if (!filePath || seen.has(filePath)) continue;
      seen.add(filePath);
      requiredOutputs.push(filePath);
    }
  }
  let incompleteFinalizeCount = 0;

  const nextMissingRequired = () => {
    if (!trackRequired) return null;
    for (const filePath of requiredOutputs) {
      if (edits.has(filePath) || creates.has(filePath)) continue;
      const contract = contractByPath.get(filePath);
      const action = contract && contract.action === "create" ? "create" : "replace_range";
      return { path: filePath, action };
    }
    return null;
  };

  const missingRequiredCreateRejection = () => {
    const nextMissing = nextMissingRequired();
    if (!nextMissing || nextMissing.action !== "create") return null;
    const reason = "missing_required_create";
    const action = "v3_create";
    return Object.freeze({
      reason,
      path: nextMissing.path,
      action,
      identity: `${reason}:${nextMissing.path}:${action}`,
    });
  };

  const requiredProgress = () => {
    if (!trackRequired) return {};
    const staged = new Set([...edits.keys(), ...creates.keys()]);
    const completed_outputs = requiredOutputs.filter((filePath) => staged.has(filePath));
    const missing_outputs = requiredOutputs.filter((filePath) => !staged.has(filePath));
    const required_output_count = requiredOutputs.length;
    const nextMissing = nextMissingRequired();
    return {
      required_output_count,
      completed_outputs,
      missing_outputs,
      completion_rate: required_output_count === 0 ? 1 : completed_outputs.length / required_output_count,
      ...(nextMissing ? {
        next_missing_path: nextMissing.path,
        next_missing_action: nextMissing.action,
      } : {}),
    };
  };

  const boundedReceipt = (operation, filePath, content, extra = {}) => ({
    ok: true,
    schema_id: "aiworkhub.vscode_lm.staged_edit_receipt.v1",
    operation,
    path: filePath,
    content_sha256: crypto.createHash("sha256").update(String(content), "utf8").digest("hex"),
    staged_path_count: new Set([...edits.keys(), ...creates.keys()]).size,
    ...extra,
    ...requiredProgress(),
  });

  const reject = (reason) => ({
    ok: false,
    reason: `semantic_edit_stage_rejected:${reason}`,
    ...requiredProgress(),
  });
  // NF-2026-02288: the one corrective result every stale-coordinate refusal returns. It arms
  // (or keeps) the fresh-read recovery of filePath and tells the model to re-prepare the exact
  // refused range from a fresh read; the bounded retry count decides when a repeat stops
  // re-grounding and starts spending forced-stage corrections.
  const staleRecoveryResult = () => {
    const range = recoveryRange
      ? ` lines ${recoveryRange.start_line}-${recoveryRange.end_line} (old coordinates)` : "";
    const retries = Math.min(staleRetriesFor(recoveryPath), VSCODE_LM_MAX_STALE_COORDINATE_RETRIES);
    return { ...reject(`coordinates_shifted_requires_fresh_worker_pair:${recoveryPath}`),
      corrective: true, stale_coordinate_retries: retries,
      stale_coordinate_retry_limit: VSCODE_LM_MAX_STALE_COORDINATE_RETRIES,
      ...(recoveryRange ? { reprepare_range: { ...recoveryRange } } : {}),
      instruction: `Line numbers of ${recoveryPath} moved after an applied edit; earlier applied edits are kept. ` +
        `Read a fresh bounded Source Graph body (mode body, target ${recoveryPath}) covering the range you meant${range}, ` +
        `then re-prepare exactly that range with its CURRENT line numbers and expected_first_line/expected_last_line ` +
        `anchors from that read (worker semantic-edit prepare, then apply the returned target_id, or stage it again). ` +
        `Do not reuse launch coordinates. Stale-coordinate retries used: ${retries} of ` +
        `${VSCODE_LM_MAX_STALE_COORDINATE_RETRIES}.` };
  };
  const staleCoordinatesRefusal = (filePath, input = null) => {
    const retries = (staleRetriesByPath.get(filePath) ?? -1) + 1;
    staleRetriesByPath.set(filePath, retries);
    const samePath = recoveryPath === filePath;
    recoveryPath = filePath;
    recoveryTarget = "";
    recoveryEvidence = [];
    if (input && Number.isSafeInteger(input.start_line) && Number.isSafeInteger(input.end_line)) {
      recoveryRange = { start_line: input.start_line, end_line: input.end_line };
    } else if (!samePath || retries === 0) recoveryRange = null;
    return staleRecoveryResult();
  };
  // A rejected recovery-tool call (for example a prepare before the fresh read) while the
  // recovery is pending re-grounds within the same per-path bound; null once it is spent.
  const regroundRecoveryCall = () => {
    if (!recoveryPath || staleRetriesFor(recoveryPath) >= VSCODE_LM_MAX_STALE_COORDINATE_RETRIES) return null;
    staleRetriesByPath.set(recoveryPath, staleRetriesFor(recoveryPath) + 1);
    return staleRecoveryResult();
  };

  const decimalProtocolLine = (value) => {
    if (typeof value === "boolean" || typeof value === "number") return value;
    if (typeof value === "string" && /^[0-9]+$/.test(value.trim())) {
      const parsed = Number(value.trim());
      if (Number.isSafeInteger(parsed)) return parsed;
    }
    return value;
  };
  // The range a worker prepare bound: the requested one, or the same-span range the
  // worker relocated an anchored request to. null means the reply is not for this stage.
  const preparedRange = (prepared, input) => {
    const from = prepared.anchor_relocated_from;
    if (from === undefined || from === null) {
      return prepared.start_line === input.start_line && prepared.end_line === input.end_line
        ? { start_line: input.start_line, end_line: input.end_line } : null;
    }
    if (typeof input.expected_first_line !== "string" || typeof input.expected_last_line !== "string" ||
        from.start_line !== input.start_line || from.end_line !== input.end_line ||
        !Number.isSafeInteger(prepared.start_line) || prepared.start_line < 1 || !Number.isSafeInteger(prepared.end_line) ||
        prepared.end_line - prepared.start_line !== input.end_line - input.start_line) return null;
    return { start_line: prepared.start_line, end_line: prepared.end_line,
      relocated_from: { start_line: from.start_line, end_line: from.end_line } };
  };
  const stage = async (rawInput, authenticate, originalCoordinateBatch = false) => {
    if (!rawInput || typeof rawInput !== "object" || Array.isArray(rawInput)) return reject("input_invalid");
    const input = { ...rawInput };
    if (typeof input.action === "string" && input.action.trim()) {
      if (input.operation && input.operation !== input.action) return reject("operation_conflict");
      input.operation = input.action;
    }
    if (typeof input.path === "string" && input.path.trim()) {
      if (input.file_path && input.file_path !== input.path) return reject("path_conflict");
      input.file_path = input.path;
    }
    delete input.action;
    delete input.path;
    if ("start_line" in input) input.start_line = decimalProtocolLine(input.start_line);
    if ("end_line" in input) input.end_line = decimalProtocolLine(input.end_line);
    const operation = String(input.operation || "");
    if (operation !== "create" && operation !== "replace_range") return reject("operation_invalid");
    const filePath = vscodeLmNormalizedPath(input.file_path);
    if (!filePath || !allowedWrites.some((pattern) => vscodeLmPathMatchesPattern(filePath, pattern))) {
      return reject(`path_not_allowed:${filePath || "missing"}`);
    }
    if (trackRequired && incompleteFinalizeCount >= 2) {
      return reject("required_outputs_correction_exhausted");
    }
    // Required outputs are completion obligations, not a second write scope.
    // Exact allowed-write and action contracts authorize optional outputs too.
    const contract = contractByPath.get(filePath);
    const unexpectedKeys = (candidate) => {
      const all = ["operation", "file_path"];
      if (candidate === "create") {
        return Object.keys(input).filter((key) => !all.concat(["content"]).includes(key));
      }
      return Object.keys(input).filter((key) => !all.concat(["start_line", "end_line", "expected_first_line", "expected_last_line", "new", "preserve_trailing_newline"]).includes(key));
    };
    if (operation === "create") {
      if (!contract || contract.action !== "create") return reject(`action_mismatch:${filePath}:create`);
      const unknown = unexpectedKeys("create");
      if (unknown.length > 0) return reject(`stage_payload_extra_fields:${filePath}:${unknown.join(",")}`);
      if (typeof input.content !== "string") return reject(`content_invalid:${filePath}`);
      const fidelity = vscodeLmFidelityError(input.content, filePath, "staged_create", { create: true });
      if (fidelity) return reject(fidelity);
      if (edits.has(filePath)) return reject(`path_conflict:${filePath}`);
      const existing = creates.get(filePath);
      if (existing && existing.content !== input.content) return reject(`create_conflict:${filePath}`);
      creates.set(filePath, { path: filePath, content: input.content });
      return boundedReceipt(operation, filePath, input.content, { idempotent_replay: Boolean(existing) });
    }
    if (!contract || contract.action !== "edit") return reject(`action_mismatch:${filePath}:replace_range`);
    // NF-2026-01404: a range ending above the first line-count change keeps its coordinates.
    const shiftedFrom = edits.get(filePath)?.shiftedFrom;
    // NF-2026-01539: a stage inside a fresh body read of the current staged content completes the recovery.
    const recoveryEntry = edits.get(filePath);
    const freshRecovery = recoveryPath === filePath && !originalCoordinateBatch &&
      typeof authenticate === "function" && Boolean(recoveryEntry && recoveryEntry.last_sha256) &&
      Number.isSafeInteger(input.start_line) && Number.isSafeInteger(input.end_line) &&
      recoveryEvidence.some(row => row.source_hash === recoveryEntry.last_sha256 &&
        row.line_start <= input.start_line && row.line_end >= input.end_line);
    if (Number.isSafeInteger(shiftedFrom) && !(input.end_line < shiftedFrom) && !originalCoordinateBatch && !freshRecovery) {
      return staleCoordinatesRefusal(filePath, input);
    }
    const unknown = unexpectedKeys("replace_range");
    if (unknown.length > 0) return reject(`stage_payload_extra_fields:${filePath}:${unknown.join(",")}`);
    if (!Number.isSafeInteger(input.start_line) || input.start_line < 1 ||
        !Number.isSafeInteger(input.end_line) || input.end_line < input.start_line ||
        typeof input.new !== "string" ||
        (input.preserve_trailing_newline !== undefined && typeof input.preserve_trailing_newline !== "boolean")) {
      return reject(`range_invalid:${filePath}`);
    }
    if (!freshRecovery && Number.isSafeInteger(contract.line_count) && input.end_line > contract.line_count) {
      return reject(`range_out_of_bounds:${filePath}:start=${input.start_line}:end=${input.end_line}:lines=${contract.line_count}`);
    }
    const fidelity = vscodeLmFidelityError(input.new, filePath, "staged_range");
    if (fidelity) return reject(fidelity);
    if (creates.has(filePath)) return reject(`path_conflict:${filePath}`);
    // This collector also serves pure validation tests. Production protocols
    // always supply the request-bound authenticated bridge here; only durable
    // worker apply receipts complete an existing-file output.
    const currentSha256 = String(contract.current_sha256 || "");
    if (!/^[0-9a-f]{64}$/.test(currentSha256)) return reject(`contract_hash_invalid:${filePath}`);
    // A final-envelope range carries no anchor fields; only a stage tool call must anchor its range.
    if (!originalCoordinateBatch &&
        (typeof input.expected_first_line !== "string" || typeof input.expected_last_line !== "string")) {
      return reject("anchor_required");
    }
    const entry = edits.get(filePath) || { path: filePath, current_sha256: currentSha256, ranges: [] };
    // Stored ranges of a shifted file are in older coordinates, so a fresh-read recovery stage skips range matching.
    const exact = freshRecovery ? undefined : entry.ranges.find(range =>
      range.start_line === input.start_line && range.end_line === input.end_line);
    if (exact) {
      if (exact.new !== input.new || exact.preserve_trailing_newline !== (input.preserve_trailing_newline !== false)) {
        // NF1322: an applied worker mistake needs fresh-pair recovery, not a blind overwrite.
        if (!originalCoordinateBatch && request.request_kind === "worker" &&
            exact.mcp_receipt && typeof authenticate === "function" &&
            input.preserve_trailing_newline !== false) {
          return staleCoordinatesRefusal(filePath, input);
        }
        return reject(`range_conflict:${filePath}:${input.start_line}:${input.end_line}`);
      }
      return boundedReceipt(operation, filePath, input.new, {
        current_sha256: currentSha256, start_line: input.start_line, end_line: input.end_line,
        idempotent_replay: true, ...(exact.mcp_receipt ? { mcp_receipt: exact.mcp_receipt } : {}),
      });
    }
    if (!freshRecovery && entry.ranges.some(range => input.start_line <= range.end_line && input.end_line >= range.start_line)) {
      return reject(`range_overlap:${filePath}:${input.start_line}:${input.end_line}`);
    }
    let mcpReceipt;
    let rangeStart = input.start_line;
    let rangeEnd = input.end_line;
    let relocatedFrom;
    if (typeof authenticate === "function") {
      // The native worker editor has fixed trailing-newline semantics. Never
      // silently reinterpret an explicit unsupported deletion of that newline.
      if (input.preserve_trailing_newline === false) return reject("preserve_trailing_newline_unsupported");
      const anchors = {};
      if (input.expected_first_line !== undefined) anchors.expected_first_line = input.expected_first_line;
      if (input.expected_last_line !== undefined) anchors.expected_last_line = input.expected_last_line;
      const prepared = await authenticate({ name: "aiworkhub_worker_semantic_edit_prepare",
        input: { file_path: filePath, start_line: input.start_line, end_line: input.end_line, ...anchors } });
      const expectedHash = entry.last_sha256 || currentSha256;
      if (!prepared || prepared.ok !== true) {
        const refusal = reject(prepared?.reason || "prepare_failed");
        if (!String(prepared?.reason || "").startsWith("semantic_edit_anchor_mismatch:")) return refusal;
        return { ...refusal, actual_first_line: prepared.actual_first_line,
          actual_last_line: prepared.actual_last_line, numbered_context: prepared.numbered_context,
          candidates: prepared.candidates, corrective: true,
          instruction: "Restage replace_range with start_line/end_line from candidates or numbered_context and set expected_first_line/expected_last_line to the exact text of that range's first and last line." };
      }
      const bound = preparedRange(prepared, input);
      if (prepared.path !== filePath || !bound || prepared.current_sha256 !== expectedHash ||
          !/^[0-9a-f]{64}$/.test(String(prepared.fragment_sha256 || "")) || !prepared.target_id) {
        return reject(`prepare_identity_mismatch:${filePath}`);
      }
      rangeStart = bound.start_line;
      rangeEnd = bound.end_line;
      relocatedFrom = bound.relocated_from;
      // The overlap check above ran on the requested range; a relocated range needs its own.
      if (!freshRecovery && relocatedFrom && entry.ranges.some(range => rangeStart <= range.end_line && rangeEnd >= range.start_line)) {
        return reject(`range_overlap:${filePath}:${rangeStart}:${rangeEnd}`);
      }
      const key = crypto.createHash("sha256").update(JSON.stringify([
        String(request.requestId || ""), filePath, prepared.target_id, input.new,
      ])).digest("hex");
      mcpReceipt = await authenticate({ name: "aiworkhub_worker_semantic_edit_apply",
        input: { target_id: prepared.target_id, new: input.new, idempotency_key: key } });
      if (!mcpReceipt || mcpReceipt.ok !== true) return reject(mcpReceipt?.reason || "apply_failed");
      if (mcpReceipt.schema_id !== "aiworkhub.semantic_edit_apply_receipt.v1" ||
          mcpReceipt.target_id !== prepared.target_id || mcpReceipt.path !== filePath ||
          mcpReceipt.before_sha256 !== expectedHash || mcpReceipt.preimage_verified !== true ||
          mcpReceipt.idempotency_key !== key ||
          !/^[0-9a-f]{64}$/.test(String(mcpReceipt.after_sha256 || ""))) {
        return reject(`apply_identity_mismatch:${filePath}`);
      }
      entry.applied = true;
      // NF-2026-01404: only lines below the first line-count change move.
      if (replacementLineCount(input.new) !== rangeEnd - rangeStart + 1) {
        entry.shiftedFrom = Math.min(entry.shiftedFrom ?? rangeStart, rangeStart);
      }
      entry.coordinatesShifted = Number.isSafeInteger(entry.shiftedFrom);
      entry.last_sha256 = mcpReceipt.after_sha256;
    }
    entry.ranges.push({ start_line: rangeStart, end_line: rangeEnd,
      new: input.new, preserve_trailing_newline: input.preserve_trailing_newline !== false,
      ...(mcpReceipt ? { mcp_receipt: mcpReceipt } : {}) });
    entry.ranges.sort((left, right) => left.start_line - right.start_line || left.end_line - right.end_line);
    edits.set(filePath, entry);
    if (freshRecovery) { recoveryPath = ""; recoveryTarget = ""; recoveryEvidence = []; }
    return boundedReceipt(operation, filePath, input.new, {
      current_sha256: currentSha256, start_line: rangeStart, end_line: rangeEnd,
      idempotent_replay: false, ...(relocatedFrom ? { anchor_relocated_from: relocatedFrom } : {}),
      ...(mcpReceipt ? { mcp_receipt: mcpReceipt } : {}),
    });
  };

  const finalize = (summary) => {
    const progress = requiredProgress();
    if (trackRequired && incompleteFinalizeCount >= 2) {
      const missingRequiredCreate = missingRequiredCreateRejection();
      return {
        ok: false,
        reason: "semantic_edit_required_outputs_correction_exhausted",
        ...(missingRequiredCreate ? { missingRequiredCreate } : {}),
        ...progress,
      };
    }
    // NF-2026-01404: a stage rejected for fresh-pair recovery is never dropped silently;
    // it counts toward the bounded escape above, so it never blocks finalize forever.
    if (recoveryPath) {
      incompleteFinalizeCount += 1;
      return {
        ok: false,
        reason: incompleteFinalizeCount >= 2
          ? `semantic_edit_recovery_exhausted:${recoveryPath}`
          : `semantic_edit_recovery_outstanding:${recoveryPath}`,
        ...progress,
      };
    }
    if (trackRequired && progress.missing_outputs.length > 0) {
      incompleteFinalizeCount += 1;
      const missingRequiredCreate = missingRequiredCreateRejection();
      return {
        ok: false,
        reason: incompleteFinalizeCount >= 2
          ? "semantic_edit_required_outputs_correction_exhausted"
          : "semantic_edit_required_outputs_incomplete",
        ...(missingRequiredCreate ? { missingRequiredCreate } : {}),
        ...progress,
      };
    }
    const envelope = {
      schema_id: VSCODE_LM_EDIT_RESPONSE_SCHEMA,
      summary: String(summary || "").trim(),
      edits: [...edits.values()].filter(edit => !edit.applied),
      creates: [...creates.values()],
    };
    const error = validateVscodeLmFinalEnvelope(envelope, allowedWrites, pathContracts, request && request.required_create_paths);
    if (error) return { ok: false, reason: `semantic_edit_finalize_rejected:${error}`, ...progress };
    return {
      ok: true,
      schema_id: "aiworkhub.vscode_lm.staged_edit_finalize_receipt.v1",
      staged_path_count: new Set([...edits.keys(), ...creates.keys()]).size,
      staged_edit_count: [...edits.values()].reduce((total, edit) => total + edit.ranges.length, 0),
      staged_create_count: creates.size,
      ...progress,
      __finalEnvelope: envelope,
    };
  };

  // NF-2026-00831: a valid V3 direct envelope may contain only the output
  // completed on this provider turn. Reuse the same stage validator so those
  // edits remain authoritative while the protocol asks only for the next
  // missing required path. No raw/direct payload bypasses the stage contract.
  const ingestFinalEnvelope = async (envelope, authenticate) => {
    if (!envelope || envelope.schema_id !== VSCODE_LM_EDIT_RESPONSE_SCHEMA ||
        !Array.isArray(envelope.edits) || !Array.isArray(envelope.creates)) {
      return reject("final_envelope_invalid");
    }
    // The descending bypass covers only growth inside this pristine batch.
    // Inspect every path first so an earlier-sorted path cannot partially apply.
    for (const edit of envelope.edits) {
      const filePath = vscodeLmNormalizedPath(edit.path);
      if (!edits.get(filePath)?.coordinatesShifted) continue;
      return staleCoordinatesRefusal(filePath);
    }
    // Descending original coordinates keep earlier edits stable when line counts change.
    const ranges = envelope.edits.flatMap(edit => edit.ranges.map(range => ({ path: edit.path, range })))
      .sort((left, right) => left.path.localeCompare(right.path) || right.range.start_line - left.range.start_line);
    for (const { path: editPath, range } of ranges) {
        const receipt = await stage({
          operation: "replace_range",
          file_path: editPath,
          start_line: range.start_line,
          end_line: range.end_line,
          new: range.new,
          preserve_trailing_newline: range.preserve_trailing_newline,
        }, authenticate, true);
        if (!receipt.ok) return receipt;
    }
    for (const create of envelope.creates) {
      const receipt = await stage({
        operation: "create",
        file_path: create.path,
        content: create.content,
      });
      if (!receipt.ok) return receipt;
    }
    return {
      ok: true,
      schema_id: "aiworkhub.vscode_lm.staged_edit_ingest_receipt.v1",
      ...requiredProgress(),
    };
  };

  const observeSemanticEdit = (call, result) => {
    if (!result || result.ok !== true) return false;
    const input = call.input || {};
    if (call.name === "aiworkhub_worker_semantic_edit_prepare") {
      const filePath = vscodeLmNormalizedPath(input.file_path || input.path);
      if (result.target_id && contractByPath.get(filePath)?.action === "edit") {
        preparedTargets.set(result.target_id, { path: filePath,
          start_line: input.start_line, end_line: input.end_line });
        if (recoveryPath === filePath && result.path === filePath &&
            result.current_sha256 === edits.get(filePath)?.last_sha256 &&
            result.start_line === input.start_line && result.end_line === input.end_line &&
            allowsRecoveryCall(call)) recoveryTarget = result.target_id;
      }
      return false;
    }
    if (call.name !== "aiworkhub_worker_semantic_edit_apply") return false;
    // NF-2026-01605: a one-call apply (file_path/start_line/end_line plus anchors, no
    // target_id) binds its own target, so its receipt names the range it applied. It
    // credits the output exactly like the prepare/apply pair; uncredited, forced staging
    // re-demanded an already-edited output and the run died with zero changes.
    const oneShotPath = input.target_id ? "" : vscodeLmNormalizedPath(input.file_path || input.path);
    const oneShotStart = decimalProtocolLine(input.start_line);
    const oneShotEnd = decimalProtocolLine(input.end_line);
    const prepared = input.target_id ? preparedTargets.get(input.target_id)
      : oneShotPath && contractByPath.get(oneShotPath)?.action === "edit" &&
        Number.isSafeInteger(oneShotStart) && oneShotStart >= 1 &&
        Number.isSafeInteger(oneShotEnd) && oneShotEnd >= oneShotStart
        ? { path: oneShotPath, start_line: oneShotStart, end_line: oneShotEnd } : null;
    const targetId = input.target_id || String(result.target_id || "");
    if (!prepared || !targetId || result.schema_id !== "aiworkhub.semantic_edit_apply_receipt.v1" ||
        result.target_id !== targetId || result.path !== prepared.path ||
        result.preimage_verified !== true ||
        !/^[0-9a-f]{64}$/.test(String(result.before_sha256 || "")) ||
        !/^[0-9a-f]{64}$/.test(String(result.after_sha256 || ""))) return false;
    const entry = edits.get(prepared.path) || { path: prepared.path,
      current_sha256: result.before_sha256, ranges: [] };
    const expected = entry.last_sha256 || contractByPath.get(prepared.path).current_sha256;
    if (expected !== result.before_sha256 && !result.idempotent_replay) return false;
    if (!entry.ranges.some(range => range.mcp_receipt?.target_id === targetId)) {
      entry.ranges.push({ start_line: prepared.start_line, end_line: prepared.end_line,
        new: input.new, preserve_trailing_newline: true, mcp_receipt: result });
    }
    entry.applied = true;
    // NF-2026-01404: only lines below the first line-count change move.
    if (replacementLineCount(input.new) !== prepared.end_line - prepared.start_line + 1) {
      entry.shiftedFrom = Math.min(entry.shiftedFrom ?? prepared.start_line, prepared.start_line);
    }
    entry.coordinatesShifted = Number.isSafeInteger(entry.shiftedFrom);
    if (recoveryPath === prepared.path && recoveryTarget === input.target_id) {
      recoveryPath = ""; recoveryTarget = ""; recoveryEvidence = [];
    }
    entry.last_sha256 = result.after_sha256;
    edits.set(prepared.path, entry);
    return true;
  };
  return {
    stage,
    finalize,
    ingestFinalEnvelope,
    observeSemanticEdit,
    recoveryToolNames,
    allowsRecoveryCall,
    noteRecoverySourceGraph,
    regroundRecoveryCall,
    staleCoordinateRetries: () => recoveryPath ? staleRetriesFor(recoveryPath) : 0,
    recoveryRequiredOutput: () => recoveryPath ? { path: recoveryPath, action: "replace_range", recovery: true } : null,
    hasChanges: () => edits.size > 0 || creates.size > 0,
    nextMissingRequired,
    // NF-2026-01980: every still-missing required output, in required_outputs order.
    missingRequired: () => !trackRequired ? [] : requiredOutputs
      .filter((filePath) => !edits.has(filePath) && !creates.has(filePath))
      .map((filePath) => ({
        path: filePath,
        action: contractByPath.get(filePath)?.action === "create" ? "create" : "replace_range",
      })),
  };
}

function vscodeLmNextMissingRequiredOutput(stagedEdits) {
  return stagedEdits && typeof stagedEdits.nextMissingRequired === "function"
    ? stagedEdits.nextMissingRequired()
    : null;
}

function vscodeLmPendingRecoveryOutput(stagedEdits) {
  return stagedEdits && typeof stagedEdits.recoveryRequiredOutput === "function"
    ? stagedEdits.recoveryRequiredOutput()
    : null;
}

function vscodeLmNextStageOutput(stagedEdits) {
  return vscodeLmNextMissingRequiredOutput(stagedEdits) || vscodeLmPendingRecoveryOutput(stagedEdits);
}

function vscodeLmStagedOutputsReady(stagedEdits) {
  return Boolean(stagedEdits && stagedEdits.hasChanges()) && !vscodeLmNextMissingRequiredOutput(stagedEdits) &&
    !vscodeLmPendingRecoveryOutput(stagedEdits);
}

function vscodeLmShouldKeepStagedEdit(writableTask, stagedEdits) {
  return Boolean(writableTask) && !vscodeLmStagedOutputsReady(stagedEdits);
}

// NF-2026-01605: a forced stage refused because the worker's own applied edit shifted
// that file's lines is not a phase violation. The refusal arms a fresh-read recovery
// (bounded by the unchanged forced-stage read cap), so it re-grounds instead of spending
// a forced-stage correction. NF-2026-02288: a repeat while that recovery is still pending
// re-grounds too while the path's retries stay below VSCODE_LM_MAX_STALE_COORDINATE_RETRIES
// (counted per path, never reset by a path switch); only then does it spend forced-stage
// corrections and fail closed as before.
const VSCODE_LM_COORDINATES_SHIFTED_REFUSAL =
  "semantic_edit_stage_rejected:coordinates_shifted_requires_fresh_worker_pair:";
const VSCODE_LM_MAX_STALE_COORDINATE_RETRIES = 3;
function vscodeLmForcedStageRegrounds(toolName, result, stagedEdits) {
  if (toolName !== VSCODE_LM_STAGE_EDIT_TOOL || !result || result.ok !== false ||
      result.corrective !== true) return false;
  const reason = String(result.reason || "");
  if (!reason.startsWith(VSCODE_LM_COORDINATES_SHIFTED_REFUSAL)) return false;
  const recovery = vscodeLmPendingRecoveryOutput(stagedEdits);
  return Boolean(recovery) && recovery.path === reason.slice(VSCODE_LM_COORDINATES_SHIFTED_REFUSAL.length) &&
    stagedEdits.recoveryToolNames().length > 0 &&
    stagedEdits.staleCoordinateRetries() < VSCODE_LM_MAX_STALE_COORDINATE_RETRIES;
}

// NF-2026-02288: during a pending recovery, forced staging refuses a recovery-tool call it
// cannot authorize yet (a prepare before the fresh body read, a stale target). That refusal
// re-grounds the model with a tool result naming the range to re-prepare, within the same
// per-recovery retry bound; null means the bound is spent and the refusal counts as before.
function vscodeLmRecoveryCallReground(stagedEdits, calls) {
  if (!stagedEdits || typeof stagedEdits.regroundRecoveryCall !== "function" ||
      !vscodeLmPendingRecoveryOutput(stagedEdits)) return null;
  const names = stagedEdits.recoveryToolNames();
  if (!names.length || !calls.length || !calls.every((call) => call && names.includes(call.name))) return null;
  return stagedEdits.regroundRecoveryCall();
}

// Exact (non-glob) paths this request declared writable. During forced staging
// a worker may still read these, because a later required edit often has to
// call into one of them (NF-2026-00023).
function vscodeLmExactAllowedWrites(request) {
  const declared = request && Array.isArray(request.allowedWrites) ? request.allowedWrites : [];
  return new Set(declared.filter((entry) => typeof entry === "string" && entry && !/[*?[\]]/.test(entry)));
}

// Appended only to the text-protocol variant: that path honours bounded
// declared-file reads while staging; the native tool-call path does not.
const VSCODE_LM_FORCED_STAGE_READ_HINT =
  " If you must first see the exact current content of a file this task may write, " +
  "you may instead request one read-only Source Graph lookup with mode \"file\" and " +
  "query and target both set to that exact path; such reads are strictly limited.";

function vscodeLmMissingRequiredStageInstruction(nextMissing, native = false) {
  const stageNow = native
    ? `Call ${VSCODE_LM_STAGE_EDIT_TOOL} now`
    : `Output ONLY one ${VSCODE_LM_TOOL_REQUEST_SCHEMA} request for ${VSCODE_LM_STAGE_EDIT_TOOL}`;
  const readHint = native ? "" : VSCODE_LM_FORCED_STAGE_READ_HINT;
  if (nextMissing && nextMissing.recovery === true && nextMissing.path) {
    return `Required output ${nextMissing.path} needs recovery because earlier edits shifted its line numbers. ` +
      `Do not reuse earlier coordinates and do not emit a final edit envelope. First read a fresh bounded Source Graph body ` +
      `for ${nextMissing.path}, then stage the range again with ${VSCODE_LM_STAGE_EDIT_TOOL} using its CURRENT line numbers ` +
      `and expected_first_line/expected_last_line anchors taken from that read.` + readHint;
  }
  if (!nextMissing || !nextMissing.path || !nextMissing.action) {
    return `The bounded discovery phase is complete. Do not regenerate a full file or final edit envelope. ` +
      (native
        ? `${stageNow} with only the smallest required replacement/create.`
        : `${stageNow}.`) + readHint;
  }
  const action = nextMissing.action === "create" ? "v3_create" : nextMissing.action;
  return `Required output ${nextMissing.path} is still missing. Do not emit a final edit envelope. ` +
    `${stageNow} with operation ${nextMissing.action} (action ${action}) for ${nextMissing.path}.` + readHint;
}

function vscodeLmForcedStageCorrection(nextMissing) {
  return {
    ok: false,
    error: "vscode_lm_semantic_edit_stage_required",
    corrective: true,
    allowed_tool: VSCODE_LM_STAGE_EDIT_TOOL,
    ...(nextMissing && nextMissing.path ? { next_missing_path: nextMissing.path } : {}),
    ...(nextMissing && nextMissing.action ? { next_missing_action: nextMissing.action } : {}),
  };
}

function vscodeLmForcedStageMissingKey(nextMissing) {
  return nextMissing && nextMissing.action && nextMissing.path
    ? `${nextMissing.action}:${nextMissing.path}`
    : "";
}

const VSCODE_LM_MAX_FORCED_STAGE_CORRECTIONS = 2;
const VSCODE_LM_MAX_LINE_ONE_PINS = 2;
const VSCODE_LM_MAX_INVALID_JSON = 2;

// NF-2026-01980: a terminal forced-stage failure names WHY the last stage was
// refused, not only the outcome label. Bounded, printable, single line.
function vscodeLmBoundedStageRejectionReason(reason) {
  return String(reason || "").replace(/[^\x21-\x7e]+/g, "_").slice(0, 240);
}

function vscodeLmStageRequiredFailure(rejectionReason, protocolTrace, lastProtocolPreview, nextMissing = null) {
  const reason = vscodeLmBoundedStageRejectionReason(rejectionReason);
  const failure = vscodeLmProtocolFailure(
    reason ? `vscode_lm_semantic_edit_stage_required:${reason}` : "vscode_lm_semantic_edit_stage_required",
    protocolTrace, lastProtocolPreview,
  );
  if (reason) failure.rejectionReason = reason;
  if (nextMissing && nextMissing.path) {
    failure.missingRequiredOutput = nextMissing.path;
    failure.missingRequiredAction = nextMissing.action || "";
  }
  return failure;
}

function vscodeLmNoteForcedStageFailure(counter, nextMissing, protocolTrace, lastProtocolPreview, rejectionReason = "") {
  const key = vscodeLmForcedStageMissingKey(nextMissing);
  if (key !== counter.key) {
    counter.key = key;
    counter.count = 0;
  }
  // Live GLM runs use the first correction to acknowledge the phase boundary
  // in prose, then comply on the next turn. Keep both corrections bounded per
  // missing output; a third violation still terminalizes deterministically.
  if (counter.count >= VSCODE_LM_MAX_FORCED_STAGE_CORRECTIONS) {
    if (!rejectionReason) {
      throw vscodeLmProtocolFailure(
        "vscode_lm_semantic_edit_stage_required", protocolTrace, lastProtocolPreview,
      );
    }
    throw vscodeLmStageRequiredFailure(rejectionReason, protocolTrace, lastProtocolPreview, nextMissing);
  }
  counter.count += 1;
}

function vscodeLmMissingRequiredOutputs(stagedEdits) {
  return stagedEdits && typeof stagedEdits.missingRequired === "function"
    ? stagedEdits.missingRequired()
    : [];
}

// NF-2026-01980: the forced-stage selector names ONE next missing output, but a
// stage that completes ANY still-missing required output is real progress. Two
// claude-sonnet-5 runs staged a valid create of a later required output, kept
// the refusal budget of the earlier one, and died as stage_required. Progress
// on any missing output resets the bounded refusal count.
function vscodeLmNoteForcedStageProgress(counter, toolName, result, missingBefore) {
  if (toolName !== VSCODE_LM_STAGE_EDIT_TOOL || !result || result.ok !== true ||
      result.idempotent_replay === true) return false;
  const filePath = vscodeLmNormalizedPath(result.path);
  if (!filePath || !missingBefore.some((item) => item.path === filePath)) return false;
  counter.count = 0;
  return true;
}

// NF-2026-01980: a refused stage names the refusal and every exact path/action
// still owed, so the model can correct the request instead of guessing.
function vscodeLmForcedStageRejectionInstruction(toolName, result, stagedEdits, native = false) {
  const reason = vscodeLmBoundedStageRejectionReason(
    (result && (result.reason || result.error)) || "stage_rejected",
  );
  const expected = vscodeLmMissingRequiredOutputs(stagedEdits).map((item) =>
    `${item.path} (operation ${item.action}, action ${item.action === "create" ? "v3_create" : item.action})`);
  return `The ${String(toolName || VSCODE_LM_STAGE_EDIT_TOOL).slice(0, 120)} request was rejected: ${reason}. ` +
    (expected.length
      ? `Expected exactly one ${VSCODE_LM_STAGE_EDIT_TOOL} request for one of the still-missing required outputs: ${expected.join("; ")}. `
      : "") +
    vscodeLmMissingRequiredStageInstruction(vscodeLmNextStageOutput(stagedEdits), native);
}

function vscodeLmIsLineOnePin(input) {
  return Boolean(input)
    && input.operation === "replace_range"
    && Number(input.start_line) === 1
    && Number(input.end_line) === 1;
}

function vscodeLmNoteLineOnePin(counter, input, protocolTrace, lastProtocolPreview) {
  if (!vscodeLmIsLineOnePin(input)) return;
  counter.count = (counter.count || 0) + 1;
  if (counter.count > VSCODE_LM_MAX_LINE_ONE_PINS) {
    throw vscodeLmProtocolFailure(
      "vscode_lm_semantic_edit_no_progress", protocolTrace, lastProtocolPreview,
    );
  }
}

// NF-2026-01179: the bound itself is unchanged -- the same second malformed
// reply in a row is still terminal. Only its identity can differ, and the
// caller owns that choice by passing or withholding the output the request
// still owes. Reporting a generic transport error on a run that had already
// been told to stage a declared output, and then answered in prose, hid the one
// actionable fact: that output was never staged. Name it with the forced-stage
// identity whenever the caller supplies one; the transport error stays the
// outcome while the request owes nothing, and while the protocol has never
// asked for a stage at all, where the malformed reply is the whole story.
function vscodeLmNoteInvalidJson(counter, protocolTrace, lastProtocolPreview, nextMissing = null) {
  counter.count = (counter.count || 0) + 1;
  if (counter.count < VSCODE_LM_MAX_INVALID_JSON) return;
  if (!nextMissing) {
    throw vscodeLmProtocolFailure(
      "vscode_lm_text_protocol_invalid_json", protocolTrace, lastProtocolPreview,
    );
  }
  const stageRequired = vscodeLmProtocolFailure(
    "vscode_lm_semantic_edit_stage_required", protocolTrace, lastProtocolPreview,
  );
  stageRequired.missingRequiredOutput = nextMissing.path || "";
  stageRequired.missingRequiredAction = nextMissing.action || "";
  throw stageRequired;
}

const VSCODE_LM_WORKER_SOURCE_GRAPH_TOOL = "aiworkhub_worker_source_graph_query";
const VSCODE_LM_SOURCE_GRAPH_DUPLICATE_SCHEMA = "aiworkhub.vscode_lm.source_graph_duplicate.v1";
const VSCODE_LM_WORKER_SOURCE_GRAPH_READY_TIMEOUT_MS = 2000;
const VSCODE_LM_WORKER_SOURCE_GRAPH_READY_POLL_MS = 20;
// NF-2026-00907: bounded renewals of the readiness wait before failing.
const VSCODE_LM_WORKER_SOURCE_GRAPH_READY_ATTEMPTS = 3;
let vscodeLmWorkerSourceGraphReadyTimeoutMs = VSCODE_LM_WORKER_SOURCE_GRAPH_READY_TIMEOUT_MS;
let vscodeLmWorkerSourceGraphReadinessArmed = false;
let vscodeLmWorkerSourceGraphReadinessConsumed = false;
let vscodeLmWorkerSourceGraphReadinessWait = null;
let vscodeLmWorkerSourceGraphReadinessForceWaitForTest = false;
const vscodeLmWorkerSourceGraphReadyWaiters = [];

function vscodeLmProviderBridgeReady() {
  return Boolean(mcpClient && activeRepoIdentity);
}

function armVscodeLmProviderBridgeReadiness(options = {}) {
  vscodeLmWorkerSourceGraphReadinessArmed = true;
  if (options && options.forceWaitForTest) {
    vscodeLmWorkerSourceGraphReadinessForceWaitForTest = true;
  }
}

function resolveVscodeLmProviderBridgeReadiness() {
  const waiters = vscodeLmWorkerSourceGraphReadyWaiters.splice(0);
  for (const waiter of waiters) waiter();
}

function bindVscodeLmProviderBridgeForTest(binding) {
  mcpClient = binding && Object.prototype.hasOwnProperty.call(binding, "mcpClient")
    ? binding.mcpClient
    : null;
  vscodeLmWorkerMcpClient = binding && Object.prototype.hasOwnProperty.call(binding, "workerMcpClient")
    ? binding.workerMcpClient
    : null;
  activeRepoIdentity = binding && Object.prototype.hasOwnProperty.call(binding, "activeRepoIdentity")
    ? binding.activeRepoIdentity
    : null;
  if (vscodeLmProviderBridgeReady()) resolveVscodeLmProviderBridgeReadiness();
}

function resetVscodeLmWorkerSourceGraphReadinessForTest() {
  vscodeLmWorkerSourceGraphReadinessArmed = false;
  vscodeLmWorkerSourceGraphReadinessConsumed = false;
  vscodeLmWorkerSourceGraphReadinessWait = null;
  vscodeLmWorkerSourceGraphReadinessForceWaitForTest = false;
  vscodeLmWorkerSourceGraphReadyTimeoutMs = VSCODE_LM_WORKER_SOURCE_GRAPH_READY_TIMEOUT_MS;
  vscodeLmWorkerSourceGraphReadyWaiters.splice(0, vscodeLmWorkerSourceGraphReadyWaiters.length);
  mcpClient = null;
  vscodeLmWorkerMcpClient = null;
  managerLoopMcpClient = null;
  activeRepoIdentity = null;
}

function setVscodeLmWorkerSourceGraphReadyTimeoutMsForTest(timeoutMs) {
  const parsed = Number(timeoutMs);
  vscodeLmWorkerSourceGraphReadyTimeoutMs = Number.isFinite(parsed) && parsed >= 0
    ? parsed
    : VSCODE_LM_WORKER_SOURCE_GRAPH_READY_TIMEOUT_MS;
}

// NF-2026-00907: the first editor-hosted Source Graph call no longer burns a
// one-shot budget. The bounded wait is renewed up to
// VSCODE_LM_WORKER_SOURCE_GRAPH_READY_ATTEMPTS times (re-kicking the window
// bind each round), concurrent callers share the one in-flight wait, and the
// readiness is only marked consumed after every round expired unbound.
async function waitVscodeLmWorkerSourceGraphReadiness() {
  for (let attempt = 0; attempt < VSCODE_LM_WORKER_SOURCE_GRAPH_READY_ATTEMPTS; attempt += 1) {
    try {
      if (extensionContext) getMcpClient(extensionContext);
    } catch (_err) { /* remain unbound until the window bind lands or the budget expires */ }
    if (vscodeLmProviderBridgeReady()) return;
    const deadline = Date.now() + vscodeLmWorkerSourceGraphReadyTimeoutMs;
    while (Date.now() < deadline) {
      if (vscodeLmProviderBridgeReady()) return;
      await new Promise((resolve) => {
        vscodeLmWorkerSourceGraphReadyWaiters.push(resolve);
        setTimeout(resolve, VSCODE_LM_WORKER_SOURCE_GRAPH_READY_POLL_MS);
      });
    }
    if (vscodeLmProviderBridgeReady()) return;
  }
  vscodeLmWorkerSourceGraphReadinessConsumed = true;
  const error = new Error("vscode_lm_mcp_unavailable");
  error.readinessAttempts = VSCODE_LM_WORKER_SOURCE_GRAPH_READY_ATTEMPTS;
  throw error;
}

async function awaitVscodeLmWorkerSourceGraphReadinessOnce() {
  if (vscodeLmProviderBridgeReady()) return;
  if (vscodeLmWorkerSourceGraphReadinessConsumed) {
    throw new Error("vscode_lm_mcp_unavailable");
  }
  if (!vscodeLmWorkerSourceGraphReadinessArmed) return;
  if (!extensionContext && !vscodeLmWorkerSourceGraphReadinessForceWaitForTest) return;
  if (!vscodeLmWorkerSourceGraphReadinessWait) {
    const wait = waitVscodeLmWorkerSourceGraphReadiness().finally(() => {
      if (vscodeLmWorkerSourceGraphReadinessWait === wait) vscodeLmWorkerSourceGraphReadinessWait = null;
    });
    vscodeLmWorkerSourceGraphReadinessWait = wait;
  }
  return vscodeLmWorkerSourceGraphReadinessWait;
}

// A no-progress streak of Source Graph calls: novel source evidence or a staged
// edit resets it (NF1260/NF1290), while duplicate and forced-stage limits stay.
// It keeps the NF1179 12+4 value as a literal now that the post-source turn
// allowance it was derived from is gone (NF-2026-01632).
const VSCODE_LM_MAX_SOURCE_GRAPH_WITHOUT_EDIT = 16;
// NF-2026-02246: exact repeats with an identical reply tolerated before no-progress.
// Re-querying the same focus after a page is normal orientation, so two is too few.
const VSCODE_LM_MAX_IDENTICAL_SOURCE_GRAPH_REPEATS = 4;

// A paged reply carries its bytes as UTF-8 text, or base64 when the page is not valid UTF-8.
function vscodeLmIsPagedSourceGraphReply(result) {
  return result.content_encoding === "base64" || result.content_encoding === "utf-8";
}

// A non-paged reply carries `content` as a JSON string, or as an already-parsed object
// when the server returns structured content. A non-JSON string still throws.
function vscodeLmSourceGraphReplyPayload(result) {
  return typeof result.content === "string" ? JSON.parse(result.content) : result.content;
}

// Validate the backend's byte-page contract, not a partially decoded JSON page.
function vscodeLmSourceGraphPageBytes(result) {
  const encoding = result.content_encoding;
  if (typeof result.content !== "string" ||
      (encoding !== "utf-8" && !/^[A-Za-z0-9+/]*={0,2}$/.test(result.content)) ||
      !/^[a-f0-9]{64}$/i.test(result.content_sha256 || "") ||
      !/^[a-f0-9]{64}$/i.test(result.page_sha256 || "") ||
      !Number.isInteger(result.page_index) || result.page_index < 0 ||
      !Number.isInteger(result.page_count) || result.page_index >= result.page_count ||
      !Number.isInteger(result.full_bytes) || result.full_bytes < result.bytes ||
      !Number.isInteger(result.bytes) || result.bytes < 1) return null;
  const bytes = Buffer.from(result.content, encoding === "utf-8" ? "utf8" : "base64");
  const roundTrips = encoding === "utf-8"
    ? bytes.toString("utf8") === result.content
    : bytes.toString("base64") === result.content;
  if (bytes.length !== result.bytes || !roundTrips ||
      crypto.createHash("sha256").update(bytes).digest("hex") !== result.page_sha256) return null;
  return bytes;
}

// A `file` reply has no per-row source: its evidence is one window of one file version.
function vscodeLmSourceGraphFileEvidenceKey(payload) {
  const context = Array.isArray(payload.contexts) ? payload.contexts[0] : null;
  if (!context || typeof context !== "object") return "";
  const text = (value) => (typeof value === "string" ? value.trim() : "");
  const file = context.file && typeof context.file === "object" ? context.file : {};
  const filePath = text(context.file_path) || text(file.file_path);
  const sourceHash = text(file.source_hash).toLowerCase();
  const preview = context.source_preview;
  if (!filePath || !/^[a-f0-9]{64}$/.test(sourceHash) ||
      typeof preview !== "string" || !preview.trim()) return "";
  const first = context.source_preview_line_start;
  const last = context.source_preview_line_end;
  const ranged = first !== undefined || last !== undefined;
  if (ranged && !(Number.isInteger(first) && first >= 1 &&
      Number.isInteger(last) && last >= first)) return "";
  const returnedWindow = ranged ? first + "-" + last
    : crypto.createHash("sha256").update(preview, "utf8").digest("hex");
  return JSON.stringify(["file", filePath, sourceHash, returnedWindow]);
}

// Distinct requests alone are not progress. Novel backend source evidence
// resets the bounded no-progress streak. An exact repeat is never executed: it
// gets the duplicate corrective, and trips no-progress only after
// VSCODE_LM_MAX_IDENTICAL_SOURCE_GRAPH_REPEATS consecutive repeats with no other
// tool call or edit in between (NF-2026-02246).
function createVscodeLmSourceGraphGuard() {
  let lastIdentity = "";
  let duplicates = 0;
  let callsSinceEdit = 0;
  let progressRevision = 0;
  const seenStages = new Set();
  const seenEvidence = new Set();
  const pages = new Map();
  const raw = (value) => String(value == null ? "" : value);
  const normalize = (value) => raw(value).trim();
  const identityFor = (call) => {
    const name = String(call.name || "").trim();
    if (name !== "aiworkhub_manager_source_graph_query" &&
        name !== VSCODE_LM_WORKER_SOURCE_GRAPH_TOOL) return "";
    const input = call.input || {};
    const mode = normalize(input.mode).toLowerCase();
    return JSON.stringify([
      name, mode, mode === "bodygrep" ? raw(input.query) : normalize(input.query),
      normalize(input.target).replace(/\\/g, "/"), normalize(input.workflow_stage).toLowerCase(),
      normalize(input.bundle_type).toLowerCase(),
      normalize(input.cursor), normalize(input.continuation_cursor),
    ]);
  };
  return {
    isDuplicate(call) {
      const identity = identityFor(call);
      return Boolean(identity) && identity === lastIdentity;
    },
    before(call) {
      const identity = identityFor(call);
      if (!identity) {
        // Any other tool call between two Source Graph calls ends a repeat run.
        lastIdentity = "";
        duplicates = 0;
        return null;
      }
      callsSinceEdit += 1;
      if (callsSinceEdit > VSCODE_LM_MAX_SOURCE_GRAPH_WITHOUT_EDIT) {
        throw new Error("vscode_lm_source_graph_no_progress");
      }
      if (identity !== lastIdentity) {
        lastIdentity = identity;
        duplicates = 0;
        return null;
      }
      duplicates += 1;
      if (duplicates > VSCODE_LM_MAX_IDENTICAL_SOURCE_GRAPH_REPEATS) {
        throw new Error("vscode_lm_source_graph_no_progress");
      }
      return {
        ok: false,
        schema_id: VSCODE_LM_SOURCE_GRAPH_DUPLICATE_SCHEMA,
        duplicate: true,
        error: "vscode_lm_source_graph_duplicate",
        corrective: true,
      };
    },

    observed(call, result) {
      // Only backend replies reaching this shared dispatcher can earn progress;
      // query/cursor/receipt churn and generic ok envelopes never do.
      if (!identityFor(call) || !result || result.ok !== true ||
          result.tool !== "source_graph" ||
          !["canonical", "rework_overlay", "candidate_overlay"].includes(result.authority_source) ||
          !normalize(result.authority_repo) ||
          normalize(result.mode) !== normalize(call.input && call.input.mode)) return;
      const keys = [];
      if (vscodeLmIsPagedSourceGraphReply(result)) {
        const chunk = vscodeLmSourceGraphPageBytes(result);
        const input = call.input || {};
        const chainIdentity = JSON.stringify([call.name, input.mode, input.query, input.target,
          result.authority_source, result.authority_repo, result.page_count, result.full_bytes]);
        const prior = pages.get(result.content_sha256);
        const cursor = normalize(input.continuation_cursor);
        if (!chunk || !["body", "file", "function", "class"].includes(result.mode) ||
            !(result.hit_count > 0) || !normalize(input.query) ||
            (result.page_index === 0 ? Boolean(cursor) : (!cursor || !prior ||
              prior.identity !== chainIdentity || prior.nextIndex !== result.page_index ||
              prior.cursor !== cursor))) return;
        pages.set(result.content_sha256, {
          identity: chainIdentity, nextIndex: result.page_index + 1,
          cursor: normalize(result.continuation_cursor),
        });
        // A chunk may split UTF-8 or JSON. Hash its verified raw bytes, never
        // truncate/decode it into a guessed source record.
        keys.push("page:" + result.page_sha256);
      } else {
        let payload;
        try { payload = vscodeLmSourceGraphReplyPayload(result); } catch (_err) { return; }
        if (!payload || !Array.isArray(payload.matches)) return;
        for (const row of payload.matches) {
          if (!row || !normalize(row.file_path) ||
              !Number.isInteger(row.line_start) || row.line_start < 1 ||
              !Number.isInteger(row.line_end) || row.line_end < row.line_start ||
              row.freshness && ["stale", "missing"].includes(row.freshness.state)) continue;
          const sourceHash = row.source_hash || row.freshness && row.freshness.disk_source_hash || "";
          const source = normalize(row.source);
          const indexed = normalize(row.qualname) && normalize(row.kind) &&
            normalize(row.signature);
          if (!(source && /^[a-f0-9]{64}$/i.test(sourceHash)) && !indexed) continue;
          keys.push(JSON.stringify([row.file_path, sourceHash, row.line_start,
            row.line_end, row.qualname || "", source || row.signature]));
        }
        if (normalize(result.mode) === "file") {
          const fileKey = vscodeLmSourceGraphFileEvidenceKey(payload);
          if (fileKey) keys.push(fileKey);
        }
      }
      let progressed = false;
      for (const key of keys) {
        if (!seenEvidence.has(key)) { seenEvidence.add(key); progressed = true; }
      }
      if (progressed) { callsSinceEdit = 0; progressRevision += 1; }
    },
    staged(result, validatedStage = false) {
      lastIdentity = ""; // NF-2026-02246: any edit attempt ends an exact-repeat run.
      duplicates = 0;
      if (result && result.ok === true && result.idempotent_replay !== true) {
        callsSinceEdit = 0;
        if (validatedStage && result.schema_id === "aiworkhub.vscode_lm.staged_edit_receipt.v1") {
          const identity = JSON.stringify([result.operation, result.path, result.content_sha256]);
          if (!seenStages.has(identity)) { seenStages.add(identity); progressRevision += 1; }
        }
      }
    },
    progressRevision() { return progressRevision; },
    sourceEvidenceRevision() { return seenEvidence.size; }, stageRevision() { return Math.max(0, seenStages.size - 1); }, // ranges after the first (NF-2026-01385)
  };
}

// NF-2026-01632: the one progress watchdog both agent loops share. A provider
// turn is stalled unless it moved the guard's progress, source-evidence or stage
// revision; any movement resets the streak. The first Source Graph
// acknowledgement also starts a fresh window, because the work phase (and the
// post-source allowance this replaces) begins there.
function createVscodeLmProgressWatchdog(sourceGraphGuard, sourceGraphAcknowledged) {
  const mark = () => JSON.stringify([
    sourceGraphGuard.progressRevision(),
    sourceGraphGuard.sourceEvidenceRevision(),
    sourceGraphGuard.stageRevision(),
    Boolean(sourceGraphAcknowledged()),
  ]);
  let lastMark = null;
  let turnsWithoutProgress = 0;
  return {
    // Called once at the top of every turn: the turn before it either moved a
    // revision or it extends the stalled streak.
    beginTurn() {
      const current = mark();
      turnsWithoutProgress = lastMark !== null && current === lastMark ? turnsWithoutProgress + 1 : 0;
      lastMark = current;
      return turnsWithoutProgress;
    },
    // Forced staging is not bounded by protocol limits alone (an idempotent
    // restage is not progress), so it gets a fresh stall window, not none.
    restart() { turnsWithoutProgress = 0; },
    turnsWithoutProgress() { return turnsWithoutProgress; },
  };
}

async function invokeVscodeLmProtocolTool(call, requestId, invokeTool, stagedEdits, providerCallId = "", sourceGraphGuard = null) {
  const toolName = String(call && call.name || "").trim();
  if (toolName === VSCODE_LM_STAGE_EDIT_TOOL) {
    const result = await stagedEdits.stage(call.input,
      (semanticCall) => invokeTool(semanticCall, requestId, providerCallId));
    if (sourceGraphGuard) sourceGraphGuard.staged(result, true);
    return result;
  }
  if (toolName === VSCODE_LM_FINALIZE_EDIT_TOOL) {
    return stagedEdits.finalize(call.input && call.input.summary);
  }
  if (sourceGraphGuard) {
    const duplicate = sourceGraphGuard.before(call);
    if (duplicate) return duplicate;
  }
  if (toolName === VSCODE_LM_WORKER_SOURCE_GRAPH_TOOL) {
    await awaitVscodeLmWorkerSourceGraphReadinessOnce();
  }
  if (toolName === "aiworkhub_worker_semantic_edit_apply") {
    const fidelity = vscodeLmFidelityError(call.input && call.input.new, "", "worker_apply");
    if (fidelity) return { ok: false, reason: fidelity };
  }
  const result = await invokeTool({ ...call, name: toolName }, requestId, providerCallId);
  stagedEdits.noteRecoverySourceGraph(call, result);
  if (sourceGraphGuard) sourceGraphGuard.observed(call, result);
  if (toolName.startsWith("aiworkhub_worker_semantic_edit_")) {
    stagedEdits.observeSemanticEdit(call, result);
    if (sourceGraphGuard) sourceGraphGuard.staged(result);
  }
  return result;
}

function vscodeLmProtocolToolTransport(toolName) {
  const normalized = String(toolName || "").trim();
  return normalized === VSCODE_LM_STAGE_EDIT_TOOL || normalized === VSCODE_LM_FINALIZE_EDIT_TOOL
    ? "offline_staged"
    : "mcp";
}

function glmTextToolProtocolPrompt(prompt, allowedWrites, sourceGraphPrefetched = false, pathContracts = {}, requestKind = "worker") {
  const qualityReview = requestKind === "quality_review";
  const isWorker = requestKind === "worker" || qualityReview;
  const toolNames = vscodeLmToolsForRequest(
    { request_kind: requestKind }, true,
  ).map((tool) => tool.name);
  const sourceGraphToolName = isWorker ? "aiworkhub_worker_source_graph_query" : "aiworkhub_manager_source_graph_query";
  const editStageName = VSCODE_LM_STAGE_EDIT_TOOL;
  const editFinalizeName = VSCODE_LM_FINALIZE_EDIT_TOOL;
  const basePrompt = qualityReview
    ? `${prompt}\n\nAIWorkHub quality-review contract:\n` +
      `- You MUST finish by calling aiworkhub_worker_quality_review_submit exactly once.\n` +
      `- Do not output a coding edit envelope, prose-only verdict, or simulated tool receipt.\n`
    : glmAgentProtocolPrompt(prompt, allowedWrites, pathContracts);
  return `${basePrompt}\n` +
    `This provider does not expose native tool calling. Use the strict JSON transport below.\n` +
    `The absence of native toolCalling does not mean tools are unavailable: the AIWorkHub tools listed below remain callable through this strict JSON bridge, so never report that MCP/callable tools are missing while that list is present.\n` +
    (sourceGraphPrefetched
      ? `- The bridge has already executed the mandatory initial Source Graph request and supplies its result below. Request more tools only when needed.\n`
      : `- Your FIRST response MUST be a Source Graph request and nothing else.\n`) +
    `- For every tool call output ONLY the strict envelope shape: {"schema_id":"${VSCODE_LM_TOOL_REQUEST_SCHEMA}","name":"${sourceGraphToolName}","input":{"mode":"<intentional mode>","query":"...","target":null,"workflow_stage":"<current stage>"}}\n` +
    `- Use mode=focus only for broad orientation. For an exact indexed file use mode=file with query and target both equal to that repo-relative path; for an exact symbol use mode=body with query equal to the indexed symbol and target equal to its repo-relative file.\n` +
    `- Never coerce or repeat mode=focus for an exact file/body lookup; preserve the intentional mode, target, and workflow_stage in the tool input.\n` +
    (qualityReview
      ? `- The only successful terminal action is an authenticated aiworkhub_worker_quality_review_submit request.\n`
      : `- After each tool result, either request another allowlisted tool or output the final ${VSCODE_LM_EDIT_RESPONSE_SCHEMA} object.\n` +
        `- Canonical stage request (replace_range) uses the exact Source Graph range plus the exact text of that range's first and last line. A one-line pin of line 1 is not a complete replacement: {"schema_id":"${VSCODE_LM_TOOL_REQUEST_SCHEMA}","name":"${editStageName}","input":{"operation":"replace_range","file_path":"<allowed-path>","start_line":"<source-graph-start>","end_line":"<source-graph-end>","expected_first_line":"<exact text of the first line of that range>","expected_last_line":"<exact text of the last line of that range>","new":"<complete replacement for that range>"}}\n` +
        `- Edit an existing file by calling ${editStageName} replace_range directly with the exact start_line/end_line, the exact text of that range's first and last line as expected_first_line/expected_last_line, and the complete replacement; it needs no prior prepare; one stage per turn. If the stage is refused with semantic_edit_anchor_mismatch, restage using start_line/end_line from the returned candidates or numbered_context. Do not call manager semantic-edit prepare/apply.\n` +
        `- Canonical stage request (create): {"schema_id":"${VSCODE_LM_TOOL_REQUEST_SCHEMA}","name":"${editStageName}","input":{"operation":"create","file_path":"<allowed-path>","content":"<full file content>"}}\n` +
        `- Canonical finalize request: {"schema_id":"${VSCODE_LM_TOOL_REQUEST_SCHEMA}","name":"${editFinalizeName}","input":{"summary":"<short applied summary>"}}\n`) +
    `- Allowed tool names: ${JSON.stringify(toolNames)}.\n` +
    `- Never wrap JSON in Markdown or add prose.`;
}

function vscodeLmCancellationPromise(cancellationToken) {
  if (!cancellationToken) return null;
  return new Promise((_resolve, reject) => {
    const rejectCancelled = () => reject(new Error("vscode_lm_request_cancelled"));
    if (cancellationToken.isCancellationRequested) {
      rejectCancelled();
      return;
    }
    if (typeof cancellationToken.onCancellationRequested === "function") {
      const disposable = cancellationToken.onCancellationRequested(rejectCancelled);
      if (disposable && typeof disposable.dispose === "function") {
        // The listener is intentionally tiny and request-bounded. VS Code
        // disposes it with the token source; callers also stop retaining the
        // raced promise as soon as either branch settles.
      }
    } else if (cancellationToken.cancelled && typeof cancellationToken.cancelled.then === "function") {
      cancellationToken.cancelled.then(rejectCancelled, rejectCancelled);
    }
  });
}

async function raceVscodeLmCancellation(value, cancellationToken) {
  throwIfVscodeLmCancelled(cancellationToken);
  const providerPromise = Promise.resolve(value);
  // A provider may ignore the VS Code token and reject minutes after the
  // bridge has released its claim. Always attach a terminal handler.
  providerPromise.catch(() => {});
  const cancellationPromise = vscodeLmCancellationPromise(cancellationToken);
  const result = cancellationPromise
    ? await Promise.race([providerPromise, cancellationPromise])
    : await providerPromise;
  throwIfVscodeLmCancelled(cancellationToken);
  return result;
}

async function collectVscodeLmResponseText(response, onProviderPart = null, cancellationToken = null) {
  const textParts = [];
  const observations = { text: [], stream: [] };
  const partCounts = { total: 0, data: 0 }; // NF-2026-02288: a data-only turn is no progress.
  // VS Code documents `response.text` as a filtered view of `response.stream`,
  // not an independent response channel.  Draining the filtered view first
  // can consume and discard non-text parts before diagnostics or a native
  // compatibility path can observe them.  The typed stream is therefore the
  // authority; use `text` only for older/custom responses with no stream.
  // NF-2026-00706: bytes are counted while streaming so an oversized reply is
  // stopped at the cap instead of drained, and the failure keeps a bounded
  // trace of the turn (sizes and part shapes only, never response text).
  const sizeTrace = { text_bytes: 0, text_parts: 0, recent_part_bytes: [] };
  let oversized = false;
  const oversizedError = (channel) => {
    const error = new Error("vscode_lm_text_response_too_large");
    error.responseDiagnostics = {
      channel,
      max_bytes: VSCODE_LM_MAX_EMULATED_RESPONSE_BYTES,
      bytes_received: sizeTrace.text_bytes,
      text_parts: sizeTrace.text_parts,
      parts_total: partCounts.total,
      data_parts: partCounts.data,
      recent_part_bytes: sizeTrace.recent_part_bytes.slice(),
      non_text_parts: observations[channel] ? observations[channel].slice() : [],
      stream_stopped_early: oversized,
    };
    return error;
  };
  const collectParts = async (iterable, channel) => {
    if (!iterable || typeof iterable[Symbol.asyncIterator] !== "function") return;
    const iterator = iterable[Symbol.asyncIterator]();
    while (true) {
      const step = await raceVscodeLmCancellation(iterator.next(), cancellationToken);
      if (!step || step.done) break;
      const part = step.value;
      throwIfVscodeLmCancelled(cancellationToken);
      partCounts.total += 1;
      if (vscodeLmIsDataPart(part)) partCounts.data += 1;
      if (typeof onProviderPart === "function") {
        try { onProviderPart(part); } catch (_err) { /* liveness only */ }
      }
      const responseText = languageModelResponseText(part);
      if (responseText) {
        textParts.push(responseText);
        const partBytes = Buffer.byteLength(responseText, "utf8");
        sizeTrace.text_bytes += partBytes;
        sizeTrace.text_parts += 1;
        sizeTrace.recent_part_bytes.push(partBytes);
        if (sizeTrace.recent_part_bytes.length > 8) sizeTrace.recent_part_bytes.shift();
        if (sizeTrace.text_bytes > VSCODE_LM_MAX_EMULATED_RESPONSE_BYTES) {
          oversized = true;
          if (typeof iterator.return === "function") {
            try { Promise.resolve(iterator.return()).catch(() => {}); } catch (_err) { /* best effort */ }
          }
          throw oversizedError(channel);
        }
      } else if (observations[channel].length < 4) {
        const value = part && part.value;
        observations[channel].push({
          part_type: typeof part,
          part_constructor: String(part && part.constructor && part.constructor.name || ""),
          keys: part && typeof part === "object" ? Object.keys(part).slice(0, 8) : [],
          value_type: typeof value,
          value_constructor: String(value && value.constructor && value.constructor.name || ""),
        });
      }
    }
  };
  const textChannel = response && response.text;
  const streamChannel = response && response.stream;
  const usedChannel = streamChannel && typeof streamChannel[Symbol.asyncIterator] === "function"
    ? "stream"
    : "text";
  if (usedChannel === "stream") {
    await collectParts(streamChannel, "stream");
  } else {
    await collectParts(textChannel, "text");
  }
  const text = textParts.join("").trim();
  if (!text) {
    const error = new Error("vscode_lm_empty_response");
    error.responseDiagnostics = {
      text_channel_available: Boolean(textChannel && typeof textChannel[Symbol.asyncIterator] === "function"),
      stream_channel_available: Boolean(streamChannel && typeof streamChannel[Symbol.asyncIterator] === "function"),
      text_parts: observations.text,
      stream_parts: observations.stream,
      ...(partCounts.total > 0 && partCounts.data === partCounts.total ? { data_only: true } : {}),
    };
    throw error;
  }
  if (Buffer.byteLength(text, "utf8") > VSCODE_LM_MAX_EMULATED_RESPONSE_BYTES) {
    throw oversizedError(usedChannel);
  }
  return text;
}

function parseVscodeLmJsonEnvelope(text, { preferFinal = false } = {}) {
  const source = String(text || "").trim();
  const normalize = (candidate) => {
    if (!candidate || typeof candidate !== "object" || Array.isArray(candidate)) return null;
    if ([VSCODE_LM_TOOL_REQUEST_SCHEMA, VSCODE_LM_EDIT_RESPONSE_SCHEMA, VSCODE_LM_EDIT_RESPONSE_SCHEMA_V2, VSCODE_LM_EDIT_RESPONSE_SCHEMA_V1].includes(candidate.schema_id)) {
      return candidate;
    }
    // GLM custom endpoints commonly serialize a function request using an
    // OpenAI-style object even when VS Code reports toolCalling=false.  Map
    // only one allowlisted read-only AIWorkHub call into our private schema.
    let call = candidate;
    if (Array.isArray(candidate.tool_calls) && candidate.tool_calls.length === 1) {
      [call] = candidate.tool_calls;
    }
    if (call && call.function && typeof call.function === "object") call = call.function;
    const name = String((call && (call.name || call.tool)) || "");
    let input = call && (call.input !== undefined ? call.input : call.arguments);
    if (typeof input === "string") {
      try { input = JSON.parse(input); } catch (_err) { return null; }
    }
    if (VSCODE_LM_PRIVATE_TOOLS.some((tool) => tool.name === name) &&
        input && typeof input === "object" && !Array.isArray(input)) {
      return { schema_id: VSCODE_LM_TOOL_REQUEST_SCHEMA, name, input };
    }
    // Likewise tolerate an omitted final schema only when the complete edit
    // response shape is unmistakable; downstream validation still enforces
    // allowed paths and complete UTF-8 file contents.
    if (typeof candidate.summary === "string" && Array.isArray(candidate.edits) && Array.isArray(candidate.creates)) {
      return { ...candidate, schema_id: VSCODE_LM_EDIT_RESPONSE_SCHEMA };
    }
    if (typeof candidate.summary === "string" && Array.isArray(candidate.files)) {
      return { ...candidate, schema_id: VSCODE_LM_EDIT_RESPONSE_SCHEMA_V1 };
    }
    // NF-2026-00168 / NF166: a substantive GLM correctness-review response may
    // omit the tool-request wrapper entirely and emit the review findings
    // object directly (optionally alongside a summary/verdict). Re-wrap any
    // such findings-bearing object as the single allowlisted worker
    // quality-review submit request. Downstream role gates keep manager/worker
    // authority fail-closed: only a quality_review request can invoke it.
    if (!name && Array.isArray(candidate.findings)) {
      const input = { findings: candidate.findings };
      if (typeof candidate.packet_sha256 === "string") input.packet_sha256 = candidate.packet_sha256;
      if (typeof candidate.lens === "string") input.lens = candidate.lens;
      return {
        schema_id: VSCODE_LM_TOOL_REQUEST_SCHEMA,
        name: "aiworkhub_worker_quality_review_submit",
        input,
      };
    }
    return null;
  };
  let payload;
  try {
    payload = normalize(JSON.parse(source));
    if (!payload) throw new Error("unsupported_json_shape");
  } catch (_err) {
    // Some VS Code LM providers prepend a short explanation or wrap an
    // otherwise valid envelope in a Markdown JSON fence even when instructed
    // not to.  Recover exactly one supported top-level object without ever
    // evaluating text, accepting nested tool input braces, or silently
    // choosing between multiple envelopes.
    const candidates = [];
    let start = -1;
    let depth = 0;
    let inString = false;
    let escaped = false;
    for (let index = 0; index < source.length; index += 1) {
      const char = source[index];
      if (inString) {
        if (escaped) escaped = false;
        else if (char === "\\") escaped = true;
        else if (char === '"') inString = false;
        continue;
      }
      if (char === '"') {
        inString = true;
        continue;
      }
      if (char === "{") {
        if (depth === 0) start = index;
        depth += 1;
      } else if (char === "}" && depth > 0) {
        depth -= 1;
        if (depth === 0 && start >= 0) {
          const candidateText = source.slice(start, index + 1);
          try {
            const candidate = JSON.parse(candidateText);
            const normalized = normalize(candidate);
            if (normalized) candidates.push(normalized);
          } catch (_candidateErr) {
            // Keep scanning; malformed prose fragments are not envelopes.
          }
          start = -1;
        }
      }
    }
    const uniqueCandidates = [];
    const seen = new Set();
    for (const candidate of candidates) {
      const identity = JSON.stringify(candidate);
      if (!seen.has(identity)) {
        seen.add(identity);
        uniqueCandidates.push(candidate);
      }
    }
    if (uniqueCandidates.length === 1) return uniqueCandidates[0];
    if (preferFinal) {
      const finals = uniqueCandidates.filter((candidate) =>
        candidate.schema_id === VSCODE_LM_EDIT_RESPONSE_SCHEMA || candidate.schema_id === VSCODE_LM_EDIT_RESPONSE_SCHEMA_V2 || candidate.schema_id === VSCODE_LM_EDIT_RESPONSE_SCHEMA_V1
      );
      // Text-only GLM endpoints may narrate or restate the prompt's example
      // envelope before emitting the real final object. The last complete
      // final envelope is the provider's answer; downstream validation still
      // fail-closes schema, allowed path, content and required output.
      if (finals.length >= 1) return finals[finals.length - 1];
    }
    const toolRequests = uniqueCandidates.filter(
      (candidate) => candidate.schema_id === VSCODE_LM_TOOL_REQUEST_SCHEMA,
    );
    // Providers may echo a protocol example before their actual request.
    // Every bridge tool is read-only and allowlisted; selecting the last
    // complete request is deterministic and still passes the normal name,
    // input-size, Source Graph ordering and invocation gates below.  Once
    // Source Graph is acknowledged a final envelope still wins above.
    if (toolRequests.length >= 1) return toolRequests[toolRequests.length - 1];
    if (uniqueCandidates.length !== 1) {
      const error = new Error(uniqueCandidates.length > 1
        ? "vscode_lm_text_protocol_ambiguous_json"
        : "vscode_lm_text_protocol_invalid_json");
      error.protocolPreview = source.slice(0, 768).replace(/\s+/g, " ");
      throw error;
    }
    [payload] = uniqueCandidates;
  }
  if (!payload || typeof payload !== "object" || Array.isArray(payload)) {
    throw new Error("vscode_lm_text_protocol_invalid_object");
  }
  return payload;
}

function vscodeLmProtocolFailure(code, trace, preview = "") {
  const error = new Error(code);
  error.protocolPreview = sanitizeStderrChunk(String(preview || "")).slice(0, 768);
  error.protocolTrace = Array.isArray(trace) ? trace.slice(-16) : [];
  return error;
}

function throwIfVscodeLmCancelled(cancellationToken) {
  if (cancellationToken && cancellationToken.isCancellationRequested) {
    throw new Error("vscode_lm_request_cancelled");
  }
}

// NF389: atomic single-flight dedup + deterministic bounded provider-call id.
// Concurrent identical sendRequest calls (same requestId + model + canonical
// messages) execute exactly once; waiters replay the same Promise. State is
// removed on settle (success, failure or cancellation) so failures retry.
const vscodeLmInFlightCalls = new Map();

function canonicalizeVscodeLmMessages(messages) {
  return JSON.stringify(
    (Array.isArray(messages) ? messages : []).map((message) => {
      if (!message || typeof message !== "object") return { role: "unknown" };
      return { role: message.role, content: message.content };
    }),
  );
}

function synthesizeVscodeLmProviderCallId(requestId, turn, canonicalMessages, modelKey, canonicalOptions) {
  // NF389 sealed correction: the synthesized identity is aligned with the
  // single-flight key — model identity and canonical options/tool context
  // participate, so a different model or tool set cannot collapse into the
  // same provider-call id.
  const raw = [
    String(requestId || ""),
    String(turn),
    String(canonicalMessages || ""),
    String(modelKey || ""),
    String(canonicalOptions || ""),
  ].join("\n");
  // NF389 rework: SHA-256 replaces the 32-bit FNV-1a so the synthesized id is
  // collision-resistant. 28 base36 characters carry ~144 bits of the digest
  // (above the 128-bit floor) and stay within the 32-character Python bound.
  const digest = crypto.createHash("sha256").update(raw, "utf8").digest("hex");
  const base36 = BigInt(`0x${digest}`).toString(36).padStart(28, "0");
  return `pci_${base36.slice(0, 28)}`;
}

const VSCODE_LM_REQUEST_JUSTIFICATION = "Run this explicitly queued AIWorkHub repository task using the user's existing VS Code model authorization.";
const VSCODE_LM_EFFORT_KEY_RANK = Object.freeze(Object.assign(Object.create(null), {
  minimal: 10, none: 10, off: 10, low: 20, med: 30, medium: 30, standard: 30,
  medhigh: 40, mediumhigh: 40, high: 50, extrahigh: 60, veryhigh: 60, xhigh: 60,
  highest: 70, max: 70, maximum: 70, ultra: 70, ultrahigh: 70,
}));
const VSCODE_LM_REQUIRED_EFFORT_RANK = Object.freeze(Object.assign(Object.create(null), {
  canonical_medium_high: 40,
  canonical_high: 50,
  canonical_maximum: 50,
}));

function vscodeLmCanonicalEffortKey(name) {
  return String(name || "").trim().toLowerCase().replace(/[^a-z0-9]+/g, "");
}

function vscodeLmOwnRank(table, name) {
  const key = vscodeLmCanonicalEffortKey(name);
  return Object.prototype.hasOwnProperty.call(table, key) ? table[key] : undefined;
}

function vscodeLmDeclaredEffortControl(model) {
  const caps = model && model.capabilities;
  if (!caps || typeof caps !== "object" || Array.isArray(caps)) return null;
  const nested = caps.effortControl && typeof caps.effortControl === "object" && !Array.isArray(caps.effortControl)
    ? caps.effortControl
    : caps;
  const optionKey = String(nested.effortOptionKey || nested.optionKey || "").trim();
  if (!optionKey) return null;
  const rawKeys = nested.effortKeys || nested.keys;
  const keys = Array.isArray(rawKeys)
    ? rawKeys.map((key) => String(key || "").trim()).filter(Boolean)
    : [];
  return { optionKey, keys };
}

function vscodeLmCanonicalProfile(request) {
  const profile = request && request.reasoning_decision && String(request.reasoning_decision.profile || "");
  if (profile === "canonical_maximum" || profile === "canonical_high" || profile === "canonical_medium_high") {
    return profile;
  }
  return request && request.request_kind === "quality_review" ? "canonical_maximum" : "canonical_high";
}

function vscodeLmNormalizeEffortForControl(profile, control) {
  if (!control || !control.optionKey) {
    return {
      status: "unsupported",
      applied: false,
      applied_key: null,
      option_key: null,
      mapping: "none",
      detail: "route declares no reasoning-effort control",
    };
  }
  if (!control.keys.length) {
    return {
      status: "provider_default",
      applied: false,
      applied_key: null,
      option_key: control.optionKey,
      mapping: "none",
      detail: "route exposes the control but declares no selectable keys",
    };
  }
  const ranked = [];
  const ignored = [];
  control.keys.forEach((raw, index) => {
    const rank = vscodeLmOwnRank(VSCODE_LM_EFFORT_KEY_RANK, raw);
    if (typeof rank !== "number") ignored.push(raw);
    else ranked.push([rank, index, raw]);
  });
  const required = vscodeLmOwnRank(VSCODE_LM_REQUIRED_EFFORT_RANK, profile);
  const requiredRank = typeof required === "number" ? required : 50;
  if (!ranked.length) {
    return {
      status: "unverifiable",
      applied: false,
      applied_key: null,
      option_key: control.optionKey,
      mapping: "positional",
      detail: "no rankable key names; canonical request was not applied",
    };
  }
  let ceiling = ranked[0];
  ranked.forEach((entry) => {
    if (entry[0] > ceiling[0] || (entry[0] === ceiling[0] && entry[1] > ceiling[1])) ceiling = entry;
  });
  let chosen = ceiling;
  if (profile !== "canonical_maximum") {
    const honoring = ranked.filter((entry) => entry[0] >= requiredRank);
    if (honoring.length) {
      chosen = honoring.reduce((best, entry) => (
        entry[0] < best[0] || (entry[0] === best[0] && entry[1] < best[1]) ? entry : best
      ));
    }
  }
  if (chosen[0] < requiredRank) {
    return {
      status: "capability_ceiling",
      applied: false,
      applied_key: ceiling[2],
      option_key: control.optionKey,
      mapping: "semantic",
      detail: `route ceiling ${JSON.stringify(ceiling[2])} sits below ${profile}`,
    };
  }
  return {
    status: "applied",
    applied: true,
    applied_key: chosen[2],
    option_key: control.optionKey,
    mapping: "semantic",
    detail: `${profile} honored by ${JSON.stringify(chosen[2])}`,
  };
}

function vscodeLmReasoningEffortReceipt(model, request) {
  const profile = vscodeLmCanonicalProfile(request);
  const control = vscodeLmDeclaredEffortControl(model);
  const normalized = vscodeLmNormalizeEffortForControl(profile, control);
  if (!normalized.applied) {
    return { ...normalized, profile, model_options: undefined };
  }
  return {
    ...normalized,
    profile,
    model_options: { [normalized.option_key]: normalized.applied_key },
  };
}

function vscodeLmModelContextReceipt(model, request) {
  const declared = Number(model && model.maxInputTokens);
  const capacity = Number.isFinite(declared) && declared > 0 ? declared : null;
  const published = request && request.model_context && Number(request.model_context.capacity_tokens);
  const requestCapacity = Number.isFinite(published) && published > 0 ? published : null;
  const capacitySource = capacity != null
    ? "model.maxInputTokens"
    : (requestCapacity != null ? "request.model_context" : "unknown");
  return {
    capacity_tokens: capacity != null ? capacity : requestCapacity,
    capacity_source: capacitySource,
    prompt_byte_cap: request && request.model_context ? request.model_context.prompt_byte_cap : undefined,
    pad_prompt: false,
    token_spend_cap_tokens: null,
  };
}

const VSCODE_LM_REASONING_CONTEXT_ATTEMPT_SCHEMA = "aiworkhub.reasoning_context_attempt.v1";
const VSCODE_LM_ATTEMPT_MAX_SEND_TURNS = 64;
const VSCODE_LM_ATTEMPT_LABEL_RE = /^[\x20-\x7E]{0,128}$/;
const VSCODE_LM_ATTEMPT_OPTION_TOKEN_RE = /^[A-Za-z0-9][A-Za-z0-9._:+\/ -]{0,63}$/;

function vscodeLmAttemptLabel(value) {
  return typeof value === "string" && VSCODE_LM_ATTEMPT_LABEL_RE.test(value) ? value : null;
}

function vscodeLmAttemptRequestedModel(value) {
  return typeof value === "string" && VSCODE_LM_REQUESTED_MODEL_RE.test(value) ? value : null;
}

function vscodeLmAttemptModelIdentity(model) {
  return {
    id: vscodeLmAttemptLabel(model && model.id),
    family: vscodeLmAttemptLabel(model && model.family),
    name: vscodeLmAttemptLabel(model && model.name),
    vendor: vscodeLmAttemptLabel(model && model.vendor),
    version: vscodeLmAttemptLabel(model && model.version),
  };
}

// Context capacity only: a model window is never a token budget or spend cap.
function vscodeLmAttemptContext(model, request) {
  const context = vscodeLmModelContextReceipt(model, request);
  const tokens = context.capacity_tokens;
  if (!Number.isSafeInteger(tokens) || tokens < 1) return { tokens: null, source: "unknown" };
  return { tokens, source: context.capacity_source };
}

// Reads what `options.modelOptions` actually carried into one sendRequest
// call; null means the shape is not a single bounded string option.
function vscodeLmSentEffortOption(options) {
  const sent = options && typeof options === "object" ? options.modelOptions : undefined;
  if (sent === undefined || sent === null) return { key: null, value: null };
  if (typeof sent !== "object" || Array.isArray(sent)) return null;
  const keys = Object.keys(sent);
  if (keys.length === 0) return { key: null, value: null };
  if (keys.length !== 1) return null;
  const key = keys[0];
  const value = sent[key];
  if (typeof value !== "string" ||
      !VSCODE_LM_ATTEMPT_OPTION_TOKEN_RE.test(key) || !VSCODE_LM_ATTEMPT_OPTION_TOKEN_RE.test(value)) {
    return null;
  }
  return { key, value };
}

// Request-local evidence of what the host handed to model.sendRequest. A sent
// option is never proof of provider-internal reasoning, so that state is
// always "unknown"; recorder methods never throw into the send path.
function createVscodeLmSendReceiptRecorder(request, model, identity = {}) {
  const state = {
    model,
    sendTurnCount: 0,
    acknowledgedCount: 0,
    failed: false,
    first: null,
    unknownReason: "",
    corrupt: false,
  };
  const flag = (reason) => { if (!state.unknownReason) state.unknownReason = reason; };
  const scalar = (value) => (typeof value === "string" ? value : null);
  return {
    recordSend(sendModel, options) {
      state.sendTurnCount += 1;
      try {
        state.model = sendModel || state.model;
        const expected = vscodeLmReasoningEffortReceipt(sendModel, request);
        const sent = vscodeLmSentEffortOption(options);
        const observed = { status: expected.status, key: null, value: null };
        if (sent === null) {
          flag("option_shape_unrecognized");
        } else {
          observed.key = sent.key;
          observed.value = sent.value;
          const expectedKey = expected.applied ? expected.option_key : null;
          const expectedValue = expected.applied ? expected.applied_key : null;
          if (sent.key !== expectedKey || sent.value !== expectedValue) {
            flag("sent_option_disagrees_with_effort_status");
          }
        }
        if (state.first === null) {
          state.first = observed;
        } else if (
          state.first.status !== observed.status ||
          state.first.key !== observed.key ||
          state.first.value !== observed.value
        ) {
          flag("option_changed_between_turns");
        }
      } catch (_err) {
        state.corrupt = true;
      }
    },
    recordAcknowledged() { state.acknowledgedCount += 1; },
    recordFailure() { state.failed = true; },
    snapshot() {
      const count = state.sendTurnCount;
      const sent = count > 0;
      let unknownReason = state.corrupt ? "receipt_recorder_error" : state.unknownReason;
      if (!unknownReason && count > VSCODE_LM_ATTEMPT_MAX_SEND_TURNS) unknownReason = "send_turn_count_out_of_bounds";
      if (!unknownReason && sent && state.first === null) unknownReason = "receipt_recorder_error";
      let optionStatus = "not_sent";
      let optionKey = null;
      let optionValue = null;
      if (sent && unknownReason) {
        optionStatus = "unknown";
      } else if (sent) {
        optionStatus = state.first.status;
        optionKey = state.first.key;
        optionValue = state.first.value;
      }
      const context = vscodeLmAttemptContext(state.model, request);
      return {
        schema_id: VSCODE_LM_REASONING_CONTEXT_ATTEMPT_SCHEMA,
        request_id: scalar(identity.requestId),
        repo_id: scalar(identity.repoId),
        requested_model: scalar(identity.requestedModel),
        host_model: vscodeLmAttemptModelIdentity(state.model),
        requested_profile: vscodeLmCanonicalProfile(request),
        send_state: sent ? "sent" : "not_sent",
        send_turn_count: Math.min(count, VSCODE_LM_ATTEMPT_MAX_SEND_TURNS),
        provider_request_acknowledged: sent && !state.failed && state.acknowledgedCount === count,
        option_status: optionStatus,
        option_key: optionKey,
        option_value: optionValue,
        context_capacity_tokens: context.tokens,
        context_capacity_source: context.source,
        provider_internal_state: "unknown",
        unknown_reason: optionStatus === "unknown" ? unknownReason : null,
      };
    },
  };
}

// Evidence is advisory: a recorder fault must never block terminal publication.
function vscodeLmAttemptSnapshotOrNull(sendReceipt) {
  try {
    return sendReceipt ? sendReceipt.snapshot() : null;
  } catch (_err) {
    return null;
  }
}

function vscodeLmLanguageModelRequestOptions(model, request, extra) {
  const effort = vscodeLmReasoningEffortReceipt(model, request);
  const options = {
    justification: VSCODE_LM_REQUEST_JUSTIFICATION,
    ...(extra && typeof extra === "object" ? extra : {}),
  };
  if (effort.applied && effort.option_key && effort.applied_key) {
    options.modelOptions = { [effort.option_key]: effort.applied_key };
  }
  return options;
}

function canonicalizeVscodeLmOptions(options) {
  if (!options || typeof options !== "object") return "";
  const normalized = {};
  for (const key of Object.keys(options).sort()) {
    const value = options[key];
    if (key === "tools" && Array.isArray(value)) {
      normalized[key] = value.map((tool) => ({
        name: String((tool && tool.name) || ""),
        inputSchema: (tool && typeof tool === "object") ? (tool.inputSchema || {}) : {},
      })).sort((a, b) => (a.name < b.name ? -1 : a.name > b.name ? 1 : 0));
    } else {
      normalized[key] = value;
    }
  }
  try {
    return JSON.stringify(normalized);
  } catch (_err) {
    return "";
  }
}

function dedupeVscodeLmSendRequest(model, messages, options, cancellationToken, requestId, turn, sendReceipt = null) {
  const modelKey = (model && (model.id || model.family || model.name)) || "model";
  const canonical = canonicalizeVscodeLmMessages(messages);
  // NF389 sealed correction: single-flight equivalence includes the canonical
  // options/tool context and the turn so distinct calls (different tool set,
  // different toolMode, different turn) can never collapse into one in-flight
  // request.
  const canonicalOptions = canonicalizeVscodeLmOptions(options);
  const key = `${String(requestId || "")}\u0000${modelKey}\u0000${String(turn)}\u0000${canonicalOptions}\u0000${canonical}`;
  const existing = vscodeLmInFlightCalls.get(key);
  if (existing) return existing;
  const providerCallId = synthesizeVscodeLmProviderCallId(requestId, turn, canonical, modelKey, canonicalOptions);
  // The single real send boundary: the attempt receipt captures the options
  // handed to this exact invocation, never a replayed single-flight entry.
  if (sendReceipt) sendReceipt.recordSend(model, options);
  let promise;
  try {
    promise = model.sendRequest(messages, options, cancellationToken);
  } catch (err) {
    if (sendReceipt) sendReceipt.recordFailure();
    throw err;
  }
  if (sendReceipt) promise.then(() => sendReceipt.recordAcknowledged(), () => sendReceipt.recordFailure());
  // The provider-call id is returned alongside the promise so callers consume
  // it and forward it into the authenticated worker audit identity; it is not
  // left dangling as an unused Promise property.
  const entry = { promise, providerCallId, key };
  vscodeLmInFlightCalls.set(key, entry);
  const release = () => {
    // Delete only THIS entry; a newer identical call must never be dropped.
    if (vscodeLmInFlightCalls.get(key) === entry) {
      vscodeLmInFlightCalls.delete(key);
    }
  };
  // NF389 rework: cancellation must release the exact single-flight entry even
  // when the provider ignores it and the promise stays pending — otherwise an
  // identical retry would reuse a stale entry forever.
  let cancelDisposable = null;
  if (cancellationToken && typeof cancellationToken.onCancellationRequested === "function") {
    cancelDisposable = cancellationToken.onCancellationRequested(release);
  }
  const settle = () => {
    if (cancelDisposable && typeof cancelDisposable.dispose === "function") {
      cancelDisposable.dispose();
    }
    release();
  };
  promise.then(settle, settle);
  return entry;
}

async function runVscodeLmTextProtocol(
  model,
  request,
  cancellationToken,
  invokeTool = invokeVscodeLmPrivateTool,
  onToolTurn = null,
  onProviderPart = null,
  assertActive = null,
  sendReceipt = null,
) {
  const assertRequestActive = () => {
    if (typeof assertActive === "function") assertActive();
    throwIfVscodeLmCancelled(cancellationToken);
  };
  const expectedSgTool = (request.request_kind === "worker" || request.request_kind === "quality_review")
    ? "aiworkhub_worker_source_graph_query"
    : "aiworkhub_manager_source_graph_query";
  let sourceGraphAcknowledged = request.request_kind === "quality_review";
  let initialSourceGraphResult = null;
  if (request.initial_source_graph_request) {
    initialSourceGraphResult = request.initial_source_graph_result || null;
    if (!initialSourceGraphResult) {
      try {
        assertRequestActive();
        const prefetchToolName = expectedSgTool;
        // NF389/r6: the launch-time fallback prefetch is an injected
        // coordinator-side observation. Tag it provenance="prefetch" so the
        // worker bridge binds it as auditable-but-never-live instead of
        // defaulting the Source Graph call to provenance="live".
        initialSourceGraphResult = await raceVscodeLmCancellation(invokeTool({
          name: prefetchToolName,
          input: { ...request.initial_source_graph_request, provenance: "prefetch" },
        }, request.requestId), cancellationToken);
        assertRequestActive();
      } catch (cause) {
        const error = vscodeLmProtocolFailure(
          "vscode_lm_initial_source_graph_failed",
          [{
            turn: 0,
            phase: "initial_source_graph",
            outcome: sanitizeErrorMessage(cause),
          }],
          String((cause && cause.protocolPreview) || ""),
        );
        error.protocolPhase = "initial_source_graph";
        error.protocolCause = sanitizeErrorMessage(cause);
        error.protocolRequest = request.initial_source_graph_request;
        throw error;
      }
    }
    if (!initialSourceGraphResult || initialSourceGraphResult.ok !== true) {
      const reason = sanitizeErrorMessage(
        (initialSourceGraphResult && (
          initialSourceGraphResult.error
          || initialSourceGraphResult.reason
          || initialSourceGraphResult.stderr
        )) || "source_graph_result_not_ok",
      );
      const error = vscodeLmProtocolFailure(
        "vscode_lm_initial_source_graph_failed",
        [{ turn: 0, phase: "initial_source_graph", outcome: reason }],
      );
      error.protocolPhase = "initial_source_graph";
      error.protocolCause = reason;
      error.protocolRequest = request.initial_source_graph_request;
      throw error;
    }
    sourceGraphAcknowledged = true;
  }
  const messages = [vscode.LanguageModelChatMessage.User(
      glmTextToolProtocolPrompt(
        request.prompt,
        request.allowedWrites,
        sourceGraphAcknowledged,
        request.path_contracts,
        request.request_kind,
      ) +
      (sourceGraphAcknowledged
        ? `\nINITIAL_SOURCE_GRAPH_RESULT:${JSON.stringify(initialSourceGraphResult)}`
        : ""),
  )];
  let finalizationTurns = 0;
  let forceFinal = false;
  let forceFinalViolations = 0;
  let reviewSubmitForced = false;
  let reviewSubmitViolations = 0;
  let toolNotAllowedViolations = 0;
  const oversizedStageFailure = { key: "", count: 0 }; // Two strikes per missing output, not per run.
  let invalidJsonCorrected = false;
  const invalidJsonCount = { count: 0 };
  const lineOnePins = { count: 0 };
  let forceStagedEdit = false;
  let stagedEditInstructionSent = false;
  let stagedEditMissingPathSent = "";
  const stagedEditFailure = { key: "", count: 0 };
  const stageContextReads = new Map(); // At most two exact reads per declared target during forced staging.
  let forcedStageReadsTotal = 0; // ...and at most VSCODE_LM_MAX_FORCED_STAGE_READS across all targets.
  let lastMissingCreateRejectionIdentity = "";
  const protocolTrace = [];
  let lastProtocolPreview = "";
  const stagedEdits = createVscodeLmStagedEditCollector(request);
  const sourceGraphGuard = createVscodeLmSourceGraphGuard();
  const writableTask = request.request_kind !== "quality_review" &&
    Array.isArray(request.allowedWrites) && request.allowedWrites.length > 0;
  let lastTurnProgress = -1;
  const progressWatchdog = createVscodeLmProgressWatchdog(sourceGraphGuard, () => sourceGraphAcknowledged);
  // NF-2026-01632: no turn counter ends this loop. VSCODE_LM_STALL_TURNS turns in a
  // row without progress force the endgame below; when none can be forced, the run
  // ends at VSCODE_LM_NO_ENDGAME_STALL_TURNS. Termination stays guaranteed by four
  // things: the stall watchdog, assertRequestActive (cancellation and deadline), the
  // finite set of novel evidence rows and stage identities that can reset the
  // watchdog, and the supervisor's wall-clock timeout.
  for (let turn = 0; ; turn += 1) {
    const progressBeforeTurn = sourceGraphGuard.progressRevision();
    const stalledLastTurn = progressBeforeTurn === lastTurnProgress;
    lastTurnProgress = progressBeforeTurn;
    const turnsWithoutProgress = progressWatchdog.beginTurn();
    assertRequestActive();
    if (request.request_kind === "quality_review" &&
        turnsWithoutProgress >= VSCODE_LM_QUALITY_REVIEW_STALL_TURNS &&
        !reviewSubmitForced) {
      reviewSubmitForced = true;
    }
    if (request.request_kind !== "quality_review" &&
        sourceGraphAcknowledged &&
        (!writableTask || !Array.isArray(request.required_outputs) || request.required_outputs.length > 0) &&
        turnsWithoutProgress >= VSCODE_LM_STALL_TURNS) {
      const wasStaging = forceStagedEdit;
      if (stagedEdits.hasChanges() && vscodeLmShouldKeepStagedEdit(writableTask, stagedEdits)) forceStagedEdit = true;
      else if (!writableTask || (stagedEdits && stagedEdits.hasChanges())) forceFinal = true;
      if (forceStagedEdit && !wasStaging) progressWatchdog.restart();
    }
    // NF-2026-01378: one staged edit per required output is readiness, not completion;
    // finalize offline once the model stops progressing, so later edits to an output land.
    if (vscodeLmStagedOutputsReady(stagedEdits) && (
        forceStagedEdit
        || (Array.isArray(request.required_outputs) && request.required_outputs.length > 0 &&
          stalledLastTurn)
    )) {
      forceStagedEdit = false;
      forceFinal = true;
    }
    if ((forceFinal || finalizationTurns > 0) &&
        finalizationTurns >= VSCODE_LM_MAX_FINALIZATION_TURNS) {
      throw vscodeLmProtocolFailure("vscode_lm_finalization_limit", protocolTrace, lastProtocolPreview);
    }
    // A stall that armed no endgame above ends the run before another provider
    // turn once it reaches VSCODE_LM_NO_ENDGAME_STALL_TURNS; forced finalization is
    // bounded by VSCODE_LM_MAX_FINALIZATION_TURNS.
    if (!forceFinal && progressWatchdog.turnsWithoutProgress() >= VSCODE_LM_NO_ENDGAME_STALL_TURNS) {
      protocolTrace.push({ turn, phase: "progress_watchdog", outcome: "stalled" });
      break;
    }
    if (forceStagedEdit) {
      const nextMissing = vscodeLmNextStageOutput(stagedEdits);
      const missingKey = vscodeLmForcedStageMissingKey(nextMissing);
      if (missingKey !== stagedEditFailure.key) {
        stagedEditFailure.key = missingKey;
        stagedEditFailure.count = 0;
      }
      if (!stagedEditInstructionSent || missingKey !== stagedEditMissingPathSent) {
        stagedEditInstructionSent = true;
        stagedEditMissingPathSent = missingKey;
        messages.push(vscode.LanguageModelChatMessage.User(
          vscodeLmMissingRequiredStageInstruction(nextMissing, false),
        ));
      }
    }
    if (forceFinal) {
      if (finalizationTurns >= VSCODE_LM_MAX_FINALIZATION_TURNS) {
        throw vscodeLmProtocolFailure("vscode_lm_finalization_limit", protocolTrace, lastProtocolPreview);
      }
      if (stagedEdits.hasChanges()) {
        const offline = stagedEdits.finalize("Applied validated staged semantic edits.");
        if (offline.ok) return JSON.stringify(offline.__finalEnvelope);
        const missingCreate = offline.missingRequiredCreate || null;
        protocolTrace.push({
          turn,
          phase: "offline_finalization",
          outcome: offline.reason,
          ...(missingCreate ? { rejectionIdentity: missingCreate.identity } : {}),
        });
        if (missingCreate) {
          if (lastMissingCreateRejectionIdentity === missingCreate.identity) {
            const missingCreateError = vscodeLmProtocolFailure(
              "vscode_lm_finalization_nonprogress", protocolTrace, lastProtocolPreview,
            );
            missingCreateError.nonprogressReason = "repeated_missing_required_create";
            missingCreateError.missingCreatePath = missingCreate.path;
            missingCreateError.missingCreateAction = "v3_create";
            missingCreateError.rejectionIdentity = missingCreate.identity;
            throw missingCreateError;
          }
          lastMissingCreateRejectionIdentity = missingCreate.identity;
          finalizationTurns += 1;
          messages.push(vscode.LanguageModelChatMessage.User(
            vscodeLmMissingRequiredCreateInstruction(missingCreate, request.allowedWrites),
          ));
          continue;
        }
      }
      finalizationTurns += 1;
      messages.push(vscode.LanguageModelChatMessage.User(
        `The bounded tool/reasoning phase is complete. Do not request more tools. ` +
        `Output ONLY one final ${VSCODE_LM_EDIT_RESPONSE_SCHEMA} JSON object matching ` +
        `allowed_writes=${JSON.stringify(request.allowedWrites)}.`,
      ));
    }
    // NF-2026-00168: validate provider history before each turn to ensure
    // no unmatched assistant tool-call parts remain in the accumulated history.
    const historyErrors = validateProviderHistory(messages);
    if (historyErrors.length > 0) {
      throw vscodeLmProtocolFailure(
        "vscode_lm_provider_history_invalid",
        [...protocolTrace, { turn, phase: "history_validation", outcome: historyErrors.join(";") }],
        lastProtocolPreview,
      );
    }
    assertRequestActive();
    const sendRequest = dedupeVscodeLmSendRequest(
      model,
      messages,
      vscodeLmLanguageModelRequestOptions(model, request),
      cancellationToken,
      request.requestId,
      turn,
      sendReceipt,
    );
    const turnProviderCallId = sendRequest.providerCallId || "";
    const response = await raceVscodeLmCancellation(sendRequest.promise, cancellationToken);
    assertRequestActive();
    let text;
    try {
      text = await collectVscodeLmResponseText(response, onProviderPart, cancellationToken);
      assertRequestActive();
    } catch (err) {
      if (String(err && err.message || err) !== "vscode_lm_empty_response") throw err;
      if (request.request_kind === "quality_review") {
        throw vscodeLmProtocolFailure(
          "vscode_lm_quality_review_submit_required",
          [{ turn, phase: "review_submit", outcome: "empty" }],
        );
      }
      messages.push(vscode.LanguageModelChatMessage.User(
        forceStagedEdit
          ? vscodeLmMissingRequiredStageInstruction(vscodeLmNextStageOutput(stagedEdits), false)
          : forceFinal
          ? `The previous provider turn contained no text. Output ONLY one final ${VSCODE_LM_EDIT_RESPONSE_SCHEMA} JSON object.`
          : `The previous provider turn contained no text. Retry without prose and output only the next strict ` +
            `${VSCODE_LM_TOOL_REQUEST_SCHEMA} tool request or final ${VSCODE_LM_EDIT_RESPONSE_SCHEMA} JSON object.`,
      ));
      // NF-2026-02288: a data-only turn is a no-progress turn for the progress watchdog
      // (which bounds it), not a work turn and not a forced-stage violation.
      const dataOnly = Boolean(err && err.responseDiagnostics && err.responseDiagnostics.data_only === true);
      protocolTrace.push({
        turn,
        phase: dataOnly ? "no_progress" : forceFinal ? "final" : "work",
        outcome: dataOnly ? "data_only" : "empty",
        response: err && err.responseDiagnostics || {},
      });
      if (forceStagedEdit && !dataOnly) {
        vscodeLmNoteForcedStageFailure(
          stagedEditFailure,
          vscodeLmNextStageOutput(stagedEdits),
          protocolTrace,
          lastProtocolPreview,
        );
      }
      continue;
    }
    let envelope;
    try {
      envelope = parseVscodeLmJsonEnvelope(text, { preferFinal: sourceGraphAcknowledged });
    } catch (err) {
      let invalidJsonCorrection = ""; // NF-2026-02233: set only by the forced-staging invalid-JSON branch.
      lastProtocolPreview = String((err && err.protocolPreview) || text || "");
      protocolTrace.push({ turn, phase: forceFinal ? "final" : "work", outcome: sanitizeErrorMessage(err) });
      if (request.request_kind === "quality_review") {
        // NF-2026-00968: a readable-prose reply with no JSON object at all
        // gets one corrective turn restating the review-submit envelope;
        // a second invalid-JSON reply in the same run still fails here.
        const correctInvalidJson = !invalidJsonCorrected &&
          String((err && err.message) || err) === "vscode_lm_text_protocol_invalid_json";
        if (correctInvalidJson) {
          invalidJsonCorrected = true;
          protocolTrace.push({ turn, phase: "review_submit", outcome: "invalid_json_corrected" });
        } else {
          throw vscodeLmProtocolFailure(
            "vscode_lm_quality_review_submit_required",
            protocolTrace,
            lastProtocolPreview,
          );
        }
      } else if (String((err && err.message) || err) === "vscode_lm_text_protocol_invalid_json" &&
          forceStagedEdit) {
        // NF-2026-02233: during forced semantic-edit staging, consecutive invalid-JSON
        // replies each get a corrective turn that quotes the rejected reply and
        // restates the stage envelope still owed, until the shared forced-stage budget
        // (2) is spent; the next one is terminal (vscode_lm_semantic_edit_stage_required).
        // The correction is recorded in protocolTrace only after
        // vscodeLmNoteForcedStageFailure accepts it.
        const rejected = String(lastProtocolPreview || "").replace(/\s+/g, " ").slice(0, 300);
        invalidJsonCorrection = `Your previous reply was rejected as invalid JSON: it is not one parseable ` +
          `envelope. Rejected reply (first 300 chars): ${JSON.stringify(rejected)}. ` +
          vscodeLmMissingRequiredStageInstruction(vscodeLmNextStageOutput(stagedEdits), false);
      } else if (String((err && err.message) || err) === "vscode_lm_text_protocol_invalid_json" &&
          !forceStagedEdit) {
        // NF-2026-01179: the per-missing-output correction budget below is only
        // armed once forced staging begins, so this two-strike budget has to stay
        // armed until exactly that point -- keying it off "nothing is staged yet"
        // instead left a run that staged one output early and then answered in
        // prose with no bound at all short of the post-source turn allowance.
        //
        // Which identity that bound reports is a narrower question than when it
        // fires. Naming a still-missing output is only truthful once the protocol
        // has actually asked for one: a request that answers in prose from its
        // first turn, before Source Graph is even acknowledged, was never told to
        // stage anything, so the malformed transport reply really is the whole
        // story and vscode_lm_text_protocol_invalid_json is the honest cause.
        // Once a stage instruction HAS been issued -- forced staging, or a
        // successful stage that left another declared output owed -- the transport
        // error hides the one actionable fact, so carry the still-missing output
        // through and report the forced-stage identity instead.
        vscodeLmNoteInvalidJson(
          invalidJsonCount, protocolTrace, lastProtocolPreview,
          stagedEditInstructionSent ? vscodeLmNextMissingRequiredOutput(stagedEdits) : null,
        );
      }
      messages.push(vscode.LanguageModelChatMessage.Assistant([languageModelTextPart(text)]));
      if (forceStagedEdit) {
        vscodeLmNoteForcedStageFailure(
          stagedEditFailure,
          vscodeLmNextStageOutput(stagedEdits),
          protocolTrace,
          lastProtocolPreview,
        );
        if (invalidJsonCorrection) {
          protocolTrace.push({ turn, phase: "semantic_edit_stage", outcome: "invalid_json_corrected" });
        }
        messages.push(vscode.LanguageModelChatMessage.User(
          invalidJsonCorrection ||
            vscodeLmMissingRequiredStageInstruction(vscodeLmNextStageOutput(stagedEdits), false),
        ));
        continue;
      }
      messages.push(vscode.LanguageModelChatMessage.User(
        forceFinal
          ? `The previous response was not valid final JSON. Output ONLY one ${VSCODE_LM_EDIT_RESPONSE_SCHEMA} JSON object.`
          : `The previous response was not a supported transport envelope. Output ONLY one strict ` +
            `${sourceGraphAcknowledged ? `${VSCODE_LM_EDIT_RESPONSE_SCHEMA} final object or allowlisted ${VSCODE_LM_TOOL_REQUEST_SCHEMA} request` : `${VSCODE_LM_TOOL_REQUEST_SCHEMA} Source Graph request`} with no prose.`,
      ));
      continue;
    }
    // NF-2026-01200: only CONSECUTIVE malformed replies exhaust the budget.
    invalidJsonCount.count = 0;
    if (envelope.schema_id === VSCODE_LM_EDIT_RESPONSE_SCHEMA || envelope.schema_id === VSCODE_LM_EDIT_RESPONSE_SCHEMA_V2 || envelope.schema_id === VSCODE_LM_EDIT_RESPONSE_SCHEMA_V1) {
      if (!sourceGraphAcknowledged) throw new Error("vscode_lm_source_graph_not_acknowledged");
      if (request.request_kind === "quality_review") {
        throw vscodeLmProtocolFailure(
          "vscode_lm_quality_review_submit_required",
          [{ turn, phase: "review_submit", outcome: "edit_or_prose_instead_of_submit" }],
          text,
        );
      }
      if (forceStagedEdit) {
        protocolTrace.push({ turn, phase: "semantic_edit_stage", outcome: "full_envelope_rejected" });
        vscodeLmNoteForcedStageFailure(
          stagedEditFailure,
          vscodeLmNextStageOutput(stagedEdits),
          protocolTrace,
          lastProtocolPreview,
        );
        messages.push(vscode.LanguageModelChatMessage.Assistant([languageModelTextPart(text)]));
        messages.push(vscode.LanguageModelChatMessage.User(
          vscodeLmMissingRequiredStageInstruction(vscodeLmNextStageOutput(stagedEdits), false),
        ));
        continue;
      }
      const finalError = validateVscodeLmFinalEnvelope(envelope, request.allowedWrites, request.path_contracts, request.required_create_paths);
      const missingCreate = vscodeLmMissingRequiredCreateRejection(
        finalError, vscodeLmContractMap(request.path_contracts),
      );
      const stageRequiredDirectV3 = envelope.schema_id === VSCODE_LM_EDIT_RESPONSE_SCHEMA &&
        (!finalError || (Boolean(missingCreate) && Array.isArray(request.required_outputs) && request.required_outputs.length > 0));
      if (stageRequiredDirectV3) {
        const ingested = await stagedEdits.ingestFinalEnvelope(envelope,
          call => invokeTool(call, request.requestId, turnProviderCallId));
        if (!ingested.ok) {
          protocolTrace.push({ turn, phase: "semantic_edit_stage", outcome: ingested.reason });
          if (ingested.corrective === true &&
              String(ingested.reason).startsWith(VSCODE_LM_COORDINATES_SHIFTED_REFUSAL) &&
              stagedEdits.recoveryToolNames().length > 0) {
            messages.push(vscode.LanguageModelChatMessage.Assistant([languageModelTextPart(text)]));
            messages.push(vscode.LanguageModelChatMessage.User(ingested.instruction));
            continue;
          }
          throw vscodeLmStageRequiredFailure(
            ingested.reason, protocolTrace, lastProtocolPreview, vscodeLmNextStageOutput(stagedEdits),
          );
        }
        const nextMissing = vscodeLmNextMissingRequiredOutput(stagedEdits);
        if (!nextMissing) {
          const stagedFinal = stagedEdits.finalize(envelope.summary);
          protocolTrace.push({
            turn,
            phase: "semantic_edit_stage",
            outcome: stagedFinal.ok ? "required_outputs_complete" : stagedFinal.reason,
          });
          if (stagedFinal.ok) return JSON.stringify(stagedFinal.__finalEnvelope);
          throw vscodeLmStageRequiredFailure(stagedFinal.reason, protocolTrace, lastProtocolPreview);
        }
        const missingIdentity = `required_output:${nextMissing.path}:${nextMissing.action}`;
        protocolTrace.push({
          turn,
          phase: "semantic_edit_stage",
          outcome: "semantic_edit_required_outputs_incomplete",
          rejectionIdentity: missingIdentity,
        });
        if (lastMissingCreateRejectionIdentity === missingIdentity) {
          const nonprogress = vscodeLmProtocolFailure(
            "vscode_lm_finalization_nonprogress", protocolTrace, lastProtocolPreview,
          );
          nonprogress.rejectionIdentity = missingIdentity;
          if (nextMissing.action === "create") {
            nonprogress.nonprogressReason = "repeated_missing_required_create";
            nonprogress.missingCreatePath = nextMissing.path;
            nonprogress.missingCreateAction = "v3_create";
          } else {
            nonprogress.nonprogressReason = "repeated_missing_required_output";
            nonprogress.missingOutputPath = nextMissing.path;
            nonprogress.missingOutputAction = nextMissing.action;
          }
          throw nonprogress;
        }
        if (finalizationTurns >= VSCODE_LM_MAX_FINALIZATION_TURNS) {
          throw vscodeLmProtocolFailure(
            "vscode_lm_finalization_limit", protocolTrace, lastProtocolPreview,
          );
        }
        finalizationTurns += 1;
        lastMissingCreateRejectionIdentity = missingIdentity;
        messages.push(vscode.LanguageModelChatMessage.Assistant([languageModelTextPart(text)]));
        messages.push(vscode.LanguageModelChatMessage.User(
          vscodeLmMissingRequiredStageInstruction(nextMissing, false),
        ));
        continue;
      }
      if (finalError) {
        if (missingCreate) {
          protocolTrace.push({
            turn,
            phase: forceFinal ? "final" : "work",
            outcome: finalError,
            rejectionIdentity: missingCreate.identity,
          });
          if (lastMissingCreateRejectionIdentity === missingCreate.identity) {
            const missingCreateError = vscodeLmProtocolFailure(
              "vscode_lm_finalization_nonprogress", protocolTrace, lastProtocolPreview,
            );
            missingCreateError.nonprogressReason = "repeated_missing_required_create";
            missingCreateError.missingCreatePath = missingCreate.path;
            missingCreateError.missingCreateAction = "v3_create";
            missingCreateError.rejectionIdentity = missingCreate.identity;
            throw missingCreateError;
          }
          if (finalizationTurns >= VSCODE_LM_MAX_FINALIZATION_TURNS) {
            throw vscodeLmProtocolFailure("vscode_lm_finalization_limit", protocolTrace, lastProtocolPreview);
          }
          finalizationTurns += 1;
          lastMissingCreateRejectionIdentity = missingCreate.identity;
          messages.push(vscode.LanguageModelChatMessage.Assistant([languageModelTextPart(text)]));
          messages.push(vscode.LanguageModelChatMessage.User(
            vscodeLmMissingRequiredCreateInstruction(missingCreate, request.allowedWrites),
          ));
          continue;
        }
        lastMissingCreateRejectionIdentity = "";
        protocolTrace.push({ turn, phase: forceFinal ? "final" : "work", outcome: finalError });
        messages.push(vscode.LanguageModelChatMessage.Assistant([languageModelTextPart(text)]));
        messages.push(vscode.LanguageModelChatMessage.User(
          `The previous final envelope was rejected (${finalError}). ` +
          `Output ONLY one corrected ${VSCODE_LM_EDIT_RESPONSE_SCHEMA} JSON object. ` +
          `Every file path must match allowed_writes=${JSON.stringify(request.allowedWrites)}.`,
        ));
        continue;
      }
      // Always hand the Python worker a canonical JSON-only payload even when
      // the provider surrounded the envelope with prose or a Markdown fence.
      return JSON.stringify(envelope);
    }
    // NF-2026-00168: force-final two-strikes in text protocol path.
    // One corrective retry then a second violation fails structurally.
    if (forceFinal && envelope.name !== VSCODE_LM_FINALIZE_EDIT_TOOL) {
      protocolTrace.push({ turn, phase: "final", outcome: "tool_request_rejected", rejectedTool: envelope.name });
      if (forceFinalViolations >= 1) {
        throw vscodeLmProtocolFailure(
          "vscode_lm_finalization_tool_violation", protocolTrace, lastProtocolPreview,
        );
      }
      forceFinalViolations += 1;
      messages.push(vscode.LanguageModelChatMessage.Assistant([languageModelTextPart(text)]));
      messages.push(vscode.LanguageModelChatMessage.User(
        `Tool requests are no longer accepted. Output ONLY one final ${VSCODE_LM_EDIT_RESPONSE_SCHEMA} JSON object.`,
      ));
      continue;
    }
    if (envelope.schema_id !== VSCODE_LM_TOOL_REQUEST_SCHEMA) {
      throw new Error("vscode_lm_text_protocol_schema_mismatch");
    }
    const availableTools = vscodeLmToolsForRequest(
      request, sourceGraphAcknowledged, forceStagedEdit, stagedEdits.recoveryToolNames(),
    );
    const permitted = availableTools.find(tool => tool.name === envelope.name &&
      (!forceStagedEdit || tool.name === VSCODE_LM_STAGE_EDIT_TOOL ||
        (tool.name !== expectedSgTool && stagedEdits.allowsRecoveryCall(envelope))));
    const nextRequired = forceStagedEdit
      ? (vscodeLmNextMissingRequiredOutput(stagedEdits) || stagedEdits.recoveryRequiredOutput()) : null;
    const stageInput = envelope.input && typeof envelope.input === "object" &&
      !Array.isArray(envelope.input) ? envelope.input : null;
    // Forced staging still needs bounded context. NF-651 allowed exact reads of
    // the next required edit file only; NF-2026-00023 measured that this starves
    // a worker which must read a *dependency* it has to call (glm-5.3 needed the
    // windows_appcontainer API to write the helper that calls it, was refused,
    // and died as vscode_lm_semantic_edit_stage_required). Any exact path this
    // request itself declared writable is therefore readable too. Everything
    // else is unchanged: read-only Source Graph only, exact file/body lookups,
    // two reads per target, and a total cap so the discovery loop guard holds.
    const stageTarget = nextRequired && nextRequired.path;
    const stageReadTarget = stageInput && typeof stageInput.target === "string"
      ? stageInput.target : "";
    const stageReadDeclared = Boolean(stageReadTarget) && (
      stageReadTarget === stageTarget
        ? nextRequired.action === "replace_range"
        : vscodeLmExactAllowedWrites(request).has(stageReadTarget)
    );
    const stageRead = !permitted && Boolean(nextRequired) && stageReadDeclared &&
      envelope.name === expectedSgTool &&
      ((stageInput.mode === "file" && typeof stageInput.query === "string" &&
        (stageInput.query === stageReadTarget || /^\d+-\d+$/.test(stageInput.query))) ||
        (stageInput.mode === "body" && typeof stageInput.query === "string" &&
          stageInput.query.trim() && stageInput.query.length <= 512)) &&
      (stageInput.budget === undefined ||
        (Number.isInteger(stageInput.budget) && stageInput.budget > 0 && stageInput.budget <= 160)) &&
      (sourceGraphGuard.isDuplicate({ name: envelope.name, input: stageInput }) || (
        (stageContextReads.get(stageReadTarget) || 0) < 2 &&
        forcedStageReadsTotal < VSCODE_LM_MAX_FORCED_STAGE_READS
      ));
    if (!permitted && !stageRead) {
      // A non-stage tool request during forced staging is a phase violation, not
      // an authority violation. Correct it once without invoking MCP; a repeated
      // request fails with one bounded structured error.
      if (forceStagedEdit) {
        const regrounded = vscodeLmRecoveryCallReground(stagedEdits, [envelope]);
        if (regrounded) {
          protocolTrace.push({ turn, phase: "semantic_edit_stage", outcome: "recovery_call_regrounded" });
          messages.push(vscode.LanguageModelChatMessage.Assistant([languageModelTextPart(text)]));
          messages.push(vscode.LanguageModelChatMessage.User(JSON.stringify({
            schema_id: VSCODE_LM_TOOL_RESULT_SCHEMA,
            name: envelope.name,
            result: regrounded,
            instruction: regrounded.instruction,
          })));
          continue;
        }
        const nextMissing = vscodeLmNextStageOutput(stagedEdits);
        protocolTrace.push({ turn, phase: "semantic_edit_stage", outcome: "non_stage_tool_rejected" });
        vscodeLmNoteForcedStageFailure(
          stagedEditFailure,
          nextMissing,
          protocolTrace,
          lastProtocolPreview,
        );
        messages.push(vscode.LanguageModelChatMessage.Assistant([languageModelTextPart(text)]));
        messages.push(vscode.LanguageModelChatMessage.User(JSON.stringify({
          schema_id: VSCODE_LM_TOOL_RESULT_SCHEMA,
          name: envelope.name,
          result: vscodeLmForcedStageCorrection(nextMissing),
          instruction: vscodeLmMissingRequiredStageInstruction(nextMissing, false),
        })));
        continue;
      }
      // NF-2026-00032: outside forced staging an unknown or non-allowlisted name
      // (glm-5.3 once named a response schema id as a tool) is a protocol slip,
      // not an authority grant. It is never executed. The first one gets one
      // corrective, non-executing tool_result naming the allowlist, as the native
      // authority gate does; any second one in this request, whatever its name,
      // fails with the turn trace and the offending response kept.
      const rejectedTool = String(envelope.name || "").slice(0, 120);
      lastProtocolPreview = text;
      protocolTrace.push({ turn, phase: "authority_gate", outcome: "tool_not_allowed", rejectedTool });
      if (toolNotAllowedViolations >= 1) {
        throw vscodeLmProtocolFailure(
          `vscode_lm_tool_not_allowed:${rejectedTool}`, protocolTrace, lastProtocolPreview,
        );
      }
      toolNotAllowedViolations += 1;
      messages.push(vscode.LanguageModelChatMessage.Assistant([languageModelTextPart(text)]));
      messages.push(vscode.LanguageModelChatMessage.User(JSON.stringify({
        schema_id: VSCODE_LM_TOOL_RESULT_SCHEMA,
        name: rejectedTool,
        result: { ok: false, error: "vscode_lm_tool_not_allowed", corrective: true },
        instruction: `${JSON.stringify(rejectedTool)} is not an allowed tool and was not executed. ` +
          `Allowed tool names: ${JSON.stringify(availableTools.map((tool) => tool.name))}. Output ONLY one strict ` +
          `${sourceGraphAcknowledged ? `${VSCODE_LM_EDIT_RESPONSE_SCHEMA} final object or allowlisted ${VSCODE_LM_TOOL_REQUEST_SCHEMA} request` : `${VSCODE_LM_TOOL_REQUEST_SCHEMA} Source Graph request`} with no prose.`,
      })));
      continue;
    }
    // NF-2026-00229: quality-review forced-submit boundary — after the initial
    // Source Graph work turns, a non-submit tool request receives one corrective,
    // non-executing result; a repeated violation terminalizes truthfully.
    if (request.request_kind === "quality_review" && reviewSubmitForced &&
        envelope.name !== "aiworkhub_worker_quality_review_submit") {
      protocolTrace.push({
        turn,
        phase: "review_submit",
        outcome: "non_submit_tool_rejected",
        rejectedTool: envelope.name,
      });
      if (reviewSubmitViolations >= 1) {
        throw vscodeLmProtocolFailure(
          "vscode_lm_quality_review_submit_required",
          protocolTrace,
          lastProtocolPreview,
        );
      }
      reviewSubmitViolations += 1;
      messages.push(vscode.LanguageModelChatMessage.Assistant([languageModelTextPart(text)]));
      messages.push(vscode.LanguageModelChatMessage.User(JSON.stringify({
        schema_id: VSCODE_LM_TOOL_RESULT_SCHEMA,
        name: envelope.name,
        result: { ok: false, error: "vscode_lm_quality_review_submit_required", corrective: true },
        instruction: "The review work phase is complete. Call aiworkhub_worker_quality_review_submit now with your findings.",
      })));
      continue;
    }
    if (!envelope.input || typeof envelope.input !== "object" || Array.isArray(envelope.input)) {
      const reason = Array.isArray(envelope.input)
        ? "tool_input_is_array"
        : (envelope.input === null || envelope.input === undefined)
          ? "tool_input_missing"
          : "tool_input_not_object";
      const traceEntry = {
        turn,
        phase: "tool_input_validation",
        outcome: "vscode_lm_tool_input_invalid",
        tool_name: String(envelope.name || "unknown").slice(0, 120),
        reason,
      };
      const diagnostic = buildToolInputInvalidDiagnostic(
        envelope.name,
        new Error(reason),
        envelope.input,
        [...protocolTrace, traceEntry],
      );
      const invalidInputError = new Error("vscode_lm_tool_input_invalid");
      invalidInputError.protocolPhase = "tool_input_validation";
      invalidInputError.protocolCause = diagnostic.parser_error;
      invalidInputError.protocolPreview = diagnostic.protocol_preview;
      invalidInputError.protocolTrace = diagnostic.turn_trace;
      invalidInputError.responseDiagnostics = diagnostic;
      throw invalidInputError;
    }
    const toolInputBytes = Buffer.byteLength(JSON.stringify(envelope.input), "utf8");
    // Complete creates cannot be chunked. Reserve 1KiB of the existing transport
    // ceiling for the request envelope; all other inputs retain the 16KiB cap.
    const createPath = vscodeLmNormalizedPath(envelope.input.file_path || envelope.input.path);
    const completeCreate = envelope.name === VSCODE_LM_STAGE_EDIT_TOOL &&
      (envelope.input.operation || envelope.input.action) === "create" &&
      (!envelope.input.action || envelope.input.action === "create") &&
      (!envelope.input.path || !envelope.input.file_path || envelope.input.path === envelope.input.file_path) &&
      Object.keys(envelope.input).every(key => ["operation", "action", "file_path", "path", "content"].includes(key)) &&
      typeof envelope.input.content === "string" &&
      vscodeLmContractMap(request.path_contracts).get(createPath)?.action === "create" &&
      request.allowedWrites.some(pattern => vscodeLmPathMatchesPattern(createPath, pattern)) &&
      (!Array.isArray(request.required_outputs) || request.required_outputs.length === 0 ||
        request.required_outputs.some(item => vscodeLmNormalizedPath(item) === createPath)) &&
      !vscodeLmFidelityError(envelope.input.content, createPath, "staged_create", { create: true });
    const toolInputMaxBytes = completeCreate
      ? VSCODE_LM_MAX_EMULATED_RESPONSE_BYTES - 1024 : VSCODE_LM_MAX_EMULATED_TOOL_INPUT_BYTES;
    const toolInputTooLarge = toolInputBytes > toolInputMaxBytes;
    if (toolInputTooLarge) {
      protocolTrace.push({
        turn,
        phase: "tool_input_validation",
        outcome: "vscode_lm_tool_input_too_large",
        tool_name: String(envelope.name || "unknown").slice(0, 120),
        actual_bytes: toolInputBytes,
        max_bytes: toolInputMaxBytes,
      });
    }
    let result;
    let toolFailureReported = false;
    const toolStartedAt = Date.now();
    const recoveryBeforeCall = vscodeLmPendingRecoveryOutput(stagedEdits);
    const missingBeforeCall = vscodeLmMissingRequiredOutputs(stagedEdits);
    if (!toolInputTooLarge && typeof onToolTurn === "function") {
      try { onToolTurn(envelope.name, { tool_state: "started", tool_input: envelope.input,
        call_id: String(turnProviderCallId || `emulated-${turn}`), activity_transport: "emulated" }); } catch (_err) { /* advisory activity */ }
    }
    try {
      assertRequestActive();
      if (toolInputTooLarge) {
        result = {
          ok: false,
          error: "vscode_lm_tool_input_too_large",
          actual_bytes: toolInputBytes,
          max_bytes: toolInputMaxBytes,
        };
      } else {
        if (envelope.name === VSCODE_LM_STAGE_EDIT_TOOL) {
          vscodeLmNoteLineOnePin(lineOnePins, envelope.input, protocolTrace, lastProtocolPreview);
        }
        result = await raceVscodeLmCancellation(
          invokeVscodeLmProtocolTool(
            { name: envelope.name, input: envelope.input },
            request.requestId,
            invokeTool,
            stagedEdits,
            turnProviderCallId,
            sourceGraphGuard,
          ),
          cancellationToken,
        );
      }
      assertRequestActive();
      if (stageRead && !toolInputTooLarge &&
          !(result && result.schema_id === VSCODE_LM_SOURCE_GRAPH_DUPLICATE_SCHEMA)) {
        stageContextReads.set(stageReadTarget, (stageContextReads.get(stageReadTarget) || 0) + 1);
        forcedStageReadsTotal += 1;
      }
    } catch (err) {
      if (String(err && err.message || err) === "vscode_lm_request_cancelled") throw err;
      if (String(err && err.message || err) === "vscode_lm_source_graph_no_progress") {
        protocolTrace.push({ turn, phase: "source_graph", outcome: "duplicate_no_progress" });
        // NF-2026-01378: a stall after every required output is staged ends the run with that work.
        if (vscodeLmStagedOutputsReady(stagedEdits)) {
          const offline = stagedEdits.finalize("Applied validated staged semantic edits.");
          if (offline.ok) return JSON.stringify(offline.__finalEnvelope);
        }
        throw vscodeLmProtocolFailure("vscode_lm_source_graph_no_progress", protocolTrace, lastProtocolPreview);
      }
      if (stageRead && !toolInputTooLarge) {
        stageContextReads.set(stageReadTarget, (stageContextReads.get(stageReadTarget) || 0) + 1);
        forcedStageReadsTotal += 1;
      }
      result = {
        ok: false,
        error: isQualityReviewSubmitTool(envelope.name)
          ? qualityReviewSubmitErrorMessage(err)
          : sanitizeErrorMessage(err),
      };
      if (typeof onToolTurn === "function") {
        try {
          onToolTurn(envelope.name, {
            call_id: String(turnProviderCallId || `emulated-${turn}`), activity_transport: "emulated", tool_result: result,
            tool_state: "failed",
            elapsed_ms: Math.max(0, Date.now() - toolStartedAt),
            error_code: sanitizeErrorMessage(result.error).slice(0, 256),
            timeout_phase: String((err && err.mcpDiagnostics && err.mcpDiagnostics.phase) || "").slice(0, 80),
            timeout_ms: Number((err && err.mcpDiagnostics && err.mcpDiagnostics.timeout_ms) || 0),
          });
        } catch (_err) { /* liveness only */ }
      }
      toolFailureReported = true;
    }
    // NF-2026-00169: recognize ONLY the role-correct Source Graph tool as
    // acknowledgement in the fallback text-protocol path.
    if (envelope.name === expectedSgTool && result && result.ok === true) {
      sourceGraphAcknowledged = true;
    }
    result = normalizeQualityReviewSubmitResult(envelope.name, result);
    if (typeof onToolTurn === "function" && !toolFailureReported) {
      try {
        onToolTurn(envelope.name, {
          call_id: String(turnProviderCallId || `emulated-${turn}`), activity_transport: "emulated", tool_result: result,
          tool_state: result && result.ok === false ? "failed" : "completed",
          elapsed_ms: Math.max(0, Date.now() - toolStartedAt),
          error_code: result && result.ok === false
            ? sanitizeErrorMessage(result.error || result.reason || "tool_result_not_ok").slice(0, 256)
            : "",
        });
      } catch (_err) { /* liveness only */ }
    }
    const completedReview = completedQualityReviewResponse(request, envelope.name, result);
    if (completedReview) return completedReview;
    if (qualityReviewSubmitIncomplete(request, envelope.name, result)) {
      protocolTrace.push({
        turn,
        phase: "review_submit",
        outcome: sanitizeErrorMessage(result && (result.error || result.reason) || "submit_not_durable"),
      });
      if (reviewSubmitViolations >= 1) {
        throw vscodeLmProtocolFailure(
          "vscode_lm_quality_review_submit_required",
          protocolTrace,
          lastProtocolPreview,
        );
      }
      reviewSubmitViolations += 1;
    }
    if (result && result.ok === true && result.__finalEnvelope) {
      return JSON.stringify(result.__finalEnvelope);
    }
    let forcedStageRejection = null;
    if (forceStagedEdit && vscodeLmForcedStageRegrounds(envelope.name, result, stagedEdits, recoveryBeforeCall)) {
      protocolTrace.push({ turn, phase: "semantic_edit_stage", outcome: "stage_regrounded" });
    } else if (forceStagedEdit && result && result.ok === false &&
        result.schema_id !== VSCODE_LM_SOURCE_GRAPH_DUPLICATE_SCHEMA) {
      protocolTrace.push({ turn, phase: "semantic_edit_stage", outcome: "stage_rejected" });
      forcedStageRejection = result;
      vscodeLmNoteForcedStageFailure(
        stagedEditFailure,
        vscodeLmNextStageOutput(stagedEdits),
        protocolTrace,
        lastProtocolPreview,
        result.reason || result.error || "stage_rejected",
      );
    } else if (forceStagedEdit &&
        vscodeLmNoteForcedStageProgress(stagedEditFailure, envelope.name, result, missingBeforeCall)) {
      protocolTrace.push({ turn, phase: "semantic_edit_stage", outcome: "required_output_progress" });
    }
    // NF-2026-01179: an oversized stage payload is never executed, and every turn
    // already carries the exact missing-required-output instruction, so repeating
    // the identical payload adds no information. Bound it with the same two-strike
    // gate the oversized review-submit path uses instead of spending the remaining
    // agent turns on bytes that can never be applied; the failure names the real
    // reason (the required output is still unstaged), not a generic turn limit.
    //
    // The strike is keyed to the output that is still owed, exactly like the
    // forced-stage correction budget, and a payload that actually staged clears
    // it. A run-global counter made the second strike mean "two oversized stage
    // payloads happened at some point", so a request that staged output A and
    // then oversized output B once -- having repeated nothing -- was terminalized
    // on B's very first corrective turn. Two strikes must mean the SAME missing
    // output was oversized twice, which is the only shape that adds no
    // information and cannot end any other way.
    if (envelope.name === VSCODE_LM_STAGE_EDIT_TOOL && result && result.ok === true &&
        result.idempotent_replay !== true) {
      oversizedStageFailure.key = "";
      oversizedStageFailure.count = 0;
    }
    const oversizedStageMissing = toolInputTooLarge && envelope.name === VSCODE_LM_STAGE_EDIT_TOOL
      ? vscodeLmNextMissingRequiredOutput(stagedEdits)
      : null;
    if (oversizedStageMissing) {
      const oversizedKey = vscodeLmForcedStageMissingKey(oversizedStageMissing);
      if (oversizedKey !== oversizedStageFailure.key) {
        oversizedStageFailure.key = oversizedKey;
        oversizedStageFailure.count = 0;
      }
      protocolTrace.push({ turn, phase: "semantic_edit_stage", outcome: "oversized_stage_rejected" });
      if (oversizedStageFailure.count >= 1) {
        throw vscodeLmProtocolFailure(
          "vscode_lm_semantic_edit_stage_required", protocolTrace, lastProtocolPreview,
        );
      }
      oversizedStageFailure.count += 1;
    }
    protocolTrace.push({ turn, phase: "work", outcome: `tool:${envelope.name}` });
    const historyText = toolInputTooLarge ? "[oversized tool request omitted]" : text;
    messages.push(vscode.LanguageModelChatMessage.Assistant([languageModelTextPart(historyText)]));
    const nextMissing = vscodeLmNextStageOutput(stagedEdits);
    const nextInstruction = forcedStageRejection
      ? vscodeLmForcedStageRejectionInstruction(envelope.name, forcedStageRejection, stagedEdits, false)
      : nextMissing || forceStagedEdit
      ? vscodeLmMissingRequiredStageInstruction(nextMissing, false)
      : "Output only the next strict tool-request JSON or final edit-response JSON object.";
    messages.push(vscode.LanguageModelChatMessage.User(JSON.stringify({
      schema_id: VSCODE_LM_TOOL_RESULT_SCHEMA,
      name: envelope.name,
      result,
      instruction: toolInputTooLarge
        ? `This tool input was not executed. Split it into smaller bounded calls. ${nextInstruction}`
        : nextInstruction,
    })));
    if (envelope.name === VSCODE_LM_STAGE_EDIT_TOOL && result && result.ok === true && nextMissing) {
      // The result envelope already carries the next stage instruction. Keep
      // its receipt visible as the latest user turn instead of masking it.
      stagedEditInstructionSent = true;
      stagedEditMissingPathSent = vscodeLmForcedStageMissingKey(nextMissing);
    }
  }
  throw vscodeLmProtocolFailure(
    request.request_kind === "quality_review"
      ? "vscode_lm_quality_review_submit_required"
      : "vscode_lm_source_graph_no_progress",
    protocolTrace,
    lastProtocolPreview,
  );
}

async function runVscodeLmAgent(
  model,
  request,
  cancellationToken,
  invokeTool = invokeVscodeLmPrivateTool,
  onToolTurn = null,
  onProviderPart = null,
  assertActive = null,
  sendReceipt = null,
) {
  if (!model) throw new Error("vscode_lm_model_not_visible");
  if (!model.capabilities || !model.capabilities.toolCalling) {
    return runVscodeLmTextProtocol(
      model, request, cancellationToken, invokeTool, onToolTurn, onProviderPart, assertActive, sendReceipt,
    );
  }
  const assertRequestActive = () => {
    if (typeof assertActive === "function") assertActive();
    throwIfVscodeLmCancelled(cancellationToken);
  };
  const initialSourceGraphResult = request.initial_source_graph_result || null;
  const qualityReview = request.request_kind === "quality_review";
  const expectedSgTool = (request.request_kind === "worker" || request.request_kind === "quality_review")
    ? "aiworkhub_worker_source_graph_query"
    : "aiworkhub_manager_source_graph_query";
  const agentPrompt = qualityReview
    ? `${request.prompt}\n\nAIWorkHub quality-review contract:\n` +
      `- You MUST finish by calling aiworkhub_worker_quality_review_submit exactly once.\n` +
      `- Do not output a coding edit envelope, prose-only verdict, or simulated tool receipt.`
    : glmAgentProtocolPrompt(request.prompt, request.allowedWrites, request.path_contracts);
  const messages = [vscode.LanguageModelChatMessage.User(
    agentPrompt +
    (initialSourceGraphResult
      ? `\nINITIAL_SOURCE_GRAPH_RESULT:${JSON.stringify(initialSourceGraphResult)}`
      : ""),
  )];
  let sourceGraphAcknowledged = request.request_kind === "quality_review" || Boolean(initialSourceGraphResult);
  let finalizationTurns = 0;
  let forceFinal = false;
  let forceFinalViolations = 0;
  let reviewSubmitForced = false;
  let reviewSubmitViolations = 0;
  let forceStagedEdit = false;
  let stagedEditInstructionSent = false;
  let stagedEditMissingPathSent = "";
  const stagedEditFailure = { key: "", count: 0 };
  const lineOnePins = { count: 0 };
  let lastMissingCreateRejectionIdentity = "";
  const protocolTrace = [];
  let lastProtocolPreview = "";
  const stagedEdits = createVscodeLmStagedEditCollector(request);
  const sourceGraphGuard = createVscodeLmSourceGraphGuard();
  const writableTask = !qualityReview && Array.isArray(request.allowedWrites) &&
    request.allowedWrites.length > 0;
  let wrongToolViolations = 0;
  let lastTurnProgress = -1;
  // NF-2026-01632: the same progress watchdog and termination argument as
  // runVscodeLmTextProtocol; no turn counter ends this loop either.
  const progressWatchdog = createVscodeLmProgressWatchdog(sourceGraphGuard, () => sourceGraphAcknowledged);
  for (let turn = 0; ; turn += 1) {
    const progressBeforeTurn = sourceGraphGuard.progressRevision();
    const stalledLastTurn = progressBeforeTurn === lastTurnProgress;
    lastTurnProgress = progressBeforeTurn;
    const turnsWithoutProgress = progressWatchdog.beginTurn();
    assertRequestActive();
    if (qualityReview &&
        turnsWithoutProgress >= VSCODE_LM_QUALITY_REVIEW_STALL_TURNS &&
        !reviewSubmitForced) {
      reviewSubmitForced = true;
    }
    if (sourceGraphAcknowledged &&
        (!writableTask || !Array.isArray(request.required_outputs) || request.required_outputs.length > 0) &&
        turnsWithoutProgress >= VSCODE_LM_STALL_TURNS &&
        !forceFinal) {
      const wasStaging = forceStagedEdit;
      if (vscodeLmShouldKeepStagedEdit(writableTask, stagedEdits)) {
        forceStagedEdit = true;
      } else if (!writableTask || (stagedEdits && stagedEdits.hasChanges())) {
        forceFinal = true;
      }
      if (forceStagedEdit && !wasStaging) progressWatchdog.restart();
    }
    // NF-2026-01378: one staged edit per required output is readiness, not completion;
    // finalize offline once the model stops progressing, so later edits to an output land.
    if (vscodeLmStagedOutputsReady(stagedEdits) && (
        forceStagedEdit
        || (Array.isArray(request.required_outputs) && request.required_outputs.length > 0 &&
          stalledLastTurn)
    )) {
      forceStagedEdit = false;
      forceFinal = true;
    }
    if ((forceFinal || finalizationTurns > 0) &&
        finalizationTurns >= VSCODE_LM_MAX_FINALIZATION_TURNS) {
      throw vscodeLmProtocolFailure("vscode_lm_finalization_limit", protocolTrace, lastProtocolPreview);
    }
    // A stall that armed no endgame above ends the run before another provider
    // turn once it reaches VSCODE_LM_NO_ENDGAME_STALL_TURNS; forced finalization is
    // bounded by VSCODE_LM_MAX_FINALIZATION_TURNS.
    if (!forceFinal && progressWatchdog.turnsWithoutProgress() >= VSCODE_LM_NO_ENDGAME_STALL_TURNS) {
      protocolTrace.push({ turn, phase: "progress_watchdog", outcome: "stalled" });
      break;
    }
    if (forceStagedEdit) {
      const nextMissing = vscodeLmNextStageOutput(stagedEdits);
      const missingKey = vscodeLmForcedStageMissingKey(nextMissing);
      if (missingKey !== stagedEditFailure.key) {
        stagedEditFailure.key = missingKey;
        stagedEditFailure.count = 0;
      }
      if (!stagedEditInstructionSent || missingKey !== stagedEditMissingPathSent) {
        stagedEditInstructionSent = true;
        stagedEditMissingPathSent = missingKey;
        messages.push(vscode.LanguageModelChatMessage.User(
          vscodeLmMissingRequiredStageInstruction(nextMissing, true),
        ));
      }
    }
    if (forceFinal) {
      if (stagedEdits.hasChanges()) {
        const offline = stagedEdits.finalize("Applied validated staged semantic edits.");
        if (offline.ok) return JSON.stringify(offline.__finalEnvelope);
        const missingCreate = offline.missingRequiredCreate || null;
        protocolTrace.push({
          turn,
          phase: "offline_finalization",
          outcome: offline.reason,
          ...(missingCreate ? { rejectionIdentity: missingCreate.identity } : {}),
        });
        if (missingCreate) {
          if (lastMissingCreateRejectionIdentity === missingCreate.identity) {
            const missingCreateError = vscodeLmProtocolFailure(
              "vscode_lm_finalization_nonprogress", protocolTrace, lastProtocolPreview,
            );
            missingCreateError.nonprogressReason = "repeated_missing_required_create";
            missingCreateError.missingCreatePath = missingCreate.path;
            missingCreateError.missingCreateAction = "v3_create";
            missingCreateError.rejectionIdentity = missingCreate.identity;
            throw missingCreateError;
          }
          lastMissingCreateRejectionIdentity = missingCreate.identity;
          finalizationTurns += 1;
          messages.push(vscode.LanguageModelChatMessage.User(
            vscodeLmMissingRequiredCreateInstruction(missingCreate, request.allowedWrites),
          ));
          continue;
        }
      }
      if (finalizationTurns >= VSCODE_LM_MAX_FINALIZATION_TURNS) {
        throw vscodeLmProtocolFailure("vscode_lm_finalization_limit", protocolTrace, lastProtocolPreview);
      }
      finalizationTurns += 1;
    }
    const availableTools = vscodeLmToolsForRequest(
      request, sourceGraphAcknowledged, forceStagedEdit, stagedEdits.recoveryToolNames(),
    );
    const options = vscodeLmLanguageModelRequestOptions(model, request);
    if (!forceFinal) {
      options.tools = reviewSubmitForced ? availableTools.filter((tool) => isQualityReviewSubmitTool(tool.name)) : availableTools; // NF-2026-01388
      options.toolMode = qualityReview || forceStagedEdit ||
        vscodeLmShouldKeepStagedEdit(writableTask, stagedEdits)
        ? vscode.LanguageModelChatToolMode.Required
        : sourceGraphAcknowledged
          ? vscode.LanguageModelChatToolMode.Auto
          : vscode.LanguageModelChatToolMode.Required;
    }
    // NF-2026-00168: validate provider history before each turn to ensure
    // no unmatched assistant tool-call parts remain in the accumulated history.
    const historyErrors = validateProviderHistory(messages);
    if (historyErrors.length > 0) {
      throw vscodeLmProtocolFailure(
        "vscode_lm_provider_history_invalid",
        [...protocolTrace, { turn, phase: "history_validation", outcome: historyErrors.join(";") }],
        lastProtocolPreview,
      );
    }
    assertRequestActive();
    const sendRequest = dedupeVscodeLmSendRequest(
      model, messages, options, cancellationToken, request.requestId, turn, sendReceipt,
    );
    const turnProviderCallId = sendRequest.providerCallId || "";
    const response = await raceVscodeLmCancellation(sendRequest.promise, cancellationToken);
    assertRequestActive();
    const assistantParts = [];
    const textParts = [];
    const calls = [];
    const streamIterator = response.stream[Symbol.asyncIterator]();
    while (true) {
      const step = await raceVscodeLmCancellation(
        streamIterator.next(), cancellationToken,
      );
      if (!step || step.done) break;
      const part = step.value;
      assertRequestActive();
      if (typeof onProviderPart === "function") {
        try { onProviderPart(part); } catch (_err) { /* liveness only */ }
      }
      assistantParts.push(part);
      if (isLanguageModelToolCallPart(part)) calls.push(part);
      else {
        const responseText = languageModelResponseText(part);
        if (responseText) textParts.push(responseText);
      }
    }
    // NF-2026-02288: refused recovery-tool calls of a turn are answered with the re-grounding
    // result. A turn that also carries allowed calls (stage, fresh recovery read) still runs
    // those through the normal loop below; only the refused calls are answered without MCP.
    let regroundedCallIds = null;
    let regroundedResult = null;
    if (forceStagedEdit && calls.some(call => call.name !== VSCODE_LM_STAGE_EDIT_TOOL &&
        !stagedEdits.allowsRecoveryCall(call))) {
      const refusedCalls = calls.filter((call) => call.name !== VSCODE_LM_STAGE_EDIT_TOOL &&
        !stagedEdits.allowsRecoveryCall(call));
      const regrounded = vscodeLmRecoveryCallReground(stagedEdits, refusedCalls);
      if (regrounded && refusedCalls.length === calls.length) {
        protocolTrace.push({ turn, phase: "semantic_edit_stage", outcome: "recovery_call_regrounded" });
        messages.push(vscode.LanguageModelChatMessage.Assistant(assistantParts));
        messages.push(vscode.LanguageModelChatMessage.User(
          calls.map((call) => languageModelToolResultPart(call.callId, regrounded)),
        ));
        continue;
      }
      if (regrounded) {
        protocolTrace.push({ turn, phase: "semantic_edit_stage", outcome: "recovery_call_regrounded" });
        regroundedCallIds = new Set(refusedCalls.map((call) => call.callId));
        regroundedResult = regrounded;
      } else {
        const nextMissing = vscodeLmNextStageOutput(stagedEdits);
        protocolTrace.push({ turn, phase: "semantic_edit_stage", outcome: "non_stage_tool_rejected" });
        vscodeLmNoteForcedStageFailure(
          stagedEditFailure,
          nextMissing,
          protocolTrace,
          lastProtocolPreview,
        );
        messages.push(vscode.LanguageModelChatMessage.Assistant(assistantParts));
        messages.push(vscode.LanguageModelChatMessage.User(
          calls.map((call) => languageModelToolResultPart(
            call.callId,
            vscodeLmForcedStageCorrection(nextMissing),
          )),
        ));
        messages.push(vscode.LanguageModelChatMessage.User(
          vscodeLmMissingRequiredStageInstruction(nextMissing, true),
        ));
        continue;
      }
    }
    if (calls.length === 0) {
      if (!sourceGraphAcknowledged) throw new Error("vscode_lm_source_graph_not_acknowledged");
      const text = textParts.join("").trim();
      if (qualityReview) {
        throw vscodeLmProtocolFailure(
          "vscode_lm_quality_review_submit_required",
          [{
            turn,
            phase: "review_submit",
            outcome: text ? "text_instead_of_submit" : "empty",
          }],
          text,
        );
      }
      if (!text) {
        // NF-2026-02288: a data-only turn is a no-progress turn for the progress watchdog
        // (which bounds it), not a work turn and not a forced-stage violation.
        const dataOnly = vscodeLmIsDataOnlyTurn(assistantParts);
        protocolTrace.push(dataOnly
          ? { turn, phase: "no_progress", outcome: "data_only" }
          : { turn, phase: forceFinal ? "final" : "work", outcome: "empty" });
        if (forceStagedEdit && !dataOnly) {
          vscodeLmNoteForcedStageFailure(
            stagedEditFailure,
            vscodeLmNextStageOutput(stagedEdits),
            protocolTrace,
            lastProtocolPreview,
          );
        }
        messages.push(vscode.LanguageModelChatMessage.User(
          forceStagedEdit
            ? vscodeLmMissingRequiredStageInstruction(vscodeLmNextStageOutput(stagedEdits), true)
            : `The previous provider turn contained neither a tool call nor text. ` +
              `Output ONLY one final ${VSCODE_LM_EDIT_RESPONSE_SCHEMA} JSON object matching ` +
              `allowed_writes=${JSON.stringify(request.allowedWrites)}.`,
        ));
        continue;
      }
      if (forceStagedEdit) {
        protocolTrace.push({ turn, phase: "semantic_edit_stage", outcome: "full_envelope_rejected" });
        vscodeLmNoteForcedStageFailure(
          stagedEditFailure,
          vscodeLmNextStageOutput(stagedEdits),
          protocolTrace,
          lastProtocolPreview,
        );
        messages.push(vscode.LanguageModelChatMessage.Assistant([languageModelTextPart(text)]));
        messages.push(vscode.LanguageModelChatMessage.User(
          vscodeLmMissingRequiredStageInstruction(vscodeLmNextStageOutput(stagedEdits), true),
        ));
        continue;
      }
      let envelope;
      try {
        envelope = parseVscodeLmJsonEnvelope(text, { preferFinal: true });
      } catch (err) {
        lastProtocolPreview = String((err && err.protocolPreview) || text || "");
        protocolTrace.push({ turn, phase: forceFinal ? "final" : "work", outcome: sanitizeErrorMessage(err) });
        messages.push(vscode.LanguageModelChatMessage.Assistant([languageModelTextPart(text)]));
        messages.push(vscode.LanguageModelChatMessage.User(
          `The previous response was not a supported JSON envelope. ` +
          `Output ONLY one final ${VSCODE_LM_EDIT_RESPONSE_SCHEMA} JSON object matching ` +
          `allowed_writes=${JSON.stringify(request.allowedWrites)}.`,
        ));
        continue;
      }
      if (envelope.schema_id !== VSCODE_LM_EDIT_RESPONSE_SCHEMA && envelope.schema_id !== VSCODE_LM_EDIT_RESPONSE_SCHEMA_V2 && envelope.schema_id !== VSCODE_LM_EDIT_RESPONSE_SCHEMA_V1) {
        protocolTrace.push({ turn, phase: forceFinal ? "final" : "work", outcome: "non_final_envelope" });
        messages.push(vscode.LanguageModelChatMessage.Assistant([languageModelTextPart(text)]));
        messages.push(vscode.LanguageModelChatMessage.User(
          `Tool discovery is complete. Output ONLY one final ${VSCODE_LM_EDIT_RESPONSE_SCHEMA} JSON object.`,
        ));
        continue;
      }
      const finalError = validateVscodeLmFinalEnvelope(envelope, request.allowedWrites, request.path_contracts, request.required_create_paths);
      const missingCreate = vscodeLmMissingRequiredCreateRejection(
        finalError, vscodeLmContractMap(request.path_contracts),
      );
      const stageRequiredDirectV3 = envelope.schema_id === VSCODE_LM_EDIT_RESPONSE_SCHEMA &&
        (!finalError || (Boolean(missingCreate) && Array.isArray(request.required_outputs) && request.required_outputs.length > 0));
      if (stageRequiredDirectV3) {
        const ingested = await stagedEdits.ingestFinalEnvelope(envelope,
          call => invokeTool(call, request.requestId, turnProviderCallId));
        if (!ingested.ok) {
          protocolTrace.push({ turn, phase: "semantic_edit_stage", outcome: ingested.reason });
          if (ingested.corrective === true &&
              String(ingested.reason).startsWith(VSCODE_LM_COORDINATES_SHIFTED_REFUSAL) &&
              stagedEdits.recoveryToolNames().length > 0) {
            messages.push(vscode.LanguageModelChatMessage.Assistant([languageModelTextPart(text)]));
            messages.push(vscode.LanguageModelChatMessage.User(ingested.instruction));
            continue;
          }
          throw vscodeLmProtocolFailure(
            "vscode_lm_semantic_edit_stage_required", protocolTrace, lastProtocolPreview,
          );
        }
        const nextMissing = vscodeLmNextMissingRequiredOutput(stagedEdits);
        if (!nextMissing) {
          const stagedFinal = stagedEdits.finalize(envelope.summary);
          protocolTrace.push({
            turn,
            phase: "semantic_edit_stage",
            outcome: stagedFinal.ok ? "required_outputs_complete" : stagedFinal.reason,
          });
          if (stagedFinal.ok) return JSON.stringify(stagedFinal.__finalEnvelope);
          throw vscodeLmProtocolFailure(
            "vscode_lm_semantic_edit_stage_required", protocolTrace, lastProtocolPreview,
          );
        }
        const missingIdentity = `required_output:${nextMissing.path}:${nextMissing.action}`;
        protocolTrace.push({
          turn,
          phase: "semantic_edit_stage",
          outcome: "semantic_edit_required_outputs_incomplete",
          rejectionIdentity: missingIdentity,
        });
        if (lastMissingCreateRejectionIdentity === missingIdentity) {
          const nonprogress = vscodeLmProtocolFailure(
            "vscode_lm_finalization_nonprogress", protocolTrace, lastProtocolPreview,
          );
          nonprogress.rejectionIdentity = missingIdentity;
          if (nextMissing.action === "create") {
            nonprogress.nonprogressReason = "repeated_missing_required_create";
            nonprogress.missingCreatePath = nextMissing.path;
            nonprogress.missingCreateAction = "v3_create";
          } else {
            nonprogress.nonprogressReason = "repeated_missing_required_output";
            nonprogress.missingOutputPath = nextMissing.path;
            nonprogress.missingOutputAction = nextMissing.action;
          }
          throw nonprogress;
        }
        if (finalizationTurns >= VSCODE_LM_MAX_FINALIZATION_TURNS) {
          throw vscodeLmProtocolFailure(
            "vscode_lm_finalization_limit", protocolTrace, lastProtocolPreview,
          );
        }
        finalizationTurns += 1;
        lastMissingCreateRejectionIdentity = missingIdentity;
        messages.push(vscode.LanguageModelChatMessage.Assistant([languageModelTextPart(text)]));
        messages.push(vscode.LanguageModelChatMessage.User(
          vscodeLmMissingRequiredStageInstruction(nextMissing, true),
        ));
        continue;
      }
      if (finalError) {
        if (missingCreate) {
          protocolTrace.push({
            turn,
            phase: forceFinal ? "final" : "work",
            outcome: finalError,
            rejectionIdentity: missingCreate.identity,
          });
          if (lastMissingCreateRejectionIdentity === missingCreate.identity) {
            const missingCreateError = vscodeLmProtocolFailure(
              "vscode_lm_finalization_nonprogress", protocolTrace, lastProtocolPreview,
            );
            missingCreateError.nonprogressReason = "repeated_missing_required_create";
            missingCreateError.missingCreatePath = missingCreate.path;
            missingCreateError.missingCreateAction = "v3_create";
            missingCreateError.rejectionIdentity = missingCreate.identity;
            throw missingCreateError;
          }
          if (finalizationTurns >= VSCODE_LM_MAX_FINALIZATION_TURNS) {
            throw vscodeLmProtocolFailure("vscode_lm_finalization_limit", protocolTrace, lastProtocolPreview);
          }
          finalizationTurns += 1;
          lastMissingCreateRejectionIdentity = missingCreate.identity;
          messages.push(vscode.LanguageModelChatMessage.Assistant([languageModelTextPart(text)]));
          messages.push(vscode.LanguageModelChatMessage.User(
            vscodeLmMissingRequiredCreateInstruction(missingCreate, request.allowedWrites),
          ));
          continue;
        }
        lastMissingCreateRejectionIdentity = "";
        protocolTrace.push({ turn, phase: forceFinal ? "final" : "work", outcome: finalError });
        messages.push(vscode.LanguageModelChatMessage.Assistant([languageModelTextPart(text)]));
        messages.push(vscode.LanguageModelChatMessage.User(
          `The previous final envelope was rejected (${finalError}). ` +
          `Output ONLY one corrected ${VSCODE_LM_EDIT_RESPONSE_SCHEMA} JSON object. ` +
          `Every file path must match allowed_writes=${JSON.stringify(request.allowedWrites)}.`,
        ));
        continue;
      }
      return JSON.stringify(envelope);
    }
    // NF-2026-00168: callId pairing validator for force-final. Each tool-call part
    // must have a matching LanguageModelToolResultPart; one corrective turn then a
    // structured second violation fails.
    if (forceFinal && calls.some((call) => call.name !== VSCODE_LM_FINALIZE_EDIT_TOOL)) {
      protocolTrace.push({ turn, phase: "final", outcome: "tool_call_rejected", rejectedCallIds: calls.filter((c) => c.name !== VSCODE_LM_FINALIZE_EDIT_TOOL).map((c) => c.callId) });
      if (forceFinalViolations >= 1) {
        throw vscodeLmProtocolFailure(
          "vscode_lm_finalization_tool_violation", protocolTrace, lastProtocolPreview,
        );
      }
      forceFinalViolations += 1;
      messages.push(vscode.LanguageModelChatMessage.Assistant(filterOutToolCallParts(assistantParts)));
      messages.push(vscode.LanguageModelChatMessage.User(
        `Tool calls are no longer available in the finalization phase. ` +
        `Output ONLY one final ${VSCODE_LM_EDIT_RESPONSE_SCHEMA} JSON object.`,
      ));
      continue;
    }
    // NF-2026-00168/NF-2026-00169: authority gate — build request-scoped
    // permitted tool-name set from availableTools. A wrong-role/unoffered
    // call must never reach onToolTurn or invokeVscodeLmProtocolTool.
    const permittedToolNames = new Set(availableTools.map((tool) => tool.name));
    const forbiddenCalls = calls.filter((call) => !permittedToolNames.has(call.name));
    if (forbiddenCalls.length > 0) {
      wrongToolViolations += 1;
      protocolTrace.push({
        turn,
        phase: "authority_gate",
        outcome: `forbidden_tools:${forbiddenCalls.map((c) => c.name).join(",")}`,
      });
      if (wrongToolViolations >= 2) {
        throw vscodeLmProtocolFailure(
          "vscode_lm_authority_gate_violation", protocolTrace, lastProtocolPreview,
        );
      }
      messages.push(vscode.LanguageModelChatMessage.Assistant(filterOutToolCallParts(assistantParts)));
      messages.push(vscode.LanguageModelChatMessage.User(
        `The previous turn contained one or more tool calls that are not permitted for this request role. ` +
        `Allowed tool names: ${JSON.stringify([...permittedToolNames])}. ` +
        `Only call tools from this list.`,
      ));
      continue;
    }
    // NF-2026-00229: quality-review forced-submit boundary — after the initial
    // Source Graph work turns, a non-submit tool call receives one corrective,
    // non-executing result (paired by callId); a repeated violation terminalizes.
    if (qualityReview && reviewSubmitForced &&
        calls.some((call) => call.name !== "aiworkhub_worker_quality_review_submit")) {
      protocolTrace.push({
        turn,
        phase: "review_submit",
        outcome: "non_submit_tool_rejected",
        rejectedCallIds: calls
          .filter((c) => c.name !== "aiworkhub_worker_quality_review_submit")
          .map((c) => c.callId),
      });
      if (reviewSubmitViolations >= 1) {
        throw vscodeLmProtocolFailure(
          "vscode_lm_quality_review_submit_required",
          protocolTrace,
          lastProtocolPreview,
        );
      }
      reviewSubmitViolations += 1;
      messages.push(vscode.LanguageModelChatMessage.Assistant(assistantParts));
      messages.push(vscode.LanguageModelChatMessage.User(
        calls.map((call) => languageModelToolResultPart(call.callId, {
          ok: false,
          error: "vscode_lm_quality_review_submit_required",
          corrective: true, instruction: "The review work phase is complete. Call aiworkhub_worker_quality_review_submit now with your findings.",
        })),
      ));
      continue;
    }
    messages.push(vscode.LanguageModelChatMessage.Assistant(assistantParts));
    const results = [];
    let submitIncompleteThisTurn = false;
    for (const call of calls) {
      if (regroundedCallIds && regroundedCallIds.has(call.callId)) {
        // NF-2026-02288: a refused recovery call of a mixed turn never reaches MCP.
        results.push(languageModelToolResultPart(call.callId, regroundedResult));
        continue;
      }
      let result;
      let toolFailureReported = false;
      const toolStartedAt = Date.now();
      const recoveryBeforeCall = vscodeLmPendingRecoveryOutput(stagedEdits);
      const missingBeforeCall = vscodeLmMissingRequiredOutputs(stagedEdits);
      if (typeof onToolTurn === "function") {
        try { onToolTurn(call.name, { tool_state: "started", tool_input: call.input,
          call_id: `${turnProviderCallId || `native-${turn}`}:${results.length}`, activity_transport: "native" }); } catch (_err) { /* advisory activity */ }
      }
      try {
        assertRequestActive();
        if (call.name === VSCODE_LM_STAGE_EDIT_TOOL) {
          vscodeLmNoteLineOnePin(lineOnePins, call.input, protocolTrace, lastProtocolPreview);
        }
        result = await raceVscodeLmCancellation(
          invokeVscodeLmProtocolTool(call, request.requestId, invokeTool, stagedEdits, turnProviderCallId, sourceGraphGuard), cancellationToken,
        );
        assertRequestActive();
      } catch (err) {
        if (String(err && err.message || err) === "vscode_lm_request_cancelled") throw err;
        if (String(err && err.message || err) === "vscode_lm_source_graph_no_progress") {
          protocolTrace.push({ turn, phase: "source_graph", outcome: "duplicate_no_progress" });
          // NF-2026-01378: a stall after every required output is staged ends the run with that work.
          if (vscodeLmStagedOutputsReady(stagedEdits)) {
            const offline = stagedEdits.finalize("Applied validated staged semantic edits.");
            if (offline.ok) return JSON.stringify(offline.__finalEnvelope);
          }
          throw vscodeLmProtocolFailure("vscode_lm_source_graph_no_progress", protocolTrace, lastProtocolPreview);
        }
        result = {
          ok: false,
          error: isQualityReviewSubmitTool(call.name)
            ? qualityReviewSubmitErrorMessage(err)
            : sanitizeErrorMessage(err),
        };
        if (typeof onToolTurn === "function") {
          try {
            onToolTurn(call.name, {
              call_id: `${turnProviderCallId || `native-${turn}`}:${results.length}`, activity_transport: "native", tool_result: result,
              tool_state: "failed",
              elapsed_ms: Math.max(0, Date.now() - toolStartedAt),
              error_code: sanitizeErrorMessage(result.error).slice(0, 256),
              timeout_phase: String((err && err.mcpDiagnostics && err.mcpDiagnostics.phase) || "").slice(0, 80),
              timeout_ms: Number((err && err.mcpDiagnostics && err.mcpDiagnostics.timeout_ms) || 0),
            });
          } catch (_err) { /* liveness only */ }
        }
        toolFailureReported = true;
      }
      // NF-2026-00169: recognize ONLY the role-correct Source Graph tool as
      // acknowledgement. Worker native must never acknowledge manager SG;
      // manager native must never acknowledge worker SG.
      if (call.name === expectedSgTool && result && result.ok === true) {
        sourceGraphAcknowledged = true;
      }
      result = normalizeQualityReviewSubmitResult(call.name, result);
      if (typeof onToolTurn === "function" && !toolFailureReported) {
        try {
          onToolTurn(call.name, {
            call_id: `${turnProviderCallId || `native-${turn}`}:${results.length}`, activity_transport: "native", tool_result: result,
            tool_state: result && result.ok === false ? "failed" : "completed",
            elapsed_ms: Math.max(0, Date.now() - toolStartedAt),
            error_code: result && result.ok === false
              ? sanitizeErrorMessage(result.error || result.reason || "tool_result_not_ok").slice(0, 256)
              : "",
          });
        } catch (_err) { /* liveness only */ }
      }
      const completedReview = completedQualityReviewResponse(request, call.name, result);
      if (completedReview) return completedReview;
      if (qualityReviewSubmitIncomplete(request, call.name, result)) {
        submitIncompleteThisTurn = true;
        protocolTrace.push({
          turn,
          phase: "review_submit",
          outcome: sanitizeErrorMessage(result && (result.error || result.reason) || "submit_not_durable"),
        });
      }
      if (result && result.ok === true && result.__finalEnvelope) {
        return JSON.stringify(result.__finalEnvelope);
      }
      if (forceStagedEdit && vscodeLmForcedStageRegrounds(call.name, result, stagedEdits, recoveryBeforeCall)) {
        protocolTrace.push({ turn, phase: "semantic_edit_stage", outcome: "stage_regrounded" });
      } else if (forceStagedEdit && result && result.ok === false) {
        protocolTrace.push({ turn, phase: "semantic_edit_stage", outcome: "stage_rejected" });
        vscodeLmNoteForcedStageFailure(
          stagedEditFailure,
          vscodeLmNextStageOutput(stagedEdits),
          protocolTrace,
          lastProtocolPreview,
          result.reason || result.error || "stage_rejected",
        );
        result = {
          ...result,
          expected_missing_outputs: vscodeLmMissingRequiredOutputs(stagedEdits),
          instruction: vscodeLmForcedStageRejectionInstruction(call.name, result, stagedEdits, true),
        };
      } else if (forceStagedEdit &&
          vscodeLmNoteForcedStageProgress(stagedEditFailure, call.name, result, missingBeforeCall)) {
        protocolTrace.push({ turn, phase: "semantic_edit_stage", outcome: "required_output_progress" });
      }
      results.push(languageModelToolResultPart(call.callId, result));
    }
    protocolTrace.push({ turn, phase: "work", outcome: `tools:${calls.length}` });
    messages.push(vscode.LanguageModelChatMessage.User(results));
    if (submitIncompleteThisTurn) {
      if (reviewSubmitViolations >= 1) {
        throw vscodeLmProtocolFailure(
          "vscode_lm_quality_review_submit_required",
          protocolTrace,
          lastProtocolPreview,
        );
      }
      reviewSubmitViolations += 1;
    }
  }
  throw vscodeLmProtocolFailure(
    qualityReview
      ? "vscode_lm_quality_review_submit_required"
      : "vscode_lm_source_graph_no_progress",
    protocolTrace,
    lastProtocolPreview,
  );
}

class VscodeLmBridgeHost {
  constructor(context) {
    this.context = context;
    this.repoInfo = null;
    this.pollTimer = null;
    this.heartbeatTimer = null;
    this.activeClaims = new Map();
    this.activeSources = new Set();
    this.cancelledRequestKeys = new Set();
    this.maxParallelRequests = VSCODE_LM_MAX_PARALLEL_REQUESTS;
    this.permissionPrompts = new Map();
    // permission storage key -> "granted_session" | "authorization_required",
    // bounded by VSCODE_LM_SESSION_PERMISSION_MAX_ENTRIES (NF-2026-00678).
    this.sessionModelPermissions = new Map();
    this.disposed = false;
    this.initialHeartbeat = null;
  }

  // NF-2026-00643: start() must never block its caller on the VS Code language
  // model catalog.  Measured over 40 extension activations, that single call
  // cost a median of 6.870 s, a p90 of 12.893 s and a maximum of 31.619 s, and
  // activation awaited it before registering a single command.
  async start(repoInfo) {
    this.stop();
    if (!repoInfo || !REAL_REPO_ID_RE.test(String(repoInfo.repoId || ""))) return;
    this.repoInfo = { ...repoInfo };
    vscodeLmWorkerSourceGraphReadinessConsumed = false;
    armVscodeLmProviderBridgeReadiness();
    // Arm the timers before anything asks a provider for anything.  Claiming
    // and answering a queued request needs the repo binding above, not the
    // catalog, so the bridge is serving from here on.
    this.pollTimer = setInterval(() => this.poll().catch((err) => recordSystemLog(`[glm bridge] ERROR ${sanitizeErrorMessage(err)}`)), VSCODE_LM_POLL_MS);
    this.heartbeatTimer = setInterval(() => this.publishHeartbeat().catch(() => {}), VSCODE_LM_HEARTBEAT_MS);
    if (this.pollTimer && typeof this.pollTimer.unref === "function") this.pollTimer.unref();
    if (this.heartbeatTimer && typeof this.heartbeatTimer.unref === "function") this.heartbeatTimer.unref();
    // The broker is an optional execution route.  A malformed third-party
    // model catalog or a transient provider failure must never abort -- or
    // delay -- the dashboard/MCP extension activation.  The timer retries and
    // preflight reports the missing/stale heartbeat as bounded degraded
    // evidence.  `initialHeartbeat` is the awaitable seam for a caller (or a
    // test) that genuinely needs the first published catalog.
    this.initialHeartbeat = this.publishHeartbeat().catch((err) => {
      recordSystemLog(`[vscode lm bridge] heartbeat unavailable ${sanitizeErrorMessage(err)}`);
    });
  }

  stop() {
    if (this.pollTimer) clearInterval(this.pollTimer);
    if (this.heartbeatTimer) clearInterval(this.heartbeatTimer);
    this.pollTimer = null;
    this.heartbeatTimer = null;
    for (const execution of this.activeClaims.values()) {
      execution.cancelRequested = true;
      if (execution.requestKey) this.cancelledRequestKeys.add(execution.requestKey);
      if (execution.request) {
        try {
          atomicWriteOwnerJsonExclusive(
            execution.request.responsePath,
            vscodeLmCancelPayload(execution.request, execution.repoInfo.repoId, "bridge_host_stopped"),
          );
        } catch (err) {
          recordSystemLog(`[vscode lm bridge] stop cancellation publish failed ${sanitizeErrorMessage(err)}`);
        }
      }
      if (execution.source) {
        try { execution.source.cancel(); } catch (_err) { /* already disposed */ }
      }
    }
    for (const source of this.activeSources) {
      try { source.cancel(); } catch (_err) { /* compatibility cleanup */ }
    }
    if (this.repoInfo && REAL_REPO_ID_RE.test(String(this.repoInfo.repoId || ""))) {
      const hostPath = path.join(vscodeLmBridgeRoot(), "hosts", this.repoInfo.repoId, `${WINDOW_SCOPE_ID}.json`);
      try { fs.unlinkSync(hostPath); } catch (_err) { /* absent */ }
    }
    this.repoInfo = null;
  }

  dispose() {
    this.disposed = true;
    this.stop();
  }

  async models() {
    if (!vscode.lm || typeof vscode.lm.selectChatModels !== "function") return [];
    const models = await vscode.lm.selectChatModels();
    return models.filter(isCallableVscodeLmProvider);
  }

  modelAccessState(model) {
    const nativeState = vscodeLmAccessState(model);
    if (nativeState === "granted") return nativeState;
    const sessionDecision = this.sessionModelDecision(vscodeLmPermissionStorageKey(model));
    const globalState = this.context && this.context.globalState;
    if (globalState && typeof globalState.get === "function" &&
        globalState.get(vscodeLmPermissionStorageKey(model), false)) {
      return "granted_remembered";
    }
    if (sessionDecision === "granted_session") return sessionDecision;
    // A session decline is surfaced as a retryable state, not re-prompted.
    if (sessionDecision === "authorization_required") return sessionDecision;
    return nativeState;
  }

  async rememberModelPermission(model) {
    const globalState = this.context && this.context.globalState;
    if (globalState && typeof globalState.update === "function") {
      await globalState.update(vscodeLmPermissionStorageKey(model), true);
    }
  }

  async publishHeartbeat() {
    if (!this.repoInfo || this.disposed) return;
    const models = await this.models();
    // The catalog round-trip is unbounded provider work: a stop()/dispose()
    // that lands while it is in flight must not be published over.
    if (!this.repoInfo || this.disposed) return;
    // The published catalog is exactly what VS Code reported, minus the
    // measured non-callable providers -- no hardcoded model list is consulted.
    const visibleModels = vscodeLmDiscoverCallableNames(models);
    const modelMetadata = visibleModels.slice(0, 64).flatMap((name) => {
      const model = selectVscodeLanguageModel(models, name);
      if (!model) return [];
      const effort = vscodeLmDeclaredEffortControl(model);
      return [{
        canonical: name,
        id: model.id,
        family: model.family,
        name: model.name,
        vendor: model.vendor,
        version: model.version,
        maxInputTokens: model.maxInputTokens,
        ...(effort ? { effortOptionKey: effort.optionKey, effortKeys: effort.keys } : {}),
        access_state: this.modelAccessState(model),
      }];
    });
    const payload = {
      schema_id: VSCODE_LM_HOST_SCHEMA,
      repo_id: this.repoInfo.repoId,
      window_id: WINDOW_SCOPE_ID,
      extension_host_pid: process.pid,
      models: visibleModels,
      model_metadata: modelMetadata,
      permission_granted: modelMetadata.some((entry) => entry.access_state.startsWith("granted")),
      max_parallel_requests: this.maxParallelRequests,
      active_request_count: this.activeClaims.size,
      extension_version: String(this.context.extension && this.context.extension.packageJSON &&
        this.context.extension.packageJSON.version || ""),
      bridge_capabilities: ["offline_staged_semantic_edit_v1", "tool_transport_receipts_v1"],
      updated_at: new Date().toISOString(),
    };
    const hostPath = path.join(vscodeLmBridgeRoot(), "hosts", this.repoInfo.repoId, `${WINDOW_SCOPE_ID}.json`);
    atomicWriteOwnerJson(hostPath, payload);
  }

  // NF-2026-00678: one consent decision per model per host session. The
  // decision is recorded before any await so a concurrent task, a failed
  // globalState write or a flipped native canSendRequest never re-prompts.
  recordSessionModelPermission(permissionKey, decision) {
    if (!this.sessionModelPermissions.has(permissionKey) &&
        this.sessionModelPermissions.size >= VSCODE_LM_SESSION_PERMISSION_MAX_ENTRIES) {
      this.sessionModelPermissions.delete(this.sessionModelPermissions.keys().next().value);
    }
    this.sessionModelPermissions.set(permissionKey, { decision, at: Date.now() });
  }

  // A grant holds for the whole session. A decline is retryable: it suppresses
  // the modal for VSCODE_LM_SESSION_PERMISSION_DECLINE_RETRY_MS, then expires
  // so a later queued task asks exactly once more.
  sessionModelDecision(permissionKey) {
    const entry = this.sessionModelPermissions.get(permissionKey);
    if (!entry) return "";
    if (entry.decision === "authorization_required" &&
        Date.now() - entry.at >= VSCODE_LM_SESSION_PERMISSION_DECLINE_RETRY_MS) {
      this.sessionModelPermissions.delete(permissionKey);
      return "";
    }
    return entry.decision;
  }

  async ensurePermission(model, cancellationToken = null) {
    if (this.modelAccessState(model).startsWith("granted")) return true;
    const permissionKey = vscodeLmPermissionStorageKey(model);
    if (this.sessionModelDecision(permissionKey) === "authorization_required") {
      const declined = new Error("vscode_lm_permission_denied");
      declined.accessState = "authorization_required";
      declined.retryable = true;
      throw declined;
    }
    if (!this.permissionPrompts.has(permissionKey)) {
      const label = String((model && (model.name || model.family || model.id)) || "the selected model");
      const prompt = vscode.window.showInformationMessage(
        `AIWorkHub has a queued worker task for ${label}. Allow this VS Code model?`,
        { modal: true, detail: "Permission is scoped to this exact VS Code model and is remembered immediately after approval. Provider failures will not ask again." },
        "Allow VS Code models",
      ).finally(() => {
        if (this.permissionPrompts.get(permissionKey) === prompt) {
          this.permissionPrompts.delete(permissionKey);
        }
      });
      this.permissionPrompts.set(permissionKey, prompt);
    }
    const choice = await raceVscodeLmCancellation(
      this.permissionPrompts.get(permissionKey), cancellationToken,
    );
    throwIfVscodeLmCancelled(cancellationToken);
    if (choice !== "Allow VS Code models") {
      this.recordSessionModelPermission(permissionKey, "authorization_required");
      return false;
    }
    this.recordSessionModelPermission(permissionKey, "granted_session");
    // Persist only while this exact request is still live. A cancelled task
    // must not mutate permission memory when a modal resolves later.
    await raceVscodeLmCancellation(
      this.rememberModelPermission(model), cancellationToken,
    );
    throwIfVscodeLmCancelled(cancellationToken);
    try {
      await raceVscodeLmCancellation(this.publishHeartbeat(), cancellationToken);
    } catch (err) {
      if (String(err && err.message || err) === "vscode_lm_request_cancelled") throw err;
      // The next heartbeat retries provider-catalog failures.
    }
    return true;
  }

  async poll() {
    if (this.activeClaims.size >= this.maxParallelRequests || !this.repoInfo || this.disposed) return;
    // A request keeps the repository identity under which it was claimed.
    // start()/stop() may switch the dashboard to another repository while a
    // provider call is still in flight; never validate or report that old
    // request against the new repository identity.
    const repoInfo = { ...this.repoInfo };
    const requestDir = path.join(vscodeLmBridgeRoot(), "requests", repoInfo.repoId);
    let names;
    try { names = fs.readdirSync(requestDir).filter((name) => VSCODE_LM_REQUEST_ID_RE.test(path.basename(name, ".json")) && name.endsWith(".json")).sort(); }
    catch (_err) { return; }
    if (!names.length) return;
    let claimPath = null;
    let execution = null;
    try {
      const requestName = names.find((name) =>
        vscodeLmRequestClaimableByThisWindow(path.join(requestDir, name))
      );
      if (!requestName) return;
      const requestPath = path.join(requestDir, requestName);
      claimPath = `${requestPath}.claim-${WINDOW_SCOPE_ID}`;
      try { fs.renameSync(requestPath, claimPath); } catch (_err) { return; }
      execution = {
        claimPath,
        repoInfo,
        request: null,
        requestKey: "",
        source: null,
        cancelRequested: false,
      };
      this.activeClaims.set(claimPath, execution);
      await this.processClaim(claimPath, repoInfo, execution);
    } catch (err) {
      recordSystemLog(`[glm bridge] ERROR ${sanitizeErrorMessage(err)}`);
    } finally {
      if (claimPath) {
        if (execution && execution.requestKey) {
          this.cancelledRequestKeys.delete(execution.requestKey);
        }
        this.activeClaims.delete(claimPath);
        try { fs.unlinkSync(claimPath); } catch (_err) { /* absent */ }
      }
    }
  }

  async processClaim(claimPath, repoInfo, execution = null) {
    const state = execution || {
      claimPath, repoInfo, request: null, requestKey: "", source: null, cancelRequested: false,
    };
    let source = null;
    let request = null;
    let deadlineTimer = null;
    let cancelTimer = null;
    let terminalDecisionAction = "";
    const decisionRetryState = { invalidReads: 0 };
    let progressSequence = 0;
    let lastProviderProgressAt = 0;
    try {
      if (!ownerOnlyRegularFile(claimPath)) throw new Error("vscode_lm_request_not_owner_only");
      const payload = JSON.parse(fs.readFileSync(claimPath, "utf8"));
      const requestPath = vscodeLmRequestPathFromClaim(claimPath);
      request = validateVscodeLmRequest(payload, repoInfo, requestPath);
      state.request = request;
      state.requestKey = `${request.repo_id}:${request.requestId}`;
      if (this.cancelledRequestKeys.has(state.requestKey)) state.cancelRequested = true;
      source = new vscode.CancellationTokenSource();
      state.source = source;
      this.activeSources.add(source);
      const cancellationObserved = () => (
        state.cancelRequested || this.cancelledRequestKeys.has(state.requestKey)
      );
      const cancelExecution = (reason, { publish = false } = {}) => {
        state.cancelRequested = true;
        this.cancelledRequestKeys.add(state.requestKey);
        if (publish && !terminalDecisionAction) {
          try {
            if (atomicWriteOwnerJsonExclusive(
              request.responsePath, vscodeLmCancelPayload(request, repoInfo.repoId, reason),
            )) terminalDecisionAction = "cancel";
          } catch (err) {
            recordSystemLog(`[vscode lm bridge] cancellation publish failed ${sanitizeErrorMessage(err)}`);
          }
        }
        try { source.cancel(); } catch (_err) { /* already disposed */ }
      };
      const observeCancellation = () => {
        if (terminalDecisionAction === "cancel") return;
        if (cancellationObserved()) {
          cancelExecution("bridge_host_stopped", { publish: true });
        }
        try {
          const decision = readVscodeLmCancelDecision(request, decisionRetryState);
          if (!decision) return;
          if (decision.action === "pending") return;
          terminalDecisionAction = decision.action;
          if (decision.action === "cancel") {
            cancelExecution("manager_cancelled");
          } else {
            cancelExecution("response_already_committed");
            recordSystemLog("[vscode lm bridge] terminal response already committed");
          }
        } catch (err) {
          cancelExecution("invalid_terminal_decision");
          recordSystemLog(`[vscode lm bridge] cancel decision rejected ${sanitizeErrorMessage(err)}`);
        }
      };
      observeCancellation();
      cancelTimer = setInterval(observeCancellation, VSCODE_LM_CANCEL_POLL_MS);
      if (cancelTimer && typeof cancelTimer.unref === "function") cancelTimer.unref();
      if (cancellationObserved()) return;
      const models = await raceVscodeLmCancellation(this.models(), source.token);
      observeCancellation();
      if (cancellationObserved()) return;
      const model = selectVscodeLanguageModel(models, request.model);
      if (!model) throw new Error("vscode_lm_model_not_visible");
      if (!(await this.ensurePermission(model, source.token))) throw new Error("vscode_lm_permission_denied");
      observeCancellation();
      if (cancellationObserved()) return;
      const writeProgress = (phase, extra = {}, minimumIntervalMs = 0) => {
        observeCancellation();
        if (cancellationObserved()) return;
        const now = Date.now();
        if (minimumIntervalMs && now - lastProviderProgressAt < minimumIntervalMs) return;
        progressSequence += 1;
        if (phase === "provider_response") lastProviderProgressAt = now;
        try {
          atomicWriteOwnerJson(request.progressPath, {
            schema_id: VSCODE_LM_PROGRESS_SCHEMA,
            request_id: request.requestId,
            repo_id: repoInfo.repoId,
            window_id: WINDOW_SCOPE_ID,
            extension_host_pid: process.pid,
            extension_version: String(this.context.extension && this.context.extension.packageJSON &&
              this.context.extension.packageJSON.version || ""),
            sequence: progressSequence,
            phase,
            updated_at: new Date(now).toISOString(),
            ...extra,
          });
        } catch (_err) { /* progress is advisory, never completion */ }
      };
      writeProgress("request_accepted");
      const activityJournal = createVscodeLmActivityJournal(request);
      const onToolTurn = (toolName, details = {}) => {
        activityJournal.record(toolName, details);
        writeProgress("tool_turn", {
          activity_capture_status: activityJournal.status(),
        tool_name: Buffer.from(vscodeLmActivityRedactText(toolName || ""), "utf8").toString("utf8").slice(0, 200),
        tool_transport: vscodeLmProtocolToolTransport(toolName),
        tool_state: ["started", "completed", "failed"].includes(String(details.tool_state || ""))
          ? String(details.tool_state)
          : "started",
        elapsed_ms: Math.max(0, Math.min(Number(details.elapsed_ms || 0), 86_400_000)),
        error_code: vscodeLmActivityRedactText(details.error_code || "").slice(0, 256),
        timeout_phase: String(details.timeout_phase || "").slice(0, 80),
        timeout_ms: Math.max(0, Math.min(Number(details.timeout_ms || 0), 86_400_000)),
        });
      };
      const onProviderPart = (part) => {
        const thinking = vscodeLmThinkingPartText(part);
        if (thinking) activityJournal.recordText("reasoning", thinking);
        else {
          const text = languageModelResponseText(part);
          if (text) activityJournal.recordText("assistant_text", text);
        }
        writeProgress("provider_response", {}, 2000);
      };
      const remainingMs = Math.max(1, Date.parse(String(request.deadline)) - Date.now());
      deadlineTimer = setTimeout(() => {
        source.cancel();
      }, remainingMs);
      let text = "";
      let error = "";
      let diagnostics = null;
      const sendReceipt = createVscodeLmSendReceiptRecorder(request, model, {
        requestId: request.requestId,
        repoId: repoInfo.repoId,
        requestedModel: vscodeLmAttemptRequestedModel(payload.model),
      });
      try {
        text = await runVscodeLmAgent(
          model,
          request,
          source.token,
          invokeVscodeLmPrivateTool,
          onToolTurn,
          onProviderPart,
          () => {
            observeCancellation();
            if (cancellationObserved()) {
              throw new Error("vscode_lm_request_cancelled");
            }
          },
          sendReceipt,
        );
        writeProgress("final_edit");
      }
      catch (err) {
        observeCancellation();
        if (cancellationObserved()) return;
        error = sanitizeErrorMessage(err);
        writeProgress("terminal_error", { error: error.slice(0, 256) });
        diagnostics = {
          phase: String((err && err.protocolPhase) || "provider_request"),
          error_code: error,
          cause: sanitizeStderrChunk(String((err && err.protocolCause) || "")).slice(0, 500),
          source_graph_request: (err && err.protocolRequest) || null,
          mcp: (err && err.mcpDiagnostics) || null,
          protocol_preview: sanitizeStderrChunk(String((err && err.protocolPreview) || "")).slice(0, 768),
          turn_trace: Array.isArray(err && err.protocolTrace) ? err.protocolTrace.slice(-16) : [],
          tool_input_invalid: (err && err.responseDiagnostics) || null,
        };
        if (err && err.protocolPreview) {
          recordSystemLog(`[vscode lm bridge] rejected response preview ${diagnostics.protocol_preview}`);
        }
        recordSystemLog(`[vscode lm bridge] ${error} trace=${JSON.stringify(diagnostics.turn_trace)}`);
      }
      finally {
        activityJournal.finish();
        if (deadlineTimer) clearTimeout(deadlineTimer);
        deadlineTimer = null;
      }
      observeCancellation();
      if (cancellationObserved()) return;
      // The response path itself is the single terminal commit point.  Both
      // Python cancellation and provider completion publish a fully-written
      // owner-only file through an atomic no-replace hard link.  There is no
      // separate reservation to leak after a host crash and no overwrite
      // window in which a late provider response can replace cancellation.
      const responsePayload = {
        activity_capture_status: activityJournal.status(),
        schema_id: VSCODE_LM_RESPONSE_SCHEMA,
        request_id: request.requestId,
        repo_id: repoInfo.repoId,
        window_id: WINDOW_SCOPE_ID,
        extension_host_pid: process.pid,
        extension_version: String(this.context.extension && this.context.extension.packageJSON &&
          this.context.extension.packageJSON.version || ""),
        bridge_capabilities: ["offline_staged_semantic_edit_v1", "tool_transport_receipts_v1"],
        model: { id: model.id, family: model.family, name: model.name, vendor: model.vendor, version: model.version },
        text,
        error,
        diagnostics,
        reasoning_context_attempt: vscodeLmAttemptSnapshotOrNull(sendReceipt),
        decision: { action: "response", cancel_token: request.cancelToken },
        completed_at: new Date().toISOString(),
      };
      if (!atomicWriteOwnerJsonExclusive(request.responsePath, responsePayload)) {
        observeCancellation();
        return;
      }
      if (cancelTimer) clearInterval(cancelTimer);
      cancelTimer = null;
    } catch (err) {
      recordSystemLog(`[glm bridge] ERROR ${sanitizeErrorMessage(err)}`);
    } finally {
      if (deadlineTimer) clearTimeout(deadlineTimer);
      if (cancelTimer) clearInterval(cancelTimer);
      if (source) {
        this.activeSources.delete(source);
        try { source.dispose(); } catch (_err) { /* already disposed */ }
      }
      state.source = null;
    }
  }
}
const SYSTEM_LOG_MAX_ENTRIES = 1200;
const SYSTEM_LOG_MAX_LINE_CHARS = 800;
const SYSTEM_LOG_RETENTION_MS = 7 * 24 * 60 * 60 * 1000;
const SYSTEM_LOG_MAX_FILE_BYTES = 1024 * 1024;
const SYSTEM_LOG_MAX_PERSISTED_ENTRIES = SYSTEM_LOG_MAX_ENTRIES;
// The ring may overshoot its caps by this much before a recorded line triggers
// a batch trim, so trimming is amortized over many lines instead of per line.
const SYSTEM_LOG_TRIM_SLACK_ENTRIES = 256;
const SYSTEM_LOG_TRIM_SLACK_BYTES = 256 * 1024;
const SYSTEM_LOG_FLUSH_DEBOUNCE_MS = 500;
let systemLogSequence = 0;
// Oldest-first ring of { entry, size, at, ordinal }. `size` is the entry's
// serialized bytes + 1 (comma), measured once when it is recorded; `ordinal`
// is a never-reused cursor value (distinct from the persisted `sequence`,
// which restarts each session); `epoch` changes whenever the ring is cleared or
// replaced so a stale cursor can never address a different list.
let systemLogRing = [];
let systemLogRingBytes = 0;
let systemLogOrdinal = 0;
let systemLogEpoch = 0;
let systemLogRepoRoot = "";
let systemLogFlushTimer = null;
let systemLogWriteInFlight = null;
let systemLogWriteQueued = false;
// Bumped by every synchronous flush: an asynchronous write that started before
// it must not rename its (older) snapshot over the newer file.
let systemLogFlushEpoch = 0;
const systemLogStats = { writes: 0, trims: 0 };

function systemLogFile(root) {
  return path.join(root, ".aiworkhub", "runtime", "logs", "dashboard-system.json");
}

function pushSystemLogRecord(entry, at) {
  const size = Buffer.byteLength(JSON.stringify(entry), "utf8") + 1; // + comma
  systemLogRing.push({ entry, size, at, ordinal: ++systemLogOrdinal });
  systemLogRingBytes += size;
}

// Drops, from the oldest end, exactly what the previous per-line prune dropped:
// entries past the retention window, past the entry cap, or past the byte cap
// (the newest entry is always kept for the byte cap). It runs from running
// totals -- no re-serialization -- so it costs O(entries dropped), and it is
// invoked only when the ring has overshot its caps by the slack margin, or when
// the ring is read or persisted. The previous shape re-serialized the whole
// retained array on every recorded line, which at the 1 MiB cap stalled the
// extension-host thread long enough to miss VS Code's ping.
function pruneSystemLogs() {
  const cutoff = Date.now() - SYSTEM_LOG_RETENTION_MS;
  const ring = systemLogRing;
  let bytes = systemLogRingBytes;
  let drop = 0;
  while (drop < ring.length) {
    const remaining = ring.length - drop;
    const withinBytes = remaining <= 1 || 2 + bytes <= SYSTEM_LOG_MAX_FILE_BYTES; // 2 = the enclosing "[]"
    if (ring[drop].at >= cutoff && remaining <= SYSTEM_LOG_MAX_PERSISTED_ENTRIES && withinBytes) break;
    bytes -= ring[drop].size;
    drop += 1;
  }
  if (drop > 0) {
    ring.splice(0, drop);
    systemLogRingBytes = bytes;
    systemLogStats.trims += 1;
  }
}

// Replaces the ring with `newestFirst` entries (startup merge with the
// persisted file), then applies the same retention and caps.
function loadSystemLogRing(newestFirst) {
  systemLogRing = [];
  systemLogRingBytes = 0;
  const cutoff = Date.now() - SYSTEM_LOG_RETENTION_MS;
  for (let index = newestFirst.length - 1; index >= 0; index -= 1) {
    const entry = newestFirst[index];
    const at = Date.parse(entry && entry.timestamp);
    // Unparseable or expired entries are skipped wherever they sit in the file.
    if (Number.isFinite(at) && at >= cutoff) pushSystemLogRecord(entry, at);
  }
  systemLogEpoch += 1;
  // A replaced list must advance the cursor even when it holds no entry, so a
  // Webview already past the old cursor still accepts the replacement.
  systemLogOrdinal += 1;
  pruneSystemLogs();
}

function systemLogPersistPayload() {
  return {
    schema_id: "aiworkhub.dashboard_system_log.v1",
    retention_days: 7,
    max_bytes: SYSTEM_LOG_MAX_FILE_BYTES,
    entries: systemLogEntriesNewestFirst(),
  };
}

// Synchronous flush, for the moments that must be durable before returning:
// deactivate, clear, repository rebind, initialize. Never on the per-line path.
function flushSystemLogs() {
  if (systemLogFlushTimer) {
    clearTimeout(systemLogFlushTimer);
    systemLogFlushTimer = null;
  }
  systemLogFlushEpoch += 1;
  if (!systemLogRepoRoot || !fs.existsSync(path.join(systemLogRepoRoot, ".aiworkhub", "project.json"))) return;
  try {
    systemLogStats.writes += 1;
    atomicWriteJson(systemLogFile(systemLogRepoRoot), systemLogPersistPayload());
  } catch (_err) {
    // Logging must never take the dashboard or MCP lifecycle down.
  }
}

// Debounced asynchronous flush: one write per burst. A request that arrives
// while a write is in flight is coalesced into a single follow-up write.
function flushSystemLogsAsync() {
  if (systemLogFlushTimer) {
    clearTimeout(systemLogFlushTimer);
    systemLogFlushTimer = null;
  }
  if (systemLogWriteInFlight) {
    systemLogWriteQueued = true;
    return systemLogWriteInFlight;
  }
  systemLogWriteInFlight = (async () => {
    try {
      do {
        systemLogWriteQueued = false;
        const root = systemLogRepoRoot;
        if (!root) return;
        const epoch = systemLogFlushEpoch;
        const payload = systemLogPersistPayload();
        try {
          await fs.promises.access(path.join(root, ".aiworkhub", "project.json"));
        } catch (_err) {
          return;
        }
        systemLogStats.writes += 1;
        await atomicWriteJsonAsync(systemLogFile(root), payload, () => epoch === systemLogFlushEpoch);
      } while (systemLogWriteQueued);
    } catch (_err) {
      // Logging must never take the dashboard or MCP lifecycle down.
    } finally {
      systemLogWriteInFlight = null;
    }
  })();
  return systemLogWriteInFlight;
}

// Read-only test hook: resolves once the in-flight async system-log write (if
// any) has landed on disk. Never starts a write and never touches the debounce.
function systemLogWriteSettled() {
  return systemLogWriteInFlight || Promise.resolve();
}

function scheduleSystemLogFlush() {
  if (!systemLogRepoRoot || systemLogFlushTimer) return;
  systemLogFlushTimer = setTimeout(() => {
    systemLogFlushTimer = null;
    flushSystemLogsAsync();
  }, SYSTEM_LOG_FLUSH_DEBOUNCE_MS);
  if (typeof systemLogFlushTimer.unref === "function") systemLogFlushTimer.unref();
}

function bindSystemLogRepository(root) {
  if (!root || root === systemLogRepoRoot) return;
  flushSystemLogs();
  const startupEntries = systemLogRepoRoot ? [] : systemLogEntriesNewestFirst();
  systemLogRepoRoot = root;
  let persisted = [];
  try {
    const file = systemLogFile(root);
    const stat = fs.lstatSync(file);
    if (stat.isFile() && stat.size <= SYSTEM_LOG_MAX_FILE_BYTES + 4096) {
      const payload = JSON.parse(fs.readFileSync(file, "utf8"));
      persisted = Array.isArray(payload.entries) ? payload.entries : [];
    }
  } catch (_err) {
    persisted = [];
  }
  loadSystemLogRing([...startupEntries, ...persisted]);
  scheduleSystemLogFlush();
}

function systemLogLevel(message) {
  const normalized = String(message || "").toLowerCase();
  if (normalized.includes("error") || normalized.includes("failed") || normalized.includes("mismatch")) return "error";
  if (normalized.includes("warning") || normalized.includes("degraded")) return "warning";
  return "info";
}

// Structured `key=value` fields whose lowercase snake_case values (tool names,
// error codes) are identifiers rather than secrets and stay visible in the log.
const SYSTEM_LOG_IDENTIFIER_FIELD_PATTERN =
  /(\b(?:tool|error|error_code|code|reason|status|failure_class)=)?([A-Za-z0-9_-]{24,})/g;
const SYSTEM_LOG_IDENTIFIER_VALUE_PATTERN = /^[a-z]+(?:_[a-z]+)+$/;

function sanitizeSystemLogText(value) {
  const text = String(value || "").slice(0, MCP_MAX_STDERR_LOG_BYTES);
  return text.replace(SYSTEM_LOG_IDENTIFIER_FIELD_PATTERN, (match, field, token) => {
    if (field && SYSTEM_LOG_IDENTIFIER_VALUE_PATTERN.test(token)) return match;
    return `${field || ""}[REDACTED]`;
  });
}

// O(1) per line: one serialization to learn the entry's size, one push onto the
// ring, one timer check. No prune, no file write on this path. The ring is
// trimmed in a batch once it passes its cap by the slack margin (and exactly,
// by `pruneSystemLogs`, whenever it is read or persisted), and the file write
// is the debounced asynchronous `flushSystemLogsAsync`.
function recordSystemLog(value) {
  const raw = sanitizeSystemLogText(value);
  for (const candidate of raw.split(/\r?\n/)) {
    const message = candidate.trim().slice(0, SYSTEM_LOG_MAX_LINE_CHARS);
    if (!message) continue;
    const componentMatch = /^\[([^\]]{1,24})\]\s*/.exec(message);
    const now = new Date();
    pushSystemLogRecord({
      sequence: ++systemLogSequence,
      timestamp: now.toISOString(),
      level: systemLogLevel(message),
      component: componentMatch ? componentMatch[1] : "system",
      message: componentMatch ? message.slice(componentMatch[0].length) : message,
    }, now.getTime());
  }
  if (
    systemLogRing.length > SYSTEM_LOG_MAX_ENTRIES + SYSTEM_LOG_TRIM_SLACK_ENTRIES
    || systemLogRingBytes > SYSTEM_LOG_MAX_FILE_BYTES + SYSTEM_LOG_TRIM_SLACK_BYTES
  ) {
    pruneSystemLogs();
  }
  scheduleSystemLogFlush();
}

// Retained entries, newest first (the persisted and displayed order). Entry
// objects are shared with the ring and never mutated after they are recorded.
function systemLogEntriesNewestFirst() {
  pruneSystemLogs();
  const out = [];
  for (let index = systemLogRing.length - 1; index >= 0; index -= 1) out.push(systemLogRing[index].entry);
  return out;
}

// Without a view: the retained entries, newest first. With a view: that view's
// payload fields (delta since its cursor); paintFullSnapshot reaches the log
// only through this one name so its self-contained slice stays evaluable.
function systemLogSnapshot(view) {
  if (view) return systemLogViewFields(view);
  return systemLogEntriesNewestFirst().slice(0, SYSTEM_LOG_MAX_ENTRIES).map((entry) => ({ ...entry }));
}

// Entries recorded after `cursor` (newest first). A cursor from another epoch
// (list cleared or replaced) or a negative one yields the full retained list,
// reported as since=0; the Webview applies since=0 as a replacement and any
// other `since` as a prepend onto the list it holds at exactly that cursor.
function systemLogDelta(cursor, epoch) {
  pruneSystemLogs();
  const since = epoch === systemLogEpoch && Number.isFinite(cursor) && cursor > 0 ? cursor : 0;
  const entries = [];
  for (let index = systemLogRing.length - 1; index >= 0 && entries.length < SYSTEM_LOG_MAX_ENTRIES; index -= 1) {
    const record = systemLogRing[index];
    if (record.ordinal <= since) break;
    entries.push({ ...record.entry });
  }
  return { entries, since, cursor: systemLogOrdinal, epoch: systemLogEpoch };
}

function systemLogDeltaFields(delta) {
  return {
    system_logs: delta.entries,
    system_log_since: delta.since,
    system_log_cursor: delta.cursor,
  };
}

// The per-view cursor advances only here, right before the payload is posted.
function systemLogViewFields(view) {
  const delta = systemLogDelta(view.systemLogCursor, view.systemLogEpoch);
  view.systemLogCursor = delta.cursor;
  view.systemLogEpoch = delta.epoch;
  return systemLogDeltaFields(delta);
}

function clearSystemLogs() {
  systemLogRing = [];
  systemLogRingBytes = 0;
  systemLogEpoch += 1;
  // Advance the cursor so a Webview already at the old one accepts the empty list.
  systemLogOrdinal += 1;
  flushSystemLogs();
}

function createManagedOutputChannel() {
  const channel = vscode.window.createOutputChannel("AIWorkHub");
  const appendLine = channel.appendLine.bind(channel);
  channel.appendLine = (value) => {
    try {
      appendLine(value);
    } catch (_err) {
      // Child stderr can race extension-host disposal on Windows. Logging must
      // never turn a normal reload/close into an extension-host exception.
    }
    recordSystemLog(value);
  };
  return channel;
}

// Installed VSIX directories are versioned and VS Code is free to remove the
// previous directory as soon as an upgrade lands.  Long-lived Codex/MCP
// processes must therefore never import from `<extensions>/aiworkhub-X/runtime`:
// a second window upgrading the extension would orphan the first window's
// process and every worker it launches.  Materialise immutable, content-
// addressed runtime generations under extension-global storage instead.
// Generations are intentionally retained; a later bounded lease-aware GC may
// remove unused ones, but an upgrade must never delete code beneath a live
// process.
const STABLE_RUNTIME_SCHEMA = "aiworkhub.stable_runtime.v1";

function _runtimeTreeFingerprint(root) {
  const hash = crypto.createHash("sha256");
  function visit(dir, relBase) {
    const entries = fs.readdirSync(dir, { withFileTypes: true })
      .filter((entry) => entry.name !== "__pycache__" && entry.name !== ".pytest_cache")
      .sort((a, b) => a.name.localeCompare(b.name));
    for (const entry of entries) {
      const rel = path.join(relBase, entry.name);
      const full = path.join(dir, entry.name);
      if (entry.isFile()) {
        hash.update(`F\0${rel}\0`);
        hash.update(fs.readFileSync(full));
      } else if (entry.isSymbolicLink()) {
        throw new Error(`stable_runtime_unsupported_entry:${rel}`);
      } else {
        hash.update(`D\0${rel}\0`);
        visit(full, rel);
      }
    }
  }
  visit(root, "");
  return hash.digest("hex");
}

function _copyRuntimeTree(source, destination) {
  fs.mkdirSync(destination, { recursive: true });
  const entries = fs.readdirSync(source, { withFileTypes: true });
  for (const entry of entries) {
    if (entry.name === "__pycache__" || entry.name === ".pytest_cache") continue;
    const src = path.join(source, entry.name);
    const dst = path.join(destination, entry.name);
    if (entry.isFile()) {
      fs.copyFileSync(src, dst);
    } else if (entry.isSymbolicLink()) {
      throw new Error(`stable_runtime_unsupported_entry:${entry.name}`);
    } else {
      _copyRuntimeTree(src, dst);
    }
  }
}

function materializeStableRuntimeGeneration(context) {
  const sourceRuntime = resolveExtensionRuntimeDir(context.extensionUri.fsPath);
  const sourcePackage = path.join(sourceRuntime, "aiworkhub", "__init__.py");
  if (!fs.existsSync(sourcePackage)) {
    throw new Error(`bundled_runtime_missing:${sourceRuntime}`);
  }
  // Minimal unit-test hosts do not provide VS Code's globalStorageUri.
  if (!context.globalStorageUri || !context.globalStorageUri.fsPath) {
    return {
      runtimeDir: sourceRuntime,
      generationRoot: sourceRuntime,
      fingerprint: _runtimeTreeFingerprint(sourceRuntime),
      version: String((context.extension && context.extension.packageJSON && context.extension.packageJSON.version) || EXPECTED_MCP_PACKAGE_VERSION),
      storageRoot: null,
    };
  }
  const version = String(
    (context.extension && context.extension.packageJSON && context.extension.packageJSON.version)
      || EXPECTED_MCP_PACKAGE_VERSION,
  );
  const fingerprint = _runtimeTreeFingerprint(sourceRuntime);
  const storageRoot = context.globalStorageUri.fsPath;
  const generationsRoot = path.join(storageRoot, "runtime", "generations");
  const generationName = `${version}-${fingerprint.slice(0, 16)}`;
  const generationRoot = path.join(generationsRoot, generationName);
  const runtimeDir = path.join(generationRoot, "runtime");
  const manifestPath = path.join(generationRoot, "manifest.json");

  let ready = false;
  try {
    const manifest = JSON.parse(fs.readFileSync(manifestPath, "utf8"));
    ready = manifest.schema_id === STABLE_RUNTIME_SCHEMA
      && manifest.version === version
      && manifest.fingerprint === fingerprint
      && fs.existsSync(path.join(runtimeDir, "aiworkhub", "server.py"));
  } catch (_err) {
    ready = false;
  }

  if (!ready) {
    fs.mkdirSync(generationsRoot, { recursive: true });
    const staging = path.join(
      generationsRoot,
      `.${generationName}.${process.pid}.${crypto.randomBytes(6).toString("hex")}.tmp`,
    );
    fs.rmSync(staging, { recursive: true, force: true });
    try {
      _copyRuntimeTree(sourceRuntime, path.join(staging, "runtime"));
      atomicWriteJson(path.join(staging, "manifest.json"), {
        schema_id: STABLE_RUNTIME_SCHEMA,
        version,
        fingerprint,
        created_at: new Date().toISOString(),
      });
      // Same-content concurrent activations converge on one immutable
      // generation. Never replace a complete generation another window may
      // already be executing.
      try {
        fs.renameSync(staging, generationRoot);
      } catch (err) {
        if (!fs.existsSync(manifestPath)) throw err;
        fs.rmSync(staging, { recursive: true, force: true });
      }
    } catch (err) {
      fs.rmSync(staging, { recursive: true, force: true });
      throw err;
    }
  }

  atomicWriteJson(path.join(storageRoot, "runtime", "current.json"), {
    schema_id: STABLE_RUNTIME_SCHEMA,
    version,
    fingerprint,
    generation: generationName,
    runtime_dir: runtimeDir,
    updated_at: new Date().toISOString(),
  });
  return { runtimeDir, generationRoot, fingerprint, version, storageRoot };
}

function bundledRuntimeFallback(context) {
  const runtimeDir = resolveExtensionRuntimeDir(context.extensionUri.fsPath);
  if (!fs.existsSync(path.join(runtimeDir, "aiworkhub", "server.py"))) {
    throw new Error(`bundled_runtime_missing:${runtimeDir}`);
  }
  return {
    runtimeDir,
    generationRoot: null,
    fingerprint: "",
    version: String(
      (context.extension && context.extension.packageJSON && context.extension.packageJSON.version)
        || EXPECTED_MCP_PACKAGE_VERSION,
    ),
    storageRoot: null,
  };
}

// ── Codex config.toml PYTHONPATH runtime migration (B894a) ─────────────────
// 0.6.20 compatibility: resolves ~/.codex/config.toml's location, honoring
// CODEX_HOME when set (matching Codex CLI's own resolution) and otherwise
// falling back to the current user's homedir. Never a hardcoded/global
// repo-relative fallback -- `env` defaults to process.env only so callers
// (and tests) can override it deterministically.
function resolveCodexConfigTomlPath(env) {
  const source = env || process.env || {};
  const codexHome = source.CODEX_HOME;
  if (codexHome) {
    return path.join(codexHome, "config.toml");
  }
  return path.join(os.homedir(), ".codex", "config.toml");
}

function codexConfigTomlPath() {
  return resolveCodexConfigTomlPath(process.env);
}

/** Resolve the directory that must be on PYTHONPATH for `python -m
 *  aiworkhub.server` to import the bundled runtime. A packaged VSIX ships the
 *  package at `<ext>/runtime/aiworkhub`; a development checkout has it at
 *  `<ext>/../src/aiworkhub` and only produces `runtime/` at VSIX build time.
 *  Prefer the packaged `runtime/`, fall back to the repo `src/` -- the SAME
 *  runtime/ -> src/ resolution used in development. Writing a `runtime/` path that does not exist is
 *  exactly what silently breaks Codex's `python -m aiworkhub.server`
 *  (ModuleNotFoundError: No module named 'aiworkhub') and stops the Codex chat
 *  from launching, so this never returns a directory that lacks the aiworkhub
 *  package unless NEITHER candidate exists (then the packaged path, so the
 *  existing repair still runs as before). */
function resolveExtensionRuntimeDir(extensionFsPath) {
  const packaged = path.join(extensionFsPath, "runtime");
  if (fs.existsSync(path.join(packaged, "aiworkhub", "__init__.py"))) return packaged;
  const devSrc = path.resolve(extensionFsPath, "..", "src");
  if (fs.existsSync(path.join(devSrc, "aiworkhub", "__init__.py"))) return devSrc;
  return packaged;
}

// Matches only extension-versioned AIWorkHub runtime paths this extension
// itself ever writes into PYTHONPATH (`.../shrec.aiworkhub-<version>/runtime`),
// on any OS path separator. An optional leading Windows drive letter (e.g.
// `C:`) is captured as part of the match so it is never left behind when the
// match is replaced -- omitting it would duplicate the drive prefix (see
// repairCodexConfigTomlText tests). A custom/non-AIWorkHub MCP entry's
// PYTHONPATH value never matches this shape, so it is left untouched.
const AIWORKHUB_RUNTIME_PATH_RE = /(?<![A-Za-z0-9_])(?:[A-Za-z]:)?[^\s"';:]*[\\/]shrec\.aiworkhub-[^\s"';:\\/]+[\\/]runtime/g;

// Broader match used ONLY by migrateCodexConfigTomlText: any safe VS Code
// extension-publisher prefix (marketplace publisher ids are
// lowercase-alphanumeric-and-hyphen, never a dot) ending in
// `.aiworkhub-<version>/runtime`, on any OS path separator -- a single
// backslash, a TOML-escaped doubled backslash (B894b: a Windows fixture path
// stored as `C:\\Users...publisher.aiworkhub-...\\runtime` in TOML's escaped
// string form), or POSIX `/`. This recognizes a versioned runtime installed
// under a publisher other than `shrec` (e.g. `publisher.aiworkhub-0.6.19/runtime`)
// without broadening to an arbitrary, non-versioned path.
// repairCodexConfigTomlText intentionally keeps using the strict shrec-only
// AIWORKHUB_RUNTIME_PATH_RE above.
const MIGRATABLE_AIWORKHUB_RUNTIME_PATH_RE = /(?<![A-Za-z0-9_])(?:[A-Za-z]:)?[^\s"';:]*(?:\\\\|\\|\/)[A-Za-z0-9][A-Za-z0-9-]*\.aiworkhub-[^\s"';:\\/]+(?:\\\\|\\|\/)runtime/g;

// 0.6.20 compatibility alias: current-main callers/tests refer to this
// pattern as "the AIWorkHub-owned runtime path segment this extension is
// allowed to migrate." Reuses MIGRATABLE_AIWORKHUB_RUNTIME_PATH_RE directly
// rather than duplicating its (unsafe-to-drift) matching logic.
const CODEX_OWNED_RUNTIME_SEGMENT_RE = MIGRATABLE_AIWORKHUB_RUNTIME_PATH_RE;

// TOML table header, e.g. "[mcp_servers.aiworkhub.env]" or
// "[mcp_servers.AIWorkHub_Ultrafast]".
const TOML_SECTION_RE = /^\s*\[([^\]]+)\]\s*$/;

// Canonical AIWorkHub-owned MCP server names this extension is allowed to
// repair PYTHONPATH for. Case-insensitive to tolerate existing config
// casing conventions.
const OWNED_MCP_SERVER_NAMES = new Set(["aiworkhub", "aiworkhub_ultrafast"]);

function isOwnedMcpSection(sectionPath) {
  const segments = String(sectionPath || "").trim().split(".");
  if (segments.length < 2 || segments[0].toLowerCase() !== "mcp_servers") {
    return false;
  }
  return OWNED_MCP_SERVER_NAMES.has(segments[1].toLowerCase());
}

/** Pure text repair: replace every AIWorkHub-owned runtime path segment on a
 *  PYTHONPATH line with currentRuntimeDir, but only inside a canonical
 *  AIWorkHub-owned MCP section (`[mcp_servers.aiworkhub...]` or
 *  `[mcp_servers.aiworkhub_ultrafast...]`, case-insensitive). Leaves
 *  non-PYTHONPATH lines, non-AIWorkHub-owned entries, and PYTHONPATH lines
 *  in custom sections (even ones that happen to point at a
 *  shrec.aiworkhub-<version>/runtime path) untouched. Idempotent -- a path already
 *  equal to currentRuntimeDir is left as-is, so re-running never rewrites a
 *  file that is already current.
 */
function repairCodexConfigTomlText(text, currentRuntimeDir) {
  let changed = false;
  let currentSection = "";
  const nextLines = String(text || "").split("\n").map((line) => {
    const sectionMatch = line.match(TOML_SECTION_RE);
    if (sectionMatch) {
      currentSection = sectionMatch[1];
      return line;
    }
    // A Codex MCP entry is application-global, while repository authority is
    // chat/process-local. Persisting a repository path here makes the last
    // reloaded VS Code window steal every other window's AIWorkHub binding.
    // Remove only AIWorkHub-owned repository bindings; the MCP process will
    // resolve its repository from its own cwd, while the dashboard child is
    // still explicitly bound by McpStdioClient._start().
    if (
      isOwnedMcpSection(currentSection)
      && /^\s*AIWORKHUB_REPO(?:_ROOT)?\s*=/.test(line)
    ) {
      changed = true;
      return null;
    }
    if (!line.includes("PYTHONPATH") || !isOwnedMcpSection(currentSection)) {
      return line;
    }
    if (line.includes(currentRuntimeDir)) return line;
    const migratedLine = line.replace(AIWORKHUB_RUNTIME_PATH_RE, (match) => {
      if (match === currentRuntimeDir) {
        return match;
      }
      changed = true;
      return currentRuntimeDir;
    });
    if (migratedLine !== line) return migratedLine;
    const pythonPathAssignment = line.match(/^(\s*PYTHONPATH\s*=\s*)"(?:[^"\\]|\\.)*"(\s*(?:#.*)?)$/);
    if (pythonPathAssignment) {
      changed = true;
      return `${pythonPathAssignment[1]}"${currentRuntimeDir}"${pythonPathAssignment[2]}`;
    }
    return line;
  }).filter((line) => line !== null);
  return { text: nextLines.join("\n"), changed };
}

/** Ensure the canonical Codex manager MCP entry can perform the task
 * lifecycle it exposes. Repository binding remains process-cwd scoped; these
 * gates only enable already capability-checked manager writes/launches. An
 * explicit existing value is preserved, so an operator can still disable a
 * gate. Dashboard children remain read-only because _start() deletes both
 * variables from their private child environment. */
function ensureCodexManagerGatesTomlText(text) {
  const input = String(text || "");
  const lines = input.split("\n");
  const insertedSuffix = input.includes("\r\n") ? "\r" : "";
  const result = [];
  let currentSection = "";
  let ownedEnv = false;
  let hasWrites = false;
  let hasLaunch = false;
  let changed = false;

  function flushMissingGates() {
    if (!ownedEnv) return;
    if (!hasWrites) {
      result.push(`AIWORKHUB_ALLOW_WRITES = "1"${insertedSuffix}`);
      changed = true;
    }
    if (!hasLaunch) {
      result.push(`AIWORKHUB_ALLOW_LAUNCH = "1"${insertedSuffix}`);
      changed = true;
    }
  }

  for (const line of lines) {
    const sectionMatch = line.match(TOML_SECTION_RE);
    if (sectionMatch) {
      flushMissingGates();
      currentSection = sectionMatch[1];
      const segments = currentSection.trim().split(".");
      ownedEnv = segments.length === 3
        && segments[0].toLowerCase() === "mcp_servers"
        && OWNED_MCP_SERVER_NAMES.has(segments[1].toLowerCase())
        && segments[2].toLowerCase() === "env";
      hasWrites = false;
      hasLaunch = false;
      result.push(line);
      continue;
    }
    if (ownedEnv) {
      if (/^\s*AIWORKHUB_ALLOW_WRITES\s*=/.test(line)) hasWrites = true;
      if (/^\s*AIWORKHUB_ALLOW_LAUNCH\s*=/.test(line)) hasLaunch = true;
    }
    result.push(line);
  }
  flushMissingGates();
  return { text: result.join("\n"), changed };
}

function tomlQuoted(value) {
  return JSON.stringify(String(value));
}

function hasAiWorkHubMcpRegistrationToml(text) {
  let currentSection = "";
  for (const line of String(text || "").split("\n")) {
    const sectionMatch = line.match(TOML_SECTION_RE);
    if (sectionMatch) {
      currentSection = sectionMatch[1];
      continue;
    }
    const segments = currentSection.trim().split(".");
    if (segments.length !== 2 || segments[0].toLowerCase() !== "mcp_servers") continue;
    if (OWNED_MCP_SERVER_NAMES.has(segments[1].toLowerCase())) return true;
    if (/^\s*args\s*=/.test(line) && line.includes("aiworkhub.server")) return true;
  }
  return false;
}

/** Add the canonical application-global Codex MCP registration on a clean
 * install. It deliberately carries no repository path: each Codex chat binds
 * the server from its own cwd, preserving multi-window/repository isolation. */
function ensureCodexMcpRegistrationTomlText(text, runtimeDir, python) {
  const input = String(text || "");
  if (hasAiWorkHubMcpRegistrationToml(input)) return { text: input, changed: false };
  const prefix = input && !input.endsWith("\n") ? "\n\n" : input ? "\n" : "";
  const args = [...(Array.isArray(python.argsPrefix) ? python.argsPrefix : []), "-m", "aiworkhub.server"];
  const block = [
    "[mcp_servers.aiworkhub]",
    `command = ${tomlQuoted(python.command)}`,
    `args = [${args.map(tomlQuoted).join(", ")}]`,
    "",
    "[mcp_servers.aiworkhub.env]",
    `PYTHONPATH = ${tomlQuoted(runtimeDir)}`,
    'AIWORKHUB_MCP_STDIO_BACKEND = "stdlib"',
    'AIWORKHUB_MCP_SURFACE = "manager"',
    'AIWORKHUB_ALLOW_WRITES = "1"',
    'AIWORKHUB_ALLOW_LAUNCH = "1"',
    "",
  ].join("\n");
  return { text: `${input}${prefix}${block}`, changed: true };
}

/** Point every AIWorkHub-owned Codex MCP entry at one host-stable launcher.
 *
 * The launcher resolves the current immutable runtime generation at process
 * start.  Extension upgrades therefore update only current.json; they no
 * longer rewrite ~/.codex/config.toml while an existing Codex chat owns an
 * MCP transport.  That removes the Windows config-reload race which could
 * close stdio after a task mutation but before its receipt reached the chat.
 */
function ensureCodexStableMcpRegistrationTomlText(text, launcherPath, python) {
  const input = String(text || "");
  const launcherArgs = [
    ...(Array.isArray(python.argsPrefix) ? python.argsPrefix : []),
    launcherPath,
  ];
  const commandLine = `command = ${tomlQuoted(python.command)}`;
  const argsLine = `args = [${launcherArgs.map(tomlQuoted).join(", ")}]`;
  const lines = input.split("\n");
  const output = [];
  const topSections = new Set();
  const envSections = new Set();
  let currentSection = "";
  let changed = false;

  for (const line of lines) {
    const sectionMatch = line.match(TOML_SECTION_RE);
    if (sectionMatch) currentSection = sectionMatch[1];
    const segments = currentSection.trim().split(".");
    const owned = segments.length >= 2
      && segments[0].toLowerCase() === "mcp_servers"
      && OWNED_MCP_SERVER_NAMES.has(segments[1].toLowerCase());
    const topLevel = owned && segments.length === 2;
    const envLevel = owned && segments.length === 3 && segments[2].toLowerCase() === "env";
    if (topLevel) topSections.add(segments[1]);
    if (envLevel) envSections.add(segments[1].toLowerCase());
    const suffix = line.endsWith("\r") ? "\r" : "";
    if (topLevel && /^\s*command\s*=/.test(line)) {
      const replacement = `${commandLine}${suffix}`;
      output.push(replacement);
      if (replacement !== line) changed = true;
      continue;
    }
    if (topLevel && /^\s*args\s*=/.test(line)) {
      const replacement = `${argsLine}${suffix}`;
      output.push(replacement);
      if (replacement !== line) changed = true;
      continue;
    }
    if (
      envLevel
      && /^\s*(?:PYTHONPATH|AIWORKHUB_REPO(?:_ROOT|_ID)?)\s*=/.test(line)
    ) {
      changed = true;
      continue;
    }
    output.push(line);
  }

  if (topSections.size === 0) {
    const prefix = input && !input.endsWith("\n") ? "\n\n" : input ? "\n" : "";
    output.length = 0;
    output.push(`${input}${prefix}[mcp_servers.aiworkhub]`);
    output.push(commandLine);
    output.push(argsLine);
    output.push("");
    output.push("[mcp_servers.aiworkhub.env]");
    output.push('AIWORKHUB_ALLOW_WRITES = "1"');
    output.push('AIWORKHUB_ALLOW_LAUNCH = "1"');
    output.push("");
    changed = true;
  } else {
    for (const serverName of topSections) {
      if (envSections.has(serverName.toLowerCase())) continue;
      output.push("");
      output.push(`[mcp_servers.${serverName}.env]`);
      output.push('AIWORKHUB_ALLOW_WRITES = "1"');
      output.push('AIWORKHUB_ALLOW_LAUNCH = "1"');
      changed = true;
    }
  }
  const withGates = ensureCodexManagerGatesTomlText(output.join("\n"));
  return { text: withGates.text, changed: changed || withGates.changed };
}

function materializeStableMcpLauncher(context) {
  const storageRoot = context.globalStorageUri && context.globalStorageUri.fsPath
    ? context.globalStorageUri.fsPath
    : path.join(
      os.tmpdir(),
      "aiworkhub-extension-fallback",
      crypto.createHash("sha256").update(String(context.extensionUri.fsPath)).digest("hex").slice(0, 16),
    );
  const binDir = path.join(storageRoot, "bin");
  const launcher = path.join(binDir, "aiworkhub-mcp-server.py");
  // NF-2026-01546: the launcher is a stdio supervisor. It serves the generation
  // current.json names, and swaps to a newer one at the next request (even with
  // requests in flight, NF-2026-02588: the retired child drains their replies),
  // so a running client picks up an upgrade without a restart. `--serve-runtime <dir>` is the
  // child mode: the in-process boot for one runtime directory.
  const script = String.raw`#!/usr/bin/env python3
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

os.environ["AIWORKHUB_MCP_STDIO_BACKEND"] = "stdlib"
os.environ.setdefault("AIWORKHUB_MCP_SURFACE", "manager")
INIT_TIMEOUT = 60.0
# Shutdown (client EOF, e.g. VS Code deactivate): short stop, then kill.
STOP_TIMEOUT = 10.0
# NF-2026-02581: hot-swap retirement drain. A retired child keeps running
# until it exits on its own; it is killed only past this deadline.
RETIRE_DRAIN_TIMEOUT_DEFAULT = 600.0
# Windows proc.wait(timeout) overflows past ~49 days; cap the env value far below it.
RETIRE_DRAIN_TIMEOUT_MAX = 86400.0
RETIRE_DRAIN_ENV = "AIWORKHUB_MCP_RETIRE_DRAIN_SECONDS"
OUT_LOCK = threading.Lock()
LIST_CHANGED = b'{"jsonrpc":"2.0","method":"notifications/tools/list_changed"}\n'


def log(text):
    try:
        sys.stderr.write("aiworkhub-mcp-supervisor: " + text + "\n")
        sys.stderr.flush()
    except (OSError, ValueError):
        pass


def retire_drain_timeout():
    raw = os.environ.get(RETIRE_DRAIN_ENV, "").strip()
    if not raw:
        return RETIRE_DRAIN_TIMEOUT_DEFAULT
    try:
        value = float(raw)
    except ValueError:
        value = float("nan")
    if not (0.0 < value <= RETIRE_DRAIN_TIMEOUT_MAX):
        log("retire_drain_timeout_invalid %s=%r (need seconds in (0, %.0f]); using %.0fs" % (RETIRE_DRAIN_ENV, raw, RETIRE_DRAIN_TIMEOUT_MAX, RETIRE_DRAIN_TIMEOUT_DEFAULT))
        return RETIRE_DRAIN_TIMEOUT_DEFAULT
    return value


def emit(line):
    if not line.endswith(b"\n"):
        line += b"\n"
    with OUT_LOCK:
        try:
            sys.stdout.buffer.write(line)
            sys.stdout.buffer.flush()
        except (OSError, ValueError):
            pass


def error_line(request_id, message):
    body = {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32603, "message": message}}
    return (json.dumps(body, separators=(",", ":")) + "\n").encode("utf-8")


def current_runtime_dir(root):
    record = json.loads((root / "runtime" / "current.json").read_text(encoding="utf-8"))
    return str(Path(record["runtime_dir"]))


def serve_runtime(runtime_dir):
    # The venv hand-off variable from serve_command() has already selected
    # this interpreter's prefix; a subprocess the server starts must not
    # inherit it, or a "py -3" / worker python would resolve the venv prefix.
    os.environ.pop("__PYVENV_LAUNCHER__", None)
    runtime = Path(runtime_dir)
    if not (runtime / "aiworkhub" / "server.py").is_file():
        raise SystemExit("AIWorkHub stable MCP runtime is missing")
    sys.argv = sys.argv[:1]
    sys.path.insert(0, str(runtime))
    os.environ["AIWORKHUB_MCP_SUPERVISED"] = str(os.getpid())
    from aiworkhub.server import main
    return main()


def serve_command(runtime_dir):
    # NF-2026-02113: a Windows venv python.exe is a redirector that starts the
    # base interpreter as a second process. Start the base interpreter
    # directly with the redirector's own hand-off variable (the bpo-35797
    # multiprocessing pattern), so the served runtime is one python process.
    env = dict(os.environ)
    executable = sys.executable
    base = getattr(sys, "_base_executable", "") or ""
    if (
        os.name == "nt"
        and base
        and os.path.normcase(os.path.abspath(base)) != os.path.normcase(os.path.abspath(executable))
        and os.path.isfile(base)
    ):
        env["__PYVENV_LAUNCHER__"] = executable
        executable = base
    return [executable, os.path.abspath(__file__), "--serve-runtime", runtime_dir], env


class Child:
    def __init__(self, runtime_dir, private_id):
        command, env = serve_command(runtime_dir)
        self.runtime_dir = runtime_dir
        self.private_key = json.dumps(private_id) if private_id else None
        self.lock = threading.Lock()
        self.inflight = {}
        self.dead = False
        self.retiring = False
        self.init_ok = False
        self.init_event = threading.Event()
        self.proc = subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            env=env,
        )
        self.pump = threading.Thread(target=self._pump, daemon=True)
        self.pump.start()

    def write(self, line):
        if not line.endswith(b"\n"):
            line += b"\n"
        self.proc.stdin.write(line)
        self.proc.stdin.flush()

    def close_stdin(self):
        try:
            self.proc.stdin.close()
        except (OSError, ValueError):
            pass

    def stop(self, timeout=STOP_TIMEOUT):
        self.retiring = True
        self.close_stdin()
        try:
            code = self.proc.wait(timeout=max(0.0, timeout))
        except subprocess.TimeoutExpired:
            self.proc.kill()
            code = self.proc.wait()
        self.pump.join(5)
        return code

    def retire(self, drain_timeout):
        # NF-2026-02581: hot-swap retirement. Closing stdin lets the served
        # runtime exit on its own after finishing work it already
        # acknowledged (a reviewer preparation joining at shutdown); only a
        # child still running at the drain deadline is killed.
        self.retiring = True
        self.close_stdin()
        self.drainer = threading.Thread(target=self._drain, args=(drain_timeout,), daemon=True)
        self.drainer.start()

    def _drain(self, drain_timeout):
        try:
            self.proc.wait(timeout=drain_timeout)
        except subprocess.TimeoutExpired:
            log("aiworkhub_mcp_child_drain_deadline_exceeded runtime=%s drain=%.1fs; killing" % (self.runtime_dir, drain_timeout))
            try:
                self.proc.kill()
            except OSError:
                pass
            self.proc.wait()
        self.pump.join(5)

    def kill(self):
        self.retiring = True
        self.proc.kill()
        self.proc.wait()
        self.close_stdin()
        self.pump.join(5)

    def _route(self, line):
        msg = None
        text = line.strip()
        if text.startswith(b"{"):
            try:
                msg = json.loads(text)
            except ValueError:
                msg = None
        if isinstance(msg, dict) and "method" not in msg and "id" in msg:
            key = json.dumps(msg["id"])
            if key == self.private_key:
                self.init_ok = "error" not in msg
                self.init_event.set()
                return
            with self.lock:
                entry = self.inflight.pop(key, None)
            if entry is not None and entry[1] == "initialize" and isinstance(msg.get("result"), dict):
                capabilities = msg["result"].setdefault("capabilities", {})
                if isinstance(capabilities, dict):
                    tools = capabilities.get("tools")
                    if not isinstance(tools, dict):
                        tools = capabilities["tools"] = {}
                    tools["listChanged"] = True
                    line = (json.dumps(msg, separators=(",", ":")) + "\n").encode("utf-8")
        emit(line)

    def _pump(self):
        for line in iter(self.proc.stdout.readline, b""):
            self._route(line)
        code = self.proc.wait()
        with self.lock:
            self.dead = True
            pending = list(self.inflight.values())
            self.inflight.clear()
        self.init_event.set()
        if not self.retiring:
            log("aiworkhub_mcp_child_exited runtime=%s code=%s" % (self.runtime_dir, code))
        for request_id, _method in pending:
            emit(error_line(request_id, "aiworkhub_mcp_child_exited"))


class Supervisor:
    def __init__(self, root):
        self.root = root
        self.init_msg = None
        self.initialized_line = None
        self.counter = 0
        self.current = None
        self.retired = []
        self.drain_timeout = retire_drain_timeout()

    def spawn(self, runtime_dir, replay):
        replay = replay and self.init_msg is not None
        private_id = None
        if replay:
            self.counter += 1
            private_id = "aiworkhub-supervisor-init-%d" % self.counter
        child = Child(runtime_dir, private_id)
        if not replay:
            return child
        try:
            init = dict(self.init_msg)
            init["id"] = private_id
            child.write(json.dumps(init, separators=(",", ":")).encode("utf-8"))
            if not child.init_event.wait(INIT_TIMEOUT) or not child.init_ok:
                raise RuntimeError("initialize replay was not answered")
            if self.initialized_line is not None:
                child.write(self.initialized_line)
        except (OSError, RuntimeError) as exc:
            child.kill()
            raise RuntimeError("new runtime did not initialize: %s" % exc)
        return child

    def install(self, new):
        old = self.current
        self.current = new
        if old is not None:
            # NF-2026-02581: never block on the old child. It is retired --
            # stdin closed, left to finish on its own within the drain
            # deadline -- while the new child serves the next request now.
            self.retired = [c for c in self.retired if c.proc.poll() is None]
            old.retire(self.drain_timeout)
            self.retired.append(old)
            if old.runtime_dir != new.runtime_dir:
                emit(LIST_CHANGED)

    def ensure_child(self):
        child = self.current
        if not child.dead:
            return child
        self.install(self.spawn(current_runtime_dir(self.root), True))
        return self.current

    def maybe_swap(self):
        child = self.current
        if child.dead:
            return
        try:
            target = current_runtime_dir(self.root)
        except Exception:
            return
        if target == child.runtime_dir:
            return
        # NF-2026-02588: swap even while requests are in flight. The retired
        # child keeps routing late replies until it exits (bounded by the
        # drain deadline); keys it never answers get child_exited errors, so
        # an abandoned request cannot pin an old generation.
        with child.lock:
            busy = len(child.inflight)
        try:
            new = self.spawn(target, True)
        except Exception as exc:
            log("runtime %s not adopted, still serving %s: %s" % (target, child.runtime_dir, exc))
            return
        self.install(new)
        log("aiworkhub_mcp_hot_swap adopted=%s retired=%s inflight=%d" % (new.runtime_dir, child.runtime_dir, busy))

    def send(self, line, request_id, method, has_id):
        key = json.dumps(request_id) if has_id else None
        for _attempt in range(2):
            try:
                child = self.ensure_child()
            except Exception as exc:
                log("cannot start the MCP child: %s" % exc)
                break
            with child.lock:
                if child.dead:
                    continue
                if key is not None:
                    child.inflight[key] = (request_id, method)
            try:
                child.write(line)
                return
            except (OSError, ValueError):
                child.pump.join(5)
                with child.lock:
                    mine = child.inflight.pop(key, None) if key is not None else None
                if key is not None and mine is None:
                    return
        if key is not None:
            emit(error_line(request_id, "aiworkhub_mcp_child_exited"))

    def handle(self, line):
        msg = None
        text = line.strip()
        if text.startswith(b"{"):
            try:
                msg = json.loads(text)
            except ValueError:
                msg = None
        if not isinstance(msg, dict):
            self.send(line, None, None, False)
            return
        method = msg.get("method")
        has_id = "id" in msg and method is not None
        if method == "initialize":
            self.init_msg = None
        elif method == "notifications/initialized":
            self.initialized_line = line
        elif has_id:
            self.maybe_swap()
        elif method == "notifications/cancelled":
            params = msg.get("params")
            cancelled = params.get("requestId") if isinstance(params, dict) else None
            with self.current.lock:
                self.current.inflight.pop(json.dumps(cancelled), None)
        self.send(line, msg.get("id"), method, has_id)
        if method == "initialize":
            self.init_msg = msg

    def run(self):
        try:
            runtime_dir = current_runtime_dir(self.root)
        except Exception as exc:
            raise SystemExit("AIWorkHub stable MCP runtime is missing: %s" % exc)
        self.current = self.spawn(runtime_dir, False)
        for line in iter(sys.stdin.buffer.readline, b""):
            self.handle(line)
        return self.shutdown()

    def shutdown(self):
        # Client EOF (VS Code deactivate, client exit) keeps the short stop:
        # the current child and every child still draining from a hot-swap
        # share one STOP_TIMEOUT deadline, then are killed -- none is orphaned.
        deadline = time.monotonic() + STOP_TIMEOUT
        for old in self.retired:
            old.close_stdin()
        code = self.current.stop()
        for old in self.retired:
            old.stop(deadline - time.monotonic())
        self.retired = []
        return code


def main():
    if len(sys.argv) >= 3 and sys.argv[1] == "--serve-runtime":
        return serve_runtime(sys.argv[2])
    return Supervisor(Path(__file__).resolve().parents[1]).run()


if __name__ == "__main__":
    raise SystemExit(main())
`;
  fs.mkdirSync(binDir, { recursive: true });
  let existing = "";
  try {
    existing = fs.readFileSync(launcher, "utf8");
  } catch (_err) {
    existing = "";
  }
  if (existing !== script) {
    fs.writeFileSync(launcher, script, { encoding: "utf8", mode: 0o755 });
  }
  if (process.platform !== "win32") fs.chmodSync(launcher, 0o755);
  return launcher;
}

// Liveness gate for a materialized launcher: `<storageRoot>/bin/<launcher>`
// must resolve to a live `<storageRoot>/runtime/current.json` whose runtime
// holds aiworkhub/server.py. A Temp-fallback layout has no runtime dir, so
// pinning it would write a dead command into every consumer config
// (measured: opencode awh entry crashing on missing current.json). Callers
// log and skip the write instead -- activation itself never throws.
function stableMcpLauncherLayoutOk(launcherPath) {
  const storageRoot = path.dirname(path.dirname(String(launcherPath || "")));
  try {
    const current = JSON.parse(fs.readFileSync(path.join(storageRoot, "runtime", "current.json"), "utf8"));
    return Boolean(current && typeof current.runtime_dir === "string"
      && fs.existsSync(path.join(current.runtime_dir, "aiworkhub", "server.py")));
  } catch (_err) {
    return false;
  }
}

function ensureCodexStableMcpRegistered(context) {
  const configPath = resolveCodexConfigTomlPath(process.env);
  let original = "";
  try {
    original = fs.readFileSync(configPath, "utf8");
  } catch (err) {
    if (err && err.code !== "ENOENT") {
      outputChannel.appendLine(`[codex] failed to read config.toml: ${sanitizeErrorMessage(err)}`);
      return false;
    }
  }
  const launcher = materializeStableMcpLauncher(context);
  if (!stableMcpLauncherLayoutOk(launcher)) {
    outputChannel.appendLine("[codex] stable launcher layout unverifiable; registration left untouched");
    return false;
  }
  const python = findPythonCommand(os.homedir(), { preflight: false });
  if (!python.command) {
    outputChannel.appendLine(`[codex] ${python.reason}; registration left untouched`);
    return false;
  }
  const result = ensureCodexStableMcpRegistrationTomlText(original, launcher, python);
  if (!result.changed || result.text === original) return false;
  try {
    fs.mkdirSync(path.dirname(configPath), { recursive: true });
    // Exactly one write per activation migration. Subsequent versions update
    // only the launcher's current.json pointer and leave this live transport
    // configuration byte-identical.
    atomicWriteText(configPath, result.text);
    outputChannel.appendLine("[codex] migrated AIWorkHub MCP to the host-stable runtime launcher");
    return true;
  } catch (err) {
    outputChannel.appendLine(`[codex] failed to install stable AIWorkHub MCP launcher: ${sanitizeErrorMessage(err)}`);
    return false;
  }
}

function ensureCodexMcpRegistered(context, _repoRoot) {
  const configPath = resolveCodexConfigTomlPath(process.env);
  let original = "";
  try {
    original = fs.readFileSync(configPath, "utf8");
  } catch (err) {
    if (err && err.code !== "ENOENT") {
      outputChannel.appendLine(`[codex] failed to read config.toml: ${sanitizeErrorMessage(err)}`);
      return false;
    }
  }
  const runtimeDir = extensionRuntimeDir || resolveExtensionRuntimeDir(context.extensionUri.fsPath);
  // Codex registration is application-global, so it must never point at one
  // repository's disposable virtualenv. Resolve only a stable user/system
  // interpreter; the packaged runtime itself comes from PYTHONPATH.
  const python = findPythonCommand(os.homedir(), { preflight: false });
  if (!python.command) {
    outputChannel.appendLine(`[codex] ${python.reason}; registration left untouched`);
    return false;
  }
  const result = ensureCodexMcpRegistrationTomlText(original, runtimeDir, python);
  if (!result.changed) return false;
  try {
    fs.mkdirSync(path.dirname(configPath), { recursive: true });
    fs.writeFileSync(configPath, result.text, "utf8");
    outputChannel.appendLine("[codex] registered the packaged AIWorkHub MCP runtime for new chats");
    return true;
  } catch (err) {
    outputChannel.appendLine(`[codex] failed to register AIWorkHub MCP: ${sanitizeErrorMessage(err)}`);
    return false;
  }
}

/** B894a backward-compatible pure helper: like repairCodexConfigTomlText, but
 *  also migrates a custom-named MCP server table when (and only when) that
 *  table's own `args` line (in its top-level `[mcp_servers.<name>]` section,
 *  never a subsection) declares both `-m` and `aiworkhub.server`, and its
 *  current PYTHONPATH already points at a versioned
 *  `<publisher>.aiworkhub-<version>/runtime` path
 *  (MIGRATABLE_AIWORKHUB_RUNTIME_PATH_RE, any safe VS Code extension
 *  publisher prefix, not just `shrec`). A
 *  custom table without that args signature, or whose PYTHONPATH is some
 *  other non-versioned/unrelated path, is left byte-for-byte untouched.
 *  Preserves every byte outside the migrated PYTHONPATH values, including
 *  original line endings (splitting/joining on "\n" alone keeps a trailing
 *  "\r" attached to its own line). Returns {content, changed, migrated}
 *  where migrated is the sorted list of server names actually rewritten.
 */
function migrateCodexConfigTomlText(text, currentRuntimeDir) {
  const lines = String(text || "").split("\n");

  function serverNameForSection(sectionPath) {
    const segments = String(sectionPath || "").trim().split(".");
    if (segments.length < 2 || segments[0].toLowerCase() !== "mcp_servers") {
      return null;
    }
    return segments[1];
  }

  // Pass 1: find custom (non-canonical) server names whose OWN top-level
  // table (not a subsection like `.env`) declares an aiworkhub.server args
  // invocation.
  const customAiworkhubServerNames = new Set();
  {
    let currentSection = "";
    for (const line of lines) {
      const sectionMatch = line.match(TOML_SECTION_RE);
      if (sectionMatch) {
        currentSection = sectionMatch[1];
        continue;
      }
      const serverName = serverNameForSection(currentSection);
      if (!serverName) {
        continue;
      }
      const segments = currentSection.trim().split(".");
      const isTopLevelServerSection = segments.length === 2;
      if (
        isTopLevelServerSection
        && !OWNED_MCP_SERVER_NAMES.has(serverName.toLowerCase())
        && /\bargs\b/.test(line)
        && line.includes("-m")
        && line.includes("aiworkhub.server")
      ) {
        customAiworkhubServerNames.add(serverName.toLowerCase());
      }
    }
  }

  // Pass 2: rewrite PYTHONPATH lines within a canonical OR permitted custom
  // server's env subsection.
  let changed = false;
  const migrated = new Set();
  let currentSection = "";
  const nextLines = lines.map((line) => {
    const sectionMatch = line.match(TOML_SECTION_RE);
    if (sectionMatch) {
      currentSection = sectionMatch[1];
      return line;
    }
    const serverName = serverNameForSection(currentSection);
    if (!serverName || !line.includes("PYTHONPATH")) {
      return line;
    }
    const lowerName = serverName.toLowerCase();
    const permitted = OWNED_MCP_SERVER_NAMES.has(lowerName) || customAiworkhubServerNames.has(lowerName);
    if (!permitted) {
      return line;
    }
    return line.replace(MIGRATABLE_AIWORKHUB_RUNTIME_PATH_RE, (match) => {
      if (match === currentRuntimeDir) {
        return match;
      }
      changed = true;
      migrated.add(serverName);
      return currentRuntimeDir;
    });
  });

  return { content: nextLines.join("\n"), changed, migrated: Array.from(migrated).sort() };
}

// B894a backward-compatible pure helper: splits a PYTHONPATH-style value on
// the platform-appropriate delimiter without ever splitting a Windows drive
// letter's own colon (e.g. "C:\foo\runtime" must stay one entry, not become
// ["C", "\foo\runtime"]). A value containing ";" is treated as a
// Windows-style list and split on ";"; otherwise it is treated as a POSIX
// colon-delimited list, with any lone single-letter segment produced by that
// split re-joined onto the following segment (that lone letter is a drive
// letter, never a genuine POSIX path entry).
function splitCodexPythonPathValue(value) {
  const str = String(value || "");
  if (!str) {
    return [];
  }
  if (str.includes(";")) {
    return str.split(";").filter(Boolean);
  }
  const rawParts = str.split(":");
  const parts = [];
  for (let i = 0; i < rawParts.length; i += 1) {
    const part = rawParts[i];
    if (/^[A-Za-z]$/.test(part) && i + 1 < rawParts.length) {
      parts.push(`${part}:${rawParts[i + 1]}`);
      i += 1;
    } else {
      parts.push(part);
    }
  }
  return parts.filter(Boolean);
}

/** Activation-time repair of ~/.codex/config.toml: when an AIWorkHub-owned
 *  MCP entry's PYTHONPATH still points at an older versioned
 *  shrec.aiworkhub-{version}/runtime directory (e.g. after an extension
 *  upgrade changed the install directory name), rewrite only that runtime path
 *  segment to point at the currently installed extension's runtime/
 *  directory. Never touches a custom/non-AIWorkHub MCP entry, and never
 *  creates or otherwise mutates the file beyond that one substitution.
 *  Best-effort: a missing/unreadable/unwritable config.toml is left alone.
 */
function ensureCodexConfigTomlRepaired(context) {
  const configPath = codexConfigTomlPath();
  let original;
  try {
    original = fs.readFileSync(configPath, "utf8");
  } catch (_err) {
    return false;
  }
  const currentRuntimeDir = extensionRuntimeDir || resolveExtensionRuntimeDir(context.extensionUri.fsPath);
  const { text, changed } = repairCodexConfigTomlText(original, currentRuntimeDir);
  if (!changed) {
    return false;
  }
  try {
    fs.writeFileSync(configPath, text, "utf8");
    outputChannel.appendLine("[codex] repaired stale AIWorkHub runtime PYTHONPATH entry in ~/.codex/config.toml");
    return true;
  } catch (err) {
    outputChannel.appendLine(`[codex] failed to repair ~/.codex/config.toml: ${sanitizeErrorMessage(err)}`);
    return false;
  }
}

/** 0.6.20 compatibility: activation-time counterpart to
 *  ensureCodexConfigTomlRepaired that additionally covers the broader,
 *  custom-server-name migration case handled by migrateCodexConfigTomlText
 *  (any safe publisher prefix, not just the strict shrec-only repair path).
 *  Resolves the config.toml location via resolveCodexConfigTomlPath (honors
 *  CODEX_HOME) rather than the hardcoded homedir join, reuses
 *  migrateCodexConfigTomlText for the actual text transform, and is
 *  best-effort: a missing/unreadable/unwritable config.toml is left alone.
 */
function migrateCodexConfigTomlRuntimePath(context) {
  const configPath = resolveCodexConfigTomlPath(process.env);
  let original;
  try {
    original = fs.readFileSync(configPath, "utf8");
  } catch (_err) {
    return false;
  }
  const currentRuntimeDir = extensionRuntimeDir || resolveExtensionRuntimeDir(context.extensionUri.fsPath);
  const { content, changed } = migrateCodexConfigTomlText(original, currentRuntimeDir);
  if (!changed) {
    return false;
  }
  try {
    fs.writeFileSync(configPath, content, "utf8");
    outputChannel.appendLine("[codex] migrated AIWorkHub runtime PYTHONPATH entry in config.toml");
    return true;
  } catch (err) {
    outputChannel.appendLine(`[codex] failed to migrate config.toml: ${sanitizeErrorMessage(err)}`);
    return false;
  }
}

function ensureCodexManagerGatesRepaired() {
  const configPath = resolveCodexConfigTomlPath(process.env);
  let original;
  try {
    original = fs.readFileSync(configPath, "utf8");
  } catch (_err) {
    return false;
  }
  const { text, changed } = ensureCodexManagerGatesTomlText(original);
  if (!changed) return false;
  try {
    fs.writeFileSync(configPath, text, "utf8");
    outputChannel.appendLine("[codex] enabled capability-gated AIWorkHub manager task lifecycle");
    return true;
  } catch (err) {
    outputChannel.appendLine(`[codex] failed to repair manager gates in config.toml: ${sanitizeErrorMessage(err)}`);
    return false;
  }
}

// ── OpenCode global MCP registration (repository-neutral) ──────────────────
// OpenCode reads its MCP servers from one application-global config file
// (opencode.json), never a per-repository one, so this entry must never carry
// a repository path -- the last window/repo to (re)register would otherwise
// silently steal every other window's binding, exactly like the Codex
// application-global mcp_servers.aiworkhub table above. The MCP child instead
// resolves its own repository from its process cwd (core.repo_root()'s
// implicit fallback). An operator-authored, explicitly workspace-local
// OpenCode project config is never touched here, and core.repo_root() fails
// closed on a mismatch rather than silently crossing repositories.
function resolveOpencodeConfigJsonPath(env) {
  const source = env || process.env || {};
  const explicit = String(source.OPENCODE_CONFIG || "").trim();
  if (explicit) return explicit;
  const configHome = String(source.XDG_CONFIG_HOME || "").trim() || path.join(os.homedir(), ".config");
  const dir = path.join(configHome, "opencode");
  const jsonPath = path.join(dir, "opencode.json");
  const jsoncPath = path.join(dir, "opencode.jsonc");
  // OpenCode's one application-global config file may be named opencode.json
  // or the comment/trailing-comma tolerant opencode.jsonc. When neither
  // exists yet, opencode.json is the canonical creation target. When exactly
  // one exists on disk, that file is the effective target regardless of its
  // name. When both exist, opencode.json -- the plain, unambiguous name --
  // takes precedence as a deterministic choice.
  if (!fs.existsSync(jsonPath) && fs.existsSync(jsoncPath)) return jsoncPath;
  return jsonPath;
}

function opencodeConfigJsonPath() {
  return resolveOpencodeConfigJsonPath(process.env);
}

// The exact AIWorkHub-owned repository-identity keys a global OpenCode entry
// must never persist. Any other environment key (secrets, capability gates,
// backend selection) is left untouched by the repair below.
const OPENCODE_REPO_IDENTITY_ENV_KEYS = Object.freeze([
  "AIWORKHUB_REPO_ROOT",
  "AIWORKHUB_REPO",
  "AIWORKHUB_REPO_ID",
]);

function isOwnedOpencodeMcpEntry(name, entry) {
  if (name === CANONICAL_OPENCODE_MCP_SERVER_NAME || OWNED_MCP_SERVER_NAMES.has(String(name || "").toLowerCase())) return true;
  const command = entry && Array.isArray(entry.command) ? entry.command.map(String) : [];
  return command.some((token) => token === "aiworkhub.server" || /aiworkhub-mcp-server\.py$/.test(token));
}

// The one OpenCode MCP entry this extension creates and keeps pointed at the
// host-stable launcher. It is selected by this exact name, never by whichever
// AIWorkHub-owned entry happens to come first in `Object.entries(document.mcp)`:
// JSON object ordering is not a policy, and letting it decide would silently
// overwrite a deliberately separate registration's type/command.
const CANONICAL_OPENCODE_MCP_SERVER_NAME = "awh";

/** Pure repair of an in-memory opencode.json document: create or repair the
 * canonical AIWorkHub-owned entry to point at the host-stable launcher, strip
 * repository-identity keys from every AIWorkHub-owned entry, and disable the
 * legacy "aiworkhub" alias only when it duplicates the enabled "awh" launcher.
 * Other MCP entries, top-level keys, and unrelated environment keys are
 * preserved. A disabled canonical entry is re-enabled (reported via
 * `reenabled`, never silently): a disabled manager plane serves no tools.
 */
function repairOpencodeConfigJsonObject(document, launcherArgs) {
  let changed = false;
  if (!document || typeof document !== "object" || Array.isArray(document)) {
    document = {};
    changed = true;
  }
  if (!document.mcp || typeof document.mcp !== "object" || Array.isArray(document.mcp)) {
    document.mcp = {};
  }
  const servers = document.mcp;
  // Sanitize EVERY AIWorkHub-owned entry ("aiworkhub" and "aiworkhub_ultrafast"
  // can coexist as distinct, deliberately separate registrations, and an
  // operator may have added an owned entry under another name), not just one --
  // otherwise a second owned entry keeps a stale repository binding forever.
  // Only the canonical entry below has its type/command rewritten: AIWorkHub
  // does not own the launcher choice of an entry it did not name.
  for (const [name, entry] of Object.entries(servers)) {
    if (!entry || typeof entry !== "object" || !isOwnedOpencodeMcpEntry(name, entry)) continue;
    const environment = entry.environment && typeof entry.environment === "object" ? entry.environment : null;
    if (!environment) continue;
    for (const key of OPENCODE_REPO_IDENTITY_ENV_KEYS) {
      if (Object.prototype.hasOwnProperty.call(environment, key)) {
        delete environment[key];
        changed = true;
      }
    }
    if (typeof environment.PYTHONPATH === "string" && /[\\/]runtime[\\/]generations[\\/]/.test(environment.PYTHONPATH)) {
      delete environment.PYTHONPATH;
      changed = true;
    }
  }
  const name = CANONICAL_OPENCODE_MCP_SERVER_NAME;
  const current = servers[name];
  const existing = current && typeof current === "object" && !Array.isArray(current) ? current : null;
  const nextEnvironment = {
    ...(existing && existing.environment && typeof existing.environment === "object" ? existing.environment : {}),
  };
  if (!Object.prototype.hasOwnProperty.call(nextEnvironment, "AIWORKHUB_MCP_STDIO_BACKEND")) {
    nextEnvironment.AIWORKHUB_MCP_STDIO_BACKEND = "stdlib";
  }
  if (!Object.prototype.hasOwnProperty.call(nextEnvironment, "AIWORKHUB_ALLOW_WRITES")) {
    nextEnvironment.AIWORKHUB_ALLOW_WRITES = "1";
  }
  if (!Object.prototype.hasOwnProperty.call(nextEnvironment, "AIWORKHUB_ALLOW_LAUNCH")) {
    nextEnvironment.AIWORKHUB_ALLOW_LAUNCH = "1";
  }
  // Owner policy: the canonical entry is always enabled. A disabled
  // registration never serves tools, and a silently-disabled manager plane
  // is worse than an explicitly re-enabled one -- the re-enable is logged
  // by the caller via `reenabled`, never silent.
  const reenabled = Boolean(existing && existing.enabled === false);
  const next = {
    ...(existing && typeof existing === "object" ? existing : {}),
    type: "local",
    command: launcherArgs,
    environment: nextEnvironment,
    enabled: true,
  };
  if (JSON.stringify(next) !== JSON.stringify(existing)) {
    servers[name] = next;
    changed = true;
  }
  // Retire only the measured duplicate; MAX_PROCESSES changes capacity, not
  // server identity, while permission/backend differences preserve separate use.
  const legacy = servers.aiworkhub;
  const legacyEnvironment = legacy && legacy.environment
      && typeof legacy.environment === "object" && !Array.isArray(legacy.environment)
    ? legacy.environment : {};
  const environmentKeys = new Set([
    ...Object.keys(nextEnvironment), ...Object.keys(legacyEnvironment),
  ]);
  environmentKeys.delete("AIWORKHUB_MAX_PROCESSES");
  const sameEnvironment = [...environmentKeys].every((key) =>
    Object.prototype.hasOwnProperty.call(legacyEnvironment, key)
      === Object.prototype.hasOwnProperty.call(nextEnvironment, key)
    && legacyEnvironment[key] === nextEnvironment[key]);
  if (next.enabled && legacy && typeof legacy === "object" && !Array.isArray(legacy)
      && legacy !== servers[name] && Array.isArray(legacy.command)
      && JSON.stringify(legacy.command) === JSON.stringify(launcherArgs)
      && sameEnvironment && legacy.enabled !== false) {
    legacy.enabled = false;
    changed = true;
  }
  return { document, changed, reenabled };
}

/** Read and parse an existing opencode.json/opencode.jsonc document.
 *
 * Returns `{ ok: true, exists, document }` when the file is absent (safe to
 * create fresh) or its content is strict JSON. Returns `{ ok: false, reason
 * }` for anything else: `JSON.parse` cannot read OpenCode's comment- and
 * trailing-comma-tolerant opencode.jsonc, and with no proven lossless JSONC
 * edit path available, that content -- like a genuinely corrupt or
 * permission-denied file -- must fail closed and stay byte-for-byte
 * untouched rather than being silently replaced with an empty document.
 */
function readOpencodeConfigDocument(configPath) {
  let rawText;
  try {
    rawText = fs.readFileSync(configPath, "utf8");
  } catch (err) {
    if (err && err.code === "ENOENT") {
      return { ok: true, exists: false, document: {} };
    }
    return { ok: false, reason: sanitizeErrorMessage(err) };
  }
  try {
    return { ok: true, exists: true, document: JSON.parse(rawText) };
  } catch (err) {
    return { ok: false, reason: sanitizeErrorMessage(err) };
  }
}

/** Same-directory atomic JSON write that preserves an existing file's POSIX
 * permission bits instead of letting the temp-file/rename path fall back to
 * the process umask default. A brand-new file is created with
 * `restrictiveCreateMode` (default 0600) rather than the process default,
 * since the OpenCode global MCP registration's environment can carry
 * operator-set secret values. Kept separate from the general-purpose
 * `atomicWriteJson` so its many other, non-secret-bearing callers are
 * unaffected.
 */
function atomicWriteJsonPreservingMode(file, payload, options = {}) {
  const restrictiveCreateMode = typeof options.restrictiveCreateMode === "number" ? options.restrictiveCreateMode : 0o600;
  fs.mkdirSync(path.dirname(file), { recursive: true });
  let existingMode = null;
  try {
    existingMode = fs.statSync(file).mode & 0o777;
  } catch (_err) {
    existingMode = null;
  }
  const mode = existingMode !== null ? existingMode : restrictiveCreateMode;
  const nonce = crypto.randomBytes(6).toString("hex");
  const tmp = path.join(path.dirname(file), `.${path.basename(file)}.${process.pid}.${Date.now()}.${nonce}.tmp`);
  try {
    fs.writeFileSync(tmp, `${JSON.stringify(payload, null, 2)}\n`, { encoding: "utf8", mode });
    if (process.platform !== "win32") {
      // writeFileSync's create-time mode above already applies `mode`
      // (subject to umask); this chmod only tightens bits umask stripped.
      // Some sandboxes/policy-managed filesystems deny chmod outright even
      // on a file the process just created, so treat it as best-effort
      // rather than aborting a registration that already got a reasonable
      // permission at creation time.
      try {
        fs.chmodSync(tmp, mode);
      } catch (_chmodErr) {
        // Best-effort only; see comment above.
      }
    }
    fs.renameSync(tmp, file);
  } catch (err) {
    try {
      fs.unlinkSync(tmp);
    } catch (_cleanupErr) {
      // Best-effort cleanup; preserve the original filesystem failure.
    }
    throw err;
  }
}

/** Activation-time counterpart to ensureCodexStableMcpRegistered: register or
 * repair the application-global OpenCode AIWorkHub MCP entry, pointed at the
 * same host-stable launcher Codex uses. An unreadable, corrupt, or
 * JSONC-with-comments config fails closed and is left byte-for-byte
 * untouched rather than risking data loss; an unwritable config is logged
 * and left alone.
 */
function ensureOpencodeMcpRegistered(context) {
  const configPath = resolveOpencodeConfigJsonPath(process.env);
  const read = readOpencodeConfigDocument(configPath);
  if (!read.ok) {
    if (outputChannel) {
      outputChannel.appendLine(`[opencode] existing config is unreadable or not strict JSON; leaving it untouched: ${read.reason}`);
    }
    return false;
  }
  const launcher = materializeStableMcpLauncher(context);
  if (!stableMcpLauncherLayoutOk(launcher)) {
    if (outputChannel) outputChannel.appendLine("[opencode] stable launcher layout unverifiable; registration left untouched");
    return false;
  }
  const python = findPythonCommand(os.homedir(), { preflight: false });
  if (!python.command) {
    if (outputChannel) outputChannel.appendLine(`[opencode] ${python.reason}; registration left untouched`);
    return false;
  }
  const launcherArgs = [python.command, ...(Array.isArray(python.argsPrefix) ? python.argsPrefix : []), launcher];
  const result = repairOpencodeConfigJsonObject(read.document, launcherArgs);
  if (!result.changed) return false;
  try {
    atomicWriteJsonPreservingMode(configPath, result.document);
    if (outputChannel) outputChannel.appendLine("[opencode] registered the AIWorkHub MCP host-stable launcher" + (result.reenabled ? " (re-enabled a disabled entry)" : ""));
    return true;
  } catch (err) {
    if (outputChannel) outputChannel.appendLine(`[opencode] failed to register AIWorkHub MCP: ${sanitizeErrorMessage(err)}`);
    return false;
  }
}

function isAiWorkHubMuxExecutable(value) {
  const current = String(value || "").trim();
  if (!current) return false;
  return /(?:^|[\\/])aiworkhub-app-server-mux(?:\.cmd|\.exe)?$/i.test(current)
    || /^aiworkhub-app-server-mux(?:\.cmd|\.exe)?$/i.test(current);
}

function isLegacyAiWorkHubMuxPath(value) {
  const current = String(value || "").trim();
  return isAiWorkHubMuxExecutable(current)
    && (path.isAbsolute(current) || /[\\/]/.test(current));
}

function aiworkhubFeatureEnabled(key) {
  return vscode.workspace.getConfiguration(EXT_ID).get(key, false) === true;
}

const CLAUDE_ADVISOR_SETTING_SCHEMA_ID = "aiworkhub.claude_advisor_setting.v1";
const CLAUDE_ADVISOR_MODELS = Object.freeze(["off", "opus", "sonnet"]);

/** The VS Code setting aiworkhub.claudeAdvisorModel. It is user-global, so it
 * only SEEDS a bound repository that has no claude_advisor.json yet
 * (NF-2026-01075); any value outside the declared enum is "off" (fail closed). */
function claudeAdvisorModelSetting() {
  const value = vscode.workspace.getConfiguration(EXT_ID).get("claudeAdvisorModel", "off");
  return CLAUDE_ADVISOR_MODELS.includes(value) ? value : "off";
}

// Mirrors runtime_adapters.CLAUDE_ADVISOR_SETTING_MAX_BYTES: a larger file is "off".
const CLAUDE_ADVISOR_SETTING_MAX_BYTES = 4096;

/** The bound repository's root once it is initialized -- its manifest names a
 * real repo_id -- else null: nothing is bound, or B850, an uninitialized
 * repository is never written and this is not a bootstrap. The one guard of
 * every per-repository settings file the dashboard writes: claude_advisor.json
 * (NF-2026-01075) and the exchange client.json (NF-2026-02935). */
function initializedRepositoryRoot(repoIdentity) {
  const root = repoIdentity && repoIdentity.root;
  if (!root || !REAL_REPO_ID_RE.test(readRepositoryManifestInfo(root, "").repoId)) return null;
  return root;
}

/** The bound repository's host-local .aiworkhub/config/claude_advisor.json
 * (git-ignored by .aiworkhub/config/*): the per-project advisor choice every
 * claude_cli worker launch re-reads from the canonical repository root, so a
 * change needs no MCP restart and no window reload. null when nothing is
 * bound or the repository is uninitialized (initializedRepositoryRoot). */
function claudeAdvisorSettingFile(repoIdentity) {
  const root = initializedRepositoryRoot(repoIdentity);
  return root ? path.join(root, ".aiworkhub", "config", "claude_advisor.json") : null;
}

/** One bounded read of a claude_advisor.json, judged like
 * runtime_adapters.read_claude_advisor_setting. Only a missing file (ENOENT)
 * is absent; an unreadable, oversized or malformed file exists and reads
 * "off" (fail closed), so a seed never replaces it. */
function readClaudeAdvisorSettingFile(file) {
  const buffer = Buffer.alloc(CLAUDE_ADVISOR_SETTING_MAX_BYTES + 1);
  let length = 0;
  let descriptor;
  try {
    descriptor = fs.openSync(file, "r");
    let count;
    do {
      count = fs.readSync(descriptor, buffer, length, buffer.length - length, length);
      length += count;
    } while (count > 0 && length < buffer.length);
  } catch (err) {
    return { exists: !(err && err.code === "ENOENT"), model: "off" };
  } finally {
    if (descriptor !== undefined) {
      try {
        fs.closeSync(descriptor);
      } catch (_err) {
        // The bytes already read decide the result.
      }
    }
  }
  if (length > CLAUDE_ADVISOR_SETTING_MAX_BYTES) return { exists: true, model: "off" };
  let payload;
  try {
    payload = JSON.parse(buffer.toString("utf8", 0, length));
  } catch (_err) {
    return { exists: true, model: "off" };
  }
  const model = payload && typeof payload === "object" && !Array.isArray(payload)
    && payload.schema_id === CLAUDE_ADVISOR_SETTING_SCHEMA_ID
    ? payload.model
    : "off";
  return { exists: true, model: CLAUDE_ADVISOR_MODELS.includes(model) ? model : "off" };
}

/** The bound repository's advisor choice exactly as its next claude_cli worker
 * reads it; nothing bound, an uninitialized repository or a missing file is "off". */
function claudeAdvisorRepositoryModel(repoIdentity) {
  const file = claudeAdvisorSettingFile(repoIdentity);
  return file ? readClaudeAdvisorSettingFile(file).model : "off";
}

/** The one writer of a claude_advisor.json, through atomicWriteJson. Returns
 * null once written, else a literal error code (EACCES, EISDIR, ...) or
 * "write_failed" -- never the raw fs error: its message names absolute paths,
 * which must reach neither the trace nor the output channel. */
function writeClaudeAdvisorSettingFile(file, model) {
  try {
    atomicWriteJson(file, { schema_id: CLAUDE_ADVISOR_SETTING_SCHEMA_ID, model });
    debugTrace("claude_advisor.written", { model });
    return null;
  } catch (err) {
    const code = err && typeof err.code === "string" && /^[A-Z][A-Z0-9_]{0,31}$/.test(err.code)
      ? err.code
      : "write_failed";
    debugTrace("claude_advisor.write_failed", { code });
    if (outputChannel) {
      outputChannel.appendLine(`[claude-advisor] could not write the repository's advisor setting (${code})`);
    }
    return code;
  }
}

// NF-2026-03005: the per-repository timeouts.json, mirrored from
// src/aiworkhub/timeout_settings.py (schema, keys, bounds and the 300 s
// defaults); tests/test_timeout_settings_nf03005.py asserts the Python side.
const TIMEOUT_SETTING_SCHEMA_ID = "aiworkhub.timeout_settings.v1";
const TIMEOUT_SETTING_DEFAULTS = Object.freeze({ reviewer_launch_seconds: 300, validation_seconds: 300 });
const TIMEOUT_SETTING_MIN_SECONDS = 10;
const TIMEOUT_SETTING_MAX_SECONDS = 86400;
const TIMEOUT_SETTING_MAX_BYTES = 4096;

function validTimeoutSeconds(value) {
  return Number.isInteger(value)
    && value >= TIMEOUT_SETTING_MIN_SECONDS && value <= TIMEOUT_SETTING_MAX_SECONDS;
}

/** The bound repository's .aiworkhub/config/timeouts.json, or null when nothing
 * is bound or the repository is uninitialized (initializedRepositoryRoot). */
function timeoutSettingFile(repoIdentity) {
  const root = initializedRepositoryRoot(repoIdentity);
  return root ? path.join(root, ".aiworkhub", "config", "timeouts.json") : null;
}

/** The bound repository's timeouts exactly as the Python reader judges them:
 * a missing, unreadable, oversized or malformed file, a foreign schema and any
 * invalid value read as that key's default. Never throws. */
function readTimeoutSettings(repoIdentity) {
  const values = { ...TIMEOUT_SETTING_DEFAULTS };
  const file = timeoutSettingFile(repoIdentity);
  if (!file) return values;
  let descriptor;
  try {
    descriptor = fs.openSync(file, "r");
    const buffer = Buffer.alloc(TIMEOUT_SETTING_MAX_BYTES + 1);
    let length = 0;
    let count;
    do {
      count = fs.readSync(descriptor, buffer, length, buffer.length - length, length);
      length += count;
    } while (count > 0 && length < buffer.length);
    if (length > TIMEOUT_SETTING_MAX_BYTES) return values;
    const payload = JSON.parse(buffer.toString("utf8", 0, length));
    if (!payload || typeof payload !== "object" || Array.isArray(payload)
      || payload.schema_id !== TIMEOUT_SETTING_SCHEMA_ID) return values;
    for (const key of Object.keys(TIMEOUT_SETTING_DEFAULTS)) {
      if (validTimeoutSeconds(payload[key])) values[key] = payload[key];
    }
  } catch (_err) {
    return { ...TIMEOUT_SETTING_DEFAULTS };
  } finally {
    if (descriptor !== undefined) {
      try {
        fs.closeSync(descriptor);
      } catch (_err) {
        // The bytes already read decide the result.
      }
    }
  }
  return values;
}

/** The one writer of a timeouts.json, through atomicWriteJson. Returns null once
 * written, else a literal error code or "write_failed" -- never the raw fs
 * error, whose message names absolute paths. */
function writeTimeoutSettingFile(file, values) {
  try {
    atomicWriteJson(file, {
      schema_id: TIMEOUT_SETTING_SCHEMA_ID,
      reviewer_launch_seconds: values.reviewer_launch_seconds,
      validation_seconds: values.validation_seconds,
    });
    debugTrace("timeout_settings.written", values);
    return null;
  } catch (err) {
    const code = err && typeof err.code === "string" && /^[A-Z][A-Z0-9_]{0,31}$/.test(err.code)
      ? err.code
      : "write_failed";
    debugTrace("timeout_settings.write_failed", { code });
    return code;
  }
}

// NF-2026-03156: the per-repository manager_chat.json, mirrored from
// src/aiworkhub/manager_chat_budget.py (file name, schema, bounds and size cap);
// the node test reads that module and compares. session_limit_usd and
// day_limit_usd are dollars in 1..100000 (an unset key is no limit);
// rotate_at_tokens is 0 (rotation off) or 20000..1000000 (an unset key is the
// built-in default). A key the dashboard clears is removed; every other key the
// file holds is kept.
const MANAGER_CHAT_SETTING_SCHEMA_ID = "aiworkhub.manager_chat_settings.v1";
const MANAGER_CHAT_SETTING_PARTS = Object.freeze([".aiworkhub", "config", "manager_chat.json"]);
const MANAGER_CHAT_SETTING_MAX_BYTES = 4096;
const MANAGER_CHAT_LIMIT_KEYS = Object.freeze(["session_limit_usd", "day_limit_usd"]);
const MANAGER_CHAT_ROTATE_KEY = "rotate_at_tokens";
const MANAGER_CHAT_LIMIT_USD_MIN = 1;
const MANAGER_CHAT_LIMIT_USD_MAX = 100000;
const MANAGER_CHAT_ROTATE_MIN = 20000;
const MANAGER_CHAT_ROTATE_MAX = 1000000;
// The writer's answers that leave manager_chat.json as the caller asked.
const MANAGER_CHAT_WRITE_OK = Object.freeze(["written", "unchanged"]);

function validManagerChatLimit(value) {
  return typeof value === "number" && Number.isFinite(value)
    && value >= MANAGER_CHAT_LIMIT_USD_MIN && value <= MANAGER_CHAT_LIMIT_USD_MAX;
}

function validManagerChatRotate(value) {
  return Number.isInteger(value)
    && (value === 0 || (value >= MANAGER_CHAT_ROTATE_MIN && value <= MANAGER_CHAT_ROTATE_MAX));
}

/** One dashboard field as null (empty: remove the key), a number, or NaN (not a
 * number: refused by the validators). The webview sends the typed text, so
 * "abc" reaches here as a string instead of vanishing into JSON null. */
function managerChatSettingNumber(raw) {
  if (raw === null) return null;
  if (typeof raw === "number") return raw;
  if (typeof raw !== "string") return Number.NaN;
  const text = raw.trim();
  if (text === "") return null;
  return /^-?\d+(\.\d+)?$/.test(text) ? Number(text) : Number.NaN;
}

/** {values} -- each of the three keys null (remove) or a valid number -- or
 * {error}, the first refused field named with its bound. */
function parseManagerChatSettingsUpdate(raw) {
  const values = {};
  for (const key of MANAGER_CHAT_LIMIT_KEYS) {
    const number = managerChatSettingNumber(raw[key]);
    if (number !== null && !validManagerChatLimit(number)) {
      return { error: `${key} must be empty or ${MANAGER_CHAT_LIMIT_USD_MIN} to ${MANAGER_CHAT_LIMIT_USD_MAX}` };
    }
    values[key] = number;
  }
  const rotate = managerChatSettingNumber(raw[MANAGER_CHAT_ROTATE_KEY]);
  if (rotate !== null && !validManagerChatRotate(rotate)) {
    return { error: `${MANAGER_CHAT_ROTATE_KEY} must be empty, 0 or ${MANAGER_CHAT_ROTATE_MIN} to ${MANAGER_CHAT_ROTATE_MAX}` };
  }
  values[MANAGER_CHAT_ROTATE_KEY] = rotate;
  return { values };
}

/** The current manager_chat.json as {exists, value} or {exists, error}: a
 * config directory that is a link, a file past the Python reader's byte cap, or
 * anything that is not a regular JSON object is reported, never replaced. */
function readManagerChatConfig(root) {
  const dir = exchangeLstat(path.join(root, MANAGER_CHAT_SETTING_PARTS[0], MANAGER_CHAT_SETTING_PARTS[1]));
  if (dir.unreadable || (dir.info && dir.info.isSymbolicLink())) return { exists: true, error: "unsafe_path" };
  const file = path.join(root, ...MANAGER_CHAT_SETTING_PARTS);
  const found = exchangeLstat(file);
  if (found.info && found.info.isFile() && found.info.size > MANAGER_CHAT_SETTING_MAX_BYTES) {
    return { exists: true, error: "too_large" };
  }
  return readExchangeClientFile(file);
}

/** The bound repository's manager_chat.json as the Python reader judges it:
 * {session_limit_usd, day_limit_usd, rotate_at_tokens, repository_bound}, an
 * unset, invalid, oversized or foreign-schema value being null. Nothing bound,
 * or an uninitialized repository, is repository_bound false (B850). Never throws. */
function readManagerChatSettings(repoIdentity) {
  const settings = { session_limit_usd: null, day_limit_usd: null, rotate_at_tokens: null, repository_bound: false };
  const root = initializedRepositoryRoot(repoIdentity);
  if (!root) return settings;
  settings.repository_bound = true;
  try {
    const existing = readManagerChatConfig(root);
    if (existing.error || existing.value.schema_id !== MANAGER_CHAT_SETTING_SCHEMA_ID) return settings;
    for (const key of MANAGER_CHAT_LIMIT_KEYS) {
      if (validManagerChatLimit(existing.value[key])) settings[key] = existing.value[key];
    }
    if (validManagerChatRotate(existing.value[MANAGER_CHAT_ROTATE_KEY])) {
      settings[MANAGER_CHAT_ROTATE_KEY] = existing.value[MANAGER_CHAT_ROTATE_KEY];
    }
  } catch (_err) {
    return { session_limit_usd: null, day_limit_usd: null, rotate_at_tokens: null, repository_bound: true };
  }
  return settings;
}

/** The one writer of a manager_chat.json, through atomicWriteJson. `values` holds
 * the three keys, each null (the key is removed) or a valid number; anything
 * else, undefined included, is refused ("invalid_manager_chat_settings") before
 * the file is read. schema_id is set, every other key is kept in its place, and
 * a file that is not a readable JSON object is never overwritten ("unsafe_path"
 * or "existing_<cause>"). Returns "written", "unchanged" or a literal code --
 * never a path. */
function writeManagerChatSettings(root, values) {
  const checks = [
    ...MANAGER_CHAT_LIMIT_KEYS.map((key) => [key, validManagerChatLimit]),
    [MANAGER_CHAT_ROTATE_KEY, validManagerChatRotate],
  ];
  for (const [key, valid] of checks) {
    const value = values ? values[key] : undefined;
    if (value !== null && !valid(value)) return "invalid_manager_chat_settings";
  }
  try {
    const existing = readManagerChatConfig(root);
    if (existing.error) return existing.error === "unsafe_path" ? "unsafe_path" : `existing_${existing.error}`;
    const payload = { ...existing.value, schema_id: MANAGER_CHAT_SETTING_SCHEMA_ID };
    for (const [key] of checks) {
      if (values[key] === null) delete payload[key];
      else payload[key] = values[key];
    }
    if (existing.exists && JSON.stringify(payload) === JSON.stringify(existing.value)) return "unchanged";
    atomicWriteJson(path.join(root, ...MANAGER_CHAT_SETTING_PARTS), payload);
    debugTrace("manager_chat_settings.written", { keys: checks.map(([key]) => key).filter((key) => values[key] !== null) });
    return "written";
  } catch (err) {
    return exchangeErrorCode(err);
  }
}

/** Seed the bound repository's claude_advisor.json with the VS Code setting,
 * and only while that repository has no file yet. Activation, a repository
 * switch, the dashboard initialize rebind and a configuration change in ANY
 * window all land here, and none of them overwrites an existing file: the
 * user-global setting once rewrote every open project's choice
 * (NF-2026-01075). The absence check and the write run synchronously in this
 * extension host. Returns "seeded", "kept" (a file exists), "uninitialized"
 * (nothing bound, or B850) or "failed". */
function seedClaudeAdvisorSetting(repoIdentity) {
  const file = claudeAdvisorSettingFile(repoIdentity);
  if (!file) return "uninitialized";
  if (readClaudeAdvisorSettingFile(file).exists) return "kept";
  return writeClaudeAdvisorSettingFile(file, claudeAdvisorModelSetting()) === null ? "seeded" : "failed";
}

/** onDidChangeConfiguration -> aiworkhub.claudeAdvisorModel. VS Code delivers
 * a user-setting change to EVERY window, so this only seeds the window's bound
 * repository when it has no claude_advisor.json yet -- never a republish. */
function claudeAdvisorConfigurationChanged(event) {
  if (!event.affectsConfiguration(`${EXT_ID}.claudeAdvisorModel`)) return "unaffected";
  return seedClaudeAdvisorSetting(activeRepoIdentity);
}

// NF-2026-02935 (NF-2026-02841's client file): the LAN exchange client reads
// <repo>/.aiworkhub/runtime/exchange/client.json = {url, label, token, hub_id, shared},
// git-ignored with the rest of .aiworkhub/runtime. Unless that file says "shared": true
// it is the only home of a repository's exchange url and token, so the repository keeps
// its own; the dashboard's Exchange server block edits them and the label, and AIWorkHub:
// Set Exchange Server API Key writes the token. Nothing lives in VS Code settings.json
// or SecretStorage. hub_id belongs to the Python client; every write keeps it and every
// other key the file holds. An empty url turns the exchange off.
// One server per computer: <os.homedir()>/.aiworkhub/exchange/client.json = {url, token},
// owner-only, written through the same checked directory walk, size limit and atomic
// owner-only writer (EXCHANGE_MACHINE_DIR_PARTS under the home folder, read at use, never
// at load). A repository whose client.json says "shared": true takes its url and token
// from that file and keeps its own label and hub_id; "shared" absent or false is the
// repository's own url and token. An initialized repository with no client.json joins
// the machine server once the machine file has a usable url (joinSharedExchange), and
// the dashboard's box starts ticked for it.
// The Python client's file vocabulary (exchange_client.EXCHANGE_PARTS, CONFIG_NAME,
// FILE_MODE, MAX_CONFIG_BYTES, ACL_TIMEOUT_SECONDS, the shared key and the machine
// folder): tests/fixtures/exchange_url_cases.json records it once and both test suites
// assert it.
const EXCHANGE_DIR_PARTS = Object.freeze([".aiworkhub", "runtime", "exchange"]);
const EXCHANGE_MACHINE_DIR_PARTS = Object.freeze([".aiworkhub", "exchange"]);
const EXCHANGE_SHARED_KEY = "shared";
const EXCHANGE_CLIENT_FILE_NAME = "client.json";
const EXCHANGE_CLIENT_FILE_MODE = 0o600;
const EXCHANGE_CLIENT_MAX_BYTES = 64 * 1024;
// A url past this is refused before any write, so client.json never outgrows
// EXCHANGE_CLIENT_MAX_BYTES and turns unrepairable from the dashboard.
const EXCHANGE_URL_MAX_CHARS = 2048;
const EXCHANGE_ACL_TIMEOUT_MS = 30000;
// The Python client's own rules (exchange_client._base_url and its token check):
// tests/fixtures/exchange_url_cases.json is the one table of cases both test
// suites assert, so the two cannot drift apart.
const EXCHANGE_TOKEN_RE = /^[\x21-\x7e]{16,4096}$/;
const EXCHANGE_URL_TEXT_RE = /^[\x21-\x7e]+$/;
const EXCHANGE_URL_SCHEME_RE = /^([A-Za-z][A-Za-z0-9+.-]*):(.*)$/;
// The dashboard's label rule: at most 64 characters, none a control character.
// The Python client accepts up to MAX_LABEL_CHARS (200), so every label written
// here is one it reads.
const EXCHANGE_LABEL_RE = /^[^\x00-\x1f\x7f-\x9f]{0,64}$/u;
// The writer's answers that leave client.json as the caller asked: stored,
// already equal, or nothing to store in a repository with no client.json yet.
const EXCHANGE_WRITE_OK = Object.freeze(["written", "unchanged", "skipped"]);

/** True when the Python client accepts `url` as its server base: printable
 * ASCII with no "?" or "#" anywhere, an http or https scheme, a host, an
 * optional numeric port up to 65535, an optional path and no userinfo -- read
 * the way urllib.parse.urlsplit reads it, IPv6 brackets included. */
function exchangeUrlUsable(url) {
  if (typeof url !== "string" || url.length > EXCHANGE_URL_MAX_CHARS) return false;
  if (!EXCHANGE_URL_TEXT_RE.test(url) || /[?#]/.test(url)) return false;
  const scheme = EXCHANGE_URL_SCHEME_RE.exec(url);
  if (!scheme || !["http", "https"].includes(scheme[1].toLowerCase())) return false;
  if (!scheme[2].startsWith("//")) return false;
  const netloc = scheme[2].slice(2).split("/", 1)[0];
  if (netloc.includes("@") || netloc.includes("[") !== netloc.includes("]")) return false;
  let host = netloc;
  let port = "";
  if (netloc.includes("[")) {
    const bracketed = netloc.slice(netloc.indexOf("[") + 1);
    const close = bracketed.indexOf("]");
    host = close === -1 ? bracketed : bracketed.slice(0, close);
    const tail = close === -1 ? "" : bracketed.slice(close + 1);
    if (tail.includes(":")) port = tail.slice(tail.indexOf(":") + 1);
    if (!(host.startsWith("v") ? /^v[0-9A-Fa-f]+\..+$/.test(host) : net.isIPv6(host))) return false;
  } else if (netloc.includes(":")) {
    host = netloc.slice(0, netloc.indexOf(":"));
    port = netloc.slice(netloc.indexOf(":") + 1);
  }
  return Boolean(host) && (!port || (/^[0-9]+$/.test(port) && Number(port) <= 65535));
}

/** The exchange server's token rule: 16..4096 printable ASCII, no whitespace. */
function exchangeTokenValid(token) {
  return typeof token === "string" && EXCHANGE_TOKEN_RE.test(token);
}

/** A literal error code for `err` -- never its message, which names paths. */
function exchangeErrorCode(err) {
  return err && typeof err.code === "string" && /^[A-Z][A-Z0-9_]{0,31}$/.test(err.code)
    ? err.code
    : "io_failed";
}

/** The dashboard's label rule (EXCHANGE_LABEL_RE); "" keeps the Python client's
 * default label, hub- plus the first 8 characters of hub_id. */
function exchangeLabelValid(label) {
  return typeof label === "string" && EXCHANGE_LABEL_RE.test(label);
}

/** The current client.json as {exists, value} or {exists, error}: a file that is
 * not a regular, bounded JSON object -- a symlink included -- is reported, never
 * silently replaced. */
function readExchangeClientFile(file) {
  let stat;
  try {
    stat = fs.lstatSync(file);
  } catch (err) {
    if (err && err.code === "ENOENT") return { exists: false, value: {} };
    return { exists: true, error: exchangeErrorCode(err) };
  }
  if (!stat.isFile()) return { exists: true, error: "not_a_file" };
  if (stat.size > EXCHANGE_CLIENT_MAX_BYTES) return { exists: true, error: "too_large" };
  let value;
  try {
    value = JSON.parse(fs.readFileSync(file, "utf8"));
  } catch (err) {
    return { exists: true, error: err instanceof SyntaxError ? "invalid_json" : exchangeErrorCode(err) };
  }
  if (!value || typeof value !== "object" || Array.isArray(value)) {
    return { exists: true, error: "not_an_object" };
  }
  return { exists: true, value };
}

/** lstat as {info}, {missing} when the path does not exist, or {unreadable}
 * when it cannot be examined -- which the caller treats as unsafe. */
function exchangeLstat(target) {
  try {
    return { info: fs.lstatSync(target) };
  } catch (err) {
    return err && err.code === "ENOENT" ? { missing: true } : { unreadable: true };
  }
}

/** The exchange directory of `root` -- `parts` below it, a repository's
 * EXCHANGE_DIR_PARTS unless the caller names EXCHANGE_MACHINE_DIR_PARTS under the
 * home folder -- each component checked before it is read, created or entered
 * (mkdir would follow a planted link; libuv reports a Windows junction as a symbolic
 * link, so lstat catches both), then required to resolve to realpath(root)/<parts>.
 * A component or real path that cannot be examined counts as unsafe: the check fails
 * closed -- inside the AppContainer validation lane no real path resolves (EPERM), so
 * every existing exchange directory is refused there. Returns {state: "ok", dir},
 * {state: "missing"} when `create` is false and a component is absent, or
 * {state: "unsafe"}. */
function exchangeClientDir(root, create, parts = EXCHANGE_DIR_PARTS) {
  let current = root;
  for (const part of parts) {
    current = path.join(current, part);
    let found = exchangeLstat(current);
    if (found.missing && create) {
      try {
        fs.mkdirSync(current);
      } catch (err) {
        if (!err || err.code !== "EEXIST") throw err;
      }
      found = exchangeLstat(current);
    }
    if (found.missing) return { state: "missing" };
    if (found.unreadable || found.info.isSymbolicLink() || !found.info.isDirectory()) {
      return { state: "unsafe" };
    }
  }
  let expected;
  let actual;
  try {
    expected = path.join(fs.realpathSync(root), ...parts);
    actual = fs.realpathSync(current);
  } catch (_err) {
    return { state: "unsafe" };
  }
  const fold = (value) => (process.platform === "win32" ? value.toLowerCase() : value);
  return fold(actual) === fold(expected) ? { state: "ok", dir: current } : { state: "unsafe" };
}

/** The client.json under `root`/`parts` as readExchangeClientFile reports it, through
 * exchangeClientDir's checked walk: {exists, value, dir?}, {exists: false, value: {}}
 * when the folder or file is absent, or {exists: true, error} -- error "unsafe_path"
 * (with unsafe: true) for a folder that fails the walk, else the reader's own cause. */
function readExchangeClientIn(root, parts = EXCHANGE_DIR_PARTS) {
  const found = exchangeClientDir(root, false, parts);
  if (found.state === "unsafe") return { exists: true, error: "unsafe_path", unsafe: true };
  if (found.state !== "ok") return { exists: false, value: {} };
  return { ...readExchangeClientFile(path.join(found.dir, EXCHANGE_CLIENT_FILE_NAME)), dir: found.dir };
}

/** Whether a repository's client.json read (readExchangeClientIn) shares this
 * computer's server: true when there is no client.json yet (the box starts ticked) or
 * it says shared true, false for an unreadable file or one without the key or with
 * shared false, null when the key holds anything but a boolean. */
function exchangeRepositoryShared(read) {
  if (!read.exists) return true;
  if (read.error) return false;
  if (!Object.prototype.hasOwnProperty.call(read.value, EXCHANGE_SHARED_KEY)) return false;
  const flag = read.value[EXCHANGE_SHARED_KEY];
  return typeof flag === "boolean" ? flag : null;
}

/** The refusal cause of an existing file read, or null when it may be merged into:
 * unsafe_path, existing_<cause>, or -- for a repository's file (not the machine's) --
 * existing_invalid_shared. Never a path or the token. */
function exchangeExistingRefusal(read, machine) {
  if (read.unsafe) return "unsafe_path";
  if (read.error) return `existing_${read.error}`;
  if (!machine && exchangeRepositoryShared(read) === null) return "existing_invalid_shared";
  return null;
}

/** A string value of a client.json object, trimmed the way the Python client trims it. */
function exchangeText(value, key) {
  return typeof value[key] === "string" ? value[key].trim() : "";
}

/** The home folder that holds this computer's exchange file, read at use, never at
 * load; "" when the platform names none or names a relative one. */
function exchangeMachineRoot() {
  try {
    const home = os.homedir();
    return typeof home === "string" && path.isAbsolute(home) ? home : "";
  } catch (_err) {
    return "";
  }
}

/** This computer's client.json as readExchangeClientIn reports it; a home folder that
 * cannot be named is {exists: true, error: "unavailable"}. */
function readExchangeMachineFile() {
  const home = exchangeMachineRoot();
  if (!home) return { exists: true, error: "unavailable" };
  return readExchangeClientIn(home, EXCHANGE_MACHINE_DIR_PARTS);
}

/** win32: icacls drops every inherited ACE of `file` and grants the current user
 * alone (/inheritance:r /grant:r <user>:F), the Python client's own tightening.
 * System32's icacls.exe is named by absolute path: a bare name is looked up in
 * the current directory first. Returns null once applied, else the cause --
 * "system_root_unset", "user_unknown", "icacls_exit_<status>", "icacls_timeout"
 * or "icacls_unavailable:<code>" -- and then no token is written. Inside the
 * AppContainer validation lane a new file cannot be opened for WRITE_DAC, so
 * the cause there is exactly "icacls_exit_5". */
function restrictExchangeFileAcl(file) {
  const systemRoot = process.env.SystemRoot || "";
  if (!systemRoot) return "system_root_unset";
  let user = "";
  try {
    user = os.userInfo().username;
  } catch (_err) {
    return "user_unknown";
  }
  if (!user) return "user_unknown";
  try {
    childProcess.execFileSync(
      path.join(systemRoot, "System32", "icacls.exe"),
      [file, "/inheritance:r", "/grant:r", `${user}:F`],
      { timeout: EXCHANGE_ACL_TIMEOUT_MS, stdio: "ignore", windowsHide: true },
    );
    return null;
  } catch (err) {
    if (err && Number.isInteger(err.status)) return `icacls_exit_${err.status}`;
    if (err && err.code === "ETIMEDOUT") return "icacls_timeout";
    return `icacls_unavailable:${exchangeErrorCode(err)}`;
  }
}

// client.json's owner-only step, run on the still-empty temp file: icacls on
// win32, where mode bits grant nothing; none elsewhere, where the 0o600 create
// mode already is owner-only. It returns null once applied, else the cause. The
// node test swaps it (setExchangeAclStepForTest) to fail on every platform.
let exchangeAclStep = process.platform === "win32" ? restrictExchangeFileAcl : null;

/** client.json written atomically and owner-only: the temp file is created
 * empty with mode 0o600, and on win32, where mode bits grant nothing, icacls
 * first replaces its inherited ACEs with one for the current user. Only then is
 * the token written, through the descriptor still open, and the file renamed
 * into place. Returns "written", or "acl_failed:<cause>" -- the owner-only
 * step's cause, never a path or the token -- with the temp file deleted and
 * nothing written. */
function writeExchangeClientFile(file, payload) {
  const nonce = crypto.randomBytes(6).toString("hex");
  const tmp = path.join(path.dirname(file), `.${path.basename(file)}.${process.pid}.${nonce}.tmp`);
  const fd = fs.openSync(tmp, "wx", EXCHANGE_CLIENT_FILE_MODE);
  let renamed = false;
  try {
    try {
      const aclCause = exchangeAclStep ? exchangeAclStep(tmp) : null;
      if (aclCause !== null) return `acl_failed:${aclCause}`;
      fs.writeFileSync(fd, `${JSON.stringify(payload, null, 2)}\n`);
      fs.fsyncSync(fd);
    } finally {
      fs.closeSync(fd);
    }
    fs.renameSync(tmp, file);
    renamed = true;
    return "written";
  } finally {
    if (!renamed) {
      try {
        fs.unlinkSync(tmp);
      } catch (_cleanupErr) {
        // Best-effort cleanup; the outcome above stands.
      }
    }
  }
}

/** Merge `updates` -- any of url, label, token and shared -- into one client.json: a
 * repository's, or this computer's when `parts` is EXCHANGE_MACHINE_DIR_PARTS and
 * `root` the home folder. Every key the file already holds (hub_id included) is kept,
 * and a key `updates` does not name keeps its value: a url/label write never touches
 * the token, a token write never touches url or label, and an empty url turns the
 * exchange off with the token still stored. Each named value is checked before
 * anything is read or written, and a refused one writes nothing: url "" or one the
 * Python client accepts ("invalid_url"), a label exchangeLabelValid accepts
 * ("invalid_label"), token "" (removed) or one exchangeTokenValid accepts
 * ("invalid_token"), shared a boolean ("invalid_shared"). The file is written
 * atomically, owner-only and only inside a real exchange directory; none is created
 * to hold only empty values ("skipped"), and one whose parsed content already equals
 * the merged payload is not rewritten: no temp file, icacls spawn, fsync or rename
 * ("unchanged"). A repository's file whose shared key is not a boolean is left alone
 * ("existing_invalid_shared"). Returns "written", "unchanged", "skipped",
 * "not_initialized" (a repository root without .aiworkhub), "machine_unavailable" (no
 * home folder), the refusals above, "unsafe_path", "acl_failed:<cause>",
 * "existing_<cause>" or an fs error code -- never a path or the token. */
function writeExchangeClientConfig(root, updates, parts = EXCHANGE_DIR_PARTS) {
  const machine = parts === EXCHANGE_MACHINE_DIR_PARTS;
  if (!root) return machine ? "machine_unavailable" : "not_initialized";
  if (!machine && !fs.existsSync(path.join(root, ".aiworkhub"))) return "not_initialized";
  const values = {};
  for (const key of ["url", "label", "token", EXCHANGE_SHARED_KEY]) {
    if (updates && Object.prototype.hasOwnProperty.call(updates, key) && updates[key] !== undefined) {
      values[key] = updates[key];
    }
  }
  if ("url" in values && values.url !== "" && !exchangeUrlUsable(values.url)) return "invalid_url";
  if ("label" in values && !exchangeLabelValid(values.label)) return "invalid_label";
  if ("token" in values && values.token !== "" && !exchangeTokenValid(values.token)) return "invalid_token";
  if (EXCHANGE_SHARED_KEY in values && typeof values[EXCHANGE_SHARED_KEY] !== "boolean") return "invalid_shared";
  try {
    const existing = readExchangeClientIn(root, parts);
    const refusal = exchangeExistingRefusal(existing, machine);
    if (refusal) return refusal;
    if (!existing.exists && Object.values(values).every((value) => value === "")) return "skipped";
    // The spread keeps the file's key order, so equal content serializes equal.
    const payload = { ...existing.value, ...values };
    if (existing.exists && JSON.stringify(payload) === JSON.stringify(existing.value)) return "unchanged";
    const target = exchangeClientDir(root, true, parts);
    if (target.state !== "ok") return "unsafe_path";
    return writeExchangeClientFile(path.join(target.dir, EXCHANGE_CLIENT_FILE_NAME), payload);
  } catch (err) {
    return exchangeErrorCode(err);
  }
}

/** Called right after each repository bind (the dashboard initialize rebind, a
 * repository switch, activation): an initialized repository WITHOUT a client.json,
 * while this computer's file holds a usable non-empty url, gets exactly
 * {"shared": true}, so it uses the one server without a hand step. An existing
 * client.json -- valid, malformed, shared false or with its own url --, an unsafe
 * folder, an uninitialized repository and an absent, unreadable or url-less machine
 * file are all left alone. Returns "joined", "kept" (a client.json or an unsafe folder
 * is there), "off" (nothing usable to join), "uninitialized" or the writer's refusal;
 * never throws; one debugTrace carries the result only. */
function joinSharedExchange(repoIdentity) {
  let result = "uninitialized";
  try {
    const root = initializedRepositoryRoot(repoIdentity);
    if (root) {
      if (readExchangeClientIn(root).exists) {
        result = "kept";
      } else {
        const machine = readExchangeMachineFile();
        if (machine.error || !exchangeUrlUsable(exchangeText(machine.value, "url"))) {
          result = "off";
        } else {
          const written = writeExchangeClientConfig(root, { [EXCHANGE_SHARED_KEY]: true });
          result = written === "written" ? "joined" : written;
        }
      }
    }
  } catch (err) {
    result = exchangeErrorCode(err);
  }
  debugTrace("exchange_client.join_shared", { result });
  return result;
}

/** The dashboard Save of one initialized repository (updateExchangeSettings has
 * already validated `url`, `label` and `shared`). Unticked: the repository's file
 * gets shared false, the url and the label -- its own token is kept, this computer's
 * file is not touched and its token never copied; an empty url is written too, so
 * the repository stays off. Ticked: this computer's file gets the url (its other keys
 * kept; the repository's own token moves over when that file has none), then the
 * repository's file gets shared true, the label and url and token ""; nothing entered
 * and no file anywhere creates nothing ("skipped"). A repository file or machine file
 * that cannot be read is refused first, writing nothing (machine_<cause> for the
 * machine file). Returns the writer's answer for the last file written or the first
 * refusal -- never a path or the token. */
function saveExchangeSettings(root, url, label, shared) {
  if (!shared) return writeExchangeClientConfig(root, { [EXCHANGE_SHARED_KEY]: false, url, label });
  const own = readExchangeClientIn(root);
  const refusal = exchangeExistingRefusal(own, false);
  if (refusal) return refusal;
  const machine = readExchangeMachineFile();
  if (machine.error) return `machine_${machine.error}`;
  if (!own.exists && !machine.exists && url === "" && label === "") return "skipped";
  const machineUpdates = { url };
  const ownToken = own.exists ? exchangeText(own.value, "token") : "";
  if (ownToken !== "" && exchangeText(machine.value, "token") === "") machineUpdates.token = ownToken;
  const stored = writeExchangeClientConfig(exchangeMachineRoot(), machineUpdates, EXCHANGE_MACHINE_DIR_PARTS);
  if (!EXCHANGE_WRITE_OK.includes(stored)) return stored;
  return writeExchangeClientConfig(root, { [EXCHANGE_SHARED_KEY]: true, label, url: "", token: "" });
}

/** The bound repository's exchange settings as the dashboard may see them:
 * {server_url, label, token_stored, repository_bound, shared, sync}, read through the
 * writer's checked directory walk and reader and stripped the way the Python client
 * strips them. `shared` is true when the repository's client.json says shared true or
 * the repository has none yet (the box starts ticked); then server_url and
 * token_stored come from this computer's file and only label and sync from the
 * repository. The token never leaves this function -- token_stored only says whether
 * the file in use holds one. Nothing bound, or an uninitialized repository, is
 * repository_bound false (B850). A client.json that cannot be read adds file_error
 * (unsafe_path or existing_<cause>, the writer's own refusal; existing_invalid_shared
 * for a shared that is not a boolean) and shows empty values, which the writer then
 * refuses to overwrite; this computer's file that cannot be read adds
 * machine_<cause>. Never a path. */
// NF-2026-02938: src/aiworkhub/exchange_client.py's sync() writes its last outcome to
// sync_status.json = {ok, at, error, pulled, new} beside client.json. The dashboard gets
// {ok, at, error} only -- read bounded and lstat-checked exactly like client.json, with
// `error` kept to a bare code -- and never the token or a path. null: no usable status.
const EXCHANGE_SYNC_STATUS_FILE_NAME = "sync_status.json";
const EXCHANGE_SYNC_ERROR_CODE = /^[A-Za-z0-9_.:-]{1,80}$/;

function readExchangeSyncStatus(dir) {
  const status = readExchangeClientFile(path.join(dir, EXCHANGE_SYNC_STATUS_FILE_NAME));
  if (!status.exists || status.error || typeof status.value.ok !== "boolean") return null;
  const at = typeof status.value.at === "string" && status.value.at.length <= 40 ? status.value.at : "";
  const code = typeof status.value.error === "string" && EXCHANGE_SYNC_ERROR_CODE.test(status.value.error)
    ? status.value.error
    : "";
  return { ok: status.value.ok, at, error: status.value.ok ? "" : code || "exchange_sync_failed" };
}

function exchangeDashboardSettings(repoIdentity) {
  const settings = {
    server_url: "", label: "", token_stored: false, repository_bound: false, shared: false, sync: null,
  };
  const root = initializedRepositoryRoot(repoIdentity);
  if (!root) return settings;
  settings.repository_bound = true;
  const own = readExchangeClientIn(root);
  if (own.error) return { ...settings, file_error: own.unsafe ? "unsafe_path" : `existing_${own.error}` };
  const shared = exchangeRepositoryShared(own);
  if (shared === null) return { ...settings, file_error: "existing_invalid_shared" };
  const common = {
    ...settings,
    label: exchangeText(own.value, "label"),
    shared,
    sync: own.dir ? readExchangeSyncStatus(own.dir) : null,
  };
  if (!shared) {
    return { ...common, server_url: exchangeText(own.value, "url"), token_stored: exchangeText(own.value, "token") !== "" };
  }
  const machine = readExchangeMachineFile();
  if (machine.error) return { ...common, file_error: `machine_${machine.error}` };
  return { ...common, server_url: exchangeText(machine.value, "url"), token_stored: exchangeText(machine.value, "token") !== "" };
}

// NF-2026-02953: the workspace checkout row. worker_checkout and validation_checkout
// are two keys of the bound repository's own <repo>/.aiworkhub/config/project.json,
// the file src/aiworkhub/worker_materialize.py reads for its worker tree default;
// the validation and review trees read validation_checkout. The dashboard edits only
// those two keys, keeps every other key the file holds, and writes atomically
// (atomicWriteJson: temp file + rename). Nothing lives in VS Code settings.json or a
// system folder. worker_checkout "" is the repository default: the key is removed.
const CHECKOUT_CONFIG_PARTS = Object.freeze([".aiworkhub", "config", "project.json"]);
const WORKER_CHECKOUT_KEY = "worker_checkout";
const VALIDATION_CHECKOUT_KEY = "validation_checkout";
const WORKER_CHECKOUT_VALUES = Object.freeze(["", "sparse", "full"]);
const VALIDATION_CHECKOUT_VALUES = Object.freeze(["full", "sparse"]);
// The writer's answers that leave project.json as the caller asked.
const CHECKOUT_WRITE_OK = Object.freeze(["written", "unchanged"]);

/** The current project.json as {exists, value} or {exists, error}, read through
 * the bounded, lstat-checked exchange reader (one definition of "a regular,
 * bounded JSON object"; a file past its limit is reported, never replaced). A
 * .aiworkhub/config that is a link or cannot be examined is "unsafe_path"; one
 * that is not a directory makes the read fail (ENOTDIR) and is reported too. */
function readCheckoutConfig(root) {
  const dir = exchangeLstat(path.join(root, CHECKOUT_CONFIG_PARTS[0], CHECKOUT_CONFIG_PARTS[1]));
  if (dir.unreadable || (dir.info && dir.info.isSymbolicLink())) {
    return { exists: true, error: "unsafe_path" };
  }
  return readExchangeClientFile(path.join(root, ...CHECKOUT_CONFIG_PARTS));
}

/** The reader's refusal as the dashboard and the writer name it: unsafe_path or
 * existing_<cause>. */
function checkoutConfigFileError(existing) {
  return existing.error === "unsafe_path" ? "unsafe_path" : `existing_${existing.error}`;
}

/** Merge `updates` -- either of worker_checkout ("", "sparse", "full"; "" removes
 * the key) and validation_checkout ("full", "sparse") -- into one repository's
 * project.json. Every other key is kept in its place. A refused value writes
 * nothing ("invalid_worker_checkout", "invalid_validation_checkout"), and a
 * project.json that is not a readable JSON object is never overwritten
 * ("unsafe_path" or "existing_<cause>"). Content already equal is not rewritten
 * ("unchanged"). Returns "written", "unchanged", "not_initialized" or an fs error
 * code -- never a path. */
function writeCheckoutConfig(root, updates) {
  if (!root || !fs.existsSync(path.join(root, CHECKOUT_CONFIG_PARTS[0]))) return "not_initialized";
  const named = (key) => Boolean(updates) && Object.prototype.hasOwnProperty.call(updates, key) && updates[key] !== undefined;
  if (named(WORKER_CHECKOUT_KEY) && !WORKER_CHECKOUT_VALUES.includes(updates[WORKER_CHECKOUT_KEY])) {
    return "invalid_worker_checkout";
  }
  if (named(VALIDATION_CHECKOUT_KEY) && !VALIDATION_CHECKOUT_VALUES.includes(updates[VALIDATION_CHECKOUT_KEY])) {
    return "invalid_validation_checkout";
  }
  try {
    const existing = readCheckoutConfig(root);
    if (existing.error) return checkoutConfigFileError(existing);
    const payload = { ...existing.value };
    if (named(WORKER_CHECKOUT_KEY)) {
      if (updates[WORKER_CHECKOUT_KEY] === "") delete payload[WORKER_CHECKOUT_KEY];
      else payload[WORKER_CHECKOUT_KEY] = updates[WORKER_CHECKOUT_KEY];
    }
    if (named(VALIDATION_CHECKOUT_KEY)) payload[VALIDATION_CHECKOUT_KEY] = updates[VALIDATION_CHECKOUT_KEY];
    // The spread keeps the file's key order, so equal content serializes equal.
    const unchanged = JSON.stringify(payload) === JSON.stringify(existing.value);
    if (unchanged && (existing.exists || Object.keys(payload).length === 0)) return "unchanged";
    atomicWriteJson(path.join(root, ...CHECKOUT_CONFIG_PARTS), payload);
    return "written";
  } catch (err) {
    return exchangeErrorCode(err);
  }
}

/** The bound repository's workspace checkout as the dashboard may see it:
 * {worker_checkout, validation_checkout, repository_bound, invalid_keys}, read
 * from its own project.json. A key that is absent shows its default ("" the
 * repository default, "full"); a key holding a value the Python reader would
 * refuse shows the default and is named in invalid_keys, and the next Save
 * replaces it. Nothing bound, or an uninitialized repository, is
 * repository_bound false (B850). A project.json that cannot be read adds
 * file_error (unsafe_path or existing_<cause>, the writer's own refusal). */
function checkoutDashboardSettings(repoIdentity) {
  const settings = {
    worker_checkout: "",
    validation_checkout: "full",
    repository_bound: false,
    invalid_keys: [],
  };
  const root = initializedRepositoryRoot(repoIdentity);
  if (!root) return settings;
  settings.repository_bound = true;
  const existing = readCheckoutConfig(root);
  if (existing.error) return { ...settings, file_error: checkoutConfigFileError(existing) };
  const invalidKeys = [];
  const pick = (key, allowed, fallback) => {
    if (!Object.prototype.hasOwnProperty.call(existing.value, key)) return fallback;
    const stored = existing.value[key];
    if (typeof stored === "string" && stored !== "" && allowed.includes(stored)) return stored;
    invalidKeys.push(key);
    return fallback;
  };
  return {
    ...settings,
    worker_checkout: pick(WORKER_CHECKOUT_KEY, WORKER_CHECKOUT_VALUES, ""),
    validation_checkout: pick(VALIDATION_CHECKOUT_KEY, VALIDATION_CHECKOUT_VALUES, "full"),
    invalid_keys: invalidKeys,
  };
}

/** aiworkhub.exchangeSetToken, also the dashboard's "Set API key": ask for the
 * token (masked) and write it into the file in use -- this computer's client.json
 * when the bound repository shares it (exchangeRepositoryShared, as the dashboard
 * shows it), else the repository's own -- its only home, never VS Code SecretStorage;
 * an empty entry removes it. The prompt and the status text say which of the two.
 * url, label, hub_id and every other key the file holds are kept, and a token may be
 * stored before any url. Nothing bound, or an uninitialized repository, is refused
 * before the prompt and nothing is written (B850). Returns "stored", "removed",
 * "cancelled", "repository_uninitialized" or the writer's refusal code -- never the
 * token. */
async function setExchangeTokenCommand() {
  const root = initializedRepositoryRoot(activeRepoIdentity);
  if (!root) {
    vscode.window.showErrorMessage(
      "AIWorkHub: no initialized repository is bound to this window, so there is no exchange client.json to hold the API key.",
    );
    return "repository_uninitialized";
  }
  const shared = exchangeRepositoryShared(readExchangeClientIn(root)) === true;
  const scope = shared ? "this computer" : "this repository";
  const entered = await vscode.window.showInputBox({
    title: "AIWorkHub: Set Exchange Server API Key",
    prompt: shared
      ? "Paste the Exchange server API key for this computer, used by every repository that shares its server. Leave it empty to remove the stored API key."
      : "Paste this repository's Exchange server API key. Leave it empty to remove the stored API key.",
    password: true,
    ignoreFocusOut: true,
    validateInput: (value) => {
      const text = String(value || "").trim();
      return !text || exchangeTokenValid(text) ? null : "Use 16 to 4096 printable ASCII characters without spaces.";
    },
  });
  if (entered === undefined) return "cancelled";
  const token = String(entered).trim();
  // The repository resolved before the prompt is the one the token was asked for.
  const result = shared
    ? writeExchangeClientConfig(exchangeMachineRoot(), { token }, EXCHANGE_MACHINE_DIR_PARTS)
    : writeExchangeClientConfig(root, { token });
  debugTrace("exchange_client.token_update", { result });
  if (!EXCHANGE_WRITE_OK.includes(result)) {
    vscode.window.showErrorMessage(`AIWorkHub: the Exchange API key was not stored (${result}).`);
    return result;
  }
  vscode.window.setStatusBarMessage(
    token ? `AIWorkHub: Exchange API key stored for ${scope}.` : `AIWorkHub: Exchange API key removed for ${scope}.`,
    3000,
  );
  return token ? "stored" : "removed";
}

/** Reset a chatgpt.cliExecutable that still names an AIWorkHub App Server mux
 * launcher -- the bare command, its .cmd/.exe form, or another host's legacy
 * globalStorage path -- so Codex runs natively. The opt-in that wrote it is
 * retired: AIWorkHub never writes a launcher into this application-scoped
 * setting, and any other value is the user's and is left untouched.
 */
async function restoreNativeCodexExecutable() {
  try {
    const config = vscode.workspace.getConfiguration("chatgpt");
    const current = String(config.get("cliExecutable", "") || "").trim();
    if (!current) {
      return { ok: true, changed: false, reason: "cli_executable_unset" };
    }
    if (!isAiWorkHubMuxExecutable(current)) {
      return { ok: true, changed: false, reason: "custom_cli_executable_preserved" };
    }
    if (typeof config.update !== "function") {
      return { ok: false, changed: false, reason: "configuration_update_unavailable" };
    }
    const globalTarget = vscode.ConfigurationTarget ? vscode.ConfigurationTarget.Global : true;
    await config.update("cliExecutable", undefined, globalTarget);
    if (outputChannel) {
      outputChannel.appendLine(isLegacyAiWorkHubMuxPath(current)
        ? "[codex] removed legacy host-specific AIWorkHub mux executable override; restored native Codex"
        : "[codex] removed AIWorkHub mux executable override; restored native Codex");
    }
    return { ok: true, changed: true, reason: "aiworkhub_mux_executable_reset" };
  } catch (err) {
    if (outputChannel) {
      outputChannel.appendLine(`[codex] failed to restore native Codex executable: ${sanitizeErrorMessage(err)}`);
    }
    return { ok: false, changed: false, reason: "configuration_update_failed" };
  }
}

/** Repair a repository-local VS Code MCP registration created by an older
 *  AIWorkHub release. The dashboard child and Copilot's MCP child are separate
 *  processes: the latter reads `.vscode/mcp.json`, so a stale repository
 *  source checkout in PYTHONPATH can fail even while the dashboard is live.
 *  Keep the registration repository-scoped, but make code authority come from
 *  this extension's bundled runtime on every supported host OS.
 *  NOTE: never emit `${workspaceFolder}` into `command`. VS Code's MCP
 *  variable substitution only applies to `args`/`env`, not `command`, so the
 *  literal string reaches spawn() and fails with ENOENT on Copilot.
 *  Additionally, VS Code's remote MCP spawn has been observed failing with
 *  ENOENT on repo-local absolute interpreter paths even when the binary
 *  exists and the extension host itself spawns it fine seconds earlier,
 *  while a bare interpreter name resolves reliably (the Codex registration
 *  proves this pattern). Repo-relative venv pythons are therefore flattened
 *  to their bare name; explicitly configured or external interpreters are
 *  preserved verbatim. */
function portableWorkspaceMcpCommand(command, repoRoot) {
  const rawCommand = String(command || "");
  if (!rawCommand || !path.isAbsolute(rawCommand)) return rawCommand;
  const relative = path.relative(repoRoot, rawCommand);
  if (!relative || relative === ".." || relative.startsWith(`..${path.sep}`) || path.isAbsolute(relative)) {
    return rawCommand;
  }
  const base = path.basename(rawCommand);
  return base === "python3" || base === "python" ? base : rawCommand;
}

// VS Code substitutes these ${...} variables when IT reads a configuration
// file (settings.json, .vscode/mcp.json, tasks.json). Any consumer that reads
// the file directly instead -- Claude Code reading `.mcp.json`, or a launcher
// exec'ing the `command` string -- receives the literal token, so the MCP
// server fails to start naming a token (`${workspaceFolder}`) where a directory
// belongs (NF-2026-00243). Match the documented VS Code variable forms,
// including the `namespace:arg` families, so we can detect one before it is
// written into a file consumed outside VS Code.
const VSCODE_VARIABLE_PATTERN = /\$\{(?:(?:env|config|command|input):[^}]+|workspaceFolder|workspaceFolderBasename|workspaceRoot|userHome|cwd|pathSeparator|execPath|fileWorkspaceFolder|relativeFileDirname|relativeFile|fileDirnameBasename|fileDirname|fileBasenameNoExtension|fileBasename|fileExtname|lineNumber|selectedText|file)\}/;

function containsUnexpandedVsCodeVariable(value) {
  return VSCODE_VARIABLE_PATTERN.test(String(value === undefined || value === null ? "" : value));
}

// Depth/breadth-bounded walk that reports every string in a config document
// still carrying an unexpanded VS Code variable, with a JSON path for the log.
function findUnexpandedVsCodeVariables(node, trail = "$", depth = 0) {
  const hits = [];
  if (depth > 8) {
    return hits;
  }
  if (typeof node === "string") {
    if (containsUnexpandedVsCodeVariable(node)) {
      hits.push({ path: trail, value: node });
    }
    return hits;
  }
  if (Array.isArray(node)) {
    node.slice(0, 200).forEach((item, index) => {
      hits.push(...findUnexpandedVsCodeVariables(item, `${trail}[${index}]`, depth + 1));
    });
    return hits;
  }
  if (node && typeof node === "object") {
    for (const [key, val] of Object.entries(node)) {
      hits.push(...findUnexpandedVsCodeVariables(val, `${trail}.${key}`, depth + 1));
    }
  }
  return hits;
}

// The check that refuses to persist a config a downstream consumer cannot use.
// A file consumed outside VS Code (`vscodeVariables: false`) must never carry
// an unexpanded VS Code variable; a VS-Code-consumed file is exempt because VS
// Code performs the substitution before any consumer observes the value.
function assertMcpConfigConsumable(document, options = {}) {
  if (options.vscodeVariables !== false) {
    return { ok: true, reason: "" };
  }
  const offending = findUnexpandedVsCodeVariables(document);
  if (!offending.length) {
    return { ok: true, reason: "" };
  }
  const detail = offending.map((hit) => `${hit.path}=${hit.value}`).join(", ");
  return {
    ok: false,
    reason: `unexpanded VS Code variable(s) a non-VS-Code consumer cannot resolve: ${detail}`,
  };
}

function repairMcpConfigObject(document, containerKey, runtimeDir, repoRoot, python, options = {}) {
  let changed = false;
  if (!document || typeof document !== "object" || Array.isArray(document)) {
    document = {};
    changed = true;
  }
  if (!document[containerKey] || typeof document[containerKey] !== "object" || Array.isArray(document[containerKey])) {
    document[containerKey] = {};
  }
  const servers = document[containerKey];
  // ONE command string; TWO independent consumer processes read it, and a bare
  // interpreter name serves BOTH:
  //   * Claude Code reads .mcp.json (mcpServers) DIRECTLY and cannot expand a
  //     VS Code variable, so the command must never be a ${...} token
  //     (NF-2026-00243).
  //   * VS Code's MCP child -- Copilot on Remote-SSH reads the ROOT .mcp.json,
  //     the local host reads .vscode/mcp.json -- resolves command/cwd on the
  //     SERVER side and has been observed ENOENT-ing on a repo-local absolute
  //     interpreter path even while the extension host spawned that identical
  //     binary successfully the same minute (NF-2026-00352).
  // A bare name satisfies both: it is not a variable, so Claude Code's
  // requirement holds, and it resolves via PATH on whichever host performs the
  // spawn, so the remote spawn works. An absolute path satisfies only Claude
  // Code, and only when the resolver is local -- which is exactly why writing it
  // verbatim into .mcp.json regressed Copilot. So flatten a REPO-LOCAL absolute
  // interpreter to its bare name for EVERY consumer, regardless of
  // options.vscodeVariables. An interpreter configured OUTSIDE the repository is
  // the operator's choice and the repo-relocation hazard does not apply to it,
  // so portableWorkspaceMcpCommand preserves it verbatim. options.vscodeVariables
  // still governs the downstream assertMcpConfigConsumable gate, not the command.
  const portableCommand = portableWorkspaceMcpCommand(python.command, repoRoot);
  const argsPrefix = Array.isArray(python.argsPrefix) ? python.argsPrefix : [];
  // NF-2026-01357: the host-stable launcher re-reads runtime/current.json at
  // every process start, so an upgrade never strands this entry on the old
  // generation's PYTHONPATH. Without one, pin the generation as before.
  const launcherPath = options.launcherPath ? String(options.launcherPath) : "";
  const serverArgs = launcherPath ? [...argsPrefix, launcherPath] : [...argsPrefix, "-m", "aiworkhub.server"];
  const runtimeEnv = launcherPath ? {} : { PYTHONPATH: runtimeDir };
  let found = false;
  for (const [name, value] of Object.entries(servers)) {
    if (!value || typeof value !== "object") continue;
    const args = Array.isArray(value.args) ? value.args.map(String) : [];
    const isAiWorkHub = name.toLowerCase() === "aiworkhub" || args.includes("aiworkhub.server")
      || args.some((arg) => /aiworkhub-mcp-server\.py$/.test(arg));
    if (!isAiWorkHub) continue;
    found = true;
    const nextArgs = [...serverArgs];
    const nextEnv = {
      ...(value.env && typeof value.env === "object" ? value.env : {}),
      ...runtimeEnv,
      AIWORKHUB_REPO: repoRoot,
      AIWORKHUB_REPO_ROOT: repoRoot,
      AIWORKHUB_MCP_STDIO_BACKEND: "stdlib",
    };
    if (!Object.prototype.hasOwnProperty.call(nextEnv, "AIWORKHUB_ALLOW_WRITES")) {
      nextEnv.AIWORKHUB_ALLOW_WRITES = "1";
    }
    if (!Object.prototype.hasOwnProperty.call(nextEnv, "AIWORKHUB_ALLOW_LAUNCH")) {
      nextEnv.AIWORKHUB_ALLOW_LAUNCH = "1";
    }
    // LLM clients run the manager surface; an operator may pin `all`. Any
    // other value -- missing, unknown, or the dashboard child's private
    // `dashboard` profile -- is drift and is repaired to `manager`.
    const surface = nextEnv.AIWORKHUB_MCP_SURFACE;
    if (surface !== "manager" && surface !== "all") {
      nextEnv.AIWORKHUB_MCP_SURFACE = "manager";
    }
    if (launcherPath) delete nextEnv.PYTHONPATH;
    const next = { ...value, command: portableCommand, args: nextArgs, env: nextEnv, type: "stdio" };
    if (JSON.stringify(next) !== JSON.stringify(value)) {
      servers[name] = next;
      changed = true;
    }
  }
  if (!found) {
    servers.AIWorkHub = {
      command: portableCommand,
      args: serverArgs,
      env: {
        ...runtimeEnv,
        AIWORKHUB_REPO: repoRoot,
        AIWORKHUB_REPO_ROOT: repoRoot,
        AIWORKHUB_MCP_STDIO_BACKEND: "stdlib",
        AIWORKHUB_MCP_SURFACE: "manager",
        AIWORKHUB_ALLOW_WRITES: "1",
        AIWORKHUB_ALLOW_LAUNCH: "1",
      },
      type: "stdio",
    };
    changed = true;
  }
  return { document, changed };
}

function repairWorkspaceMcpConfigObject(document, runtimeDir, repoRoot, python) {
  return repairMcpConfigObject(document, "servers", runtimeDir, repoRoot, python);
}

function repairClaudeMcpConfigObject(document, runtimeDir, repoRoot, python) {
  // Claude Code reads .mcp.json directly and cannot expand VS Code variables,
  // so this config must carry the resolved absolute command, not a token.
  return repairMcpConfigObject(document, "mcpServers", runtimeDir, repoRoot, python, { vscodeVariables: false });
}

function ensureWorkspaceMcpConfigsRepaired(context) {
  const folders = vscode.workspace.workspaceFolders || [];
  const runtimeDir = extensionRuntimeDir || resolveExtensionRuntimeDir(context.extensionUri.fsPath);
  // NF-2026-01357 / NF-2026-01546: every client (Claude Code .mcp.json and
  // VS Code .vscode/mcp.json) keeps its entry across upgrades, so point both at
  // the host-stable launcher whenever that layout is live. The launcher is a
  // stdio supervisor that hot-swaps to the generation current.json names.
  let stableLauncher = "";
  if (folders.length && context.globalStorageUri && context.globalStorageUri.fsPath) {
    try {
      const launcher = materializeStableMcpLauncher(context);
      if (stableMcpLauncherLayoutOk(launcher)) stableLauncher = launcher;
    } catch (err) {
      if (outputChannel) outputChannel.appendLine(`[mcp] stable launcher unavailable; Claude Code and VS Code MCP pin this generation: ${sanitizeErrorMessage(err)}`);
    }
  }
  let repaired = 0;
  for (const folder of folders) {
    const repoRoot = canonicalRepositoryRoot(folder.uri.fsPath);
    const python = findPythonCommand(repoRoot, { preflight: false });
    if (!python.command) {
      // NF-2026-02716: never write an unverified interpreter into a client config.
      if (outputChannel) outputChannel.appendLine(`[mcp] ${python.reason}; MCP client configs left untouched`);
      continue;
    }
    for (const spec of [
      { configPath: path.join(repoRoot, ".vscode", "mcp.json"), container: "servers", label: "VS Code/Copilot", vscodeVariables: true, launcherPath: stableLauncher },
      { configPath: path.join(repoRoot, ".mcp.json"), container: "mcpServers", label: "Claude Code", vscodeVariables: false, launcherPath: stableLauncher },
    ]) {
      let document = {};
      let corrupt = false;
      try {
        document = JSON.parse(fs.readFileSync(spec.configPath, "utf8"));
      } catch (err) {
        if (err && err.code !== "ENOENT") {
          corrupt = true;
          if (outputChannel) outputChannel.appendLine(`[mcp] ${spec.label} config is invalid/unreadable; repairing atomically`);
        }
      }
      const result = repairMcpConfigObject(document, spec.container, runtimeDir, repoRoot, python, { vscodeVariables: spec.vscodeVariables, launcherPath: spec.launcherPath });
      if (!result.changed && !corrupt) continue;
      // Refuse to persist a config a downstream consumer cannot use: a file
      // read outside VS Code must never carry an unexpanded VS Code variable
      // (NF-2026-00243). Log the named reason and skip rather than write a
      // command that names a token where a directory belongs.
      const consumable = assertMcpConfigConsumable(result.document, { vscodeVariables: spec.vscodeVariables });
      if (!consumable.ok) {
        if (outputChannel) outputChannel.appendLine(`[mcp] refused to register ${spec.label} MCP: ${consumable.reason}`);
        continue;
      }
      try {
        atomicWriteText(spec.configPath, `${JSON.stringify(result.document, null, 2)}\n`);
        repaired += 1;
      } catch (err) {
        if (outputChannel) outputChannel.appendLine(`[mcp] failed to register ${spec.label} MCP: ${sanitizeErrorMessage(err)}`);
      }
    }
  }
  if (repaired) {
    if (outputChannel) outputChannel.appendLine(`[mcp] repaired ${repaired} repository-local AIWorkHub MCP registration(s) to bundled runtime`);
  }
  return repaired;
}

function installedExtensionVersion() {
  return String((extensionContext && extensionContext.extension && extensionContext.extension.packageJSON && extensionContext.extension.packageJSON.version) || "0.3.0");
}

function getMcpClient(context) {
  const repo = getActiveRepositoryRoot(context || extensionContext);
  const root = repo.root;
  const displayLabel = repositoryLabel(vscode.workspace.workspaceFolders || [], repo.uriStr);
  const identity = { ...repo, label: displayLabel };
  if (!mcpClient || mcpClient.repositoryRoot !== root || mcpClient.repositoryIdentity.repoId !== identity.repoId) {
    let startupBarrier = null;
    disposeVscodeLmWorkerMcpClient();
    // NF-2026-02113: the manager-loop child is bound to the replaced
    // repository identity. Keeping it alive left a third server per window
    // serving the old repository; the next Start spawns a fresh one.
    // Covers identity changes that bypass selectRepositoryCommand (workspace
    // folder removal, active-editor repository change).
    const managerLoopShutdown = managerLoopMcpClient ? settleWithin(disposeManagerLoopMcpClient(), 3000) : null;
    if (mcpClient) {
      // getMcpClient() remains synchronous, but the replacement client's first
      // start is gated by this bounded shutdown. This prevents two Windows
      // Python process trees from opening the same repository during init.
      startupBarrier = mcpClient.stopDispatcherThenTerminate({
        restart: false,
        timeoutMs: 3000,
      });
    }
    if (managerLoopShutdown) {
      startupBarrier = Promise.all([startupBarrier, managerLoopShutdown]);
    }
    // One claim episode per repository identity: adopt the dashboard
    // process's when it is already bound here, so a view bound to either
    // client stays bound across both (ViewState.stillBoundTo).
    activeClaimEpisode = dashboardClientBoundTo(root, identity.repoId)
      ? dashboardProcessClient.claimEpisode
      : `episode_${crypto.randomBytes(12).toString("hex")}`;
    activeRepoIdentity = identity;
    activeRepoLabel = displayLabel;
    // Manifest identity is enough to persist routing ownership. The Python
    // child remains the sole authority for DB/storage readiness, but waiting
    // for a dashboard snapshot here would leave callbacks unbound during
    // startup -- exactly when the dispatcher needs this window identity.
    if (REPO_ID_RE.test(identity.repoId)) {
      try {
        refreshCoordinatorRouteOwnership(identity);
      } catch (err) {
        if (outputChannel) {
          outputChannel.appendLine(`[routing] initial ownership publish deferred: ${sanitizeErrorMessage(err)}`);
        }
      }
    }
    mcpClient = new McpStdioClient(root, outputChannel, identity, activeClaimEpisode);
    mcpClient.startupBarrier = startupBarrier;
  } else {
    activeRepoIdentity = identity;
    activeRepoLabel = displayLabel;
  }
  if (vscodeLmProviderBridgeReady()) resolveVscodeLmProviderBridgeReadiness();
  return mcpClient;
}

// ── NF-2026-02287: the dashboard-only process lifecycle ───────────────────
// One DashboardProcessClient per repository identity. It is created lazily by
// the first dashboard call, so the child spawns when a dashboard surface is
// shown; it stops when every surface is disposed or none has been visible
// for DASHBOARD_PROCESS_HIDDEN_STOP_MS, and the next shown surface's first
// call respawns it.
let dashboardProcessClient = null;
const openDashboardViews = new Set();
const visibleDashboardViews = new Set();
let dashboardHiddenStopTimer = null;

function dashboardClientBoundTo(root, repoId) {
  return Boolean(
    dashboardProcessClient
    && dashboardProcessClient.repositoryRoot === root
    && dashboardProcessClient.repositoryIdentity.repoId === repoId,
  );
}

function getDashboardClient(context) {
  const repo = getActiveRepositoryRoot(context || extensionContext);
  const displayLabel = repositoryLabel(vscode.workspace.workspaceFolders || [], repo.uriStr);
  const identity = { ...repo, label: displayLabel };
  if (!dashboardClientBoundTo(repo.root, identity.repoId)) {
    if (dashboardProcessClient) dashboardProcessClient.dispose();
    // Share the routing child's claim episode when it already serves this
    // exact identity; otherwise mint the identity's episode here and the
    // routing child adopts it when it rebinds (see getMcpClient).
    if (!(mcpClient && mcpClient.repositoryRoot === repo.root && mcpClient.repositoryIdentity.repoId === identity.repoId)) {
      activeClaimEpisode = `episode_${crypto.randomBytes(12).toString("hex")}`;
    } else {
      activeClaimEpisode = mcpClient.claimEpisode || activeClaimEpisode;
    }
    dashboardProcessClient = new DashboardProcessClient(repo.root, outputChannel, identity, activeClaimEpisode);
  }
  activeRepoIdentity = identity;
  activeRepoLabel = displayLabel;
  return dashboardProcessClient;
}

function disposeDashboardProcessClient() {
  if (dashboardHiddenStopTimer) {
    clearTimeout(dashboardHiddenStopTimer);
    dashboardHiddenStopTimer = null;
  }
  const client = dashboardProcessClient;
  dashboardProcessClient = null;
  if (client) client.dispose();
}

function armDashboardHiddenStop() {
  if (dashboardHiddenStopTimer || visibleDashboardViews.size > 0) return;
  dashboardHiddenStopTimer = setTimeout(() => {
    dashboardHiddenStopTimer = null;
    if (visibleDashboardViews.size === 0 && dashboardProcessClient) {
      dashboardProcessClient.stop("dashboard_process_hidden");
    }
  }, DASHBOARD_PROCESS_HIDDEN_STOP_MS);
  if (typeof dashboardHiddenStopTimer.unref === "function") dashboardHiddenStopTimer.unref();
}

function noteDashboardViewVisibility(view, visible) {
  openDashboardViews.add(view);
  if (visible) {
    visibleDashboardViews.add(view);
    if (dashboardHiddenStopTimer) {
      clearTimeout(dashboardHiddenStopTimer);
      dashboardHiddenStopTimer = null;
    }
    return;
  }
  visibleDashboardViews.delete(view);
  armDashboardHiddenStop();
}

function noteDashboardViewDisposed(view) {
  openDashboardViews.delete(view);
  visibleDashboardViews.delete(view);
  if (openDashboardViews.size > 0) {
    armDashboardHiddenStop();
    return;
  }
  if (dashboardHiddenStopTimer) {
    clearTimeout(dashboardHiddenStopTimer);
    dashboardHiddenStopTimer = null;
  }
  if (dashboardProcessClient) dashboardProcessClient.stop("dashboard_process_disposed");
}

// Routing/dispatcher duty only: after a dashboard paint, keep this window's
// MCP child and its dispatcher/Source Graph services converging, as the first
// dashboard snapshot always triggered. No dashboard tool is sent to it.
function convergeRoutingServicesInBackground() {
  if (!extensionContext) return undefined;
  return runBackgroundTask("routing service convergence", async () => {
    const client = getMcpClient();
    await client.ensureStarted();
    return client._convergeBackgroundServices();
  });
}

let vscodeLmWorkerMcpClient = null;

// Worker writes are explicit, but launch stays closed. Every private call still
// requires the server's launched-task/active-claim/adapter/scope/HMAC checks.
// Source Graph and prepare/apply must share this process-local target cache.
// Dashboard/Manager dialog closure does not end a canonical worker's lifetime.
function getVscodeLmWorkerMcpClient(dashboardClient) {
  if (!vscodeLmWorkerMcpClient) {
    vscodeLmWorkerMcpClient = new McpStdioClient(
      dashboardClient.repositoryRoot, outputChannel,
      dashboardClient.repositoryIdentity, dashboardClient.claimEpisode,
      { grantWorkerBridgeWrites: true },
    );
  }
  return vscodeLmWorkerMcpClient;
}

function disposeVscodeLmWorkerMcpClient() {
  const client = vscodeLmWorkerMcpClient;
  vscodeLmWorkerMcpClient = null;
  // This child owns no dispatcher/daemon service; stop only its process.
  if (client) client.stop({ restart: false });
}

let managerLoopMcpClient = null;
// The manager loop is the one caller in this extension explicitly allowed to
// write and launch: the owner opted in by clicking Start in the Manager
// dialog. It gets its own child -- bound to the same repository identity and
// claim episode the routing child resolved -- so every other dashboard
// message keeps talking to a child that can do neither. Only the managerLoop*
// handlers (resolveManagerLoopReadClient and runManagerLoopAction) ever call
// this; everything else keeps using getMcpClient().
function getManagerLoopMcpClient() {
  const dashboardClient = getMcpClient();
  // The identity moved under a live child: rebuild one bound to the current identity.
  retireMovedManagerLoopMcpClient(dashboardClient);
  if (!managerLoopMcpClient) {
    managerLoopMcpClient = new McpStdioClient(
      dashboardClient.repositoryRoot,
      outputChannel,
      dashboardClient.repositoryIdentity,
      dashboardClient.claimEpisode,
      { grantManagerLoopGates: true },
    );
  }
  return managerLoopMcpClient;
}

// A gated child bound to an identity the routing child no longer serves is
// retired; the reference is cleared synchronously, so the caller sees none.
function retireMovedManagerLoopMcpClient(dashboardClient) {
  if (
    managerLoopMcpClient && (
      managerLoopMcpClient.repositoryRoot !== dashboardClient.repositoryRoot ||
      managerLoopMcpClient.repositoryIdentity.repoId !== dashboardClient.repositoryIdentity.repoId ||
      managerLoopMcpClient.repositoryIdentity.uriStr !== dashboardClient.repositoryIdentity.uriStr ||
      managerLoopMcpClient.claimEpisode !== dashboardClient.claimEpisode
    )
  ) {
    disposeManagerLoopMcpClient();
  }
}

async function disposeManagerLoopMcpClient() {
  if (!managerLoopMcpClient) {
    return;
  }
  const client = managerLoopMcpClient;
  managerLoopMcpClient = null;
  try {
    // Like the worker child, this child owns no dispatcher or Source Graph
    // service: the routing child does. Stop only its own process -- never
    // dispatcher_stop/source_graph_stop on the repository's services.
    client.stop({ restart: false });
  } catch (_err) {
    // Best-effort shutdown -- the reference above is already cleared.
  }
}

/** Push the active repository label into a Webview without exposing the
 *  host-absolute path. Called on initial connect and after every repo switch.
 */
function pushRepositoryInfo(view, repoInfo) {
  const info = repoInfo || activeRepoIdentity || {};
  view.postMessage({
    type: OUTBOUND_TYPES.repositoryInfo,
    label: info.label || activeRepoLabel,
    repoId: info.repoId || "unavailable",
    repoName: info.repoName || info.label || activeRepoLabel,
    storageReady: Boolean(info.storageReady),
    storageStatus: info.storageStatus || "unknown",
    windowId: WINDOW_SCOPE_ID,
    claimEpisode: activeClaimEpisode,
    extensionVersion: installedExtensionVersion(),
    expectedMcpVersion: EXPECTED_MCP_PACKAGE_VERSION,
  });
}

function pushCoordinatorTargets(view) {
  try {
    const repoInfo = activeRepoIdentity || getActiveRepositoryRoot(extensionContext);
    view.postMessage({ type: OUTBOUND_TYPES.coordinatorTargets, payload: sanitizeWebviewPayload(readCoordinatorTargets(repoInfo)) });
  } catch (err) {
    view.postMessage({ type: OUTBOUND_TYPES.error, message: sanitizeErrorMessage(err) });
  }
}

// B893: `reloadRequired` is retained in the payload shape for backward
// compatibility but is NEVER set true anymore -- this extension must never
// instruct a manual window/extension-host reload. A mismatch that cannot be
// repaired within the bounded budget is reported as `degraded` with a
// readable `reason` instead.
function runtimeStatusPayload({ runtimeVersion, degraded, repaired, repairAttempted, reason, attempts, maxAttempts }) {
  return {
    extensionVersion: installedExtensionVersion(),
    expectedMcpVersion: EXPECTED_MCP_PACKAGE_VERSION,
    runtimeVersion: runtimeVersion || "unavailable",
    reloadRequired: false,
    degraded: Boolean(degraded),
    repaired: Boolean(repaired),
    repairAttempted: Boolean(repairAttempted),
    reason: reason || "ok",
    attempts: Number(attempts || 0),
    maxAttempts: Number(maxAttempts || MCP_MAX_RUNTIME_REPAIR_ATTEMPTS),
  };
}

// One bounded tools/list + health round trip against `client`. Never mutates
// client state; callers decide what to do with the result.
async function checkRuntimeHealth(client) {
  // Activation intentionally starts MCP without blocking the extension host.
  // `initialized` flips true immediately after the MCP initialize exchange,
  // while the version/capability preflight is still completing under the
  // shared startup promise. Always join that promise first: otherwise the
  // dashboard can issue a second tools/list + health pair in the narrow gap,
  // race background service convergence, and restart a perfectly healthy
  // child as a false mismatch.
  await client.ensureStarted();
  // _handshake() establishes this exact evidence before ensureStarted()
  // resolves. It is valid only for the currently-owned live child and is
  // cleared on every stop/exit/restart. Reusing it prevents runtimeInfo from
  // racing the deliberately background-only dispatcher/indexer convergence
  // calls and opening a false mismatch recovery circuit on a healthy child.
  if (client.running && client.initialized && client.runtimePreflight) {
    return {
      matches: Boolean(client.runtimePreflight.matches),
      missing: [...client.runtimePreflight.missing],
      runtimeVersion: client.runtimePreflight.runtimeVersion,
    };
  }
  const tools = await client.listTools();
  const names = new Set(tools.map((tool) => String((tool && tool.name) || "")));
  const missing = EXPECTED_DASHBOARD_TOOL_NAMES.filter((name) => !names.has(name));
  let health = null;
  try {
    health = await client.callTool(DASHBOARD_TOOLS.health, {});
  } catch (_err) {
    health = null;
  }
  const runtimeVersion = String((health && (health.server_version || health.version || health.package_version)) || "unavailable");
  return { matches: missing.length === 0 && runtimeVersion === EXPECTED_MCP_PACKAGE_VERSION, missing, runtimeVersion };
}

// B893: the reloadless runtime-repair path. A detected version/capability
// mismatch is fixed by restarting ONLY this window's own repo-bound MCP
// child (client.attemptRuntimeRepair) -- bounded, never a different
// repository, never a manual reload instruction -- and, on success, the
// already-open dashboard reconnects on its own via an immediate pushSnapshot
// (no user action required). A repair that fails or exhausts its bounded
// budget surfaces a readable `degraded`/`reason` pair instead of silently
// attaching another repository or looping forever.
async function pushRuntimeInfo(view) {
  let client;
  try {
    client = getMcpClient();
  } catch (err) {
    view.postMessage({
      type: OUTBOUND_TYPES.runtimeInfo,
      payload: runtimeStatusPayload({ degraded: true, reason: sanitizeErrorMessage(err) }),
    });
    return;
  }

  let status;
  let healthError = "";
  try {
    status = await checkRuntimeHealth(client);
  } catch (err) {
    healthError = sanitizeErrorMessage(err);
    status = { matches: false, missing: [], runtimeVersion: "unavailable" };
  }

  if (status.matches) {
    client.runtimeRepairAttempts = 0;
    client.runtimeRepairBlockedReason = "";
    view.postMessage({
      type: OUTBOUND_TYPES.runtimeInfo,
      payload: runtimeStatusPayload({ runtimeVersion: status.runtimeVersion }),
    });
    return;
  }

  const mismatchReason = healthError
    ? `mcp_health_check_failed:${healthError}`
    : status.missing.length
      ? "mcp_capability_mismatch"
      : "mcp_version_mismatch";
  const repair = await client.attemptRuntimeRepair(mismatchReason);
  if (!repair.repaired) {
    view.postMessage({
      type: OUTBOUND_TYPES.runtimeInfo,
      payload: runtimeStatusPayload({
        runtimeVersion: status.runtimeVersion,
        degraded: true,
        repairAttempted: repair.attempted,
        // NF-2026-02716: an exhausted budget still names python_not_found.
        reason: repair.attempted
          ? `runtime_repair_failed: ${repair.reason}`
          : (healthError.startsWith(PYTHON_NOT_FOUND) ? `${repair.reason}:${healthError}` : repair.reason),
        attempts: client.runtimeRepairAttempts,
        maxAttempts: MCP_MAX_RUNTIME_REPAIR_ATTEMPTS,
      }),
    });
    return;
  }

  let recheck;
  try {
    recheck = await checkRuntimeHealth(client);
  } catch (err) {
    recheck = { matches: false, missing: [], runtimeVersion: "unavailable" };
  }
  if (!recheck.matches) {
    view.postMessage({
      type: OUTBOUND_TYPES.runtimeInfo,
      payload: runtimeStatusPayload({
        runtimeVersion: recheck.runtimeVersion,
        degraded: true,
        repairAttempted: true,
        reason: recheck.missing.length ? "mcp_capability_mismatch_after_repair" : "mcp_version_mismatch_after_repair",
      }),
    });
    return;
  }

  client.runtimeRepairAttempts = 0;
  client.runtimeRepairBlockedReason = "";
  view.postMessage({
    type: OUTBOUND_TYPES.runtimeInfo,
    payload: runtimeStatusPayload({ runtimeVersion: recheck.runtimeVersion, repaired: true, repairAttempted: true }),
  });
  // The dashboard tab reconnects on its own -- no manual retry/refresh/
  // reload needed after a successful bounded repair. pushSnapshot never
  // rejects (its own errors surface as an "offline" message), so this is
  // safe to await directly.
  await pushSnapshot(view);
}

function readConfiguredRefreshIntervalMs() {
  const configured = Number(
    vscode.workspace.getConfiguration(EXT_ID).get("refreshIntervalMs", DEFAULT_REFRESH_INTERVAL_MS)
  );
  return ALLOWED_REFRESH_INTERVALS_MS.has(configured) ? configured : DEFAULT_REFRESH_INTERVAL_MS;
}

function sanitizeErrorMessage(err) {
  // Every message reaching here is one of this module's own literal Error
  // strings (mcp_not_running / mcp_request_timeout / no_workspace_folder /
  // mcp_child_exited ...) -- never raw child stdout/stderr, never an
  // environment value or filesystem path. A string argument is an already
  // sanitized reason code and passes through unchanged; any other string
  // could carry free text, so it collapses to one fixed literal.
  if (typeof err === "string" && err) {
    return /^[A-Za-z0-9_.:=-]+$/.test(err)
      ? err.slice(0, 200)
      : "mcp_error_reason_unsafe";
  }
  return String((err && err.message) || "mcp_unavailable").slice(0, 200);
}

function runBackgroundTask(label, operation) {
  return Promise.resolve().then(operation).catch((err) => {
    if (outputChannel) {
      outputChannel.appendLine(`[extension] ${label} failed: ${sanitizeErrorMessage(err)}`);
    }
  });
}

// Host-owned per-webview poll state. Polling lives here (not in the
// Webview's own timers) so visibility -- a host-side fact -- is what starts
// and stops it; a hidden panel's timer is always cleared, never left
// running in a backgrounded script context.
class ViewState {
  constructor(postMessage) {
    this.postMessage = postMessage;
    this.autoRefresh = true;
    this.refreshIntervalMs = readConfiguredRefreshIntervalMs();
    this.timer = null;
    this.visible = true;
    this.repoUriStr = "";
    this.repoId = "";
    this.claimEpisode = "";
    this.snapshotRequestSeq = 0;
    // Coalesce refresh ticks while one repository snapshot is in flight.
    // A slow first snapshot must still be allowed to render; previously each
    // timer tick advanced snapshotRequestSeq, making every eventual response
    // look stale and leaving the Webview on "Connecting" forever.
    this.snapshotInFlight = null;
    this.snapshotRefreshQueued = false;
    // The bounded summary only exists to paint an empty Webview quickly.
    // Once this view holds a full snapshot for its repository, building the
    // summary again on every refresh is pure overhead (NF-2026-00633).
    this.fullSnapshotPainted = false;
    // Last full payload plus its per-section digests, bound to one client: the
    // base a delta refresh merges into (NF-2026-01731). One entry per view.
    this.snapshotDeltaCache = null;
    // The one full snapshot request of this view still in the reader (on
    // time or awaiting its late reply); refreshes join it (NF-2026-02323).
    this.fullSnapshotFlight = null;
    // Cursor into the system-log ring: the Webview is sent only entries newer
    // than this, never the whole list. Epoch -1 forces a full first send.
    this.systemLogCursor = 0;
    this.systemLogEpoch = -1;
    // Per-slice digests of what this view's Webview holds (NF-2026-02966). Null
    // means it holds nothing, so the next snapshot post carries every slice.
    this.postedSliceDigests = null;
  }

  // The Webview reloaded, rebound or may have been discarded: forget its slices
  // and let the next post replace everything, system log included.
  resetPostedSlices() {
    this.postedSliceDigests = null;
    this.systemLogEpoch = -1;
  }

  bindClient(client) {
    if (
      this.repoUriStr !== client.repositoryIdentity.uriStr ||
      this.repoId !== client.repositoryIdentity.repoId
    ) {
      this.fullSnapshotPainted = false;
      this.snapshotDeltaCache = null;
      this.postedSliceDigests = null;
      this.systemLogCursor = 0;
      this.systemLogEpoch = -1;
    }
    this.repoUriStr = client.repositoryIdentity.uriStr;
    this.repoId = client.repositoryIdentity.repoId;
    this.claimEpisode = client.claimEpisode;
  }

  stillBoundTo(client) {
    return (
      client &&
      this.repoUriStr === client.repositoryIdentity.uriStr &&
      this.repoId === client.repositoryIdentity.repoId &&
      this.claimEpisode === client.claimEpisode
    );
  }

  reschedule() {
    if (this.timer) {
      clearInterval(this.timer);
      this.timer = null;
    }
    // NF-2026-02629: the one fixed-interval host timer that only feeds the
    // dashboard view, so it is cleared while the view is hidden and
    // setVisible(true) re-arms it. Left unchanged because they also serve
    // workers or callbacks: the window route renewal, startup route
    // convergence, dispatcher watchdog, stable runtime lease heartbeat, host
    // stall probe, VS Code LM bridge poll/heartbeat/cancel and hub mail
    // request timers.
    if (!this.visible || !this.autoRefresh) {
      return;
    }
    this.timer = setInterval(() => {
      pushSnapshot(this).catch(() => {});
    }, this.refreshIntervalMs);
  }

  setVisible(visible) {
    this.visible = visible;
    // A visibility change may follow a discarded Webview: re-post every slice.
    this.resetPostedSlices();
    // Host-side visibility also owns the dashboard process lifetime.
    noteDashboardViewVisibility(this, Boolean(visible));
    this.reschedule();
  }

  dispose() {
    if (this.timer) {
      clearInterval(this.timer);
    }
    this.timer = null;
    noteDashboardViewDisposed(this);
    // A surface closing or hiding never ends the manager loop: the running
    // turn and the callback wake consumer live in its gated child. Only a
    // successful Close, a repository switch or deactivate dispose it.
  }
}

function pushSnapshot(view) {
  if (view.snapshotInFlight) {
    view.snapshotRefreshQueued = true;
    return view.snapshotInFlight;
  }
  view.snapshotRefreshQueued = false;
  const inFlight = pushSnapshotOnce(view).finally(() => {
    if (view.snapshotInFlight === inFlight) {
      view.snapshotInFlight = null;
    }
    if (view.snapshotRefreshQueued && view.visible) {
      view.snapshotRefreshQueued = false;
      return pushSnapshot(view);
    }
  });
  view.snapshotInFlight = inFlight;
  return inFlight;
}

function refreshCoordinatorRouteBeforeSnapshot() {
  if (!activeRepoIdentity) return;
  try {
    refreshCoordinatorRouteOwnership(activeRepoIdentity);
  } catch (err) {
    // Routing publication is callback metadata, not dashboard read authority.
    // Windows can transiently reject renameSync while another process has the
    // JSON open; the repo-bound MCP snapshot must still reach the Webview.
    if (outputChannel) {
      outputChannel.appendLine(
        `[routing] snapshot route refresh deferred: ${sanitizeErrorMessage(err)}`,
      );
    }
  }
}

// ── Dashboard snapshot delta channel (NF-2026-01731). An idle refresh used to
// ship the whole ~479 KB full snapshot over the one serialized stdio pipe that
// every manager/worker MCP call queues behind. A view holding a full payload
// sends one sha256 per top-level section as `previous: { section_digests }`;
// the server answers with only the changed sections plus its digest map, and
// any digest miss or merge error falls back to one plain full request. Only a
// version-converged runtime (runtimePreflight.matches) -- the server this
// extension ships with -- is asked for a delta.
const SNAPSHOT_SECTION_DIGESTS_FIELD = "section_digests";
const SNAPSHOT_DELTA_MODE = "delta";

function isPlainSnapshotObject(value) {
  return Boolean(value) && typeof value === "object" && !Array.isArray(value);
}

// Canonical JSON identical to dashboard_mcp_app._snapshot_section_digest:
// sorted keys, no whitespace, non-ASCII verbatim, hashed as UTF-8.
function canonicalSnapshotJson(value) {
  if (Array.isArray(value)) return `[${value.map((item) => canonicalSnapshotJson(item)).join(",")}]`;
  if (isPlainSnapshotObject(value)) {
    const fields = Object.keys(value).sort()
      .map((key) => `${JSON.stringify(key)}:${canonicalSnapshotJson(value[key])}`);
    return `{${fields.join(",")}}`;
  }
  const encoded = JSON.stringify(value);
  return encoded === undefined ? "null" : encoded;
}

function snapshotSectionDigest(value) {
  return crypto.createHash("sha256").update(canonicalSnapshotJson(value), "utf8").digest("hex");
}

function snapshotSectionDigests(payload) {
  const digests = {};
  for (const key of Object.keys(payload)) digests[key] = snapshotSectionDigest(payload[key]);
  return digests;
}

function clientSpeaksSnapshotDelta(client) {
  return Boolean(client && client.runtimePreflight && client.runtimePreflight.matches === true);
}

function rememberFullSnapshot(view, client, payload, digests) {
  view.snapshotDeltaCache = clientSpeaksSnapshotDelta(client)
    && isPlainSnapshotObject(payload) && payload.snapshot_mode === "full"
    ? { client, claimEpisode: client.claimEpisode, payload, digests: digests || snapshotSectionDigests(payload) }
    : null;
}

// Rebuild the full payload from a delta reply; throws on any digest miss.
function mergeSnapshotDelta(cache, delta) {
  const serverDigests = delta[SNAPSHOT_SECTION_DIGESTS_FIELD];
  const changed = delta.changed_sections;
  if (!isPlainSnapshotObject(serverDigests) || !isPlainSnapshotObject(changed)) {
    throw new Error("snapshot_delta_malformed");
  }
  const hasOwn = (object, key) => Object.prototype.hasOwnProperty.call(object, key);
  const payload = {};
  const digests = {};
  for (const [key, digest] of Object.entries(serverDigests)) {
    if (hasOwn(changed, key)) {
      payload[key] = changed[key];
      digests[key] = snapshotSectionDigest(changed[key]);
    } else if (hasOwn(cache.payload, key) && cache.digests[key] === digest) {
      payload[key] = cache.payload[key];
      digests[key] = digest;
    } else {
      throw new Error("snapshot_delta_digest_miss");
    }
  }
  if (Object.keys(changed).some((key) => !hasOwn(serverDigests, key)) || payload.snapshot_mode !== "full") {
    throw new Error("snapshot_delta_malformed");
  }
  return { payload, digests };
}

// NF-2026-02323: a dashboard request that missed its soft budget stays pending
// in the reader; its timeout error carries err.lateReply, which settles with
// the reply or with the reason the request was abandoned (hard cap, stop).
function lateSnapshotReply(err) {
  return err && err.lateReply && typeof err.lateReply.then === "function"
    && isSnapshotTimeoutReason(sanitizeErrorMessage(err))
    ? err.lateReply
    : null;
}

// Finish one snapshot reply with `finish`, on time or late: a timed-out
// request's late reply goes through the same continuation (delta merge,
// rememberFullSnapshot) before anyone paints it.
function finishFullSnapshotReply(request, finish) {
  return request.then(finish, (err) => {
    const lateReply = lateSnapshotReply(err);
    if (lateReply) {
      const finished = lateReply.then(finish)
        .catch((lateErr) => lateSnapshotReply(lateErr) || Promise.reject(lateErr));
      finished.catch(() => {});
      err.lateReply = finished;
    }
    throw err;
  });
}

// One full-shape snapshot read: a delta against this view's last full payload
// when the runtime speaks it, else -- and after any delta miss -- a plain full call.
async function requestFullSnapshot(view, client, timeoutMs) {
  const plainFull = async () => finishFullSnapshotReply(
    client.callTool(DASHBOARD_TOOLS.snapshot, { full: true }, timeoutMs),
    (payload) => {
      rememberFullSnapshot(view, client, payload);
      return payload;
    },
  );
  const cache = view.snapshotDeltaCache;
  if (
    !cache || cache.client !== client || cache.claimEpisode !== client.claimEpisode
    || !clientSpeaksSnapshotDelta(client)
  ) {
    return plainFull();
  }
  return finishFullSnapshotReply(
    client.callTool(
      DASHBOARD_TOOLS.snapshot,
      { full: true, previous: { [SNAPSHOT_SECTION_DIGESTS_FIELD]: cache.digests } },
      timeoutMs,
    ),
    (reply) => {
      if (!isPlainSnapshotObject(reply) || reply.snapshot_mode !== SNAPSHOT_DELTA_MODE) {
        rememberFullSnapshot(view, client, reply);
        return reply;
      }
      try {
        const merged = mergeSnapshotDelta(cache, reply);
        rememberFullSnapshot(view, client, merged.payload, merged.digests);
        debugTrace("snapshot.delta.merged", { changed_sections: Object.keys(reply.changed_sections).length });
        return merged.payload;
      } catch (err) {
        view.snapshotDeltaCache = null;
        debugTrace("snapshot.delta.fallback", { reason: sanitizeErrorMessage(err) });
        return plainFull();
      }
    },
  );
}

// NF-2026-02323: at most one full snapshot request per view and client is in
// the reader at a time. While one is in flight -- on time, or past its budget
// and awaiting its late reply -- a further refresh/poll joins it instead of
// writing another frame, so a slow reader never accumulates stacked requests.
async function callFullSnapshot(view, client, timeoutMs) {
  const flight = view.fullSnapshotFlight;
  if (flight && flight.client === client) {
    debugTrace("snapshot.full.joined", { late: flight.late });
    return flight.request;
  }
  const entry = { client, late: false, request: null };
  const release = () => {
    if (view.fullSnapshotFlight === entry) view.fullSnapshotFlight = null;
  };
  entry.request = requestFullSnapshot(view, client, timeoutMs).then(
    (payload) => {
      release();
      return payload;
    },
    (err) => {
      const lateReply = lateSnapshotReply(err);
      if (lateReply) {
        entry.late = true;
        lateReply.then(release, release);
      } else {
        release();
      }
      throw err;
    },
  );
  view.fullSnapshotFlight = entry;
  return entry.request;
}

// Owner escalation notice (host).
// NF-2026-02910: owner_escalations and wake_path ride on
// snapshot.callback_delivery -- the dispatcher_health payload every full
// snapshot already carries -- so no poll, timer or extra call reads them. A
// new record raises one warning; several new records in one refresh fold
// into one. Notified identities persist in workspaceState, so a window reload
// never repeats a notice. The set only grows (bounded): a missing field or a
// failed check never makes an old record new again.
const OWNER_ESCALATION_STATE_KEY = "aiworkhub.ownerEscalationsNotified";
const OWNER_ESCALATION_NOTIFIED_MAX = 256;
const OWNER_ESCALATION_NAMED_MAX = 3;
const OWNER_ESCALATION_ACTION = "Open Dashboard";
const ownerEscalationsNotified = new Set();

function ownerEscalationId(record) {
  const id = String((record && record.escalation_id) || "");
  if (id) return id.slice(0, 128);
  const taskId = String((record && record.task_id) || "");
  if (!taskId) return "";
  return [taskId, record.state, record.request_id].map((part) => String(part || "")).join("|").slice(0, 512);
}

function ownerEscalationRecords(payload) {
  const delivery = payload && payload.callback_delivery;
  const records = delivery && typeof delivery === "object" ? delivery.owner_escalations : null;
  if (!Array.isArray(records)) return [];
  return records.filter((record) => record && typeof record === "object" && ownerEscalationId(record));
}

function ownerEscalationTitles(payload) {
  const titles = new Map();
  const groups = payload && payload.tasks && typeof payload.tasks === "object" ? payload.tasks : {};
  for (const rows of Object.values(groups)) {
    if (!Array.isArray(rows)) continue;
    for (const row of rows) {
      const taskId = String((row && row.task_id) || "");
      const title = String((row && row.title) || "").trim();
      if (taskId && title && !titles.has(taskId)) titles.set(taskId, title);
    }
  }
  return titles;
}

function notifyOwnerEscalations(payload, memento = extensionContext && extensionContext.workspaceState) {
  const records = ownerEscalationRecords(payload);
  if (!records.length) return "";
  const stored = memento && typeof memento.get === "function" ? memento.get(OWNER_ESCALATION_STATE_KEY) : null;
  for (const id of Array.isArray(stored) ? stored : []) ownerEscalationsNotified.add(String(id));
  const fresh = records.filter((record) => !ownerEscalationsNotified.has(ownerEscalationId(record)));
  if (!fresh.length) return "";
  // Remember before the notice is awaited: the panel and the sidebar paint
  // the same refresh, and the second paint must find these ids already seen.
  for (const record of fresh) ownerEscalationsNotified.add(ownerEscalationId(record));
  while (ownerEscalationsNotified.size > OWNER_ESCALATION_NOTIFIED_MAX) {
    ownerEscalationsNotified.delete(ownerEscalationsNotified.values().next().value);
  }
  if (memento && typeof memento.update === "function") {
    Promise.resolve(memento.update(OWNER_ESCALATION_STATE_KEY, [...ownerEscalationsNotified])).catch((err) => {
      debugTrace("owner_escalation.persist.error", debugErrorFields(err));
    });
  }
  const titles = ownerEscalationTitles(payload);
  const named = fresh.slice(0, OWNER_ESCALATION_NAMED_MAX).map((record) => {
    const taskId = String(record.task_id || "");
    return `"${hubMailDisplayText(titles.get(taskId) || taskId, 80)}" (${hubMailDisplayText(record.state, 40)})`;
  });
  const more = fresh.length > named.length ? ` and ${fresh.length - named.length} more` : "";
  const lead = fresh.length === 1 ? "1 card waits" : `${fresh.length} cards wait`;
  const message = `AIWorkHub: ${lead} without a manager decision: ${named.join(", ")}${more}.`;
  Promise.resolve(vscode.window.showWarningMessage(message, OWNER_ESCALATION_ACTION)).then((choice) => {
    if (choice === OWNER_ESCALATION_ACTION) return vscode.commands.executeCommand(`${EXT_ID}.openDashboard`);
    return undefined;
  }).catch((err) => debugTrace("owner_escalation.notice.error", debugErrorFields(err)));
  return message;
}
// End owner escalation notice.

// NF-2026-02966: per-slice posting. A snapshot is posted slice by slice: the
// Webview holds the last posted slices, a push carries only the top-level
// slices whose digest differs from what this view last posted (plus the names
// of slices that disappeared), and the first post of a view -- after a
// reload, a repository rebind or a visibility change -- carries every slice.
// Unchanged slices are neither sanitized nor posted. The system-log fields are
// a per-view cursor delta rather than server content: they are posted whenever
// they carry news and omitted while the cursor is idle.
const SYSTEM_LOG_SLICE_KEYS = new Set(["system_logs", "system_log_since", "system_log_cursor"]);
let snapshotSliceSanitizeObserver = null;

// Test seam: called once with the slice name for every slice sanitized.
function setSnapshotSliceSanitizeObserver(observer) {
  snapshotSliceSanitizeObserver = typeof observer === "function" ? observer : null;
}

function sanitizeSnapshotSlice(key, value) {
  if (snapshotSliceSanitizeObserver) snapshotSliceSanitizeObserver(key);
  return sanitizeWebviewPayload(value);
}

function planSnapshotPost(view, payload) {
  const logFields = systemLogSnapshot(view);
  const slices = { ...payload, ...logFields, ...runtimeRetentionSnapshotFields() };
  const previous = view.postedSliceDigests;
  // The delta channel already hashed this exact payload object; reuse it.
  const cache = view.snapshotDeltaCache;
  const known = cache && cache.payload === payload ? cache.digests : null;
  const logsIdle = Boolean(previous)
    && Array.isArray(logFields.system_logs) && logFields.system_logs.length === 0
    && logFields.system_log_since === logFields.system_log_cursor;
  const hasOwn = (object, key) => Object.prototype.hasOwnProperty.call(object, key);
  const digests = {};
  const changed = {};
  for (const key of Object.keys(slices)) {
    if (SYSTEM_LOG_SLICE_KEYS.has(key)) {
      if (!logsIdle) changed[key] = sanitizeSnapshotSlice(key, slices[key]);
      continue;
    }
    const digest = known && hasOwn(known, key) && slices[key] === payload[key]
      ? known[key]
      : snapshotSectionDigest(slices[key]);
    digests[key] = digest;
    if (!previous || previous[key] !== digest) changed[key] = sanitizeSnapshotSlice(key, slices[key]);
  }
  const removed = previous ? Object.keys(previous).filter((key) => !hasOwn(digests, key)) : [];
  return { slice_mode: previous ? "delta" : "full", payload: changed, removed_slices: removed, digests };
}

// One full-snapshot paint shared by pushSnapshotOnce, pushSnapshotNoRetry and
// the late reply of either, on time or late. It posts only while the view is
// still bound to `client` and the request is the latest one. `authoritative`
// applies to an on-time reply only; a late reply never forces it. Returns true
// when posted. Background services never start from here (NF-2026-02966).
function paintFullSnapshot(view, client, payload, options) {
  const { requestSeq, authoritative = false } = options;
  if (!payload || !view.stillBoundTo(client)) return false;
  if (!authoritative && requestSeq !== view.snapshotRequestSeq) return false;
  const post = planSnapshotPost(view, payload);
  view.postMessage({
    type: OUTBOUND_TYPES.snapshot,
    slice_mode: post.slice_mode,
    payload: post.payload,
    removed_slices: post.removed_slices,
  });
  view.postedSliceDigests = post.digests;
  view.fullSnapshotPainted = true;
  noteDashboardSnapshotPainted(client);
  markDashboardFirstConnect(client, "snapshot_posted");
  try {
    notifyOwnerEscalations(payload);
  } catch (err) {
    debugTrace("owner_escalation.notice.error", debugErrorFields(err));
  }
  return true;
}

// NF-2026-02349: follow a timed-out request's late reply in the background, the
// same way pushSnapshotOnce awaits it, without holding up the caller.
// NF-2026-02966: the one paint that follows a late first reply converges the
// routing services once; options.convergeBackgroundServices === false opts out.
function paintLateSnapshotReply(view, client, err, requestSeq, options = {}) {
  const lateReply = lateSnapshotReply(err);
  if (!lateReply) return;
  lateReply.then(
    (payload) => {
      debugTrace("snapshot.late.received", { request_seq: requestSeq });
      // A late reply always obeys the latest-request rule: any newer request joined the same flight and paints it itself.
      if (paintFullSnapshot(view, client, payload, { requestSeq }) && options.convergeBackgroundServices !== false) {
        convergeBackgroundServicesOnce(client);
      }
    },
  ).catch((lateErr) => debugTrace("snapshot.late.error", { request_seq: requestSeq, ...debugErrorFields(lateErr) }));
}

// NF-2026-02966: ensure_started for the routing services (dispatcher, source
// graph) runs from this one timer, never from a snapshot push. A tick does
// work only once a dashboard snapshot has painted, so the first snapshot still
// owns the serialized transport; the converge call coalesces while one runs.
// NF-2026-03133: the delay is 15 s after a tick that was not healthy or did
// nothing and doubles to BACKGROUND_SERVICES_MAX_INTERVAL_MS after consecutive
// healthy ticks; a newly painted client starts over at 15 s.
const BACKGROUND_CONVERGENCE_INTERVAL_MS = 15000;
let backgroundConvergenceClient = null;

function noteDashboardSnapshotPainted(client) {
  if (client !== backgroundConvergenceClient) backgroundConvergenceTimer.reset();
  backgroundConvergenceClient = client;
}

// One converge call on `client`; a throw or rejection is traced, never raised.
// `settle`, when given, receives true only for a converge call that resolved to
// true (both services replied ok); false for anything else.
function convergeBackgroundServicesOnce(client, settle) {
  if (!client || typeof client._convergeBackgroundServices !== "function") return false;
  const done = (healthy) => {
    if (typeof settle === "function") settle(healthy === true);
  };
  try {
    const pending = client._convergeBackgroundServices();
    if (pending && typeof pending.then === "function") {
      pending.then(done, (err) => {
        debugTrace("background.convergence.error", debugErrorFields(err));
        done(false);
      });
    } else {
      done(false);
    }
  } catch (err) {
    debugTrace("background.convergence.error", debugErrorFields(err));
    done(false);
  }
  return true;
}

function runBackgroundConvergenceTick() {
  return convergeBackgroundServicesOnce(backgroundConvergenceClient);
}

// The timer's tick: resolves to whether both services answered healthy.
function runBackgroundConvergenceTimerTick() {
  return new Promise((resolve) => {
    if (!convergeBackgroundServicesOnce(backgroundConvergenceClient, resolve)) resolve(false);
  });
}

const backgroundConvergenceTimer = createRearmingTimer(
  runBackgroundConvergenceTimerTick,
  BACKGROUND_CONVERGENCE_INTERVAL_MS,
  BACKGROUND_SERVICES_MAX_INTERVAL_MS,
);

function startBackgroundConvergenceTimer() {
  backgroundConvergenceTimer.start();
}

function stopBackgroundConvergenceTimer() {
  backgroundConvergenceTimer.stop();
  backgroundConvergenceClient = null;
}

async function pushSnapshotOnce(view) {
  // The optional second argument is test-only dependency injection. Keep the
  // public host call shape stable: production always resolves the repo-bound
  // dashboard process through getDashboardClient() -- never the MCP child.
  const options = arguments.length > 1 && arguments[1] ? arguments[1] : {};
  const requestSeq = ++view.snapshotRequestSeq;
  let lastError = null;
  debugTrace("snapshot.begin", { request_seq: requestSeq });
  const client = options.client || getDashboardClient();
  view.bindClient(client);
  const snapshotRecovery = {
    category: "snapshot",
    reason: "",
    attempts: 0,
    maxAttempts: MCP_SNAPSHOT_RECOVERY_ATTEMPTS,
    open: false,
  };
  // Render the bounded summary first. The full snapshot intentionally joins
  // many repository-local observability sources; making the Webview wait for
  // that aggregation left every card blank for 20-30 seconds even though the
  // summary is normally available in about two seconds. After the first full
  // paint the Webview already shows every card, so a refresh asks only for the
  // full snapshot instead of building both on each poll (NF-2026-00633).
  // A summary queued behind an in-flight full snapshot on the single-threaded
  // reader would only answer after it, so that refresh joins the full one.
  const fullSnapshotInFlight = Boolean(view.fullSnapshotFlight && view.fullSnapshotFlight.client === client);
  if (!view.fullSnapshotPainted && !fullSnapshotInFlight) {
    try {
      const summaryPayload = await client.callTool(
        DASHBOARD_TOOLS.snapshot,
        { full: false },
        MCP_REQUEST_TIMEOUT_MS,
      );
      if (summaryPayload && view.stillBoundTo(client) && requestSeq === view.snapshotRequestSeq) {
        view.postMessage({
          type: OUTBOUND_TYPES.snapshotSummary,
          payload: sanitizeWebviewPayload({
            ...summaryPayload,
            ...systemLogViewFields(view),
            ...runtimeRetentionSnapshotFields(),
          }),
        });
        debugTrace("snapshot.summary.posted", { request_seq: requestSeq });
      }
    } catch (err) {
      // Summary failure does not hide a full snapshot that may still succeed.
      // Keep the existing bounded full-snapshot recovery classification below.
      debugTrace("snapshot.summary.error", {
        request_seq: requestSeq,
        ...debugErrorFields(err),
      });
    }
  }
  let payload = null;
  let received = false;
  let paintedFromLateReply = false;
  let attempt = 0;
  for (; attempt < MCP_SNAPSHOT_RECOVERY_ATTEMPTS; attempt += 1) {
    if (attempt > 0) {
      if (client.recovery.open) break;
      await new Promise((resolve) => setTimeout(resolve, MCP_RECOVERY_BACKOFF_MS[attempt - 1]));
    }
    try {
      debugTrace("snapshot.attempt.begin", { request_seq: requestSeq, attempt: attempt + 1 });
      refreshCoordinatorRouteBeforeSnapshot();
      payload = await callFullSnapshot(view, client, MCP_DASHBOARD_SNAPSHOT_TIMEOUT_MS);
      received = true;
      break;
    } catch (err) {
      debugTrace("snapshot.attempt.error", {
        request_seq: requestSeq,
        attempt: attempt + 1,
        ...debugErrorFields(err),
      });
      lastError = err;
      // A dashboard read timing out does not prove that the shared MCP child
      // or any model route is corrupt.  Keep snapshot degradation local to
      // the Webview; only child/runtime lifecycle failures may open the global
      // MCP recovery circuit.
      snapshotRecovery.reason = sanitizeErrorMessage(err);
      snapshotRecovery.attempts = attempt + 1;
      snapshotRecovery.open = attempt + 1 >= MCP_SNAPSHOT_RECOVERY_ATTEMPTS;
      // A single slow aggregation is not connection-loss evidence.  Avoid an
      // immediate retry storm on the same serialized transport and preserve
      // the last truthful snapshot in the Webview.
      if (isSnapshotTimeoutReason(snapshotRecovery.reason)) break;
    }
  }
  if (!received) {
    if (requestSeq === view.snapshotRequestSeq) {
      const delayed = isSnapshotTimeoutReason(snapshotRecovery.reason);
      view.postMessage({
        type: delayed ? OUTBOUND_TYPES.snapshotDelayed : OUTBOUND_TYPES.offline,
        reason: sanitizeErrorMessage(lastError),
        recovery: snapshotRecovery,
      });
    }
    debugTrace(
      isSnapshotTimeoutReason(snapshotRecovery.reason) ? "snapshot.delayed" : "snapshot.offline",
      { request_seq: requestSeq, ...debugErrorFields(lastError) },
    );
    // NF-2026-02323: the timed-out request is still pending in the reader. Its
    // late reply is painted below exactly like an on-time one, which replaces
    // the banner; a request abandoned at the hard cap or by a stop leaves the
    // banner for the next refresh/Retry.
    const lateReply = lateSnapshotReply(lastError);
    if (!lateReply) return;
    try {
      payload = await lateReply;
    } catch (err) {
      debugTrace("snapshot.late.error", { request_seq: requestSeq, ...debugErrorFields(err) });
      return;
    }
    debugTrace("snapshot.late.received", { request_seq: requestSeq });
    paintedFromLateReply = true;
  }
  debugTrace("snapshot.payload.received", {
    request_seq: requestSeq,
    attempt: attempt + 1,
    payload_present: Boolean(payload),
  });
  if (paintFullSnapshot(view, client, payload, { requestSeq })) {
    // NF-2026-02966: an on-time paint never starts background services (their
    // own timer does); only the late first paint converges them, once.
    if (paintedFromLateReply) convergeBackgroundServicesOnce(client);
    debugTrace("snapshot.posted", { request_seq: requestSeq, attempt: attempt + 1 });
  } else if (!payload && requestSeq === view.snapshotRequestSeq) {
    view.postMessage({ type: OUTBOUND_TYPES.error, message: "snapshot_unavailable" });
  }
}

async function pushSnapshotNoRetry(view, options = {}) {
  const requestSeq = ++view.snapshotRequestSeq;
  const authoritative = options.authoritative === true;
  let client = null;
  try {
    client = options.client || getDashboardClient();
    view.bindClient(client);
    refreshCoordinatorRouteBeforeSnapshot();
    const payload = await callFullSnapshot(view, client, MCP_DASHBOARD_SNAPSHOT_TIMEOUT_MS);
    // NF-2026-02966: painting never starts background services; they run from
    // their own timer once a snapshot has painted.
    if (paintFullSnapshot(view, client, payload, { requestSeq, authoritative })) {
      return { posted: true, payload };
    } else if (!payload && (authoritative || requestSeq === view.snapshotRequestSeq)) {
      view.postMessage({ type: OUTBOUND_TYPES.error, message: "snapshot_unavailable" });
    }
  } catch (err) {
    if (authoritative || requestSeq === view.snapshotRequestSeq) {
      const reason = sanitizeErrorMessage(err);
      view.postMessage({
        type: isSnapshotTimeoutReason(reason) ? OUTBOUND_TYPES.snapshotDelayed : OUTBOUND_TYPES.offline,
        reason,
      });
    }
    // NF-2026-02349: the timed-out request is still pending in the reader. Its
    // late reply paints in the background; this call has already returned.
    if (client) paintLateSnapshotReply(view, client, err, requestSeq, options);
  }
  return { posted: false, payload: null };
}

async function pushTaskDetail(view, taskId) {
  // Every path must answer the webview's selectTask with a taskDetail message;
  // otherwise applyTaskDetail never clears the Loading state (NF-2026-02272).
  const replyFailed = (error) => view.postMessage({
    type: OUTBOUND_TYPES.taskDetail,
    payload: { ok: false, task_id: taskId, error },
  });
  try {
    const client = getDashboardClient();
    view.bindClient(client);
    const payload = await client.callTool(
      DASHBOARD_TOOLS.taskDetail,
      { task_id: taskId },
      TASK_DETAIL_REQUEST_TIMEOUT_MS,
    );
    if (view.stillBoundTo(client)) {
      view.postMessage({ type: OUTBOUND_TYPES.taskDetail, payload: sanitizeWebviewPayload(payload) });
    } else {
      replyFailed("task_detail_client_rebound");
    }
  } catch (err) {
    replyFailed(sanitizeErrorMessage(err));
  }
}

// Bounded, single-task Live Output read. Calls the ONE read-only MCP tool
// aiworkhub_dashboard_task_live_output for exactly the selected taskId --
// never a dashboard-wide fan-out across other tasks. cursor is forwarded
// unchanged so a repeat call only requests bytes new since the last one; the
// server (aiworkhub.process_launcher.read_live_output_for_task) already
// strips ANSI/control sequences, redacts long token-like runs, and
// HTML-escapes before this ever reaches the Webview. The Webview-side
// renderer for this message (media/app.js: timelineEventFromObject /
// claudeStreamContentBlockDelta) formats each structured provider event --
// including recognizing a Claude CLI stream_event/content_block_delta whose
// delta.type is "signature_delta" as internal protocol metadata that is
// never shown -- this function and its message-contract entries
// (ALLOWED_INBOUND_MESSAGE_TYPES, OUTBOUND_TYPES.liveOutput,
// DASHBOARD_TOOLS.liveOutput) are only the host-side half of the wiring.
async function pushLiveOutput(view, taskId, cursor) {
  try {
    const client = getDashboardClient();
    view.bindClient(client);
    const payload = await client.callTool(DASHBOARD_TOOLS.liveOutput, {
      task_id: taskId,
      cursor: Number.isFinite(cursor) && cursor >= 0 ? cursor : 0,
    });
    if (view.stillBoundTo(client)) {
      view.postMessage({ type: OUTBOUND_TYPES.liveOutput, payload: sanitizeLiveOutputPayload(payload) });
    }
  } catch (err) {
    view.postMessage({ type: OUTBOUND_TYPES.error, message: sanitizeErrorMessage(err) });
  }
}

async function pushMemory(view) {
  try {
    const client = getDashboardClient();
    view.bindClient(client);
    const payload = await client.callTool(DASHBOARD_TOOLS.memory, { limit: 200 });
    if (view.stillBoundTo(client)) {
      view.postMessage({ type: OUTBOUND_TYPES.memory, payload: sanitizeWebviewPayload(payload) });
    }
  } catch (err) {
    view.postMessage({ type: OUTBOUND_TYPES.error, message: sanitizeErrorMessage(err) });
  }
}

async function pushSessions(view) {
  try {
    const client = getDashboardClient();
    view.bindClient(client);
    const payload = await client.callTool(DASHBOARD_TOOLS.sessions, { limit: 200 });
    if (view.stillBoundTo(client)) {
      view.postMessage({ type: OUTBOUND_TYPES.sessions, payload: sanitizeWebviewPayload(payload) });
    }
  } catch (err) {
    view.postMessage({ type: OUTBOUND_TYPES.error, message: sanitizeErrorMessage(err) });
  }
}

async function pushKb(view) {
  try {
    const client = getDashboardClient();
    view.bindClient(client);
    const payload = await client.callTool(DASHBOARD_TOOLS.kb, { limit: 200 });
    if (view.stillBoundTo(client)) {
      view.postMessage({ type: OUTBOUND_TYPES.kb, payload: sanitizeWebviewPayload(payload) });
    }
  } catch (err) {
    view.postMessage({ type: OUTBOUND_TYPES.error, message: sanitizeErrorMessage(err) });
  }
}

async function pushNeedfixList(view, filters = {}) {
  try {
    const client = getDashboardClient();
    view.bindClient(client);
    const payload = await client.callTool(NEEDFIX_TOOLS.list, {
      status: String(filters.status || "").slice(0, 40) || null,
      kind: String(filters.kind || "").slice(0, 60) || null,
      severity: String(filters.severity || "").slice(0, 24) || null,
      include_archived: Boolean(filters.includeArchived),
      limit: 200,
      offset: 0,
    });
    if (view.stillBoundTo(client)) {
      view.postMessage({ type: OUTBOUND_TYPES.needfix, payload: sanitizeWebviewPayload(payload) });
    }
  } catch (err) {
    view.postMessage({
      type: OUTBOUND_TYPES.needfix,
      payload: { ok: false, error: sanitizeErrorMessage(err), entries: [] },
    });
  }
}

async function pushNeedfixDetail(view, needfixId) {
  try {
    const client = getDashboardClient();
    view.bindClient(client);
    const payload = await client.callTool(NEEDFIX_TOOLS.detail, {
      needfix_id: needfixId,
      event_limit: 50,
    });
    if (view.stillBoundTo(client)) {
      view.postMessage({ type: OUTBOUND_TYPES.needfixDetail, payload: sanitizeWebviewPayload(payload) });
    }
  } catch (err) {
    view.postMessage({
      type: OUTBOUND_TYPES.needfixDetail,
      payload: { ok: false, error: sanitizeErrorMessage(err) },
    });
  }
}

async function pushRoadmapList(view, filters = {}, outboundType = OUTBOUND_TYPES.roadmap, correlation = null) {
  try {
    const client = getDashboardClient();
    view.bindClient(client);
    const payload = await client.callTool(ROADMAP_TOOLS.list, {
      status: String(filters.status || "").slice(0, 40) || null,
      include_archived: Boolean(filters.includeArchived),
      limit: 200,
      offset: 0,
    });
    if (view.stillBoundTo(client)) {
      view.postMessage({ type: outboundType, correlation, payload: sanitizeWebviewPayload(payload) });
    }
  } catch (err) {
    view.postMessage({
      type: outboundType,
      correlation,
      payload: { ok: false, error: sanitizeErrorMessage(err), entries: [] },
    });
  }
}

async function pushRoadmapDetail(view, roadmapId, outboundType = OUTBOUND_TYPES.roadmapDetail, correlation = null) {
  try {
    const client = getDashboardClient();
    view.bindClient(client);
    const payload = await client.callTool(ROADMAP_TOOLS.detail, {
      roadmap_id: roadmapId,
      event_limit: 50,
    });
    if (view.stillBoundTo(client)) {
      view.postMessage({ type: outboundType, correlation, payload: sanitizeWebviewPayload(payload) });
    }
  } catch (err) {
    view.postMessage({
      type: outboundType,
      correlation,
      payload: { ok: false, error: sanitizeErrorMessage(err) },
    });
  }
}

async function pushHubMail(view, filters = {}) {
  try {
    const client = getDashboardClient();
    view.bindClient(client);
    const payload = await client.callTool(HUB_MAIL_TOOLS.list, {
      limit: 50,
      include_archived: Boolean(filters.includeArchived),
    });
    if (view.stillBoundTo(client)) {
      view.postMessage({ type: OUTBOUND_TYPES.hubMail, payload: sanitizeWebviewPayload(payload) });
    }
  } catch (err) {
    view.postMessage({
      type: OUTBOUND_TYPES.hubMail,
      payload: { ok: false, error: sanitizeErrorMessage(err), mails: [], peers: [] },
    });
  }
}

async function pushHubMailDetail(view, messageId) {
  try {
    const client = getDashboardClient();
    view.bindClient(client);
    const payload = await client.callTool(HUB_MAIL_TOOLS.detail, { message_id: messageId });
    if (view.stillBoundTo(client)) {
      view.postMessage({ type: OUTBOUND_TYPES.hubMailDetail, payload: sanitizeWebviewPayload(payload) });
    }
  } catch (err) {
    view.postMessage({
      type: OUTBOUND_TYPES.hubMailDetail,
      payload: { ok: false, error: sanitizeErrorMessage(err) },
    });
  }
}

function postHubMailAction(view, action, payload) {
  view.postMessage({ type: OUTBOUND_TYPES.hubMailAction, action, payload });
}

async function runHubMailAction(view, action, args) {
  const tool = HUB_MAIL_TOOLS[action];
  if (!tool) return;
  try {
    const client = getDashboardClient();
    view.bindClient(client);
    const payload = await client.callTool(tool, args);
    if (!view.stillBoundTo(client)) return;
    postHubMailAction(view, action, sanitizeWebviewPayload(payload));
    // A confirmed peers write changes the machines and the pending requests.
    if (action === "peers" && args.confirm === true && args.action !== "discover" && payload && payload.ok === true) {
      await pushHubMail(view, {});
      await runHubMailAction(view, "peers", { action: "requests" });
    }
  } catch (err) {
    postHubMailAction(view, action, { ok: false, action: args.action, error: sanitizeErrorMessage(err) });
  }
}

const HUB_MAIL_REQUEST_POLL_MS = 15000;
const HUB_MAIL_NOTIFIED_MAX = 64;
const hubMailNotifiedRequests = new Set();
let hubMailRequestPollBusy = false;

function hubMailDisplayText(value, limit) {
  return String(value || "").replace(/[\u0000-\u001f\u007f]/g, " ").trim().slice(0, limit) || "unnamed";
}

async function notifyHubMailRequest(request) {
  const requestId = String(request.request_id || "");
  const label = hubMailDisplayText(request.machine_label, 40);
  const address = hubMailDisplayText(request.address, 80);
  const choice = await vscode.window.showInformationMessage(
    `WorkHub Mail: "${label}" at ${address} wants to pair. Accept only if it shows the code ${hubMailDisplayText(request.sas, 8)}.`,
    "Accept",
    "Reject",
  );
  if (choice !== "Accept" && choice !== "Reject") return;
  try {
    const result = await getDashboardClient().callTool(HUB_MAIL_TOOLS.peers, {
      action: choice.toLowerCase(),
      request_id: requestId,
      confirm: true,
    });
    armDashboardHiddenStop();
    const failure = result && result.ok === true ? "" : String((result && result.error) || "unavailable");
    if (failure) {
      vscode.window.showWarningMessage(`WorkHub Mail: ${choice.toLowerCase()} failed: ${hubMailDisplayText(failure, 120)}`);
    } else {
      vscode.window.showInformationMessage(choice === "Accept" ? `WorkHub Mail: paired with "${label}".` : `WorkHub Mail: request from "${label}" rejected.`);
      const openView = (panel && panel.__aiworkhubViewState) || (sidebarView && sidebarView.__aiworkhubViewState) || null;
      if (openView) {
        await pushHubMail(openView, {});
        await runHubMailAction(openView, "peers", { action: "requests" });
      }
    }
  } catch (err) {
    vscode.window.showWarningMessage(`WorkHub Mail: ${choice.toLowerCase()} failed: ${sanitizeErrorMessage(err)}`);
  }
}

async function pollHubMailRequests() {
  // Polls through the dashboard process only while it is already running:
  // the background watcher never spawns it and never falls back to MCP.
  const client = dashboardProcessClient;
  if (hubMailRequestPollBusy || !client || !client.running) return;
  hubMailRequestPollBusy = true;
  try {
    const payload = await client.callTool(HUB_MAIL_TOOLS.peers, { action: "requests" });
    // A failed poll says nothing about which requests are still pending; keep the notified set.
    if (!payload || payload.ok !== true) return;
    const requests = Array.isArray(payload.requests) ? payload.requests : [];
    const incomingIds = new Set(
      requests
        .filter((request) => request && request.direction === "incoming")
        .map((request) => String(request.request_id || "")),
    );
    for (const notifiedId of [...hubMailNotifiedRequests]) {
      if (!incomingIds.has(notifiedId)) hubMailNotifiedRequests.delete(notifiedId);
    }
    for (const request of requests) {
      const requestId = String((request && request.request_id) || "");
      if (!request || request.direction !== "incoming" || !request.sas || !MESSAGE_ID_RE.test(requestId)) continue;
      if (hubMailNotifiedRequests.has(requestId)) continue;
      if (hubMailNotifiedRequests.size >= HUB_MAIL_NOTIFIED_MAX) {
        hubMailNotifiedRequests.delete(hubMailNotifiedRequests.values().next().value);
      }
      hubMailNotifiedRequests.add(requestId);
      notifyHubMailRequest(request).catch((err) => debugTrace("hub_mail.request_notify.error", { reason: sanitizeErrorMessage(err) }));
    }
  } catch (err) {
    debugTrace("hub_mail.request_poll.error", { reason: sanitizeErrorMessage(err) });
  } finally {
    hubMailRequestPollBusy = false;
  }
}

function startHubMailRequestWatcher() {
  const timer = setInterval(() => { void pollHubMailRequests(); }, HUB_MAIL_REQUEST_POLL_MS);
  if (typeof timer.unref === "function") timer.unref();
  return { dispose: () => clearInterval(timer) };
}

async function runNeedfixAction(view, action, args) {
  const tool = NEEDFIX_TOOLS[action];
  if (!tool) return;
  try {
    const client = getDashboardClient();
    view.bindClient(client);
    const payload = await client.callTool(tool, args);
    if (!view.stillBoundTo(client)) return;
    view.postMessage({
      type: OUTBOUND_TYPES.needfixAction,
      action,
      payload: sanitizeWebviewPayload(payload),
    });
    if (payload && payload.ok === true) {
      // Preview is read-only and the Webview must retain its exact receipt
      // until the user explicitly confirms task creation. A detail refresh
      // here would erase that preview before the confirmation click.
      if (action === "convertPreview") return;
      await pushSnapshotNoRetry(view, { client, authoritative: true });
      await pushNeedfixList(view, {});
      const needfixId = String(args.needfix_id || (payload.item && payload.item.id) || "");
      if (NEEDFIX_ID_RE.test(needfixId) && action !== "purge") {
        await pushNeedfixDetail(view, needfixId);
      }
    }
  } catch (err) {
    view.postMessage({
      type: OUTBOUND_TYPES.needfixAction,
      action,
      payload: { ok: false, error: sanitizeErrorMessage(err) },
    });
  }
}

const NEEDFIX_REASON_ACTIONS = new Set(["triage", "defer", "reject", "resolve", "resolve_verified", "archive", "purge"]);

// Returns null when the owner cancels, else the host-collected reason and
// canonical duplicate parent. Only the exact modal label confirms.
async function confirmNeedfixRequest(action, needfixId) {
  let reason = "";
  let duplicateParentId = "";
  if (NEEDFIX_REASON_ACTIONS.has(action)) {
    const entered = await vscode.window.showInputBox({ prompt: `${action} reason`, ignoreFocusOut: true });
    if (entered === undefined) return null;
    reason = String(entered).trim();
    if ((action === "reject" || action === "purge") && !reason) return null;
  }
  if (action === "duplicate") {
    const entered = await vscode.window.showInputBox({ prompt: "Canonical NeedFix ID", ignoreFocusOut: true });
    if (entered === undefined) return null;
    duplicateParentId = String(entered).trim();
    if (!NEEDFIX_ID_RE.test(duplicateParentId)) return null;
  }
  const commit = action === "convertCommit";
  const text = commit ? `Create a task from ${needfixId}? This does not launch a worker.` : `Confirm ${action} for ${needfixId}?`;
  const label = commit ? "Create task" : action.charAt(0).toUpperCase() + action.slice(1).replace(/_/g, " ");
  const choice = await vscode.window.showWarningMessage(text, { modal: true }, label);
  return choice === label ? { reason, duplicateParentId } : null;
}

// send_queue, partial and running live only in the gated child's memory, so
// status and events read from it whenever it exists. The read-only routing
// child answers only while no gated child exists: before the first Start,
// after a successful Close, or once the identity moved -- a moved child is
// retired, never rebuilt for a poll, so a read never spawns a write+launch-
// capable child.
function resolveManagerLoopReadClient() {
  const routingClient = getMcpClient();
  retireMovedManagerLoopMcpClient(routingClient);
  return managerLoopMcpClient || routingClient;
}

// A null or non-object tool result (extractToolResult found no readable
// payload) is a named failure, never a silent empty success.
function managerLoopReplyPayload(payload) {
  if (!payload || typeof payload !== "object" || Array.isArray(payload)) {
    return { ok: false, error: "manager_loop_reply_unreadable" };
  }
  return sanitizeWebviewPayload(payload);
}

async function pushManagerLoopStatus(view) {
  try {
    const client = resolveManagerLoopReadClient();
    view.bindClient(client);
    const payload = await client.callTool(MANAGER_LOOP_TOOLS.status, {});
    if (view.stillBoundTo(client)) {
      view.postMessage({ type: OUTBOUND_TYPES.managerLoopStatus, payload: managerLoopReplyPayload(payload) });
    } else {
      view.postMessage({ type: OUTBOUND_TYPES.managerLoopStatus, payload: { ok: false, error: "manager_reply_superseded" } });
    }
  } catch (err) {
    view.postMessage({ type: OUTBOUND_TYPES.managerLoopStatus, payload: { ok: false, error: sanitizeErrorMessage(err) } });
  }
}

async function pushManagerLoopEvents(view, sessionId, afterSeq) {
  try {
    const client = resolveManagerLoopReadClient();
    view.bindClient(client);
    const payload = await client.callTool(MANAGER_LOOP_TOOLS.events, { session_id: sessionId, after_seq: afterSeq });
    if (view.stillBoundTo(client)) {
      view.postMessage({ type: OUTBOUND_TYPES.managerLoopEvents, payload: { ...managerLoopReplyPayload(payload), session_id: sessionId } });
    } else {
      view.postMessage({ type: OUTBOUND_TYPES.managerLoopEvents, payload: { ok: false, error: "manager_reply_superseded", session_id: sessionId } });
    }
  } catch (err) {
    view.postMessage({ type: OUTBOUND_TYPES.managerLoopEvents, payload: { ok: false, error: sanitizeErrorMessage(err), session_id: sessionId } });
  }
}

// Every aiworkhub_manager_loop_* tool answers {ok, ...}. The tool's OWN reply
// is forwarded (send queues behind a running turn; a refusal carries its
// reason code), and a status refresh follows so the panel's session/running
// state comes from one authoritative source. Every action gets exactly one
// final reply: manager_reply_superseded when the view moved to another child,
// manager_loop_outcome_unknown when the host stopped waiting first.
async function runManagerLoopAction(view, action, args) {
  const tool = MANAGER_LOOP_TOOLS[action];
  if (!tool) {
    view.postMessage({ type: OUTBOUND_TYPES.managerLoopAction, action, payload: { ok: false, error: "invalid_manager_loop_action" } });
    return;
  }
  let client = null;
  try {
    client = getManagerLoopMcpClient();
    view.bindClient(client);
    const payload = managerLoopReplyPayload(await client.callTool(tool, args, MANAGER_LOOP_ACTION_TIMEOUT_MS));
    if (view.stillBoundTo(client)) {
      view.postMessage({ type: OUTBOUND_TYPES.managerLoopAction, action, payload });
      await pushManagerLoopStatus(view);
    } else {
      view.postMessage({ type: OUTBOUND_TYPES.managerLoopAction, action, payload: { ok: false, error: "manager_reply_superseded" } });
    }
    if (action === "close" && payload.ok === true && managerLoopMcpClient === client) {
      // Only a successful Close ends the session: tear down this exact
      // write+launch-capable child. A refused Close keeps the turn alive.
      await disposeManagerLoopMcpClient();
    }
  } catch (err) {
    if (client && (managerLoopMcpClient !== client || !view.stillBoundTo(client))) {
      // The view moved on: a repository switch retired this child and its
      // stop() failed the pending request with mcp_stopped. That is the same
      // one final superseded reply, never a plain failure.
      view.postMessage({ type: OUTBOUND_TYPES.managerLoopAction, action, payload: { ok: false, error: "manager_reply_superseded" } });
      return;
    }
    if (err && err.message === "mcp_request_timeout") {
      // The server may still finish this action: never report a plain
      // failure the panel would answer with a duplicate resend.
      view.postMessage({ type: OUTBOUND_TYPES.managerLoopAction, action, payload: { ok: false, error: "manager_loop_outcome_unknown" } });
      await pushManagerLoopStatus(view);
      return;
    }
    view.postMessage({
      type: OUTBOUND_TYPES.managerLoopAction,
      action,
      payload: { ok: false, error: sanitizeErrorMessage(err) },
    });
  }
}

async function pushSettings(view) {
  try {
    const options = arguments.length > 1 && arguments[1] ? arguments[1] : {};
    const client = options.client || getDashboardClient();
    view.bindClient(client);
    // NF-2026-00811 cold-start ordering: an immediate requestSettings must
    // never overtake the initial full snapshot. The repo-bound preflight
    // snapshot that fills the dashboard also owns the bounded OpenCode
    // identities served here, so reuse the existing snapshotInFlight
    // transport primitive: let any in-flight snapshot settle first, then
    // call the dashboard settings tool exactly once. When nothing is in
    // flight the established snapshot already covers this call, so
    // unrelated dashboard actions are never serialized behind this wait
    // and no second `opencode models` probe is introduced.
    if (view.snapshotInFlight) {
      await view.snapshotInFlight.catch(() => {});
    }
    const payload = await client.callTool(DASHBOARD_TOOLS.settings, {});
    if (view.stillBoundTo(client)) {
      // The advisor choice is the bound repository's own claude_advisor.json
      // (NF-2026-01075) and the exchange block its own exchange client.json
      // (NF-2026-02935), the token reduced to token_stored -- both read after the
      // client above bound this window's repository, never a VS Code setting.
      const withAdvisor = payload && typeof payload === "object" && !Array.isArray(payload)
        ? {
          ...payload,
          claude_advisor: { model: claudeAdvisorRepositoryModel(activeRepoIdentity), options: [...CLAUDE_ADVISOR_MODELS] },
          // NF-2026-03005: the repository's own timeouts.json, defaults when unset.
          timeouts: readTimeoutSettings(activeRepoIdentity),
        }
        : payload;
      // The exchange url and label are the user's own editable values, so they
      // skip the host-path redaction: a path-like label would otherwise come back
      // from the next Save as "<redacted-host-path>". The block holds no token.
      const sanitized = sanitizeWebviewPayload(withAdvisor);
      // NF-2026-02953: the workspace checkout row reads the same bound repository's
      // project.json after the client bound, and holds only fixed enum values.
      const outbound = sanitized && typeof sanitized === "object" && !Array.isArray(sanitized)
        ? {
          ...sanitized,
          exchange: exchangeDashboardSettings(activeRepoIdentity),
          workspace_checkout: checkoutDashboardSettings(activeRepoIdentity),
          // NF-2026-03156: the repository's own manager_chat.json, read after the client bound.
          manager_chat: readManagerChatSettings(activeRepoIdentity),
        }
        : sanitized;
      view.postMessage({ type: OUTBOUND_TYPES.settings, payload: outbound });
    }
  } catch (err) {
    view.postMessage({ type: OUTBOUND_TYPES.error, message: sanitizeErrorMessage(err) });
  }
}

/** Dashboard Settings → the bound repository's claude_advisor.json, the
 * per-project advisor choice (NF-2026-01075). It never calls
 * configuration.update: the user-global VS Code setting turned the advisor on
 * in every open project, and .vscode/settings.json is committed to a public
 * repository. Same B850 guard and atomicWriteJson writer as the seed: nothing
 * bound, or an uninitialized repository, is refused, never bootstrapped.
 * `options` is forwarded to pushSettings (options.client binds a test client). */
async function updateClaudeAdvisorModel(view, model, options = {}) {
  if (typeof model !== "string" || !CLAUDE_ADVISOR_MODELS.includes(model)) {
    view.postMessage({ type: OUTBOUND_TYPES.error, message: "invalid_claude_advisor_update" });
    return;
  }
  const file = claudeAdvisorSettingFile(activeRepoIdentity);
  const failure = file ? writeClaudeAdvisorSettingFile(file, model) : "repository_uninitialized";
  if (failure !== null) {
    view.postMessage({ type: OUTBOUND_TYPES.error, message: `claude_advisor_update_failed: ${failure}` });
    await pushSettings(view, options);
    return;
  }
  await pushSettings(view, options);
  view.postMessage({ type: OUTBOUND_TYPES.notification, message: `Claude advisor set to ${model} for this repository` });
}

/** Dashboard Settings → the bound repository's timeouts.json (NF-2026-03005):
 * the reviewer-launch owner ceiling and the declared-check validation timeout,
 * in whole seconds within the range the Python reader accepts. Anything else,
 * a non-integer included, is refused as invalid_timeout_settings_update before
 * any file is touched; nothing bound or an uninitialized repository is refused
 * as repository_uninitialized (B850), never bootstrapped. `options` is
 * forwarded to pushSettings (options.client binds a test client). */
async function updateTimeoutSettings(view, reviewerLaunchSeconds, validationSeconds, options = {}) {
  if (!validTimeoutSeconds(reviewerLaunchSeconds) || !validTimeoutSeconds(validationSeconds)) {
    view.postMessage({ type: OUTBOUND_TYPES.error, message: "invalid_timeout_settings_update" });
    return;
  }
  const file = timeoutSettingFile(activeRepoIdentity);
  const failure = file
    ? writeTimeoutSettingFile(file, {
      reviewer_launch_seconds: reviewerLaunchSeconds,
      validation_seconds: validationSeconds,
    })
    : "repository_uninitialized";
  if (failure !== null) {
    view.postMessage({ type: OUTBOUND_TYPES.error, message: `timeout_settings_update_failed: ${failure}` });
    await pushSettings(view, options);
    return;
  }
  await pushSettings(view, options);
  view.postMessage({ type: OUTBOUND_TYPES.notification, message: "Timeouts saved for this repository" });
}

/** Dashboard Settings → the bound repository's manager_chat.json (NF-2026-03156):
 * the Manager Chat session and day spend limits (dollars) and the token
 * threshold that rotates a session. An empty value removes its key (no limit /
 * the built-in threshold); anything outside the range the Python reader
 * accepts, and a value that is not a number, is refused as
 * invalid_manager_chat_settings_update, naming the field and its bound, before
 * any file is touched. Nothing bound or an uninitialized repository is refused
 * as repository_uninitialized (B850), never bootstrapped. `options` is
 * forwarded to pushSettings (options.client binds a test client). */
async function updateManagerChatSettings(view, sessionLimit, dayLimit, rotateAt, options = {}) {
  const parsed = parseManagerChatSettingsUpdate({
    session_limit_usd: sessionLimit,
    day_limit_usd: dayLimit,
    rotate_at_tokens: rotateAt,
  });
  if (parsed.error) {
    view.postMessage({ type: OUTBOUND_TYPES.error, message: `invalid_manager_chat_settings_update: ${parsed.error}` });
    return;
  }
  const root = initializedRepositoryRoot(activeRepoIdentity);
  const result = root ? writeManagerChatSettings(root, parsed.values) : "repository_uninitialized";
  if (!MANAGER_CHAT_WRITE_OK.includes(result)) {
    view.postMessage({ type: OUTBOUND_TYPES.error, message: `manager_chat_settings_update_failed: ${result}` });
    await pushSettings(view, options);
    return;
  }
  await pushSettings(view, options);
  view.postMessage({ type: OUTBOUND_TYPES.notification, message: "Manager Chat budget saved for this repository" });
}

/** Dashboard Settings → the bound repository's exchange settings (NF-2026-02935):
 * never configuration.update, never SecretStorage. The url must be "" (the
 * exchange off) or an address the Python client accepts (exchangeUrlUsable), the
 * label at most 64 characters with no control character (exchangeLabelValid) and
 * `shared` a boolean; anything else, a non-string url or label or a non-boolean
 * `shared` included, is refused as invalid_exchange_settings_update before any file
 * is touched. Ticked, the url goes to this computer's file and the repository keeps
 * label and the shared flag; unticked, the repository keeps its own url and label
 * (saveExchangeSettings). Nothing bound, or an uninitialized repository, is refused
 * as repository_uninitialized (B850), never bootstrapped. Every token, hub_id and
 * other key a file holds is kept. `options` is forwarded to pushSettings
 * (options.client binds a test client). */
async function updateExchangeSettings(view, serverUrl, label, shared, options = {}) {
  const url = typeof serverUrl === "string" ? serverUrl.trim() : null;
  const name = typeof label === "string" ? label.trim() : null;
  if (typeof shared !== "boolean" || url === null || (url !== "" && !exchangeUrlUsable(url)) || !exchangeLabelValid(name)) {
    view.postMessage({ type: OUTBOUND_TYPES.error, message: "invalid_exchange_settings_update" });
    return;
  }
  const root = initializedRepositoryRoot(activeRepoIdentity);
  const result = root ? saveExchangeSettings(root, url, name, shared) : "repository_uninitialized";
  debugTrace("exchange_client.settings_update", { result });
  if (!EXCHANGE_WRITE_OK.includes(result)) {
    view.postMessage({ type: OUTBOUND_TYPES.error, message: `exchange_settings_update_failed: ${result}` });
    await pushSettings(view, options);
    return;
  }
  await pushSettings(view, options);
  const scope = shared ? "for every repository on this computer that shares it" : "for this repository";
  view.postMessage({
    type: OUTBOUND_TYPES.notification,
    message: url ? `Exchange server saved ${scope}` : `Exchange turned off ${scope}`,
  });
}

/** Dashboard Settings → the bound repository's workspace checkout
 * (NF-2026-02953): worker_checkout and validation_checkout in its own
 * .aiworkhub/config/project.json, never configuration.update and never a system
 * folder. worker_checkout must be "" (the repository default: the key is
 * removed), "sparse" or "full"; validation_checkout "full" or "sparse"; anything
 * else, a non-string included, is refused as invalid_checkout_settings_update
 * before any file is touched. Nothing bound, or an uninitialized repository, is
 * refused as repository_uninitialized (B850), never bootstrapped; a project.json
 * that cannot be read is reported and left as it is. Every other key is kept.
 * `options` is forwarded to pushSettings (options.client binds a test client). */
async function updateCheckoutSettings(view, workerCheckout, validationCheckout, options = {}) {
  if (!WORKER_CHECKOUT_VALUES.includes(workerCheckout) || !VALIDATION_CHECKOUT_VALUES.includes(validationCheckout)) {
    view.postMessage({ type: OUTBOUND_TYPES.error, message: "invalid_checkout_settings_update" });
    return;
  }
  const root = initializedRepositoryRoot(activeRepoIdentity);
  const result = root
    ? writeCheckoutConfig(root, { worker_checkout: workerCheckout, validation_checkout: validationCheckout })
    : "repository_uninitialized";
  debugTrace("checkout_settings.update", { result });
  if (!CHECKOUT_WRITE_OK.includes(result)) {
    view.postMessage({ type: OUTBOUND_TYPES.error, message: `checkout_settings_update_failed: ${result}` });
    await pushSettings(view, options);
    return;
  }
  await pushSettings(view, options);
  view.postMessage({ type: OUTBOUND_TYPES.notification, message: "Workspace checkout saved for this repository" });
}

/** Dashboard "Set API key" (inbound exchangeSetToken): the masked
 * AIWorkHub: Set Exchange Server API Key prompt for the bound repository, then
 * the settings pushed again so "API key: stored/not stored" follows. Only VS
 * Code's prompt ever holds the key; the webview learns token_stored alone.
 * Resolves to the command's result. */
async function exchangeSetTokenFromDashboard(view, options = {}) {
  let result;
  try {
    result = await setExchangeTokenCommand();
  } catch (err) {
    result = exchangeErrorCode(err);
    view.postMessage({ type: OUTBOUND_TYPES.error, message: `exchange_token_update_failed: ${result}` });
  }
  await pushSettings(view, options);
  return result;
}

async function updateFeatureSetting(view, feature, enabled, expectedRevision) {
  if (!FEATURE_SETTING_KEYS.has(feature) || typeof enabled !== "boolean" ||
      !Number.isSafeInteger(expectedRevision) || expectedRevision < 0) {
    view.postMessage({ type: OUTBOUND_TYPES.error, message: "invalid_feature_setting_update" });
    return;
  }
  try {
    const client = getDashboardClient();
    view.bindClient(client);
    const payload = await client.callTool(SETTINGS_UPDATE_TOOL, {
      changes: { [feature]: enabled },
      expected_revision: expectedRevision,
    });
    if (!payload || payload.ok !== true) {
      view.postMessage({ type: OUTBOUND_TYPES.error, message: (payload && payload.error) || "feature_setting_update_failed" });
      await pushSettings(view);
      return;
    }
    if (view.stillBoundTo(client)) {
      await pushSettings(view);
      view.postMessage({ type: OUTBOUND_TYPES.notification, message: `${feature.replaceAll("_", " ")} ${enabled ? "enabled" : "disabled"}` });
      await pushSnapshot(view);
    }
  } catch (err) {
    view.postMessage({ type: OUTBOUND_TYPES.error, message: sanitizeErrorMessage(err) });
    await pushSettings(view);
  }
}

async function updateModelSetting(view, provider, adapter, model, enabled, expectedRevision) {
  const identity = /^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$/;
  const modelIdentity = /^[^\x00-\x1f\x7f]{1,128}$/;
  if (!identity.test(provider) || (adapter !== "" && !identity.test(adapter)) ||
      (model !== "" && (!adapter || !modelIdentity.test(model))) ||
      typeof enabled !== "boolean" || !Number.isSafeInteger(expectedRevision) ||
      expectedRevision < 0) {
    view.postMessage({ type: OUTBOUND_TYPES.error, message: "invalid_model_setting_update" });
    return;
  }
  try {
    const client = getDashboardClient();
    view.bindClient(client);
    const args = {
      provider,
      enabled,
      expected_revision: expectedRevision,
    };
    if (adapter) args.adapter = adapter;
    if (model) args.model = model;
    const payload = await client.callTool(MODEL_SETTINGS_UPDATE_TOOL, args);
    if (!payload || payload.ok !== true) {
      view.postMessage({ type: OUTBOUND_TYPES.error, message: (payload && payload.error) || "model_setting_update_failed" });
      await pushSettings(view);
      return;
    }
    if (view.stillBoundTo(client)) {
      await pushSettings(view);
      const label = model || adapter || provider;
      view.postMessage({ type: OUTBOUND_TYPES.notification, message: `${label} ${enabled ? "enabled" : "disabled"}` });
    }
  } catch (err) {
    view.postMessage({ type: OUTBOUND_TYPES.error, message: sanitizeErrorMessage(err) });
    await pushSettings(view);
  }
}

async function updateSourceGraphLanguage(view, language, enabled, expectedRevision) {
  if (!/^[a-z][a-z0-9_]{0,63}$/.test(language) || typeof enabled !== "boolean" ||
      !Number.isSafeInteger(expectedRevision) || expectedRevision < 0) {
    view.postMessage({ type: OUTBOUND_TYPES.error, message: "invalid_source_graph_language_update" });
    return;
  }
  try {
    const client = getDashboardClient();
    view.bindClient(client);
    const payload = await client.callTool(SOURCE_GRAPH_SETTINGS_UPDATE_TOOL, {
      language_changes: { [language]: enabled },
      expected_revision: expectedRevision,
    });
    if (!payload || payload.ok !== true) {
      view.postMessage({ type: OUTBOUND_TYPES.error, message: (payload && payload.error) || "source_graph_language_update_failed" });
      await pushSettings(view);
      return;
    }
    if (view.stillBoundTo(client)) {
      await pushSettings(view);
      view.postMessage({ type: OUTBOUND_TYPES.notification, message: `${language.replaceAll("_", " ")} indexing ${enabled ? "enabled" : "disabled"}` });
      await pushSnapshot(view);
    }
  } catch (err) {
    view.postMessage({ type: OUTBOUND_TYPES.error, message: sanitizeErrorMessage(err) });
    await pushSettings(view);
  }
}

async function runStorageCleanup(view) {
  try {
    const client = getDashboardClient();
    view.bindClient(client);
    const preview = await client.callTool(STORAGE_RETENTION_TOOLS.preview, {});
    if (!preview || preview.ok !== true) {
      view.postMessage({ type: OUTBOUND_TYPES.error, message: (preview && preview.error) || "storage_preview_failed" });
      return;
    }
    const count = Math.max(0, Number(preview.candidate_count || 0));
    if (!count) {
      view.postMessage({ type: OUTBOUND_TYPES.notification, message: "No policy-aged, clean and fully-pushed worktrees are eligible" });
      return;
    }
    const bytes = Math.max(0, Number(preview.candidate_bytes || 0));
    const choice = await vscode.window.showWarningMessage(
      `Move ${count} retained worktree(s) (${bytes} bytes) into the 7-day AIWorkHub quarantine? Unsaved, unpushed, active and foreign-repository worktrees are excluded.`,
      { modal: true },
      "Quarantine",
    );
    if (choice !== "Quarantine") return;
    const result = await client.callTool(STORAGE_RETENTION_TOOLS.quarantine, {
      preview_digest: String(preview.preview_digest || ""),
      confirm: true,
    });
    if (!result || result.ok !== true) {
      view.postMessage({ type: OUTBOUND_TYPES.error, message: (result && result.error) || "storage_quarantine_failed" });
      return;
    }
    view.postMessage({ type: OUTBOUND_TYPES.notification, message: `Quarantined ${Number(result.quarantined || 0)} worktree(s)` });
    await pushSnapshot(view);
  } catch (err) {
    view.postMessage({ type: OUTBOUND_TYPES.error, message: sanitizeErrorMessage(err) });
  }
}

async function runStorageRegistrationPrune(view) {
  try {
    const client = getDashboardClient();
    view.bindClient(client);
    const preview = await client.callTool(STORAGE_RETENTION_TOOLS.preview, {});
    if (!preview || preview.ok !== true) {
      view.postMessage({ type: OUTBOUND_TYPES.error, message: (preview && preview.error) || "storage_preview_failed" });
      return;
    }
    const registrations = preview.registration_health && typeof preview.registration_health === "object"
      ? preview.registration_health
      : {};
    const count = Math.max(0, Number(registrations.stale_candidate_count || 0));
    if (!count) {
      view.postMessage({ type: OUTBOUND_TYPES.notification, message: "No stale AIWorkHub worktree registrations found" });
      return;
    }
    if (Number(registrations.foreign_stale_count || 0) > 0 || registrations.safe_to_prune !== true) {
      view.postMessage({ type: OUTBOUND_TYPES.error, message: "registration_prune_blocked_by_foreign_stale_worktree" });
      return;
    }
    const choice = await vscode.window.showWarningMessage(
      `Prune ${count} stale AIWorkHub Git worktree registration(s)? No checkout files are deleted. Foreign registrations are excluded and block the operation.`,
      { modal: true },
      "Prune Registrations",
    );
    if (choice !== "Prune Registrations") return;
    const result = await client.callTool(STORAGE_RETENTION_TOOLS.pruneRegistrations, {
      preview_digest: String(registrations.preview_digest || ""),
      confirm: true,
    });
    if (!result || result.ok !== true) {
      view.postMessage({ type: OUTBOUND_TYPES.error, message: (result && result.error) || "registration_prune_failed" });
      return;
    }
    view.postMessage({ type: OUTBOUND_TYPES.notification, message: `Pruned ${Number(result.pruned || 0)} stale registration(s)` });
    await pushSnapshot(view);
  } catch (err) {
    view.postMessage({ type: OUTBOUND_TYPES.error, message: sanitizeErrorMessage(err) });
  }
}

async function runStorageRestore(view, batchId) {
  if (!STORAGE_BATCH_ID_RE.test(batchId)) return;
  const choice = await vscode.window.showInformationMessage(
    `Restore AIWorkHub quarantine batch ${batchId}? Existing destinations are never overwritten.`,
    { modal: true },
    "Restore",
  );
  if (choice !== "Restore") return;
  try {
    const client = getDashboardClient();
    view.bindClient(client);
    const result = await client.callTool(STORAGE_RETENTION_TOOLS.restore, { batch_id: batchId, confirm: true });
    if (!result || result.ok !== true) {
      view.postMessage({ type: OUTBOUND_TYPES.error, message: (result && result.error) || "storage_restore_failed" });
      return;
    }
    view.postMessage({ type: OUTBOUND_TYPES.notification, message: `Restored ${Number(result.restored || 0)} worktree(s)` });
    await pushSnapshot(view);
  } catch (err) {
    view.postMessage({ type: OUTBOUND_TYPES.error, message: sanitizeErrorMessage(err) });
  }
}

async function runStoragePurge(view, batchId) {
  if (!STORAGE_BATCH_ID_RE.test(batchId)) return;
  const choice = await vscode.window.showWarningMessage(
    `Permanently purge expired AIWorkHub quarantine batch ${batchId}? This cannot be undone.`,
    { modal: true },
    "Permanently Purge",
  );
  if (choice !== "Permanently Purge") return;
  try {
    const client = getDashboardClient();
    view.bindClient(client);
    const result = await client.callTool(STORAGE_RETENTION_TOOLS.purge, { batch_id: batchId, confirm: true });
    if (!result || result.ok !== true) {
      view.postMessage({ type: OUTBOUND_TYPES.error, message: (result && result.error) || "storage_purge_failed" });
      return;
    }
    view.postMessage({ type: OUTBOUND_TYPES.notification, message: "Expired quarantine batch permanently purged" });
    await pushSnapshot(view);
  } catch (err) {
    view.postMessage({ type: OUTBOUND_TYPES.error, message: sanitizeErrorMessage(err) });
  }
}

async function runTerminalLogCleanup(view) {
  try {
    const client = getDashboardClient();
    view.bindClient(client);
    const preview = await client.callTool(TERMINAL_LOG_RETENTION_TOOLS.preview, {});
    if (!preview || preview.ok !== true) {
      view.postMessage({ type: OUTBOUND_TYPES.error, message: (preview && preview.error) || "terminal_log_preview_failed" });
      return;
    }
    const count = Math.max(0, Number(preview.candidate_count || 0));
    if (!count) {
      view.postMessage({ type: OUTBOUND_TYPES.notification, message: "No policy-aged terminal logs are eligible" });
      return;
    }
    const bytes = Math.max(0, Number(preview.candidate_bytes || 0));
    const choice = await vscode.window.showWarningMessage(
      `Move ${count} policy-aged terminal run(s) (${bytes} bytes) into the 7-day AIWorkHub quarantine? The canonical process ledger and active/review work remain protected.`,
      { modal: true },
      "Quarantine Logs",
    );
    if (choice !== "Quarantine Logs") return;
    const result = await client.callTool(TERMINAL_LOG_RETENTION_TOOLS.quarantine, {
      preview_digest: String(preview.preview_digest || ""),
      confirm: true,
    });
    if (!result || result.ok !== true) {
      view.postMessage({ type: OUTBOUND_TYPES.error, message: (result && result.error) || "terminal_log_quarantine_failed" });
      return;
    }
    view.postMessage({ type: OUTBOUND_TYPES.notification, message: `Quarantined ${Number(result.quarantined || 0)} terminal log file(s)` });
    await pushSnapshot(view);
  } catch (err) {
    view.postMessage({ type: OUTBOUND_TYPES.error, message: sanitizeErrorMessage(err) });
  }
}

async function runTerminalLogRestore(view, batchId) {
  if (!STORAGE_BATCH_ID_RE.test(batchId)) return;
  const choice = await vscode.window.showInformationMessage(
    `Restore terminal-log batch ${batchId}? Existing files are never overwritten.`,
    { modal: true },
    "Restore Logs",
  );
  if (choice !== "Restore Logs") return;
  try {
    const client = getDashboardClient();
    view.bindClient(client);
    const result = await client.callTool(TERMINAL_LOG_RETENTION_TOOLS.restore, { batch_id: batchId, confirm: true });
    if (!result || result.ok !== true) {
      view.postMessage({ type: OUTBOUND_TYPES.error, message: (result && result.error) || "terminal_log_restore_failed" });
      return;
    }
    view.postMessage({ type: OUTBOUND_TYPES.notification, message: `Restored ${Number(result.restored || 0)} terminal log file(s)` });
    await pushSnapshot(view);
  } catch (err) {
    view.postMessage({ type: OUTBOUND_TYPES.error, message: sanitizeErrorMessage(err) });
  }
}

async function runTerminalLogPurge(view, batchId) {
  if (!STORAGE_BATCH_ID_RE.test(batchId)) return;
  const choice = await vscode.window.showWarningMessage(
    `Permanently purge expired terminal-log batch ${batchId}? This cannot be undone.`,
    { modal: true },
    "Permanently Purge Logs",
  );
  if (choice !== "Permanently Purge Logs") return;
  try {
    const client = getDashboardClient();
    view.bindClient(client);
    const result = await client.callTool(TERMINAL_LOG_RETENTION_TOOLS.purge, { batch_id: batchId, confirm: true });
    if (!result || result.ok !== true) {
      view.postMessage({ type: OUTBOUND_TYPES.error, message: (result && result.error) || "terminal_log_purge_failed" });
      return;
    }
    view.postMessage({ type: OUTBOUND_TYPES.notification, message: "Expired terminal-log batch permanently purged" });
    await pushSnapshot(view);
  } catch (err) {
    view.postMessage({ type: OUTBOUND_TYPES.error, message: sanitizeErrorMessage(err) });
  }
}

async function runTaskArchive(view, taskId) {
  if (!TASK_ID_RE.test(taskId)) return;
  const choice = await vscode.window.showWarningMessage(
    `Archive task ${taskId}? Its evidence remains available and it can be restored until a later retention cleanup is explicitly confirmed.`,
    { modal: true },
    "Archive Task",
  );
  if (choice !== "Archive Task") return;
  try {
    const client = getMcpClient();
    view.bindClient(client);
    const result = await client.callTool(TASK_RETENTION_TOOLS.archive, {
      task_id: taskId,
      reason: "user_archived_from_dashboard",
      confirm: true,
    });
    if (!result || result.ok !== true) {
      view.postMessage({ type: OUTBOUND_TYPES.error, message: (result && result.error) || "task_archive_failed" });
      return;
    }
    view.postMessage({ type: OUTBOUND_TYPES.notification, message: `Archived ${taskId}` });
    await pushSnapshot(view);
    await pushTaskDetail(view, taskId);
  } catch (err) {
    view.postMessage({ type: OUTBOUND_TYPES.error, message: sanitizeErrorMessage(err) });
  }
}

async function runTaskRestart(view, taskId) {
  if (!TASK_ID_RE.test(taskId)) return;
  const choice = await vscode.window.showWarningMessage(
    `Restart task ${taskId}? This launches a fresh attempt for the task now.`,
    { modal: true },
    "Restart Task",
  );
  if (choice !== "Restart Task") return;
  try {
    const client = getMcpClient();
    view.bindClient(client);
    const result = await client.callTool(TASK_RETENTION_TOOLS.restart, {
      task_id: taskId,
      reason: "owner manual restart from dashboard",
      confirm: true,
    });
    if (!result || result.ok !== true) {
      view.postMessage({ type: OUTBOUND_TYPES.error, message: (result && result.error) || "task_restart_failed" });
      return;
    }
    const requestId = result.launch && result.launch.request_id;
    view.postMessage({
      type: OUTBOUND_TYPES.notification,
      message: `Restarted ${taskId}: ${result.path} (request ${requestId})`,
    });
    await pushSnapshot(view);
    await pushTaskDetail(view, taskId);
  } catch (err) {
    view.postMessage({ type: OUTBOUND_TYPES.error, message: sanitizeErrorMessage(err) });
  }
}

async function runTaskRestore(view, taskId) {
  if (!TASK_ID_RE.test(taskId)) return;
  const choice = await vscode.window.showInformationMessage(
    `Restore archived task ${taskId} to the live queue?`,
    { modal: true },
    "Restore Task",
  );
  if (choice !== "Restore Task") return;
  try {
    const client = getMcpClient();
    view.bindClient(client);
    const result = await client.callTool(TASK_RETENTION_TOOLS.restoreTask, {
      task_id: taskId,
      reason: "user_restored_from_dashboard",
      confirm: true,
    });
    if (!result || result.ok !== true) {
      view.postMessage({ type: OUTBOUND_TYPES.error, message: (result && result.error) || "task_restore_failed" });
      return;
    }
    view.postMessage({ type: OUTBOUND_TYPES.notification, message: `Restored ${taskId}` });
    await pushSnapshot(view);
    await pushTaskDetail(view, taskId);
  } catch (err) {
    view.postMessage({ type: OUTBOUND_TYPES.error, message: sanitizeErrorMessage(err) });
  }
}

async function runTaskCleanup(view) {
  const choices = [
    { label: "30 days", days: 30, description: "Archived at least one month" },
    { label: "90 days", days: 90, description: "Recommended default" },
    { label: "180 days", days: 180, description: "Archived at least six months" },
    { label: "365 days", days: 365, description: "Archived at least one year" },
  ];
  const selected = await vscode.window.showQuickPick(choices, {
    title: "Archived task retention",
    placeHolder: "Choose the minimum archive age",
  });
  if (!selected) return;
  try {
    const client = getMcpClient();
    view.bindClient(client);
    const preview = await client.callTool(TASK_RETENTION_TOOLS.preview, { older_than_days: selected.days });
    if (!preview || preview.ok !== true) {
      view.postMessage({ type: OUTBOUND_TYPES.error, message: (preview && preview.error) || "task_retention_preview_failed" });
      return;
    }
    const count = Math.max(0, Number(preview.candidate_count || 0));
    if (!count) {
      view.postMessage({ type: OUTBOUND_TYPES.notification, message: `No archived tasks older than ${selected.days} days are eligible` });
      return;
    }
    const choice = await vscode.window.showWarningMessage(
      `Move ${count} archived task(s) older than ${selected.days} days into seven-day undo quarantine? Active, Processing, Review and undelivered-callback tasks are protected.`,
      { modal: true },
      "Quarantine Tasks",
    );
    if (choice !== "Quarantine Tasks") return;
    const result = await client.callTool(TASK_RETENTION_TOOLS.quarantine, {
      preview_digest: String(preview.preview_digest || ""),
      older_than_days: selected.days,
      confirm: true,
    });
    if (!result || result.ok !== true) {
      view.postMessage({ type: OUTBOUND_TYPES.error, message: (result && result.error) || "task_retention_quarantine_failed" });
      return;
    }
    view.postMessage({ type: OUTBOUND_TYPES.notification, message: `Quarantined ${Number(result.quarantined || 0)} archived task(s)` });
    await pushSnapshot(view);
  } catch (err) {
    view.postMessage({ type: OUTBOUND_TYPES.error, message: sanitizeErrorMessage(err) });
  }
}

async function runTaskQuarantineRestore(view, batchId) {
  if (!STORAGE_BATCH_ID_RE.test(batchId)) return;
  const choice = await vscode.window.showInformationMessage(
    `Restore archived-task batch ${batchId}? Existing task IDs are never overwritten.`,
    { modal: true },
    "Restore Tasks",
  );
  if (choice !== "Restore Tasks") return;
  try {
    const client = getMcpClient();
    view.bindClient(client);
    const result = await client.callTool(TASK_RETENTION_TOOLS.restoreBatch, { batch_id: batchId, confirm: true });
    if (!result || result.ok !== true) {
      view.postMessage({ type: OUTBOUND_TYPES.error, message: (result && result.error) || "task_retention_restore_failed" });
      return;
    }
    view.postMessage({ type: OUTBOUND_TYPES.notification, message: `Restored ${Number(result.restored || 0)} archived task(s)` });
    await pushSnapshot(view);
  } catch (err) {
    view.postMessage({ type: OUTBOUND_TYPES.error, message: sanitizeErrorMessage(err) });
  }
}

async function runTaskQuarantinePurge(view, batchId) {
  if (!STORAGE_BATCH_ID_RE.test(batchId)) return;
  const choice = await vscode.window.showWarningMessage(
    `Permanently purge archived-task batch ${batchId}? This cannot be undone.`,
    { modal: true },
    "Permanently Purge Tasks",
  );
  if (choice !== "Permanently Purge Tasks") return;
  try {
    const client = getMcpClient();
    view.bindClient(client);
    const result = await client.callTool(TASK_RETENTION_TOOLS.purgeBatch, { batch_id: batchId, confirm: true });
    if (!result || result.ok !== true) {
      view.postMessage({ type: OUTBOUND_TYPES.error, message: (result && result.error) || "task_retention_purge_failed" });
      return;
    }
    view.postMessage({ type: OUTBOUND_TYPES.notification, message: "Archived-task batch permanently purged" });
    await pushSnapshot(view);
  } catch (err) {
    view.postMessage({ type: OUTBOUND_TYPES.error, message: sanitizeErrorMessage(err) });
  }
}

async function runRuntimeCleanup(view) {
  const preview = await refreshRuntimeRetentionSnapshot();
  if (!preview || preview.ok !== true) {
    view.postMessage({ type: OUTBOUND_TYPES.error, message: (preview && preview.error) || "runtime_retention_preview_failed" });
    return;
  }
  const count = Math.max(0, Number(preview.candidate_count || 0));
  if (!count) {
    view.postMessage({ type: OUTBOUND_TYPES.notification, message: "No lease-free obsolete runtime generations are eligible" });
    return;
  }
  const bytes = Math.max(0, Number(preview.candidate_bytes || 0));
  const choice = await vscode.window.showWarningMessage(
    `Move ${count} obsolete AIWorkHub runtime generation(s) (${bytes} bytes) into 7-day quarantine? The current generation, latest three generations and every live/unknown window lease remain protected.`,
    { modal: true },
    "Quarantine Runtimes",
  );
  if (choice !== "Quarantine Runtimes") return;
  try {
    const result = runtimeRetention.quarantine({
      storageRoot: stableRuntimeInfo.storageRoot,
      previewDigest: String(preview.preview_digest || ""),
      confirm: true,
    });
    invalidateRuntimeRetentionCache();
    view.postMessage({ type: OUTBOUND_TYPES.notification, message: `Quarantined ${Number(result.quarantined || 0)} runtime generation(s)` });
    // Await a scan of the changed tree so this post carries its storage data.
    await startRuntimeRetentionScan();
    await pushSnapshot(view);
  } catch (err) {
    view.postMessage({ type: OUTBOUND_TYPES.error, message: sanitizeErrorMessage(err) });
  }
}

async function runRuntimeRestore(view, batchId) {
  if (!STORAGE_BATCH_ID_RE.test(batchId) || !stableRuntimeInfo || !stableRuntimeInfo.storageRoot) return;
  const choice = await vscode.window.showInformationMessage(
    `Restore runtime generation batch ${batchId}? Existing generations are never overwritten.`,
    { modal: true },
    "Restore Runtimes",
  );
  if (choice !== "Restore Runtimes") return;
  try {
    const result = runtimeRetention.restore({ storageRoot: stableRuntimeInfo.storageRoot, batchId, confirm: true });
    invalidateRuntimeRetentionCache();
    view.postMessage({ type: OUTBOUND_TYPES.notification, message: `Restored ${Number(result.restored || 0)} runtime generation(s)` });
    // Await a scan of the changed tree so this post carries its storage data.
    await startRuntimeRetentionScan();
    await pushSnapshot(view);
  } catch (err) {
    view.postMessage({ type: OUTBOUND_TYPES.error, message: sanitizeErrorMessage(err) });
  }
}

async function runRuntimePurge(view, batchId) {
  if (!STORAGE_BATCH_ID_RE.test(batchId) || !stableRuntimeInfo || !stableRuntimeInfo.storageRoot) return;
  const choice = await vscode.window.showWarningMessage(
    `Permanently purge expired runtime generation batch ${batchId}? This cannot be undone.`,
    { modal: true },
    "Permanently Purge Runtimes",
  );
  if (choice !== "Permanently Purge Runtimes") return;
  try {
    const result = runtimeRetention.purge({ storageRoot: stableRuntimeInfo.storageRoot, batchId, confirm: true });
    invalidateRuntimeRetentionCache();
    view.postMessage({ type: OUTBOUND_TYPES.notification, message: `Purged ${Number(result.bytes || 0)} bytes of expired runtime cache` });
    // Await a scan of the changed tree so this post carries its storage data.
    await startRuntimeRetentionScan();
    await pushSnapshot(view);
  } catch (err) {
    view.postMessage({ type: OUTBOUND_TYPES.error, message: sanitizeErrorMessage(err) });
  }
}

// The sole initialization trigger: one bounded MCP tool call, tied to the
// active repo_id/window/claim episode -- the window/claim-episode binding is
// implicit in the AIWORKHUB_WINDOW_ID/AIWORKHUB_CLAIM_EPISODE env vars the
// MCP child was already spawned with (see McpStdioClient._start); the
// repo_id argument is only ever a real "repo_<hex>" identity already known
// to this window, never a placeholder label, so a first-time init on an
// uninitialized repository is never refused. Never called from activation
// or repository selection -- only from this explicit user-clicked action.
async function pushInitializeStorage(view) {
  let payload = null;
  let initializeError = "";
  let initializationClient = null;
  try {
    initializationClient = getDashboardClient();
    view.bindClient(initializationClient);
    const repoId = activeRepoIdentity && REAL_REPO_ID_RE.test(String(activeRepoIdentity.repoId || ""))
      ? activeRepoIdentity.repoId
      : "";
    payload = await initializationClient.callTool(INITIALIZE_TOOL, { repo_id: repoId });
    recordSystemLog(
      payload && payload.ok === true
        ? `[initialize] completed repo_id=${sanitizeErrorMessage(payload.repo_id || "unknown")}`
        : `[initialize] failed ${sanitizeErrorMessage(payload && (payload.message || payload.error) || "initialize_failed")}`,
    );
  } catch (err) {
    // Another window can win the first-initialize race after this window's
    // stale MCP child has already observed a missing manifest. Always
    // reconcile from disk below; the fresh snapshot is the authority for
    // whether initialization actually converged.
    initializeError = sanitizeErrorMessage(err);
    recordSystemLog(`[initialize] failed ${initializeError}`);
  }

  try {
    // The process that performed initialization is the only process guaranteed
    // to observe its writes without a Windows launcher/process-tree handoff.
    // Publish storage readiness from that process before changing repo_id and
    // spawning the replacement MCP child. Starting the replacement first can
    // overlap it with the old Source Graph/dispatcher shutdown on Windows and
    // strand the Webview on Connecting even though project.json already exists.
    const reconciliation = initializationClient
      ? await pushSnapshotNoRetry(view, {
        client: initializationClient,
        authoritative: true,
        convergeBackgroundServices: false,
      })
      : { posted: false, payload: null };
    const storageReady = Boolean(
      reconciliation.payload
      && reconciliation.payload.storage
      && reconciliation.payload.storage.ready === true,
    );
    recordSystemLog(
      `[initialize] pre-rebind snapshot posted=${reconciliation.posted ? "true" : "false"} storage_ready=${storageReady ? "true" : "false"}`,
    );
    // A fresh repository had no durable log target before project.json was
    // created. Flush now so the initialize and reconciliation outcomes survive
    // a later child-process failure or window reload.
    flushSystemLogs();

    if ((!payload || payload.ok !== true) && !storageReady) {
      view.postMessage({
        type: OUTBOUND_TYPES.error,
        message: (payload && (payload.message || payload.error)) || initializeError || "initialize_failed",
      });
      return;
    }

    const refreshedRepo = getActiveRepositoryRoot(extensionContext);
    activeRepoLabel = repositoryLabel(vscode.workspace.workspaceFolders || [], refreshedRepo.uriStr);
    activeRepoIdentity = { ...refreshedRepo, label: activeRepoLabel };
    // The repository now has its real repo_id: seed its advisor choice from
    // the VS Code setting unless it already has its own, so a freshly
    // initialized repository's next claude_cli worker sees it, no reload.
    seedClaudeAdvisorSetting(activeRepoIdentity);
    joinSharedExchange(activeRepoIdentity);
    refreshCoordinatorRouteOwnership(activeRepoIdentity);
    if (vscodeLmBridgeHost) {
      await vscodeLmBridgeHost.start(activeRepoIdentity);
    }
    // Only after the ready state is visible may the repository identity change
    // from manifest-missing to its real repo_id and create replacement
    // children. The dashboard process is rebound first so it mints the claim
    // episode; the routing child then adopts that same episode (getMcpClient),
    // so binding the view to the routing child's identity keeps it bound to
    // the dashboard process too (ViewState.stillBoundTo). bindClient records
    // identity only -- no dashboard tool is ever called on the routing child.
    getDashboardClient();
    const initializedClient = getMcpClient();
    view.bindClient(initializedClient);
    pushRepositoryInfo(view, activeRepoIdentity);

    // Storage readiness is already rendered. Source Graph convergence on the
    // NEW routing child can now take as long as Windows process/SQLite cleanup
    // needs without holding the Webview on Connecting. The index daemon is an
    // MCP service, never a dashboard-process duty.
    const sourceGraphStart = await initializedClient.callTool(
      SOURCE_GRAPH_DAEMON_TOOLS.ensureStarted,
      {},
    );
    if (!sourceGraphStart || sourceGraphStart.ok !== true ||
        (sourceGraphStart.daemon_started !== true && sourceGraphStart.status !== "disabled")) {
      const reason = String((sourceGraphStart && (sourceGraphStart.reason || sourceGraphStart.error || sourceGraphStart.status)) || "source_graph_start_failed");
      outputChannel.appendLine(`[source-graph] post-init automatic index start failed: ${sanitizeErrorMessage(reason)}`);
      view.postMessage({ type: OUTBOUND_TYPES.error, message: `source_graph_start_failed:${sanitizeErrorMessage(reason)}` });
    }
  } catch (err) {
    view.postMessage({ type: OUTBOUND_TYPES.error, message: sanitizeErrorMessage(err) });
  }
}

// The ONLY inbound message handler: rejects anything outside the fixed
// enum, and bounds/validates every payload (task_id pattern, allowlisted
// refresh intervals) before it can influence an MCP tool call.
const OPEN_REPO_FILE_PATH_MAX = 1024;
// The end column of a whole-line selection; the editor clamps it to the line's length.
const OPEN_REPO_FILE_LINE_END = 2147483647;

// A positive integer, or null when absent; undefined when the value is present but unusable.
function openRepoFileLineNumber(value) {
  if (value === undefined || value === null) return null;
  return Number.isSafeInteger(value) && value >= 1 ? value : undefined;
}

// Opens a repository-relative file from a Manager Chat link. The Webview is never trusted: the path
// is validated again here, resolved against the panel's repository root and compared by real path.
// Every refusal posts one short error code and nothing here throws.
function openRepoFile(view, message) {
  const refuse = (code) => view.postMessage({ type: OUTBOUND_TYPES.error, message: code });
  try {
    const relative = message.path;
    if (typeof relative !== "string" || relative.length === 0 || relative.length > OPEN_REPO_FILE_PATH_MAX || relative.includes("\0")) {
      refuse("open_file_invalid");
      return;
    }
    if (
      path.isAbsolute(relative) || path.win32.isAbsolute(relative) || path.posix.isAbsolute(relative)
      || /^[A-Za-z][A-Za-z0-9+.-]*:/.test(relative) || relative.split(/[\\/]/).includes("..")
    ) {
      refuse("open_file_invalid");
      return;
    }
    const line = openRepoFileLineNumber(message.line);
    const endLine = openRepoFileLineNumber(message.endLine);
    if (line === undefined || endLine === undefined) {
      refuse("open_file_invalid");
      return;
    }
    const root = getDashboardClient().repositoryRoot;
    const realRoot = fs.realpathSync.native(root);
    let real;
    try {
      real = fs.realpathSync.native(path.resolve(realRoot, relative));
    } catch (error) {
      refuse("open_file_not_found");
      return;
    }
    const inside = path.relative(realRoot, real);
    if (inside === "" || path.isAbsolute(inside) || inside.split(/[\\/]/)[0] === "..") {
      refuse("open_file_invalid");
      return;
    }
    if (!fs.statSync(real).isFile()) {
      refuse("open_file_invalid");
      return;
    }
    const options = { preview: true };
    if (line !== null) {
      const last = endLine === null || endLine < line ? null : endLine;
      options.selection = last === null
        ? new vscode.Range(line - 1, 0, line - 1, 0)
        : new vscode.Range(line - 1, 0, last - 1, OPEN_REPO_FILE_LINE_END);
    }
    Promise.resolve(vscode.window.showTextDocument(vscode.Uri.file(real), options)).catch(() => refuse("open_file_failed"));
  } catch (error) {
    refuse("open_file_failed");
  }
}

const MANAGER_CHAT_REFERENCE_GIT_ARGS = Object.freeze(["-c", "core.quotepath=off", "ls-files", "-z", "--cached", "--others", "--exclude-standard"]);
const MANAGER_CHAT_REFERENCE_TIMEOUT_MS = 10000;
const MANAGER_CHAT_REFERENCE_MAX_BUFFER = 64 * 1024 * 1024;

// Tracked and untracked files git does not ignore, each once, as git prints them (forward slashes).
function managerChatReferenceFiles(repoRoot) {
  return new Promise((resolve, reject) => {
    childProcess.execFile(
      "git",
      MANAGER_CHAT_REFERENCE_GIT_ARGS,
      { cwd: repoRoot, windowsHide: true, shell: false, encoding: "utf8", timeout: MANAGER_CHAT_REFERENCE_TIMEOUT_MS, maxBuffer: MANAGER_CHAT_REFERENCE_MAX_BUFFER },
      (error, stdout) => {
        if (error) {
          reject(error);
          return;
        }
        resolve(Array.from(new Set(String(stdout).split("\0").filter((entry) => entry.length > 0))));
      }
    );
  });
}

// The visible editor's file (and its selection) as repository-relative references; [] when the
// editor shows nothing inside the repository. Never throws.
function managerChatReferenceEditorEntries(root) {
  try {
    const editors = vscode.window.visibleTextEditors;
    const editor = vscode.window.activeTextEditor || (Array.isArray(editors) ? editors[0] : undefined);
    const uri = editor && editor.document && editor.document.uri;
    if (!uri || uri.scheme !== "file" || typeof uri.fsPath !== "string") return [];
    const realRoot = fs.realpathSync.native(root);
    const real = fs.realpathSync.native(uri.fsPath);
    const inside = path.relative(realRoot, real);
    if (inside === "" || path.isAbsolute(inside) || inside.split(/[\\/]/)[0] === "..") return [];
    if (!fs.statSync(real).isFile()) return [];
    const relative = inside.split(path.sep).join("/");
    const entries = [];
    const selection = editor.selection;
    if (selection && selection.start && selection.end) {
      const empty = selection.start.line === selection.end.line && selection.start.character === selection.end.character;
      if (!empty) {
        const first = selection.start.line + 1;
        // A selection that ends at column 0 of a later line does not include that line.
        const last = selection.end.character === 0 && selection.end.line > selection.start.line ? selection.end.line : selection.end.line + 1;
        entries.push({ reference: last > first ? `${relative}:${first}-${last}` : `${relative}:${first}`, selection: true });
      }
    }
    entries.push({ reference: relative, selection: false });
    return entries;
  } catch (error) {
    return [];
  }
}

function managerChatReferenceItem(entry) {
  const slash = entry.reference.lastIndexOf("/");
  const name = entry.reference.slice(slash + 1);
  return { label: name, description: slash === -1 ? "" : entry.reference.slice(0, slash), reference: entry.reference };
}

// One native quick pick for the composer's "@": answers the picked reference, or null when cancelled
// or when the list cannot be built. Every failure posts one short error code; nothing here throws
// and no path is logged.
async function pickManagerChatReference(view) {
  const post = (message) => {
    try {
      view.postMessage(message);
    } catch (error) {
      // A closed view has nobody left to tell.
    }
  };
  let source = null;
  let reference = null;
  let failed = false;
  try {
    const root = getDashboardClient().repositoryRoot;
    if (typeof root !== "string" || root.length === 0) throw new Error("no_root");
    source = new vscode.CancellationTokenSource();
    const head = managerChatReferenceEditorEntries(root);
    const taken = new Set(head.map((entry) => entry.reference));
    // The promise goes to the picker at once, so the list opens with its own busy state.
    const items = managerChatReferenceFiles(root).then(
      (files) => head.concat(files.filter((file) => !taken.has(file)).map((file) => ({ reference: file }))).map(managerChatReferenceItem),
      () => {
        failed = true;
        source.cancel(); // closes the picker; a rejected items promise is not relied on to do it
        return [];
      }
    );
    const picked = await vscode.window.showQuickPick(items, { placeHolder: "Pick a file or selection to reference", matchOnDescription: true }, source.token);
    if (!failed && picked && typeof picked.reference === "string") reference = picked.reference;
  } catch (error) {
    failed = true;
  } finally {
    if (source) source.dispose();
  }
  if (failed) post({ type: OUTBOUND_TYPES.error, message: "reference_list_failed" });
  post({ type: OUTBOUND_TYPES.managerChatReference, reference: failed ? null : reference });
}

function handleInboundMessage(view, message) {
  if (!message || typeof message !== "object" || !ALLOWED_INBOUND_MESSAGE_TYPES.has(message.type)) {
    return;
  }
  switch (message.type) {
    case "ready":
      // The first snapshot owns transport priority. Settings and background
      // services must never hold a Windows Webview at "Connecting".
      recordSystemLog("[webview] ready received");
      view.resetPostedSlices();
      runBackgroundTask("dashboard ready", async () => {
        await pushSnapshot(view);
        await pushSettings(view);
      });
      break;
    case "setDashboardView":
      // NF-2026-03134: classic/modern is a remembered owner choice; any other
      // value is ignored. The panel html is rebuilt at once and its "ready"
      // refills every slice, so the switch needs no reload.
      applyDashboardViewChoice(message.view, extensionContext, panel, view);
      break;
    case "refresh":
      // The Webview may have lost its held snapshot (reload, a delta it could
      // not merge): the next post carries every slice again.
      view.resetPostedSlices();
      runBackgroundTask("dashboard refresh", () => pushSnapshot(view));
      break;
    case "retry": {
      view.resetPostedSlices();
      const client = getDashboardClient();
      runBackgroundTask("dashboard retry", async () => {
        // Explicit Retry clears the respawn backoff. A live dashboard process
        // that has answered before and recorded no failure is kept with its
        // pending requests (NF-2026-02323): pushSnapshot joins the in-flight
        // full snapshot or re-sends one. Only with no live child, a recorded
        // process-level failure (exit, write failure, protocol error) or a hung
        // reader (a request past DASHBOARD_LATE_REPLY_CAP_MS) is it stopped and
        // respawned. The routing child's runtime health/repair stays with
        // pushRuntimeInfo.
        client.resetForExplicitRetry();
        await pushRuntimeInfo(view);
        await pushSnapshot(view);
      });
      break;
    }
    case "selectTask": {
      const taskId = String(message.taskId || "");
      if (!TASK_ID_RE.test(taskId)) {
        view.postMessage({ type: OUTBOUND_TYPES.error, message: "invalid_task_id" });
        return;
      }
      pushTaskDetail(view, taskId);
      break;
    }
    case "setAutoRefresh":
      view.autoRefresh = Boolean(message.enabled);
      view.reschedule();
      break;
    case "setRefreshInterval": {
      const ms = Number(message.ms);
      if (!ALLOWED_REFRESH_INTERVALS_MS.has(ms)) {
        return;
      }
      view.refreshIntervalMs = ms;
      view.reschedule();
      break;
    }
    case "selectCoordinatorTarget": {
      const targets = setCoordinatorTarget(String(message.provider || ""));
      if (targets) {
        view.postMessage({ type: OUTBOUND_TYPES.coordinatorTargets, payload: sanitizeWebviewPayload(targets) });
      }
      break;
    }
    case "initializeStorage":
      pushInitializeStorage(view);
      break;
    case "requestLiveOutput": {
      const taskId = String(message.taskId || "");
      if (!TASK_ID_RE.test(taskId)) {
        view.postMessage({ type: OUTBOUND_TYPES.error, message: "invalid_task_id" });
        return;
      }
      const cursor = Number(message.cursor || 0);
      pushLiveOutput(view, taskId, Number.isFinite(cursor) && cursor >= 0 ? cursor : 0);
      break;
    }
    case "clearSystemLogs": {
      clearSystemLogs();
      // Every view's cursor is invalidated by the epoch bump in clear; this
      // view gets the emptied list as a full (since=0) replacement.
      const cleared = systemLogDelta(0, -1);
      view.systemLogEpoch = cleared.epoch;
      view.systemLogCursor = cleared.cursor;
      view.postMessage({ type: OUTBOUND_TYPES.systemLogs, payload: systemLogDeltaFields(cleared) });
      break;
    }
    case "requestSystemLogs": {
      // The Webview could not apply a delta (reload, lost message): resend the
      // full retained list and re-anchor this view's cursor.
      const full = systemLogDelta(0, -1);
      view.systemLogEpoch = full.epoch;
      view.systemLogCursor = full.cursor;
      view.postMessage({ type: OUTBOUND_TYPES.systemLogs, payload: systemLogDeltaFields(full) });
      break;
    }
    case "copySystemLogs": {
      const text = systemLogEntriesNewestFirst()
        .slice()
        .reverse()
        .map((entry) => `${entry.timestamp} ${entry.level.toUpperCase()} [${entry.component}] ${entry.message}`)
        .join("\n");
      Promise.resolve(vscode.env.clipboard.writeText(text)).then(() => {
        view.postMessage({ type: OUTBOUND_TYPES.notification, message: "System log copied" });
      }).catch(() => {
        view.postMessage({ type: OUTBOUND_TYPES.error, message: "system_log_copy_failed" });
      });
      break;
    }
    case "copyText": {
      const text = message.text;
      if (typeof text !== "string" || text.length > 1000000) {
        view.postMessage({ type: OUTBOUND_TYPES.error, message: "copy_text_invalid" });
        break;
      }
      Promise.resolve(vscode.env.clipboard.writeText(text)).then(() => {
        view.postMessage({ type: OUTBOUND_TYPES.notification, message: "Copied" });
      }).catch(() => {
        view.postMessage({ type: OUTBOUND_TYPES.error, message: "copy_text_failed" });
      });
      break;
    }
    case "openRepoFile":
      openRepoFile(view, message);
      break;
    case "managerChatPickReference":
      pickManagerChatReference(view);
      break;
    case "requestMemory":
      pushMemory(view);
      break;
    case "requestSessions":
      pushSessions(view);
      break;
    case "requestKb":
      pushKb(view);
      break;
    case "requestNeedfix":
      pushNeedfixList(view, {
        status: message.status,
        kind: message.kind,
        severity: message.severity,
        includeArchived: message.includeArchived,
      });
      break;
    case "requestNeedfixDetail": {
      const needfixId = String(message.needfixId || "");
      if (NEEDFIX_ID_RE.test(needfixId)) pushNeedfixDetail(view, needfixId);
      break;
    }
    case "requestRoadmap": {
      const wavePurpose = message.purpose === "waveMiniRoadmap";
      const waveGeneration = wavePurpose ? Number(message.waveGeneration) : null;
      pushRoadmapList(
        view,
        {
          status: message.status,
          includeArchived: message.includeArchived,
        },
        wavePurpose ? OUTBOUND_TYPES.waveMiniRoadmap : OUTBOUND_TYPES.roadmap,
        Number.isFinite(waveGeneration) ? waveGeneration : null,
      );
      break;
    }
    case "requestRoadmapDetail": {
      const roadmapId = String(message.roadmapId || "");
      const wavePurpose = message.purpose === "waveMiniRoadmap";
      if (ROADMAP_ID_RE.test(roadmapId)) {
        const waveGeneration = wavePurpose ? Number(message.waveGeneration) : null;
        pushRoadmapDetail(
          view,
          roadmapId,
          wavePurpose ? OUTBOUND_TYPES.waveMiniRoadmapDetail : OUTBOUND_TYPES.roadmapDetail,
          Number.isFinite(waveGeneration) ? waveGeneration : null,
        );
      }
      break;
    }
    // WorkHub Mail is fetched on dialog open/refresh only.
    case "requestHubMail":
      pushHubMail(view, { includeArchived: message.includeArchived === true });
      runHubMailAction(view, "peers", { action: "requests" });
      break;
    case "requestHubMailDetail": {
      const messageId = String(message.messageId || "");
      if (MESSAGE_ID_RE.test(messageId)) pushHubMailDetail(view, messageId);
      break;
    }
    // WorkHub Mail pairing is code-free: the owner compares the SAS both screens
    // show. Every write reaches a confirm=True dashboard tool, and only after its
    // fields are shape-checked here; forgetting a machine is confirmed in a modal.
    case "hubMailPeers": {
      const action = String(message.action || "");
      const address = String(message.address || "").trim().slice(0, 300);
      const requestId = String(message.requestId || "");
      const peerId = String(message.peerId || "");
      if (action === "discover") runHubMailAction(view, "peers", { action, confirm: true });
      else if (action === "pair" && HUB_MAIL_ADDRESS_RE.test(address)) {
        runHubMailAction(view, "peers", { action, address, confirm: true });
      } else if ((action === "accept" || action === "reject") && MESSAGE_ID_RE.test(requestId)) {
        runHubMailAction(view, "peers", { action, request_id: requestId, confirm: true });
      } else if (action === "forget" && MESSAGE_ID_RE.test(peerId)) {
        vscode.window.showWarningMessage(
          "Forget this machine? Mail to and from it stops until you pair again.",
          { modal: true },
          "Forget",
        ).then((choice) => {
          if (choice === "Forget") runHubMailAction(view, "peers", { action, peer_id: peerId, confirm: true });
        });
      } else postHubMailAction(view, "peers", { ok: false, action, error: "hub_mail_peers_request_invalid" });
      break;
    }
    // The three NeedFix mutation tools now answer with a receipt whose `item`
    // is the COMPACT list projection by default; the full row (description,
    // scope, provenance, evidence) is behind `include_item`. That default was
    // chosen for the model's tool-result budget -- the Webview is not a token
    // consumer and renders `payload.item` straight into the detail pane, so
    // it opts back in here and keeps the exact pane it drew before.
    case "needfixCapture":
      runNeedfixAction(view, "capture", {
        title: String(message.title || "").slice(0, 240),
        description: String(message.description || "").slice(0, 8000),
        kind: String(message.kind || "other").slice(0, 60),
        severity: String(message.severity || "medium").slice(0, 24),
        scope: String(message.scope || "").slice(0, 4000) || null,
        tags: Array.isArray(message.tags) ? message.tags.slice(0, 24).map((value) => String(value).slice(0, 80)) : [],
        include_item: true,
      });
      break;
    case "needfixUpdate": {
      const needfixId = String(message.needfixId || "");
      if (!NEEDFIX_ID_RE.test(needfixId)) break;
      runNeedfixAction(view, "update", {
        needfix_id: needfixId,
        title: message.title == null ? null : String(message.title).slice(0, 240),
        description: message.description == null ? null : String(message.description).slice(0, 8000),
        scope: message.scope == null ? null : String(message.scope).slice(0, 4000),
        kind: message.kind == null ? null : String(message.kind).slice(0, 60),
        severity: message.severity == null ? null : String(message.severity).slice(0, 24),
        tags: Array.isArray(message.tags) ? message.tags.slice(0, 24).map((value) => String(value).slice(0, 80)) : null,
        readiness_score: Number.isFinite(Number(message.readinessScore)) ? Math.max(0, Math.min(100, Number(message.readinessScore))) : null,
        include_item: true,
      });
      break;
    }
    // Reason, canonical parent and confirmation are collected here in the
    // host: VS Code webviews lack allow-modals, so window.confirm/prompt there
    // silently answer false/null. The Webview never supplies `confirm`.
    case "needfixTransition": {
      const needfixId = String(message.needfixId || "");
      if (!NEEDFIX_ID_RE.test(needfixId)) break;
      const transitionAction = String(message.action || "").slice(0, 32);
      confirmNeedfixRequest(transitionAction, needfixId).then((confirmed) => {
        if (!confirmed) return;
        runNeedfixAction(view, "transition", {
          needfix_id: needfixId,
          action: transitionAction,
          reason: confirmed.reason.slice(0, 1000),
          readiness_score: Number.isFinite(Number(message.readinessScore)) ? Math.max(0, Math.min(100, Number(message.readinessScore))) : null,
          duplicate_parent_id: confirmed.duplicateParentId.slice(0, 32),
          confirm: true,
          include_item: true,
        });
      }).catch((err) => {
        view.postMessage({ type: OUTBOUND_TYPES.needfixAction, action: "transition", payload: { ok: false, error: sanitizeErrorMessage(err) } });
      });
      break;
    }
    case "needfixArchive":
    case "needfixRestore":
    case "needfixPurge":
    case "needfixConvertPreview":
    case "needfixConvertCommit": {
      const needfixId = String(message.needfixId || "");
      if (!NEEDFIX_ID_RE.test(needfixId)) break;
      const action = {
        needfixArchive: "archive",
        needfixRestore: "restore",
        needfixPurge: "purge",
        needfixConvertPreview: "convertPreview",
        needfixConvertCommit: "convertCommit",
      }[message.type];
      if (action === "convertPreview") {
        const previewArgs = { needfix_id: needfixId };
        if (message.taskPlan && typeof message.taskPlan === "object" && !Array.isArray(message.taskPlan)) {
          previewArgs.task_plan = message.taskPlan;
        }
        runNeedfixAction(view, action, previewArgs);
        break;
      }
      confirmNeedfixRequest(action, needfixId).then((confirmed) => {
        if (!confirmed) return;
        const args = { needfix_id: needfixId };
        const reason = confirmed.reason.slice(0, 1000);
        if (action === "archive") Object.assign(args, { reason, confirm: true });
        if (action === "restore") Object.assign(args, { target_status: "captured", confirm: true });
        if (action === "purge") Object.assign(args, { audit_reason: reason, confirm: true });
        if (action === "convertCommit") {
          args.confirm = true;
          if (message.taskPlan && typeof message.taskPlan === "object" && !Array.isArray(message.taskPlan)) args.task_plan = message.taskPlan;
          args.plan_digest = String(message.planDigest || "").slice(0, 128);
        }
        runNeedfixAction(view, action, args);
      }).catch((err) => {
        view.postMessage({ type: OUTBOUND_TYPES.needfixAction, action, payload: { ok: false, error: sanitizeErrorMessage(err) } });
      });
      break;
    }
    case "requestSettings":
      pushSettings(view);
      break;
    case "updateClaudeAdvisorModel":
      updateClaudeAdvisorModel(view, message.model);
      break;
    case "updateTimeoutSettings":
      updateTimeoutSettings(view, message.reviewer_launch_seconds, message.validation_seconds);
      break;
    case "updateManagerChatSettings":
      updateManagerChatSettings(view, message.session_limit_usd, message.day_limit_usd, message.rotate_at_tokens);
      break;
    case "updateExchangeSettings":
      updateExchangeSettings(view, message.server_url, message.label, message.shared);
      break;
    case "updateCheckoutSettings":
      updateCheckoutSettings(view, message.worker_checkout, message.validation_checkout);
      break;
    case "exchangeSetToken":
      exchangeSetTokenFromDashboard(view);
      break;
    case "updateFeatureSetting":
      updateFeatureSetting(
        view,
        String(message.feature || ""),
        message.enabled,
        Number(message.expectedRevision),
      );
      break;
    case "updateModelSetting":
      updateModelSetting(
        view,
        String(message.provider || ""),
        String(message.adapter || ""),
        String(message.model || ""),
        message.enabled,
        Number(message.expectedRevision),
      );
      break;
    case "updateSourceGraphLanguage":
      updateSourceGraphLanguage(
        view,
        String(message.language || ""),
        message.enabled,
        Number(message.expectedRevision),
      );
      break;
    case "requestStorageCleanup":
      runStorageCleanup(view);
      break;
    case "requestStorageRegistrationPrune":
      runStorageRegistrationPrune(view);
      break;
    case "requestStorageRestore": {
      const batchId = String(message.batchId || "");
      if (STORAGE_BATCH_ID_RE.test(batchId)) runStorageRestore(view, batchId);
      break;
    }
    case "requestStoragePurge": {
      const batchId = String(message.batchId || "");
      if (STORAGE_BATCH_ID_RE.test(batchId)) runStoragePurge(view, batchId);
      break;
    }
    case "requestTerminalLogCleanup":
      runTerminalLogCleanup(view);
      break;
    case "requestTerminalLogRestore": {
      const batchId = String(message.batchId || "");
      if (STORAGE_BATCH_ID_RE.test(batchId)) runTerminalLogRestore(view, batchId);
      break;
    }
    case "requestTerminalLogPurge": {
      const batchId = String(message.batchId || "");
      if (STORAGE_BATCH_ID_RE.test(batchId)) runTerminalLogPurge(view, batchId);
      break;
    }
    case "requestTaskArchive": {
      const taskId = String(message.taskId || "");
      if (TASK_ID_RE.test(taskId)) runTaskArchive(view, taskId);
      break;
    }
    case "requestTaskRestart": {
      const taskId = String(message.taskId || "");
      if (TASK_ID_RE.test(taskId)) runTaskRestart(view, taskId);
      break;
    }
    case "requestTaskRestore": {
      const taskId = String(message.taskId || "");
      if (TASK_ID_RE.test(taskId)) runTaskRestore(view, taskId);
      break;
    }
    case "requestTaskCleanup":
      runTaskCleanup(view);
      break;
    case "requestTaskQuarantineRestore": {
      const batchId = String(message.batchId || "");
      if (STORAGE_BATCH_ID_RE.test(batchId)) runTaskQuarantineRestore(view, batchId);
      break;
    }
    case "requestTaskQuarantinePurge": {
      const batchId = String(message.batchId || "");
      if (STORAGE_BATCH_ID_RE.test(batchId)) runTaskQuarantinePurge(view, batchId);
      break;
    }
    case "requestRuntimeCleanup":
      runRuntimeCleanup(view);
      break;
    case "requestRuntimeRestore": {
      const batchId = String(message.batchId || "");
      if (STORAGE_BATCH_ID_RE.test(batchId)) runRuntimeRestore(view, batchId);
      break;
    }
    case "requestRuntimePurge": {
      const batchId = String(message.batchId || "");
      if (STORAGE_BATCH_ID_RE.test(batchId)) runRuntimePurge(view, batchId);
      break;
    }
    case "managerLoopStart": {
      const backendId = String(message.backendId || "");
      if (!MANAGER_LOOP_BACKENDS.has(backendId)) {
        view.postMessage({ type: OUTBOUND_TYPES.error, message: "invalid_backend_id" });
        return;
      }
      const model = String(message.model || "").trim();
      if (!model) {
        view.postMessage({ type: OUTBOUND_TYPES.error, message: "invalid_model" });
        return;
      }
      runManagerLoopAction(view, "start", { backend_id: backendId, model });
      break;
    }
    case "managerLoopEnsure": {
      runManagerLoopAction(view, "ensure", {});
      break;
    }
    case "managerLoopRestore": {
      runManagerLoopAction(view, "restore", {});
      break;
    }
    case "managerLoopRename": {
      const renameId = String(message.sessionId || "");
      if (!MANAGER_SESSION_ID_RE.test(renameId)) {
        view.postMessage({ type: OUTBOUND_TYPES.managerLoopAction, action: "rename", payload: { ok: false, error: "invalid_session_id" } });
        return;
      }
      const explicitTitle = String(message.title || "").trim().slice(0, 80);
      if (explicitTitle) {
        runManagerLoopAction(view, "rename", { session_id: renameId, title: explicitTitle });
      } else {
        const currentTitle = String(message.currentTitle || "");
        vscode.window.showInputBox({ prompt: "Session name", value: currentTitle }).then((input) => {
          const title = String(input || "").trim().slice(0, 80);
          if (title) runManagerLoopAction(view, "rename", { session_id: renameId, title });
        });
      }
      break;
    }
    case "managerLoopDelete": {
      const deleteId = String(message.sessionId || "");
      if (!MANAGER_SESSION_ID_RE.test(deleteId)) {
        view.postMessage({ type: OUTBOUND_TYPES.managerLoopAction, action: "discard", payload: { ok: false, error: "invalid_session_id" } });
        return;
      }
      vscode.window.showWarningMessage("Delete this manager session?", { modal: true }, "Delete").then((choice) => {
        if (choice === "Delete") runManagerLoopAction(view, "discard", { session_id: deleteId });
      });
      break;
    }
    case "managerLoopContinue": {
      const sessionId = String(message.sessionId || "");
      if (!MANAGER_SESSION_ID_RE.test(sessionId)) {
        view.postMessage({ type: OUTBOUND_TYPES.managerLoopAction, action: "continue", payload: { ok: false, error: "invalid_session_id" } });
        return;
      }
      // A picked model travels with the continue: the server pins it on this
      // conversation and the pick makes it the manager seat. An unlisted backend
      // or a half route is dropped, so the continue stays a plain one.
      const continueArgs = { session_id: sessionId };
      const continueBackendId = String(message.backendId || "");
      const continueModel = String(message.model || "").trim();
      if (MANAGER_LOOP_BACKENDS.has(continueBackendId) && continueModel) {
        continueArgs.backend_id = continueBackendId;
        continueArgs.model = continueModel;
      }
      runManagerLoopAction(view, "continue", continueArgs);
      break;
    }
    case "managerLoopNew": {
      runManagerLoopAction(view, "new", {});
      break;
    }
    case "managerLoopSend": {
      const text = String(message.text || "");
      if (!text.trim()) return;
      // The picker route travels with the turn; blank means "no selection"
      // and the server keeps the legacy policy-default pin behavior. An
      // unlisted backend is refused here, like Start, before any MCP call.
      const sendBackendId = String(message.backendId || "");
      const sendModel = String(message.model || "").trim();
      const sendReasoning = String(message.reasoning || "").trim().toLowerCase();
      // Refusals answer on the send action channel: the panel set Running
      // optimistically and only a send reply reverts it and restores the text.
      if (sendBackendId && !MANAGER_LOOP_BACKENDS.has(sendBackendId)) {
        view.postMessage({ type: OUTBOUND_TYPES.managerLoopAction, action: "send", payload: { ok: false, error: "invalid_backend_id" } });
        return;
      }
      if (sendReasoning && !["low", "medium", "high", "xhigh", "max"].includes(sendReasoning)) {
        view.postMessage({ type: OUTBOUND_TYPES.managerLoopAction, action: "send", payload: { ok: false, error: "invalid_reasoning_level" } });
        return;
      }
      const sendImages = message.images == null ? [] : message.images;
      const imagesValid =
        Array.isArray(sendImages) &&
        sendImages.length <= MANAGER_CHAT_IMAGE_LIMIT &&
        sendImages.every(
          (image) =>
            image &&
            typeof image.data === "string" &&
            image.data.length <= MANAGER_CHAT_IMAGE_MAX_BASE64 &&
            /^[A-Za-z0-9+/]*={0,2}$/.test(image.data),
        );
      if (!imagesValid) {
        view.postMessage({ type: OUTBOUND_TYPES.managerLoopAction, action: "send", payload: { ok: false, error: "invalid_images" } });
        return;
      }
      const sendArgs = { text, backend_id: sendBackendId, model: sendModel, reasoning: sendReasoning };
      // The webview's per-send id lets the polled user_message/queue_dropped
      // events name the send they answer. An invalid id is dropped, never a
      // reason to refuse the send.
      if (typeof message.clientId === "string" && /^[A-Za-z0-9_-]{1,64}$/.test(message.clientId)) {
        sendArgs.client_id = message.clientId;
      }
      if (sendImages.length) {
        sendArgs.images = sendImages.map((image) => ({ name: String(image.name || "").slice(0, 200), data: image.data }));
      }
      runManagerLoopAction(view, "send", sendArgs);
      break;
    }
    case "managerLoopRotate": {
      const rotateArgs = { reason: String(message.reason || "").slice(0, 1000) };
      // keep/drop are optional owner notes; send them only when non-empty so a
      // reason-only rotate keeps its exact arguments. The server clips to 500 too.
      const rotateKeep = String(message.keep || "").slice(0, 500);
      const rotateDrop = String(message.drop || "").slice(0, 500);
      if (rotateKeep.trim()) rotateArgs.keep = rotateKeep;
      if (rotateDrop.trim()) rotateArgs.drop = rotateDrop;
      runManagerLoopAction(view, "rotate", rotateArgs);
      break;
    }
    case "managerLoopClose":
      vscode.window.showWarningMessage("Close this manager session?", { modal: true }, "Close").then((choice) => {
        if (choice === "Close") runManagerLoopAction(view, "close", {});
      });
      break;
    case "managerLoopStop":
      runManagerLoopAction(view, "stop", {});
      break;
    case "managerLoopStatus":
      pushManagerLoopStatus(view);
      break;
    case "managerLoopEvents": {
      const sessionId = String(message.sessionId || "");
      if (!MANAGER_SESSION_ID_RE.test(sessionId)) return;
      const afterSeq = Number(message.afterSeq);
      pushManagerLoopEvents(view, sessionId, Number.isFinite(afterSeq) && afterSeq >= 0 ? afterSeq : 0);
      break;
    }
    default:
      break;
  }
}

function nonce() {
  return crypto.randomBytes(16).toString("hex");
}

function applyWebviewOptions(webview, extensionUri) {
  webview.options = {
    enableScripts: true,
    localResourceRoots: [vscode.Uri.joinPath(extensionUri, "media")],
  };
}

const CODING_FOUNDATION_CARD_KEYS = ["development_rules", "skills", "tool_recipes", "semantic_edit_coverage"];
const CODING_FOUNDATION_SCHEMAS = {
  development_rules: "aiworkhub.dashboard.development_rules.v1",
  skills: "aiworkhub.dashboard.skills.v1",
  tool_recipes: "aiworkhub.dashboard.tool_recipes.v1",
  semantic_edit_coverage: "aiworkhub.dashboard.semantic_edit_coverage.v1",
};
const CODING_FOUNDATION_LABELS = {
  development_rules: "Development Rules",
  skills: "Skills",
  tool_recipes: "Tool Recipes",
  semantic_edit_coverage: "Semantic Edit",
};

function codingFoundationBoundedCount(value) {
  if (typeof value !== "number" || !Number.isFinite(value) || value < 0 || !Number.isInteger(value)) {
    return null;
  }
  return value;
}

function codingFoundationBoundText(value, limit) {
  const text = String(value == null ? "" : value);
  if (limit === false) return text;
  const max = limit || 80;
  if (text.length <= max) return text;
  return text.slice(0, Math.max(0, max - 1)) + "…";
}

function codingFoundationJoinParts(parts, limit) {
  const kept = [];
  for (let i = 0; i < parts.length; i += 1) {
    if (typeof parts[i] === "string" && parts[i]) kept.push(parts[i]);
  }
  return codingFoundationBoundText(kept.join(" · "), limit);
}

function codingFoundationMeasuredCount(projection, keys) {
  if (!projection || typeof projection !== "object") return null;
  for (let i = 0; i < keys.length; i += 1) {
    const counted = codingFoundationBoundedCount(projection[keys[i]]);
    if (counted != null) return counted;
  }
  return null;
}

function codingFoundationCountLabel(value, suffix) {
  if (value === "unknown") return "UNKNOWN " + suffix;
  const counted = codingFoundationBoundedCount(value);
  if (counted == null) return "";
  return counted + " " + suffix;
}

function codingFoundationSectionCount(section, keys, suffix) {
  if (!section || typeof section !== "object") return "";
  if (section.state === "unknown") return "UNKNOWN " + suffix;
  if (section.state !== "measured") return "";
  const counted = codingFoundationMeasuredCount(section, keys);
  return counted == null ? "" : counted + " " + suffix;
}
function codingFoundationCardModel(kind, projection) {
  if (!projection || typeof projection !== "object" || Array.isArray(projection)) return null;
  if (projection.schema_id != null && projection.schema_id !== CODING_FOUNDATION_SCHEMAS[kind]) return null;
  const state = projection.state;
  if (typeof state !== "string" || !state) return null;
  const label = CODING_FOUNDATION_LABELS[kind] || kind;
  if (state === "no_sample") {
    // NF-2026-01181. A repository with no manifest has measured nothing, but
    // "No sample / No evidence" names neither the cause nor the fix. When the
    // projection says WHY, the card says it and gives the path to create.
    if (kind === "development_rules" && projection.reason === "manifest_absent") {
      const manifestPath = typeof projection.manifest_path === "string" && projection.manifest_path
        ? codingFoundationBoundText(projection.manifest_path, 120)
        : "No manifest";
      return { state: state, value: "No manifest", detail: manifestPath, breakdown: manifestPath, title: label + ": no manifest" };
    }
    return { state: state, value: "No sample", detail: "No evidence", breakdown: "No evidence", title: label + ": no sample" };
  }
  if (state === "unknown") {
    return { state: state, value: "UNKNOWN", detail: "No evidence", breakdown: "No evidence", title: label + ": unknown" };
  }
  if (state === "unavailable") {
    const reason = typeof projection.reason === "string" && projection.reason
      ? codingFoundationBoundText(projection.reason, 48)
      : "No evidence";
    return { state: state, value: "Unavailable", detail: reason, breakdown: reason, title: label + " unavailable" };
  }
  if (state === "invalid") {
    return { state: state, value: "Unavailable", detail: "Invalid evidence", breakdown: "Invalid evidence", title: label + " invalid" };
  }
  if (state !== "measured") return null;
  if (kind === "development_rules") {
    const declared = codingFoundationBoundedCount(projection.declared_rule_count);
    const resolved = codingFoundationBoundedCount(projection.resolved_rule_count);
    const violations = projection.violation_evidence_state === "measured"
      ? codingFoundationBoundedCount(projection.violation_count)
      : null;
    const version = typeof projection.version === "string" ? codingFoundationBoundText(projection.version, 16) : "";
    const detail = codingFoundationJoinParts([
      resolved == null ? "" : resolved + " applicable",
      violations == null ? "" : violations + " viol",
      version,
    ]) || "Measured";
    return {
      state: state,
      value: declared == null ? "Measured" : declared + " rules",
      detail: detail,
      breakdown: detail,
      title: label + " measured",
    };
  }
  if (kind === "skills") {
    const count = codingFoundationMeasuredCount(projection, ["count", "returned_count"]);
    const lifecycle = projection.lifecycle && typeof projection.lifecycle === "object"
      ? projection.lifecycle
      : null;
    const proposed = lifecycle ? codingFoundationBoundedCount(lifecycle.proposed) : null;
    const active = lifecycle ? codingFoundationBoundedCount(lifecycle.active) : null;
    const retired = lifecycle ? codingFoundationBoundedCount(lifecycle.retired) : null;
    const reasons = Array.isArray(projection.active_non_injectable_reasons)
      ? projection.active_non_injectable_reasons.slice()
      : [];
    if (reasons.length === 0 && typeof projection.active_non_injectable_reason === "string") {
      const legacyReason = projection.active_non_injectable_reason;
      if (legacyReason) reasons.push(legacyReason);
    }
    const reasonSummary = reasons.join(", ")
      + (projection.active_non_injectable_reasons_truncated ? " …" : "");
    const lifecycleLine = proposed == null || active == null || retired == null
      ? ""
      : proposed + " proposed · " + active + " active · " + retired + " retired";
    const breakdown = codingFoundationJoinParts([
      lifecycleLine,
      codingFoundationCountLabel(projection.injectable_count, "injectable"),
      codingFoundationSectionCount(
        projection.selection_injection, ["count", "returned_count"], "selection/injection receipts"
      ),
      codingFoundationCountLabel(projection.accepted_evidence_count, "accepted"),
      codingFoundationCountLabel(projection.distinct_actor_count, "actors"),
      reasonSummary,
    ], false) || "Measured";
    return {
      state: state,
      value: count == null ? "Measured" : count + " skills",
      detail: codingFoundationBoundText(lifecycleLine || "Measured", 72),
      breakdown: breakdown,
      title: label + " measured",
    };
  }
  if (kind === "semantic_edit_coverage") {
    const measured = codingFoundationBoundedCount(projection.measured_runs);
    const unmeasured = codingFoundationCountLabel(projection.unmeasured_runs, "unmeasured");
    const adapterSummary = Array.isArray(projection.adapters)
      ? projection.adapters.slice(0, 8).map((adapter) => {
        if (!adapter || typeof adapter !== "object") return "";
        const name = codingFoundationBoundText(adapter.name, 32);
        const adapterMeasured = codingFoundationBoundedCount(adapter.measured_attempts);
        const adapterUnmeasured = codingFoundationBoundedCount(adapter.unmeasured_attempts);
        const semantic = codingFoundationBoundedCount(adapter.semantic_only_attempts);
        const raw = codingFoundationBoundedCount(adapter.raw_only_attempts);
        const mixed = codingFoundationBoundedCount(adapter.mixed_attempts);
        if (!name) return "";
        return name + " "
          + (adapterMeasured == null ? "?" : adapterMeasured) + " measured/"
          + (adapterUnmeasured == null ? "?" : adapterUnmeasured) + " unmeasured; "
          + (semantic == null ? "?" : semantic) + " semantic/"
          + (raw == null ? "?" : raw) + " raw/"
          + (mixed == null ? "?" : mixed) + " mixed";
      }).filter(Boolean).join(" · ")
      : "";
    const breakdown = codingFoundationJoinParts([
      unmeasured,
      codingFoundationCountLabel(projection.changed_paths, "paths"),
      codingFoundationCountLabel(projection.range_count, "ranges"),
      codingFoundationCountLabel(projection.bytes_changed, "bytes"),
      codingFoundationCountLabel(projection.paths_raw_only, "raw-only"),
      codingFoundationCountLabel(projection.declared_exceptions, "declared"),
      codingFoundationCountLabel(projection.derived_exceptions, "derived"),
      adapterSummary,
      projection.byte_coverage_rate == null ? "" : projection.byte_coverage_rate + "% bytes",
    ], false) || "Measured";
    return {
      state: state,
      value: measured == null ? "Measured" : measured + " measured",
      detail: codingFoundationBoundText(unmeasured || "Measured", 72),
      breakdown: breakdown,
      title: label + " measured",
    };
  }
  const count = codingFoundationMeasuredCount(projection, ["count", "registry_count", "returned_count"]);
  const usage = projection.usage && typeof projection.usage === "object" ? projection.usage : null;
  const usageState = usage && typeof usage.state === "string" ? usage.state : "";
  const discovery = codingFoundationBoundedCount(projection.discovery_count);
  const usageBreakdown = usageState === "unknown"
    ? "UNKNOWN usage"
    : usageState === "measured"
      ? codingFoundationJoinParts([
        codingFoundationCountLabel(usage.used_count, "used"),
        codingFoundationCountLabel(usage.unused_count, "unused"),
        codingFoundationCountLabel(usage.run_count, "runs"),
        codingFoundationCountLabel(usage.attributed_run_count, "attributed"),
        codingFoundationCountLabel(usage.unattributed_run_count, "unattributed"),
        codingFoundationCountLabel(usage.distinct_actor_count, "actors"),
      ], false)
      : "";
  const compactUsage = usageState === "unknown"
    ? "UNKNOWN usage"
    : usageState === "measured"
      ? codingFoundationJoinParts([
        codingFoundationCountLabel(usage.used_count, "used"),
        codingFoundationCountLabel(usage.unused_count, "unused"),
      ], 72)
      : "";
  const breakdown = codingFoundationJoinParts([
    usageBreakdown,
    discovery == null ? "" : discovery + " discovered",
  ], false) || "Measured";
  return {
    state: state,
    value: count == null ? "Measured" : count + " recipes",
    detail: compactUsage || (discovery == null ? "Measured" : discovery + " discovered"),
    breakdown: breakdown,
    title: label + " measured",
  };
}

// NF-2026-01399. The Skills WINDOW. This panel used to render one aggregate
// string -- "0 injectable · 8 selection/injection receipts · 2 accepted · 2
// actors · unknown" -- which answers none of the questions an owner actually
// asks: which skills exist, what each one does, why it is not reaching
// workers, and how many times and when each was injected. Everything below
// reads the projection's per-record `records` list and renders it.
//
// Two constraints shape the implementation, and both are deliberate:
//
//   * No innerHTML, anywhere. An identity, a note, a mined source anchor and a
//     procedure step are all untrusted STORED text, and a step containing
//     "<img onerror=...>" has to read as exactly those characters. textContent
//     is that escape, and unlike a helper call it cannot be forgotten on one
//     field and still look right on the others.
//   * Layout is set through the CSSOM (`node.style.prop = ...`), never a style
//     attribute and never an inline <style>. This page's CSP is
//     `style-src ${webview.cspSource}` with no nonce and no 'unsafe-inline',
//     so both of those are blocked outright while CSSOM assignment is not.
//     Every value below is a VS Code theme variable this dashboard already
//     uses, and every node keeps a stable class name so a stylesheet in
//     media/app.css can take the layout over without touching this file.
const CODING_FOUNDATION_SKILL_REASONS = {
  activation_evidence_below_two_distinct_actors:
    "needs accepted evidence from 2 different workers",
  unresolved_negative_evidence:
    "blocked by negative evidence nobody has resolved",
  lifecycle_state_is_proposed_not_active:
    "has the evidence but is still proposed, so no manager has activated it",
  lifecycle_state_is_retired: "retired, so no worker is offered it",
};
const CODING_FOUNDATION_SKILL_COLUMNS = [
  "Skill", "What it does", "Status", "Evidence", "Used", "Last evidence",
];
const CODING_FOUNDATION_SKILL_STYLES = {
  window: { display: "grid", gap: "12px" },
  kpis: { display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(9rem, 1fr))", gap: "8px" },
  kpi: {
    display: "grid", gap: "2px", padding: "8px 10px", borderRadius: "4px",
    background: "var(--vscode-editorWidget-background)",
    border: "1px solid var(--vscode-editorWidget-border)",
  },
  kpiValue: { fontSize: "1.4em", fontWeight: "600", color: "var(--vscode-foreground)" },
  kpiLabel: { fontSize: "0.85em", color: "var(--vscode-descriptionForeground)" },
  sentence: { margin: "0", color: "var(--vscode-foreground)" },
  // Columns do not stack without a media query, and media/app.css is not this
  // card's to edit, so the table scrolls horizontally instead of clipping.
  // Nothing is ever hidden: every cell wraps and every row stays reachable.
  scroll: { overflowX: "auto", overscrollBehavior: "contain" },
  table: { width: "100%", minWidth: "44rem", borderCollapse: "collapse", textAlign: "left" },
  caption: {
    captionSide: "top", textAlign: "left", paddingBottom: "4px",
    color: "var(--vscode-descriptionForeground)",
  },
  th: {
    padding: "6px 8px", fontWeight: "600", textAlign: "left",
    color: "var(--vscode-descriptionForeground)",
    borderBottom: "1px solid var(--vscode-editorWidget-border)",
  },
  rowHeader: {
    padding: "6px 8px", fontWeight: "600", textAlign: "left", verticalAlign: "top",
    color: "var(--vscode-foreground)", overflowWrap: "anywhere",
    borderBottom: "1px solid var(--vscode-editorWidget-border)",
  },
  td: {
    padding: "6px 8px", verticalAlign: "top", overflowWrap: "anywhere",
    color: "var(--vscode-foreground)",
    borderBottom: "1px solid var(--vscode-editorWidget-border)",
  },
  pill: {
    display: "inline-block", padding: "0 6px", borderRadius: "8px", fontSize: "0.85em",
    background: "var(--vscode-badge-background)", color: "var(--vscode-badge-foreground)",
    border: "1px solid var(--vscode-contrastBorder, transparent)",
  },
  badge: {
    display: "inline-block", marginLeft: "6px", padding: "0 5px", borderRadius: "8px",
    fontSize: "0.8em", background: "var(--vscode-editorWidget-background)",
    color: "var(--vscode-descriptionForeground)",
    border: "1px solid var(--vscode-editorWidget-border)",
  },
  muted: { color: "var(--vscode-descriptionForeground)" },
  reason: { display: "block", marginTop: "2px", color: "var(--vscode-foreground)" },
  details: { marginTop: "2px" },
  summary: { cursor: "pointer", color: "var(--vscode-textLink-foreground)" },
  detailBody: { display: "grid", gap: "6px", paddingTop: "4px" },
  chips: { display: "flex", flexWrap: "wrap", gap: "4px", listStyle: "none", margin: "0", padding: "0" },
  list: { margin: "0", paddingLeft: "1.1em" },
  empty: { margin: "0", color: "var(--vscode-descriptionForeground)" },
  runtimeTable: { width: "100%", borderCollapse: "collapse", textAlign: "left" },
  dim: { opacity: "0.6" },
};

function codingFoundationEl(doc, tag, options) {
  const node = doc.createElement(tag);
  const opts = options || {};
  if (opts.className) node.className = opts.className;
  // Text is set as TEXT. See this block's header comment for why, and note
  // that the token this file is forbidden to contain cannot appear even in a
  // comment: these bodies are serialized into the Webview and the popup test
  // asserts the generated string does not carry it.
  if (opts.text != null) node.textContent = String(opts.text);
  if (opts.style && node.style) {
    const names = Object.keys(opts.style);
    for (let i = 0; i < names.length; i += 1) node.style[names[i]] = opts.style[names[i]];
  }
  if (opts.attrs && typeof node.setAttribute === "function") {
    const keys = Object.keys(opts.attrs);
    for (let i = 0; i < keys.length; i += 1) node.setAttribute(keys[i], opts.attrs[keys[i]]);
  }
  if (opts.parent && typeof opts.parent.appendChild === "function") opts.parent.appendChild(node);
  return node;
}

// NF-2026-01424. Reading a bounded `records` list and disclosing its bound is
// the same job for every per-record foundation window, so it has one owner and
// each window adds only the tallies its own subject needs.
function codingFoundationRecordRows(projection) {
  if (!projection || typeof projection !== "object" || Array.isArray(projection)) return null;
  // An absent `records` is not an empty registry: the summary snapshot omits
  // the field on every poll. Only an array is a measurement.
  if (!Array.isArray(projection.records)) return null;
  const rows = [];
  for (let i = 0; i < projection.records.length; i += 1) {
    const row = projection.records[i];
    if (row && typeof row === "object" && !Array.isArray(row)) rows.push(row);
  }
  // Above the bound `records_total` is the string "unknown", which is not a
  // count, so the shown rows become the total and `totalExact` says they are a
  // floor rather than the population.
  const declared = codingFoundationBoundedCount(projection.records_total);
  const truncated = projection.records_truncated === true;
  return {
    rows: rows,
    truncated: truncated,
    total: declared == null ? rows.length : declared,
    totalExact: declared != null && !truncated,
  };
}

function codingFoundationRecordTotal(model) {
  return model.totalExact ? String(model.total) : model.rows.length + "+";
}

function codingFoundationSkillRowModel(projection) {
  const base = codingFoundationRecordRows(projection);
  if (base === null) return null;
  let injectable = 0;
  let active = 0;
  let waiting = 0;
  for (let i = 0; i < base.rows.length; i += 1) {
    if (base.rows[i].injectable === true) injectable += 1;
    if (base.rows[i].effective_lifecycle === "active") active += 1;
    if (base.rows[i].injectable_reason === "activation_evidence_below_two_distinct_actors") waiting += 1;
  }
  return {
    rows: base.rows,
    truncated: base.truncated,
    total: base.total,
    totalExact: base.totalExact,
    injectable: injectable,
    active: active,
    waiting: waiting,
    injectedCards: codingFoundationBoundedCount(projection.records_injected_card_count),
  };
}

function codingFoundationSkillReason(row) {
  if (row.injectable === true) return "reaching workers now";
  const reason = typeof row.injectable_reason === "string" ? row.injectable_reason : "";
  // hasOwnProperty, not a bare lookup: a reason named "constructor" would
  // otherwise resolve against Object.prototype and render a function body.
  const known = Object.prototype.hasOwnProperty.call(CODING_FOUNDATION_SKILL_REASONS, reason)
    ? CODING_FOUNDATION_SKILL_REASONS[reason]
    : "";
  // An untranslated reason is shown verbatim rather than dropped: a reason
  // nobody has written a sentence for must not read as no reason at all.
  const text = known || reason || "not reaching workers; no reason was recorded";
  if (reason !== "activation_evidence_below_two_distinct_actors") return text;
  const actors = Array.isArray(row.accepted_actor_ids) ? row.accepted_actor_ids : [];
  const named = actors.slice(0, 4).map(String).join(", ");
  return text + "; has " + actors.length + (named ? " (" + named + ")" : "");
}

function codingFoundationSkillStatus(row) {
  if (row.injectable === true) return "Reaching workers";
  const lifecycle = typeof row.effective_lifecycle === "string" ? row.effective_lifecycle : "";
  if (lifecycle === "retired") return "Retired";
  if (lifecycle === "active") return "Active, blocked";
  return "Waiting";
}

function codingFoundationSkillEvidence(row) {
  const counts = row.evidence_by_outcome && typeof row.evidence_by_outcome === "object"
    ? row.evidence_by_outcome
    : {};
  const accepted = codingFoundationBoundedCount(counts.accepted);
  const negative = codingFoundationBoundedCount(counts.negative);
  const actors = Array.isArray(row.accepted_actor_ids) ? row.accepted_actor_ids.length : 0;
  return "accepted ✓ " + (accepted == null ? "?" : accepted)
    + " / negative ✗ " + (negative == null ? "?" : negative)
    + " / " + actors + (actors === 1 ? " actor" : " actors");
}

function codingFoundationSkillUsed(row) {
  const cards = codingFoundationBoundedCount(row.injected_cards);
  // Unmeasured and zero are different facts and must not share a sentence.
  if (cards == null) return "Not measured";
  if (cards === 0) return "Never injected";
  const last = typeof row.last_injected_at === "string" && row.last_injected_at
    ? row.last_injected_at
    : "never";
  return "Injected into " + cards + (cards === 1 ? " card" : " cards") + ", last " + last;
}

function codingFoundationSkillLastEvidence(row) {
  const history = Array.isArray(row.evidence) ? row.evidence : [];
  if (history.length === 0) return "No evidence yet";
  const last = history[history.length - 1] && typeof history[history.length - 1] === "object"
    ? history[history.length - 1]
    : {};
  const parts = [];
  if (last.outcome) parts.push(String(last.outcome));
  if (last.actor_id) parts.push(String(last.actor_id));
  if (last.timestamp) parts.push(String(last.timestamp));
  return parts.length ? parts.join(" · ") : "No evidence yet";
}

function codingFoundationSkillSentence(model) {
  const total = codingFoundationRecordTotal(model);
  const clause = model.waiting
    ? model.waiting + (model.waiting === 1 ? " waits" : " wait")
      + " for accepted evidence from 2 different workers"
    : "";
  // Above the row bound every count in this sentence counts the SHOWN rows, so
  // the sentence scopes itself to them. One page read as the whole registry is
  // how "no skill reaches workers" becomes a claim the evidence cannot carry.
  if (model.injectable === 0) {
    return (model.totalExact
      ? "No skill reaches workers yet: "
      : "No skill among the " + model.rows.length + " shown reaches workers: ")
      + model.active + " of " + total
      + " are active" + (clause ? "; " + clause : "") + ".";
  }
  return (model.totalExact ? "" : "at least ") + model.injectable + " of " + total
    + (model.totalExact ? " skills" : " shown skills") + " reach workers; "
    + (model.rows.length - model.injectable) + " do not"
    + (clause ? ", and " + clause : "") + ".";
}

function codingFoundationSkillKpis(model) {
  // Same discipline for the tiles: above the bound these two tallies count the
  // shown rows only and say so. The total tile already discloses it as "N+",
  // and the cards tile is counted over every receipt rather than over this
  // page, so neither takes the suffix.
  const shown = model.totalExact ? "" : " (first " + model.rows.length + " shown)";
  return [
    { label: "Total skills", value: codingFoundationRecordTotal(model) },
    { label: "Active & injectable", value: String(model.injectable) + shown },
    { label: "Waiting for evidence", value: String(model.waiting) + shown },
    {
      label: "Cards that received a skill",
      value: model.injectedCards == null ? "Not measured" : String(model.injectedCards),
    },
  ];
}

function codingFoundationSkillTextList(doc, host, label, values, empty, tag) {
  const styles = CODING_FOUNDATION_SKILL_STYLES;
  const items = Array.isArray(values) ? values : [];
  const section = codingFoundationEl(doc, "div", { parent: host });
  codingFoundationEl(doc, "strong", { parent: section, text: label });
  if (items.length === 0) {
    codingFoundationEl(doc, "p", { parent: section, style: styles.empty, text: empty });
    return section;
  }
  const list = codingFoundationEl(doc, tag || "ul", { parent: section, style: styles.list });
  for (let i = 0; i < items.length; i += 1) {
    codingFoundationEl(doc, "li", { parent: list, text: String(items[i]) });
  }
  return section;
}

function codingFoundationSkillChips(doc, host, vocabulary) {
  const styles = CODING_FOUNDATION_SKILL_STYLES;
  const vocab = vocabulary && typeof vocabulary === "object" && !Array.isArray(vocabulary)
    ? vocabulary
    : {};
  const section = codingFoundationEl(doc, "div", { parent: host });
  codingFoundationEl(doc, "strong", { parent: section, text: "Vocabulary" });
  const chips = [];
  const scalars = [
    ["task family", vocab.task_family], ["stage", vocab.stage],
    ["path or symbol", vocab.path_or_symbol], ["risk", vocab.risk],
  ];
  for (let i = 0; i < scalars.length; i += 1) {
    if (scalars[i][1]) chips.push(scalars[i][0] + ": " + String(scalars[i][1]));
  }
  const lists = [["trigger", vocab.triggers], ["applies to", vocab.applicability]];
  for (let i = 0; i < lists.length; i += 1) {
    const values = Array.isArray(lists[i][1]) ? lists[i][1] : [];
    for (let j = 0; j < values.length; j += 1) {
      chips.push(lists[i][0] + ": " + String(values[j]));
    }
  }
  if (chips.length === 0) {
    codingFoundationEl(doc, "p", {
      parent: section, style: styles.empty, text: "No selection vocabulary declared",
    });
    return section;
  }
  const list = codingFoundationEl(doc, "ul", { parent: section, style: styles.chips });
  for (let i = 0; i < chips.length; i += 1) {
    const item = codingFoundationEl(doc, "li", { parent: list });
    codingFoundationEl(doc, "span", {
      parent: item, className: "coding-foundation-skills-chip",
      style: styles.pill, text: chips[i],
    });
  }
  return section;
}

function codingFoundationSkillHistory(doc, host, row) {
  const styles = CODING_FOUNDATION_SKILL_STYLES;
  const history = Array.isArray(row.evidence) ? row.evidence : [];
  const section = codingFoundationEl(doc, "div", { parent: host });
  codingFoundationEl(doc, "strong", { parent: section, text: "Evidence history" });
  if (history.length === 0) {
    codingFoundationEl(doc, "p", {
      parent: section, style: styles.empty, text: "No evidence recorded yet",
    });
    return section;
  }
  const list = codingFoundationEl(doc, "ul", { parent: section, style: styles.list });
  for (let i = 0; i < history.length; i += 1) {
    const item = history[i] && typeof history[i] === "object" ? history[i] : {};
    const parts = [];
    if (item.outcome) parts.push(String(item.outcome));
    if (item.actor_id) parts.push(String(item.actor_id));
    if (item.source) parts.push(String(item.source));
    if (item.timestamp) parts.push(String(item.timestamp));
    if (item.note) parts.push(String(item.note));
    codingFoundationEl(doc, "li", {
      parent: list,
      text: parts.length ? parts.join(" · ") : "entry recorded with no detail",
    });
  }
  return section;
}

function codingFoundationSkillDetails(doc, host, row) {
  const styles = CODING_FOUNDATION_SKILL_STYLES;
  // <details>/<summary> is focusable and operable from the keyboard with no
  // script and no ARIA, which is why it is used instead of a custom toggle.
  const details = codingFoundationEl(doc, "details", {
    className: "coding-foundation-skills-details", style: styles.details, parent: host,
  });
  codingFoundationEl(doc, "summary", {
    parent: details, style: styles.summary,
    text: "Steps, vocabulary and evidence for "
      + codingFoundationBoundText(row.identity, 64),
  });
  const body = codingFoundationEl(doc, "div", { parent: details, style: styles.detailBody });
  codingFoundationSkillTextList(
    doc, body, "Procedure steps", row.procedure_steps, "No procedure steps recorded", "ol"
  );
  codingFoundationSkillTextList(
    doc, body, "Avoid", row.avoid_rules, "No avoid rules recorded", "ul"
  );
  codingFoundationSkillChips(doc, body, row.vocabulary);
  codingFoundationSkillHistory(doc, body, row);
  const selected = codingFoundationBoundedCount(row.selection_count);
  codingFoundationEl(doc, "p", {
    parent: body, style: styles.empty,
    text: "Lifecycle: stored " + (row.stored_lifecycle || "unknown")
      + ", effective " + (row.effective_lifecycle || "unknown")
      + " · selected " + (selected == null ? "?" : selected)
      + (selected === 1 ? " time, last " : " times, last ")
      + (row.last_selected_at ? String(row.last_selected_at) : "never"),
  });
  return details;
}

function codingFoundationSkillTableRow(doc, body, row) {
  const styles = CODING_FOUNDATION_SKILL_STYLES;
  const tr = codingFoundationEl(doc, "tr", {
    className: "coding-foundation-skills-row", parent: body,
  });
  const nameCell = codingFoundationEl(doc, "th", {
    parent: tr, style: styles.rowHeader, attrs: { scope: "row" },
  });
  codingFoundationEl(doc, "span", {
    parent: nameCell, text: codingFoundationBoundText(row.identity, 64),
  });
  codingFoundationEl(doc, "span", {
    parent: nameCell, style: styles.muted,
    text: " " + codingFoundationBoundText(row.version, 24),
  });
  if (row.mined === true) {
    codingFoundationEl(doc, "span", { parent: nameCell, style: styles.badge, text: "mined" });
  }
  codingFoundationEl(doc, "td", {
    parent: tr, style: styles.td,
    text: row.what_it_does ? String(row.what_it_does) : "No procedure step recorded",
  });
  const statusCell = codingFoundationEl(doc, "td", { parent: tr, style: styles.td });
  // The pill carries the status WORD. Colour never carries it alone.
  codingFoundationEl(doc, "span", {
    parent: statusCell, className: "coding-foundation-skills-pill",
    style: styles.pill, text: codingFoundationSkillStatus(row),
  });
  codingFoundationEl(doc, "span", {
    parent: statusCell, style: styles.reason, text: codingFoundationSkillReason(row),
  });
  codingFoundationEl(doc, "td", {
    parent: tr, style: styles.td, text: codingFoundationSkillEvidence(row),
  });
  codingFoundationEl(doc, "td", {
    parent: tr, style: styles.td, text: codingFoundationSkillUsed(row),
  });
  codingFoundationEl(doc, "td", {
    parent: tr, style: styles.td, text: codingFoundationSkillLastEvidence(row),
  });
  const detailRow = codingFoundationEl(doc, "tr", {
    className: "coding-foundation-skills-detail-row", parent: body,
  });
  const detailCell = codingFoundationEl(doc, "td", {
    parent: detailRow, style: styles.td,
    attrs: { colspan: String(CODING_FOUNDATION_SKILL_COLUMNS.length) },
  });
  codingFoundationSkillDetails(doc, detailCell, row);
  return tr;
}

// NF-2026-01424. The window CHROME -- empty state, KPI tiles, pipeline
// sentence, scrolling table with scoped column headers, truncation caption and
// one row per record -- is identical for every per-record foundation window,
// so there is one renderer and `spec` carries what differs: the class prefix
// every node keeps, the columns, and the three builders that know the subject.
// The Tool Recipes window reuses this rather than forking a second copy of it.
function codingFoundationRecordWindow(doc, host, model, spec) {
  const styles = CODING_FOUNDATION_SKILL_STYLES;
  const root = codingFoundationEl(doc, "div", {
    className: spec.prefix, style: styles.window, parent: host,
  });
  if (model.rows.length === 0) {
    codingFoundationEl(doc, "p", {
      className: spec.prefix + "-empty", style: styles.empty, parent: root,
      text: spec.empty,
    });
    return root;
  }
  const kpis = codingFoundationEl(doc, "div", {
    className: spec.prefix + "-kpis", style: styles.kpis, parent: root,
  });
  const tiles = spec.kpis(model);
  for (let i = 0; i < tiles.length; i += 1) {
    const tile = codingFoundationEl(doc, "div", {
      className: spec.prefix + "-kpi", style: styles.kpi, parent: kpis,
    });
    codingFoundationEl(doc, "strong", {
      parent: tile, style: styles.kpiValue, text: tiles[i].value,
    });
    codingFoundationEl(doc, "span", {
      parent: tile, style: styles.kpiLabel, text: tiles[i].label,
    });
  }
  codingFoundationEl(doc, "p", {
    className: spec.prefix + "-pipeline", style: styles.sentence, parent: root,
    text: spec.sentence(model),
  });
  const scroll = codingFoundationEl(doc, "div", {
    className: spec.prefix + "-scroll", style: styles.scroll, parent: root,
  });
  const table = codingFoundationEl(doc, "table", {
    className: spec.prefix + "-table", style: styles.table, parent: scroll,
  });
  if (model.truncated) {
    codingFoundationEl(doc, "caption", {
      parent: table, style: styles.caption,
      text: "Showing the first " + model.rows.length + " " + spec.caption,
    });
  }
  const headRow = codingFoundationEl(doc, "tr", {
    parent: codingFoundationEl(doc, "thead", { parent: table }),
  });
  for (let i = 0; i < spec.columns.length; i += 1) {
    codingFoundationEl(doc, "th", {
      parent: headRow, style: styles.th, attrs: { scope: "col" },
      text: spec.columns[i],
    });
  }
  const body = codingFoundationEl(doc, "tbody", { parent: table });
  for (let i = 0; i < model.rows.length; i += 1) {
    spec.row(doc, body, model.rows[i]);
  }
  return root;
}

function codingFoundationSkillsWindow(doc, host, model) {
  return codingFoundationRecordWindow(doc, host, model, {
    prefix: "coding-foundation-skills",
    empty: "No skills yet. Nothing has been proposed, so nothing can reach a worker.",
    caption: "stored records; the registry holds more.",
    columns: CODING_FOUNDATION_SKILL_COLUMNS,
    kpis: codingFoundationSkillKpis,
    sentence: codingFoundationSkillSentence,
    row: codingFoundationSkillTableRow,
  });
}

// NF-2026-01424. The Tool Recipes WINDOW. This panel reported "29 recipes" over
// one aggregate line -- "14 used · 15 unused · 132 runs · 117 attributed · 15
// unattributed · 2 actors" -- which answers none of the questions an owner
// actually asks: which recipe does what, how often each one ran, by whom, and
// when. Everything below reads the projection's per-recipe `records` list and
// renders it under the two constraints the Skills window block above states in
// full: no innerHTML anywhere, because a stored purpose containing
// "<img onerror=...>" has to read as exactly those characters; and layout
// through the CSSOM with VS Code theme variables, because this page's CSP
// blocks a style attribute and an inline stylesheet outright. The style table,
// the element helper, the record model and the window renderer are that
// window's own -- reused here, never forked.
const CODING_FOUNDATION_RECIPE_COLUMNS = [
  "Recipe", "What it does", "Status", "Runs", "Actors", "Last run",
];
const CODING_FOUNDATION_RECIPE_STATUS = {
  used: "Used",
  never_used: "Never used",
  unregistered: "Unregistered",
};
const CODING_FOUNDATION_RECIPE_REASONS = {
  used: "invoked through the manager",
  never_used: "registered and offered, but nobody has invoked it",
  unregistered: "runs recorded, but the registry no longer holds this version",
};

function codingFoundationRecipeRowModel(projection) {
  const base = codingFoundationRecordRows(projection);
  if (base === null) return null;
  let used = 0;
  let neverUsed = 0;
  let unregistered = 0;
  let runs = 0;
  for (let i = 0; i < base.rows.length; i += 1) {
    const status = base.rows[i].status;
    if (status === "used") used += 1;
    if (status === "never_used") neverUsed += 1;
    if (status === "unregistered") unregistered += 1;
    const counted = codingFoundationBoundedCount(base.rows[i].runs);
    if (counted != null) runs += counted;
  }
  // Distinct actors is NOT the sum of the per-recipe counts: two recipes run by
  // one manager session are ONE actor overall and one apiece, so summing would
  // report two. The repository-wide figure is the usage section's own
  // measurement, so it is read from there or reported as unmeasured.
  const usage = projection.usage && typeof projection.usage === "object"
    && !Array.isArray(projection.usage)
    ? projection.usage
    : null;
  return {
    rows: base.rows,
    truncated: base.truncated,
    total: base.total,
    totalExact: base.totalExact,
    used: used,
    neverUsed: neverUsed,
    unregistered: unregistered,
    runs: runs,
    registered: usage && usage.state === "measured"
      ? codingFoundationBoundedCount(usage.registered_count)
      : null,
    actors: usage && usage.state === "measured"
      ? codingFoundationBoundedCount(usage.distinct_actor_count)
      : null,
  };
}

function codingFoundationRecipeStatus(row) {
  const status = typeof row.status === "string" ? row.status : "";
  // hasOwnProperty, not a bare lookup: a status named "constructor" would
  // otherwise resolve against Object.prototype and render a function body.
  if (Object.prototype.hasOwnProperty.call(CODING_FOUNDATION_RECIPE_STATUS, status)) {
    return CODING_FOUNDATION_RECIPE_STATUS[status];
  }
  // An unrecognised status is shown verbatim rather than dropped: a state
  // nobody has written a word for must not read as no state at all.
  return status || "Status not recorded";
}

function codingFoundationRecipeReason(row) {
  const status = typeof row.status === "string" ? row.status : "";
  if (Object.prototype.hasOwnProperty.call(CODING_FOUNDATION_RECIPE_REASONS, status)) {
    return CODING_FOUNDATION_RECIPE_REASONS[status];
  }
  return "no run state was recorded";
}

function codingFoundationRecipeRuns(row) {
  const runs = codingFoundationBoundedCount(row.runs);
  // Unmeasured and zero are different facts and must not share a sentence.
  if (runs == null) return "Not measured";
  if (runs === 0) return "Never run";
  const attributed = codingFoundationBoundedCount(row.attributed_runs);
  const unattributed = codingFoundationBoundedCount(row.unattributed_runs);
  return runs + (runs === 1 ? " run" : " runs")
    + " (" + (attributed == null ? "?" : attributed) + " attributed · "
    + (unattributed == null ? "?" : unattributed) + " unattributed)";
}

function codingFoundationRecipeActors(row) {
  const actors = codingFoundationBoundedCount(row.distinct_actors);
  if (actors == null) return "Not measured";
  // A run nobody could be attributed to is not a run by nobody-the-actor, so
  // zero says there is no attributed actor rather than "0 actors".
  if (actors === 0) return "No attributed actor";
  return actors + (actors === 1 ? " actor" : " actors");
}

function codingFoundationRecipeExits(row) {
  const exits = row.exit_distribution && typeof row.exit_distribution === "object"
    && !Array.isArray(row.exit_distribution)
    ? row.exit_distribution
    : {};
  const labels = Object.keys(exits);
  const cells = [];
  for (let i = 0; i < labels.length; i += 1) {
    const counted = codingFoundationBoundedCount(exits[labels[i]]);
    // "completed:0" and "completed:1" are different outcomes, so the store's
    // own cell labels are rendered verbatim rather than folded into one word.
    if (counted != null) cells.push(labels[i] + ": " + counted);
  }
  return cells;
}

function codingFoundationRecipeSentence(model) {
  const total = codingFoundationRecordTotal(model);
  // Above the row bound every count here counts the SHOWN rows, so the sentence
  // scopes itself to them and says "at least". One page read as the whole
  // registry is how "nothing is used" becomes a claim the evidence cannot carry.
  const orphans = model.unregistered
    ? "; " + model.unregistered
      + (model.unregistered === 1 ? " row records runs" : " rows record runs")
      + " for a version the registry no longer holds"
    : "";
  return "Recipes reach this registry three ways: a canonical seed every "
    + "repository gets, a conditional seed only for the toolchains this project "
    + "actually has, and mined recipes derived from past runs. A recipe runs "
    + "only when the manager invokes it today, so "
    + (model.totalExact ? "" : "at least ")
    + model.used + " of " + total + " listed recipes have ever run and "
    + model.neverUsed + " never have" + orphans + ".";
}

function codingFoundationRecipeKpis(model) {
  // Same discipline for the tiles: above the bound these tallies count the
  // shown rows only and say so. The registered and actor tiles are the
  // provider's own unbounded measurements rather than sums over this page, so
  // neither takes the suffix.
  const shown = model.totalExact ? "" : " (first " + model.rows.length + " shown)";
  return [
    {
      label: "Registered recipes",
      value: model.registered == null
        ? codingFoundationRecordTotal(model)
        : String(model.registered),
    },
    { label: "Used at least once", value: String(model.used) + shown },
    { label: "Never used", value: String(model.neverUsed) + shown },
    { label: "Runs recorded", value: String(model.runs) + shown },
    {
      label: "Distinct actors",
      value: model.actors == null ? "Not measured" : String(model.actors),
    },
  ];
}

function codingFoundationRecipeDetails(doc, host, row) {
  const styles = CODING_FOUNDATION_SKILL_STYLES;
  // <details>/<summary> is focusable and operable from the keyboard with no
  // script and no ARIA, which is why it is used instead of a custom toggle.
  const details = codingFoundationEl(doc, "details", {
    className: "coding-foundation-recipes-details", style: styles.details, parent: host,
  });
  codingFoundationEl(doc, "summary", {
    parent: details, style: styles.summary,
    text: "Contract, platforms and exits for " + codingFoundationBoundText(row.id, 64),
  });
  const body = codingFoundationEl(doc, "div", { parent: details, style: styles.detailBody });
  codingFoundationEl(doc, "p", {
    parent: body, style: styles.sentence,
    text: "Purpose: " + (row.purpose ? String(row.purpose) : "none recorded"),
  });
  codingFoundationEl(doc, "p", {
    parent: body, style: styles.empty,
    text: "Task kind " + (row.task_kind ? String(row.task_kind) : "unknown")
      + " · risk class " + (row.risk_class ? String(row.risk_class) : "unknown")
      + " · origin " + (row.origin ? String(row.origin) : "unknown"),
  });
  codingFoundationSkillTextList(
    doc, body, "Platforms", row.platforms, "No platform declared", "ul"
  );
  codingFoundationSkillTextList(
    doc, body, "Exit distribution", codingFoundationRecipeExits(row),
    "No exit recorded", "ul"
  );
  codingFoundationEl(doc, "p", {
    parent: body, style: styles.empty,
    text: "First run " + (row.first_run_at ? String(row.first_run_at) : "never")
      + " · last run " + (row.last_run_at ? String(row.last_run_at) : "never"),
  });
  return details;
}

function codingFoundationRecipeTableRow(doc, body, row) {
  const styles = CODING_FOUNDATION_SKILL_STYLES;
  const tr = codingFoundationEl(doc, "tr", {
    className: "coding-foundation-recipes-row", parent: body,
  });
  const nameCell = codingFoundationEl(doc, "th", {
    parent: tr, style: styles.rowHeader, attrs: { scope: "row" },
  });
  codingFoundationEl(doc, "span", {
    parent: nameCell, text: codingFoundationBoundText(row.id, 64),
  });
  codingFoundationEl(doc, "span", {
    parent: nameCell, style: styles.muted,
    text: " " + codingFoundationBoundText(row.version, 24),
  });
  if (row.origin) {
    // How the recipe got here is one of the owner's questions, so the origin
    // rides the identity cell as a word rather than hiding in the expansion.
    codingFoundationEl(doc, "span", {
      parent: nameCell, style: styles.badge,
      text: codingFoundationBoundText(row.origin, 16),
    });
  }
  codingFoundationEl(doc, "td", {
    parent: tr, style: styles.td,
    text: row.purpose ? String(row.purpose) : "No purpose recorded",
  });
  const statusCell = codingFoundationEl(doc, "td", { parent: tr, style: styles.td });
  // The pill carries the status WORD. Colour never carries it alone.
  codingFoundationEl(doc, "span", {
    parent: statusCell, className: "coding-foundation-recipes-pill",
    style: styles.pill, text: codingFoundationRecipeStatus(row),
  });
  codingFoundationEl(doc, "span", {
    parent: statusCell, style: styles.reason, text: codingFoundationRecipeReason(row),
  });
  codingFoundationEl(doc, "td", {
    parent: tr, style: styles.td, text: codingFoundationRecipeRuns(row),
  });
  codingFoundationEl(doc, "td", {
    parent: tr, style: styles.td, text: codingFoundationRecipeActors(row),
  });
  codingFoundationEl(doc, "td", {
    parent: tr, style: styles.td,
    text: row.last_run_at ? String(row.last_run_at) : "never",
  });
  const detailRow = codingFoundationEl(doc, "tr", {
    className: "coding-foundation-recipes-detail-row", parent: body,
  });
  const detailCell = codingFoundationEl(doc, "td", {
    parent: detailRow, style: styles.td,
    attrs: { colspan: String(CODING_FOUNDATION_RECIPE_COLUMNS.length) },
  });
  codingFoundationRecipeDetails(doc, detailCell, row);
  return tr;
}

function codingFoundationRecipesWindow(doc, host, model) {
  return codingFoundationRecordWindow(doc, host, model, {
    prefix: "coding-foundation-recipes",
    empty: "No recipes yet. Nothing is registered, so the manager has nothing to invoke.",
    caption: "registered recipes; the registry holds more.",
    columns: CODING_FOUNDATION_RECIPE_COLUMNS,
    kpis: codingFoundationRecipeKpis,
    sentence: codingFoundationRecipeSentence,
    row: codingFoundationRecipeTableRow,
  });
}

// NF-2026-01755. The Semantic Edit WINDOW. This card's dialog used to be one
// run-on line -- paths, ranges, bytes, raw-only/declared/derived counts, every
// runtime's measured/unmeasured and semantic/raw/mixed counts, then the byte
// coverage -- because it fell back to the card's breakdown string. It now
// renders the same KPI fields as a headline, a stat grid and one row per
// runtime, under the constraints the Skills window block states: text only via
// textContent, layout only via the CSSOM. A field the projection did not carry
// renders a dash, never "undefined" or NaN.
function codingFoundationSemanticCount(value) {
  const counted = codingFoundationBoundedCount(value);
  return counted == null ? "—" : String(counted);
}

function codingFoundationBytes(value) {
  const bytes = codingFoundationBoundedCount(value);
  if (bytes == null) return "—";
  if (bytes < 1024) return bytes + " B";
  const units = ["KB", "MB", "GB", "TB"];
  let scaled = bytes / 1024;
  let unit = 0;
  while (scaled >= 1024 && unit < units.length - 1) {
    scaled /= 1024;
    unit += 1;
  }
  return scaled.toFixed(1) + " " + units[unit];
}

function codingFoundationSemanticModel(projection) {
  if (!projection || typeof projection !== "object" || Array.isArray(projection)) return null;
  if (projection.schema_id != null
    && projection.schema_id !== CODING_FOUNDATION_SCHEMAS.semantic_edit_coverage) return null;
  if (projection.state !== "measured") return null;
  const adapters = Array.isArray(projection.adapters) ? projection.adapters : [];
  const runtimes = [];
  for (let i = 0; i < adapters.length && runtimes.length < 32; i += 1) {
    const adapter = adapters[i];
    if (!adapter || typeof adapter !== "object" || Array.isArray(adapter)) continue;
    runtimes.push({
      name: adapter.name == null ? "" : codingFoundationBoundText(adapter.name, 32),
      measured: codingFoundationBoundedCount(adapter.measured_attempts),
      unmeasured: codingFoundationBoundedCount(adapter.unmeasured_attempts),
      semantic: codingFoundationBoundedCount(adapter.semantic_only_attempts),
      raw: codingFoundationBoundedCount(adapter.raw_only_attempts),
      mixed: codingFoundationBoundedCount(adapter.mixed_attempts),
    });
  }
  const rate = projection.byte_coverage_rate;
  return {
    rate: typeof rate === "number" && Number.isFinite(rate) && rate >= 0 ? rate : null,
    measuredRuns: codingFoundationBoundedCount(projection.measured_runs),
    unmeasuredRuns: codingFoundationBoundedCount(projection.unmeasured_runs),
    paths: codingFoundationBoundedCount(projection.changed_paths),
    ranges: codingFoundationBoundedCount(projection.range_count),
    bytes: codingFoundationBoundedCount(projection.bytes_changed),
    rawOnly: codingFoundationBoundedCount(projection.paths_raw_only),
    declared: codingFoundationBoundedCount(projection.declared_exceptions),
    derived: codingFoundationBoundedCount(projection.derived_exceptions),
    runtimes: runtimes,
    runtimesTotal: adapters.length,
  };
}

function codingFoundationSemanticStat(doc, parent, value, label) {
  const styles = CODING_FOUNDATION_SKILL_STYLES;
  const tile = codingFoundationEl(doc, "div", {
    className: "coding-foundation-semantic-stat", style: styles.kpi, parent: parent,
  });
  codingFoundationEl(doc, "strong", { parent: tile, style: styles.kpiValue, text: value });
  codingFoundationEl(doc, "span", { parent: tile, style: styles.kpiLabel, text: label });
  return tile;
}

function codingFoundationSemanticRuntimeRow(doc, body, runtime) {
  const styles = CODING_FOUNDATION_SKILL_STYLES;
  const counts = [runtime.measured, runtime.unmeasured, runtime.semantic, runtime.raw, runtime.mixed];
  // Only a KNOWN all-zero runtime is idle: an unmeasured field is not a zero.
  let idle = true;
  for (let i = 0; i < counts.length; i += 1) {
    if (counts[i] !== 0) idle = false;
  }
  const tr = codingFoundationEl(doc, "tr", {
    className: "coding-foundation-semantic-row"
      + (idle ? " coding-foundation-semantic-row-idle" : ""),
    style: idle ? styles.dim : null,
    parent: body,
  });
  codingFoundationEl(doc, "th", {
    parent: tr, style: styles.rowHeader, attrs: { scope: "row" },
    text: runtime.name || "—",
  });
  for (let i = 0; i < counts.length; i += 1) {
    codingFoundationEl(doc, "td", {
      parent: tr, style: styles.td, text: codingFoundationSemanticCount(counts[i]),
    });
  }
  return tr;
}

function codingFoundationSemanticWindow(doc, host, model) {
  const styles = CODING_FOUNDATION_SKILL_STYLES;
  const prefix = "coding-foundation-semantic";
  const root = codingFoundationEl(doc, "div", {
    className: prefix, style: styles.window, parent: host,
  });
  const headline = codingFoundationEl(doc, "div", {
    className: prefix + "-headline", style: styles.kpi, parent: root,
  });
  codingFoundationEl(doc, "strong", {
    className: prefix + "-rate", parent: headline, style: styles.kpiValue,
    text: model.rate == null ? "—" : model.rate + "%",
  });
  codingFoundationEl(doc, "span", {
    parent: headline, style: styles.kpiLabel,
    text: "of changed bytes edited through semantic apply",
  });
  codingFoundationEl(doc, "span", {
    className: prefix + "-runs", parent: headline, style: styles.sentence,
    text: codingFoundationSemanticCount(model.measuredRuns) + " runs measured · "
      + codingFoundationSemanticCount(model.unmeasuredRuns) + " unmeasured",
  });
  const stats = codingFoundationEl(doc, "div", {
    className: prefix + "-stats", style: styles.kpis, parent: root,
  });
  codingFoundationSemanticStat(doc, stats, codingFoundationSemanticCount(model.paths), "Changed paths");
  codingFoundationSemanticStat(doc, stats, codingFoundationSemanticCount(model.ranges), "Ranges");
  codingFoundationSemanticStat(doc, stats, codingFoundationBytes(model.bytes), "Bytes changed");
  codingFoundationSemanticStat(doc, stats, codingFoundationSemanticCount(model.rawOnly), "Raw-only paths");
  codingFoundationSemanticStat(doc, stats, codingFoundationSemanticCount(model.declared), "Declared exceptions");
  codingFoundationSemanticStat(doc, stats, codingFoundationSemanticCount(model.derived), "Derived exceptions");
  codingFoundationEl(doc, "p", {
    className: prefix + "-runtimes-title", parent: root, style: styles.muted,
    text: "Runtimes",
  });
  if (model.runtimes.length === 0) {
    codingFoundationEl(doc, "p", {
      className: prefix + "-empty", parent: root, style: styles.empty,
      text: "No runtime has reported yet.",
    });
    return root;
  }
  const scroll = codingFoundationEl(doc, "div", {
    className: prefix + "-scroll", style: styles.scroll, parent: root,
  });
  const table = codingFoundationEl(doc, "table", {
    className: prefix + "-table", style: styles.runtimeTable, parent: scroll,
  });
  if (model.runtimesTotal > model.runtimes.length) {
    codingFoundationEl(doc, "caption", {
      parent: table, style: styles.caption,
      text: "Showing the first " + model.runtimes.length + " of "
        + model.runtimesTotal + " runtimes.",
    });
  }
  const columns = ["Runtime", "Measured", "Unmeasured", "Semantic", "Raw", "Mixed"];
  const headRow = codingFoundationEl(doc, "tr", {
    parent: codingFoundationEl(doc, "thead", { parent: table }),
  });
  for (let i = 0; i < columns.length; i += 1) {
    codingFoundationEl(doc, "th", {
      parent: headRow, style: styles.th, attrs: { scope: "col" }, text: columns[i],
    });
  }
  const body = codingFoundationEl(doc, "tbody", { parent: table });
  for (let i = 0; i < model.runtimes.length; i += 1) {
    codingFoundationSemanticRuntimeRow(doc, body, model.runtimes[i]);
  }
  return root;
}

// NF-2026-01181. The Development Rules WINDOW. The card used to show "20 rules"
// and nothing else, so an owner could not read WHICH rules, how severe, or
// where they apply -- and a repository with no manifest read "No sample / No
// evidence", which names no cause and no fix.
//
// Same constraints as the Skills window above: every manifest string is
// untrusted repository text and goes in through textContent only, so a rule
// title that contains a script tag reads as exactly those characters; layout
// goes through the CSSOM with the shared style table.
const CODING_FOUNDATION_RULES_COLUMNS = [
  "Rule", "Title", "Kind", "Severity", "Applies to", "Applicable",
];

function codingFoundationRulesRow(raw) {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return null;
  const text = function text(value, limit) {
    return typeof value === "string" ? codingFoundationBoundText(value, limit) : "";
  };
  const id = text(raw.id, 64);
  if (!id) return null;
  const scope = [
    ["languages", text(raw.languages, 120)],
    ["paths", text(raw.paths, 160)],
    ["tasks", text(raw.tasks, 120)],
    ["risk", text(raw.risks, 80)],
  ].filter(function present(part) { return part[1] !== ""; })
    .map(function label(part) { return part[0] + ": " + part[1]; });
  return {
    id: id,
    title: text(raw.title, 80),
    kind: text(raw.kind, 40),
    severity: text(raw.severity, 16),
    appliesTo: scope.length ? scope.join(" · ") : "every language, path, task and risk",
    applicable: typeof raw.applicable === "boolean" ? raw.applicable : null,
  };
}

function codingFoundationRulesModel(projection) {
  if (!projection || typeof projection !== "object" || Array.isArray(projection)) return null;
  if (projection.schema_id != null
    && projection.schema_id !== CODING_FOUNDATION_SCHEMAS.development_rules) return null;
  const manifestPath = typeof projection.manifest_path === "string"
    ? codingFoundationBoundText(projection.manifest_path, 120)
    : "";
  if (projection.state === "no_sample" && projection.reason === "manifest_absent") {
    return { absent: true, manifestPath: manifestPath };
  }
  // A summary projection carries counts and no rows: it has nothing to list,
  // and returning null lets the caller keep what the full snapshot brought.
  if (projection.state !== "measured" || !Array.isArray(projection.rules)) return null;
  const rows = [];
  for (let i = 0; i < projection.rules.length && rows.length < 200; i += 1) {
    const row = codingFoundationRulesRow(projection.rules[i]);
    if (row) rows.push(row);
  }
  const languages = [];
  const rawLanguages = Array.isArray(projection.languages) ? projection.languages : [];
  for (let i = 0; i < rawLanguages.length && languages.length < 200; i += 1) {
    if (typeof rawLanguages[i] === "string" && rawLanguages[i]) {
      languages.push(codingFoundationBoundText(rawLanguages[i], 40));
    }
  }
  const checks = [];
  const rawChecks = Array.isArray(projection.quality_checks) ? projection.quality_checks : [];
  for (let i = 0; i < rawChecks.length && checks.length < 8; i += 1) {
    const check = rawChecks[i];
    if (!check || typeof check !== "object" || Array.isArray(check)) continue;
    if (typeof check.id !== "string" || !check.id) continue;
    checks.push({
      id: codingFoundationBoundText(check.id, 64),
      scanRoot: typeof check.scan_root === "string" ? codingFoundationBoundText(check.scan_root, 120) : "",
      patterns: codingFoundationBoundedCount(check.pattern_count),
      current: codingFoundationBoundedCount(check.current_total),
      reference: codingFoundationBoundedCount(check.reference_total),
    });
  }
  const declared = codingFoundationBoundedCount(projection.declared_rule_count);
  const total = codingFoundationBoundedCount(projection.rules_total);
  const known = total == null ? declared : total;
  return {
    absent: false,
    manifestPath: manifestPath,
    version: typeof projection.version === "string" ? codingFoundationBoundText(projection.version, 16) : "",
    digest: typeof projection.digest_prefix === "string" ? codingFoundationBoundText(projection.digest_prefix, 16) : "",
    declared: declared,
    applicable: codingFoundationBoundedCount(projection.resolved_rule_count),
    total: known == null ? rows.length : known,
    truncated: projection.rules_truncated === true || (known != null && known > rows.length),
    rows: rows,
    languages: languages,
    languagesTotal: codingFoundationBoundedCount(projection.languages_total),
    checks: checks,
    violationState: typeof projection.violation_evidence_state === "string"
      ? projection.violation_evidence_state
      : "unknown",
    violationCount: codingFoundationBoundedCount(projection.violation_count),
  };
}

function codingFoundationRulesWindow(doc, host, model) {
  const styles = CODING_FOUNDATION_SKILL_STYLES;
  const prefix = "coding-foundation-rules";
  const root = codingFoundationEl(doc, "div", {
    className: prefix, style: styles.window, parent: host,
  });
  if (model.absent) {
    const path = model.manifestPath || "the development rules manifest";
    codingFoundationEl(doc, "p", {
      className: prefix + "-absent", parent: root, style: styles.sentence,
      text: "No development rules are declared: " + path + " does not exist.",
    });
    codingFoundationEl(doc, "p", {
      className: prefix + "-consequence", parent: root, style: styles.muted,
      text: "Workers and reviewers receive no repository rules. Create " + path
        + " to declare them.",
    });
    return root;
  }
  const declared = model.declared == null ? model.total : model.declared;
  codingFoundationEl(doc, "p", {
    className: prefix + "-header", parent: root, style: styles.sentence,
    text: [
      model.version ? "Version " + model.version : "",
      model.digest ? "digest " + model.digest : "",
      codingFoundationSemanticCount(declared) + " declared",
      codingFoundationSemanticCount(model.applicable) + " applicable",
      model.manifestPath,
    ].filter(function present(part) { return part !== ""; }).join(" · "),
  });
  if (model.rows.length === 0) {
    codingFoundationEl(doc, "p", {
      className: prefix + "-empty", parent: root, style: styles.empty,
      text: "The manifest declares no rules.",
    });
  } else {
    const scroll = codingFoundationEl(doc, "div", {
      className: prefix + "-scroll", style: styles.scroll, parent: root,
    });
    const table = codingFoundationEl(doc, "table", {
      className: prefix + "-table", style: styles.table, parent: scroll,
    });
    if (model.truncated) {
      codingFoundationEl(doc, "caption", {
        parent: table, style: styles.caption,
        text: "Showing the first " + model.rows.length + " of " + model.total + " rules.",
      });
    }
    const headRow = codingFoundationEl(doc, "tr", {
      parent: codingFoundationEl(doc, "thead", { parent: table }),
    });
    for (let i = 0; i < CODING_FOUNDATION_RULES_COLUMNS.length; i += 1) {
      codingFoundationEl(doc, "th", {
        parent: headRow, style: styles.th, attrs: { scope: "col" },
        text: CODING_FOUNDATION_RULES_COLUMNS[i],
      });
    }
    const body = codingFoundationEl(doc, "tbody", { parent: table });
    for (let i = 0; i < model.rows.length; i += 1) {
      const row = model.rows[i];
      const tr = codingFoundationEl(doc, "tr", {
        className: prefix + "-row", parent: body,
      });
      codingFoundationEl(doc, "th", {
        parent: tr, style: styles.rowHeader, attrs: { scope: "row" }, text: row.id,
      });
      const cells = [
        row.title || "—",
        row.kind || "—",
        row.severity || "not declared",
        row.appliesTo,
        row.applicable == null ? "unknown" : (row.applicable ? "yes" : "no"),
      ];
      for (let c = 0; c < cells.length; c += 1) {
        codingFoundationEl(doc, "td", { parent: tr, style: styles.td, text: cells[c] });
      }
    }
  }
  const languagesText = model.languages.length ? model.languages.join(", ") : "none declared";
  const languagesMore = typeof model.languagesTotal === "number" && model.languagesTotal > model.languages.length
    ? " (showing " + model.languages.length + " of " + model.languagesTotal + ")"
    : "";
  codingFoundationEl(doc, "p", {
    className: prefix + "-languages", parent: root, style: styles.sentence,
    text: "Languages: " + languagesText + languagesMore,
  });
  if (model.checks.length === 0) {
    codingFoundationEl(doc, "p", {
      className: prefix + "-checks", parent: root, style: styles.muted,
      text: "Quality checks: none declared.",
    });
  } else {
    codingFoundationEl(doc, "p", {
      className: prefix + "-checks-title", parent: root, style: styles.muted,
      text: "Quality checks",
    });
    const list = codingFoundationEl(doc, "ul", {
      className: prefix + "-checks", parent: root, style: styles.list,
    });
    for (let i = 0; i < model.checks.length; i += 1) {
      const check = model.checks[i];
      codingFoundationEl(doc, "li", {
        parent: list,
        text: [
          check.id,
          check.scanRoot ? "scans " + check.scanRoot : "",
          check.patterns == null ? "" : check.patterns + " patterns",
          check.current == null ? "" : check.current + " found now",
          check.reference == null ? "" : check.reference + " at reference",
        ].filter(function present(part) { return part !== ""; }).join(" · "),
      });
    }
  }
  // no_sample means no violation run was recorded. It is NOT zero violations,
  // and the sentence says so rather than leaving the reader to infer it.
  let evidence = "Violation evidence: unknown.";
  if (model.violationState === "no_sample") {
    evidence = "Violation evidence: not measured. No violation run has been recorded yet.";
  } else if (model.violationState === "measured") {
    evidence = model.violationCount == null
      ? "Violation evidence: measured, count unknown."
      : "Violation evidence: " + model.violationCount + " violation"
        + (model.violationCount === 1 ? "" : "s") + " recorded.";
  } else if (model.violationState === "invalid") {
    evidence = "Violation evidence: invalid.";
  }
  codingFoundationEl(doc, "p", {
    className: prefix + "-violations", parent: root, style: styles.sentence,
    text: evidence,
  });
  return root;
}

// NF-2026-00675. A field the summary snapshot deliberately did not send must
// not read as a field the server could not produce. `snapshot_mode: "summary"`
// keeps a bounded set and names the rest in `omitted_fields`; the webview then
// asks for the full shape. Until that arrives these cards know nothing, and
// saying so is the only honest state.
function codingFoundationOmitted(snap, kind) {
  const omitted = Array.isArray(snap.omitted_fields) ? snap.omitted_fields : [];
  if (omitted.map(String).includes(String(kind))) return true;
  // A summary can drop a field without naming it, so the mode is the
  // authority whenever the projection is simply absent.
  return String(snap.snapshot_mode || "").trim().toLowerCase() === "summary";
}

function renderCodingFoundationCards(snapshot, elements) {
  if (!elements || typeof elements !== "object") return;
  const snap = snapshot && typeof snapshot === "object" && !Array.isArray(snapshot) ? snapshot : {};
  for (let i = 0; i < CODING_FOUNDATION_CARD_KEYS.length; i += 1) {
    const kind = CODING_FOUNDATION_CARD_KEYS[i];
    const slot = elements[kind];
    if (!slot || !slot.value || !slot.detail) continue;
    const model = codingFoundationCardModel(kind, snap[kind]);
    if (!model) {
      // Only a card that has never been measured may be reset. A summary
      // refresh omits the field on every poll, so resetting unconditionally
      // would blank a card the full snapshot had already filled -- the test
      // for this caught exactly that on the first attempt. The card's own
      // state is the record of whether anything was ever established.
      const settled = slot.card && typeof slot.card.getAttribute === "function"
        ? String(slot.card.getAttribute("data-state") || "")
        : (slot.card && slot.card.attrs ? String(slot.card.attrs["data-state"] || "") : "");
      const neverMeasured = settled === "" || settled === "pending";
      if (snap[kind] === undefined && neverMeasured && codingFoundationOmitted(snap, kind)) {
        const label = CODING_FOUNDATION_LABELS[kind] || kind;
        slot.value.textContent = "Loading";
        slot.detail.textContent = "Awaiting the full snapshot";
        if (slot.card) {
          slot.card.title = label + ": awaiting the full snapshot";
          if (typeof slot.card.setAttribute === "function") slot.card.setAttribute("data-state", "pending");
          if (slot.card.dataset) slot.card.dataset.foundationBreakdown = "";
        }
      }
      continue;
    }
    slot.value.textContent = model.value;
    slot.detail.textContent = model.detail;
    if (slot.card) {
      slot.card.title = model.title;
      if (typeof slot.card.setAttribute === "function") slot.card.setAttribute("data-state", model.state);
      if (slot.card.dataset) slot.card.dataset.foundationBreakdown = model.breakdown || model.detail;
    }
  }
}

function bindCodingFoundationDashboard(doc) {
  const root = doc || (typeof document !== "undefined" ? document : null);
  if (!root || typeof root.getElementById !== "function") return null;
  const elements = {};
  for (let i = 0; i < CODING_FOUNDATION_CARD_KEYS.length; i += 1) {
    const kind = CODING_FOUNDATION_CARD_KEYS[i];
    const id = "header-" + kind.replace(/_/g, "-");
    elements[kind] = {
      card: root.getElementById(id),
      value: root.getElementById(id + "-value"),
      detail: root.getElementById(id + "-detail"),
    };
  }
  const dialog = root.getElementById("coding-foundation-dialog");
  const dialogTitle = root.getElementById("coding-foundation-dialog-title");
  const dialogSummary = root.getElementById("coding-foundation-dialog-summary");
  const dialogBody = root.getElementById("coding-foundation-dialog-body");
  let selectedKind = "";
  let skillWindow = null;
  let recipeWindow = null;
  let semanticWindow = null;
  let rulesWindow = null;
  const fillFoundationDialog = function fillFoundationDialog(kind) {
    selectedKind = kind;
    const label = CODING_FOUNDATION_LABELS[kind] || kind;
    const slot = elements[kind];
    if (dialogTitle) dialogTitle.textContent = label;
    const state = slot && slot.card && typeof slot.card.getAttribute === "function"
      ? String(slot.card.getAttribute("data-state") || "")
      : "";
    if (state === "pending" || state === "") {
      if (dialogSummary) dialogSummary.textContent = "Loading";
      if (dialogBody) dialogBody.textContent = "Awaiting the full snapshot";
      return;
    }
    if (dialogSummary) dialogSummary.textContent = slot && slot.value ? String(slot.value.textContent || "") : "";
    const breakdown = slot && slot.card && slot.card.dataset
      ? String(slot.card.dataset.foundationBreakdown || "")
      : "";
    if (!dialogBody) return;
    // NF-2026-01399, NF-2026-01424. The real Skills or Tool Recipes window,
    // whenever the full snapshot carried per-record rows. The aggregate line
    // stays the fallback for every other panel and for a snapshot with no
    // rows -- a previously correct answer, never a blank and never an invented
    // zero.
    const isRecipes = kind === "tool_recipes";
    const isSemantic = kind === "semantic_edit_coverage";
    // NF-2026-01181. Development Rules joins them: the rows, or the statement
    // that no manifest exists, rather than the one-line count.
    const isRules = kind === "development_rules";
    const record = kind === "skills"
      ? skillWindow
      : (isRecipes
        ? recipeWindow
        : (isSemantic ? semanticWindow : (isRules ? rulesWindow : null)));
    if (record && typeof root.createElement === "function") {
      // Built DETACHED and attached last: a renderer that throws part-way then
      // leaves the aggregate line standing instead of an empty dialog, and
      // nothing has to swallow the error to get that.
      const rendered = isRecipes
        ? codingFoundationRecipesWindow(root, null, record)
        : (isSemantic
          ? codingFoundationSemanticWindow(root, null, record)
          : (isRules
            ? codingFoundationRulesWindow(root, null, record)
            : codingFoundationSkillsWindow(root, null, record)));
      // Assigning textContent is what removes a previously rendered window, so
      // every refill starts from an empty body rather than stacking a second.
      dialogBody.textContent = "";
      dialogBody.appendChild(rendered);
      return;
    }
    dialogBody.textContent = breakdown || (slot && slot.detail ? String(slot.detail.textContent || "") : "");
  };
  const openFoundationDialog = function openFoundationDialog(kind) {
    fillFoundationDialog(kind);
    if (dialog && typeof dialog.showModal === "function" && !dialog.open) dialog.showModal();
  };
  for (let i = 0; i < CODING_FOUNDATION_CARD_KEYS.length; i += 1) {
    const kind = CODING_FOUNDATION_CARD_KEYS[i];
    const card = elements[kind] && elements[kind].card;
    if (!card || typeof card.addEventListener !== "function") continue;
    card.addEventListener("click", function onFoundationCardClick() {
      openFoundationDialog(kind);
    });
  }
  if (dialog && typeof dialog.addEventListener === "function") {
    dialog.addEventListener("click", function onFoundationDialogBackdrop(event) {
      if (event && event.target === dialog && typeof dialog.close === "function") dialog.close();
    });
  }
  const apply = function applyCodingFoundationSnapshot(snapshot) {
    renderCodingFoundationCards(snapshot, elements);
    const snap = snapshot && typeof snapshot === "object" && !Array.isArray(snapshot)
      ? snapshot
      : {};
    const rows = codingFoundationSkillRowModel(snap.skills);
    // A summary refresh omits `records` on every poll, so only a payload that
    // actually carried rows may replace what the full snapshot established --
    // the same rule renderCodingFoundationCards follows for the cards.
    if (rows) skillWindow = rows;
    const recipeRows = codingFoundationRecipeRowModel(snap.tool_recipes);
    if (recipeRows) recipeWindow = recipeRows;
    // A summary refresh omits the projection (undefined) and must not blank the
    // window; a projection that IS present but not measured clears it so the
    // dialog never shows numbers the card no longer vouches for.
    if (snap.semantic_edit_coverage !== undefined) {
      semanticWindow = codingFoundationSemanticModel(snap.semantic_edit_coverage);
    }
    // NF-2026-01181. A summary refresh carries the rules COUNTS but no rows, so
    // it yields no model and must not blank the rows the full snapshot brought.
    // Two things do clear it: a projection that is no longer measured, and a
    // measured one arriving while the window still says "no manifest".
    const rulesProjection = snap.development_rules;
    const rulesModel = codingFoundationRulesModel(rulesProjection);
    if (rulesModel) {
      rulesWindow = rulesModel;
    } else if (rulesProjection && typeof rulesProjection === "object" && !Array.isArray(rulesProjection)) {
      if (rulesProjection.state !== "measured" || (rulesWindow && rulesWindow.absent)) rulesWindow = null;
    }
    if (dialog && dialog.open && selectedKind) fillFoundationDialog(selectedKind);
  };
  if (typeof window !== "undefined" && typeof window.addEventListener === "function") {
    window.addEventListener("message", function onCodingFoundationSnapshot(event) {
      const message = event && event.data ? event.data : {};
      if (message.type !== "snapshot" && message.type !== "snapshotSummary") return;
      apply(message.payload || {});
    });
    window.openCodingFoundationDialog = openFoundationDialog;
  }
  return { elements: elements, apply: apply, open: openFoundationDialog };
}

// The header status-tiles collapse flag lives in the webview's own state. VS
// Code allows a single acquireVsCodeApi() per webview and media/app.js makes
// that call; this inline script runs first, so it acquires the handle once and
// gives app.js the same handle. app.js's persistState replaces the whole state
// object, so the shared setState carries the flag app.js does not know about.
// Returns null where no webview API exists, which keeps the toggle working
// without persistence.
function headerInsightsStateStore(scope) {
  const host = scope || (typeof globalThis !== "undefined" ? globalThis : null);
  if (!host || typeof host.acquireVsCodeApi !== "function") return null;
  const api = host.acquireVsCodeApi();
  const key = "headerInsightsCollapsed";
  const asObject = function asObject(value) {
    return value && typeof value === "object" && !Array.isArray(value) ? value : {};
  };
  const withFlag = function withFlag(next, flag) {
    const out = Object.assign({}, asObject(next));
    if (flag) out[key] = true;
    else delete out[key];
    return out;
  };
  const isCollapsed = function isCollapsed() {
    return asObject(api.getState())[key] === true;
  };
  const shared = Object.freeze({
    postMessage: function postMessage(message) {
      return api.postMessage(message);
    },
    getState: function getState() {
      return api.getState();
    },
    setState: function setState(next) {
      return api.setState(withFlag(next, isCollapsed()));
    },
  });
  host.acquireVsCodeApi = function acquireSharedVsCodeApi() {
    return shared;
  };
  return {
    getCollapsed: isCollapsed,
    setCollapsed: function setCollapsed(flag) {
      api.setState(withFlag(api.getState(), flag === true));
    },
  };
}

// Visibility only: the tiles stay in the DOM and keep receiving updates. The
// inline display style is set too because the grid's own display rule would
// otherwise override the hidden attribute.
function applyHeaderInsightsCollapsed(section, button, collapsed) {
  const isCollapsed = collapsed === true;
  if (section) {
    section.hidden = isCollapsed;
    if (section.style) section.style.display = isCollapsed ? "none" : "";
  }
  if (button) {
    button.setAttribute("aria-expanded", isCollapsed ? "false" : "true");
    button.textContent = isCollapsed ? "Show status" : "Hide status";
  }
  return isCollapsed;
}

function bindHeaderInsightsToggle(doc, store) {
  const root = doc || (typeof document !== "undefined" ? document : null);
  if (!root || typeof root.getElementById !== "function") return null;
  const section = root.getElementById("header-insights");
  const button = root.getElementById("header-insights-toggle");
  if (!section || !button || typeof button.addEventListener !== "function") return null;
  let collapsed = applyHeaderInsightsCollapsed(section, button, store ? store.getCollapsed() : false);
  const reapply = function reapplyHeaderInsightsCollapsed() {
    collapsed = applyHeaderInsightsCollapsed(section, button, collapsed);
    return collapsed;
  };
  const toggle = function toggleHeaderInsights() {
    collapsed = applyHeaderInsightsCollapsed(section, button, !collapsed);
    if (store) store.setCollapsed(collapsed);
    return collapsed;
  };
  button.addEventListener("click", toggle);
  if (typeof window !== "undefined" && typeof window.addEventListener === "function") {
    window.addEventListener("message", function onHeaderInsightsSnapshot(event) {
      const message = event && event.data ? event.data : {};
      if (message.type === "snapshot" || message.type === "snapshotSummary") reapply();
    });
  }
  return {
    toggle: toggle,
    reapply: reapply,
    isCollapsed: function isHeaderInsightsCollapsed() {
      return collapsed;
    },
  };
}

function codingFoundationHeaderMarkup() {
  // NF-2026-00675. These start PENDING, not "No sample". The default snapshot
  // is snapshot_mode "summary" and names development_rules, skills and
  // tool_recipes in omitted_fields, so at first paint the projection has not
  // been sent yet -- and "No sample / No evidence" is a measured claim about a
  // thing nobody has looked at. The owner read exactly that and asked why the
  // rule count had gone, while the full snapshot held 20 rules the whole time.
  return [
    // NF-2026-01181. A button like the other three: the rules, not just their
    // count, are one click away. data-state stays directly after the id.
    '<button class="header-insight-card" id="header-development-rules" data-state="pending" type="button" data-foundation-kind="development_rules" aria-haspopup="dialog" aria-controls="coding-foundation-dialog" title="Development Rules snapshot projection">',
    '<span class="header-storage-label">Development Rules</span>',
    '<strong id="header-development-rules-value">Loading</strong>',
    '<span class="header-insight-detail" id="header-development-rules-detail">Awaiting the full snapshot</span>',
    "</button>",
    '<button class="header-insight-card" id="header-skills" type="button" data-state="pending" data-foundation-kind="skills" aria-haspopup="dialog" aria-controls="coding-foundation-dialog" title="Skills snapshot projection">',
    '<span class="header-storage-label">Skills</span>',
    '<strong id="header-skills-value">Loading</strong>',
    '<span class="header-insight-detail" id="header-skills-detail">Awaiting the full snapshot</span>',
    "</button>",
    '<button class="header-insight-card" id="header-tool-recipes" type="button" data-state="pending" data-foundation-kind="tool_recipes" aria-haspopup="dialog" aria-controls="coding-foundation-dialog" title="Tool Recipes snapshot projection">',
    '<span class="header-storage-label">Tool Recipes</span>',
    '<strong id="header-tool-recipes-value">Loading</strong>',
    '<span class="header-insight-detail" id="header-tool-recipes-detail">Awaiting the full snapshot</span>',
    "</button>",
    '<button class="header-insight-card" id="header-semantic-edit-coverage" type="button" data-state="pending" data-foundation-kind="semantic_edit_coverage" aria-haspopup="dialog" aria-controls="coding-foundation-dialog" title="Semantic Edit coverage projection">',
    '<span class="header-storage-label">Semantic Edit</span>',
    '<strong id="header-semantic-edit-coverage-value">Loading</strong>',
    '<span class="header-insight-detail" id="header-semantic-edit-coverage-detail">Awaiting the full snapshot</span>',
    "</button>",
  ].join("");
}

function codingFoundationDashboardSource() {
  return [
    "const CODING_FOUNDATION_CARD_KEYS = " + JSON.stringify(CODING_FOUNDATION_CARD_KEYS) + ";",
    "const CODING_FOUNDATION_SCHEMAS = " + JSON.stringify(CODING_FOUNDATION_SCHEMAS) + ";",
    "const CODING_FOUNDATION_LABELS = " + JSON.stringify(CODING_FOUNDATION_LABELS) + ";",
    codingFoundationBoundedCount.toString(),
    codingFoundationBoundText.toString(),
    codingFoundationJoinParts.toString(),
    codingFoundationMeasuredCount.toString(),
    codingFoundationCountLabel.toString(),
    codingFoundationSectionCount.toString(),
    codingFoundationCardModel.toString(),
    codingFoundationOmitted.toString(),
    // NF-2026-01399. The Skills window ships into the Webview through this
    // same list. A helper left out here is a ReferenceError the direct unit
    // calls cannot see, which is why the popup test executes this exact string.
    "const CODING_FOUNDATION_SKILL_REASONS = " + JSON.stringify(CODING_FOUNDATION_SKILL_REASONS) + ";",
    "const CODING_FOUNDATION_SKILL_COLUMNS = " + JSON.stringify(CODING_FOUNDATION_SKILL_COLUMNS) + ";",
    "const CODING_FOUNDATION_SKILL_STYLES = " + JSON.stringify(CODING_FOUNDATION_SKILL_STYLES) + ";",
    codingFoundationEl.toString(),
    codingFoundationRecordRows.toString(),
    codingFoundationRecordTotal.toString(),
    codingFoundationSkillRowModel.toString(),
    codingFoundationSkillReason.toString(),
    codingFoundationSkillStatus.toString(),
    codingFoundationSkillEvidence.toString(),
    codingFoundationSkillUsed.toString(),
    codingFoundationSkillLastEvidence.toString(),
    codingFoundationSkillSentence.toString(),
    codingFoundationSkillKpis.toString(),
    codingFoundationSkillTextList.toString(),
    codingFoundationSkillChips.toString(),
    codingFoundationSkillHistory.toString(),
    codingFoundationSkillDetails.toString(),
    codingFoundationSkillTableRow.toString(),
    codingFoundationRecordWindow.toString(),
    codingFoundationSkillsWindow.toString(),
    // NF-2026-01424. The Tool Recipes window ships through this same list, and
    // reuses the Skills window's style table, element helper, record model and
    // window renderer. A helper left out here is a ReferenceError the direct
    // unit calls cannot see, which is why the popup test executes this string.
    "const CODING_FOUNDATION_RECIPE_COLUMNS = " + JSON.stringify(CODING_FOUNDATION_RECIPE_COLUMNS) + ";",
    "const CODING_FOUNDATION_RECIPE_STATUS = " + JSON.stringify(CODING_FOUNDATION_RECIPE_STATUS) + ";",
    "const CODING_FOUNDATION_RECIPE_REASONS = " + JSON.stringify(CODING_FOUNDATION_RECIPE_REASONS) + ";",
    codingFoundationRecipeRowModel.toString(),
    codingFoundationRecipeStatus.toString(),
    codingFoundationRecipeReason.toString(),
    codingFoundationRecipeRuns.toString(),
    codingFoundationRecipeActors.toString(),
    codingFoundationRecipeExits.toString(),
    codingFoundationRecipeSentence.toString(),
    codingFoundationRecipeKpis.toString(),
    codingFoundationRecipeDetails.toString(),
    codingFoundationRecipeTableRow.toString(),
    codingFoundationRecipesWindow.toString(),
    // NF-2026-01755. The Semantic Edit window ships through this same list.
    codingFoundationSemanticCount.toString(),
    codingFoundationBytes.toString(),
    codingFoundationSemanticModel.toString(),
    codingFoundationSemanticStat.toString(),
    codingFoundationSemanticRuntimeRow.toString(),
    codingFoundationSemanticWindow.toString(),
    // NF-2026-01181. The Development Rules window ships through this same list.
    // A helper left out here is a ReferenceError the direct unit calls cannot
    // see, which is why the rules test executes this exact string.
    "const CODING_FOUNDATION_RULES_COLUMNS = " + JSON.stringify(CODING_FOUNDATION_RULES_COLUMNS) + ";",
    codingFoundationRulesModel.toString(),
    codingFoundationRulesRow.toString(),
    codingFoundationRulesWindow.toString(),
    renderCodingFoundationCards.toString(),
    bindCodingFoundationDashboard.toString(),
    "bindCodingFoundationDashboard();",
    headerInsightsStateStore.toString(),
    applyHeaderInsightsCollapsed.toString(),
    bindHeaderInsightsToggle.toString(),
    "bindHeaderInsightsToggle(document, headerInsightsStateStore());",
    bindDashboardViewToggle.toString(),
    `bindDashboardViewToggle(document, null, ${JSON.stringify(DASHBOARD_VIEWS)});`,
  ].join("\n");
}

// NF-2026-03134: the dashboard has two views of ONE markup. "classic" is the
// default; "modern" additionally links media/modern.css and media/modern.js,
// which move the same nodes into a full-width shell. The owner's choice is a
// per-machine preference kept in globalState.
const DASHBOARD_VIEW_STATE_KEY = "aiworkhub.dashboardView";
const DASHBOARD_VIEWS = Object.freeze(["classic", "modern"]);

function normalizeDashboardView(value) {
  return DASHBOARD_VIEWS.includes(value) ? value : null;
}

function storedDashboardView(context) {
  const globalState = context && context.globalState;
  if (globalState && typeof globalState.get === "function") {
    return normalizeDashboardView(globalState.get(DASHBOARD_VIEW_STATE_KEY, "classic")) || "classic";
  }
  return "classic";
}

// Stores the choice and rebuilds the panel html at once. Returns the applied
// view, or null when the value is not one of DASHBOARD_VIEWS.
function applyDashboardViewChoice(value, context, targetPanel, view) {
  const choice = normalizeDashboardView(value);
  if (!choice) {
    recordSystemLog(`[webview] setDashboardView ignored: view must be one of ${DASHBOARD_VIEWS.join(", ")}`);
    return null;
  }
  const globalState = context && context.globalState;
  if (globalState && typeof globalState.update === "function") {
    Promise.resolve(globalState.update(DASHBOARD_VIEW_STATE_KEY, choice)).catch((error) => {
      recordSystemLog(`[webview] dashboard view not stored: ${error && error.message ? error.message : String(error)}`);
    });
  } else {
    recordSystemLog("[webview] dashboard view not stored: extension globalState unavailable");
  }
  if (!targetPanel || !targetPanel.webview) return choice;
  if (view && targetPanel.__aiworkhubViewState !== view) return choice;
  const extensionUri = context && context.extensionUri;
  if (!extensionUri) {
    recordSystemLog("[webview] dashboard view not applied: extension URI unavailable");
    return choice;
  }
  targetPanel.webview.html = getHtmlForWebview(targetPanel.webview, extensionUri, choice);
  return choice;
}

// Runs inside the webview (serialized above). The one control present in both
// views; it posts only the fixed setDashboardView message with an allowed value.
function bindDashboardViewToggle(doc, scope, views) {
  const host = scope || (typeof globalThis !== "undefined" ? globalThis : null);
  const allowed = Array.isArray(views) ? views : [];
  const button = doc && typeof doc.getElementById === "function" ? doc.getElementById("dashboard-view-toggle") : null;
  if (!button || typeof button.addEventListener !== "function" || typeof button.getAttribute !== "function") return false;
  button.addEventListener("click", function onDashboardViewToggle() {
    const target = button.getAttribute("data-view-target");
    if (allowed.indexOf(target) === -1 || !host || typeof host.acquireVsCodeApi !== "function") return;
    host.acquireVsCodeApi().postMessage({ type: "setDashboardView", view: target });
  });
  return true;
}

// Strict nonce CSP: only webview.cspSource + this exact nonce may run/style
// the page -- no remote origin, no inline handler, no eval, no embedded frame.
function dashboardAssetUri(webview, mediaUri, fileName) {
  const assetUri = vscode.Uri.joinPath(mediaUri, fileName);
  const assetIdentity = crypto
    .createHash("sha256")
    .update(fs.readFileSync(assetUri.fsPath))
    .digest("hex")
    .slice(0, 16);
  return webview.asWebviewUri(assetUri.with({ query: `v=${assetIdentity}` }));
}

function getHtmlForWebview(webview, extensionUri, viewOverride) {
  const mediaUri = vscode.Uri.joinPath(extensionUri, "media");
  const scriptUri = dashboardAssetUri(webview, mediaUri, "app.js");
  const styleUri = dashboardAssetUri(webview, mediaUri, "app.css");
  const consoleScriptUri = dashboardAssetUri(webview, mediaUri, "manager_console.js");
  const consoleStyleUri = dashboardAssetUri(webview, mediaUri, "manager_console.css");
  const logoUri = webview.asWebviewUri(vscode.Uri.joinPath(mediaUri, "aiworkhub-icon.png"));
  const nonceValue = nonce();
  // NF-2026-03134: only the modern view links its two assets; classic markup
  // differs from before solely by the view toggle button.
  const dashboardView = normalizeDashboardView(viewOverride) || storedDashboardView(extensionContext);
  const modernView = dashboardView === "modern";
  const modernStyleLink = modernView
    ? `\n<link rel="stylesheet" href="${dashboardAssetUri(webview, mediaUri, "modern.css")}">`
    : "";
  const modernScriptTag = modernView
    ? `\n  <script nonce="${nonceValue}" src="${dashboardAssetUri(webview, mediaUri, "modern.js")}"></script>`
    : "";
  const viewToggleTarget = modernView ? "classic" : "modern";
  const viewToggleLabel = modernView ? "Classic view" : "New view";
  const csp = [
    "default-src 'none'",
    `style-src ${webview.cspSource}`,
    `script-src 'nonce-${nonceValue}'`,
    `img-src ${webview.cspSource} data:`,
    `font-src ${webview.cspSource}`,
    "frame-src 'none'",
    "connect-src 'none'",
    "object-src 'none'",
    "base-uri 'none'",
    "form-action 'none'",
  ].join("; ");

  return `<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="${csp}">
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="stylesheet" href="${styleUri}">
<link rel="stylesheet" href="${consoleStyleUri}">${modernStyleLink}
<title>AIWorkHub</title>
</head>
<body>
  <a class="skip-link" href="#task-table">Skip to task table</a>

  <div class="dashboard-shell" id="dashboard-shell">
    <div class="dashboard-column" id="dashboard-column">
  <header class="app-header">
    <div class="header-main">
      <div class="brand-block">
        <img class="brand-logo" src="${logoUri}" alt="" aria-hidden="true">
      <div>
        <h1>AIWorkHub</h1>
        <p class="repo-label" id="repo-label">Loading repository</p>
      </div>
      <span class="readonly-badge">Read only</span>
      <div class="release-metadata" aria-label="AIWorkHub release and runtime">
        <span id="extension-version">Extension 0.3.0</span>
        <span id="mcp-runtime-version">MCP runtime checking</span>
      </div>
      </div>

      <div class="header-actions">
      <div class="connection-state" id="connection-state" role="status" aria-live="polite">
        <span class="connection-dot" aria-hidden="true"></span>
        <span id="connection-label">Connecting</span>
      </div>
      <span class="last-sync" id="last-sync">Not synced</span>
      <label class="switch-control" title="Auto refresh">
        <input id="auto-refresh" type="checkbox" checked>
        <span class="switch-track" aria-hidden="true"></span>
        <span>Auto</span>
      </label>
      <select id="refresh-interval" class="compact-select" aria-label="Refresh interval">
        <option value="10000">10s</option>
        <option value="30000" selected>30s</option>
        <option value="60000">60s</option>
      </select>
      <button class="primary-button" id="refresh-button" type="button">Refresh</button>
      <button class="primary-button" id="header-insights-toggle" type="button" aria-controls="header-insights" aria-expanded="true">Hide status</button>
      <button class="primary-button" id="dashboard-view-toggle" type="button" data-view-target="${viewToggleTarget}" title="Switch the dashboard layout">${viewToggleLabel}</button>
      </div>
    </div>

    <div class="header-insights" id="header-insights" aria-label="Repository storage and AI infrastructure status">
      <button class="header-insight-card header-storage" id="header-storage" type="button" title="Open detailed storage metrics">
        <span class="header-storage-label">Storage</span>
        <strong id="header-storage-managed">Calculating</strong>
        <span id="header-storage-free">Free —</span>
      </button>

      <button class="header-insight-card header-tool-use" id="header-source-graph" type="button" title="Open Source Graph tool-use telemetry">
        <span class="header-storage-label">Source Graph</span>
        <strong id="header-source-graph-rate">—</strong>
        <span id="header-source-graph-detail">No evidence</span>
      </button>

      <div class="header-insight-card" id="header-session-manager" title="Session Manager context recovered across latest task runs">
        <span class="header-storage-label">Session Manager</span>
        <strong id="header-session-manager-value">—</strong>
        <span class="header-insight-detail" id="header-session-manager-detail">No evidence</span>
      </div>

      <div class="header-insight-card" id="header-ai-memory" title="AI Memory evidence across latest task runs">
        <span class="header-storage-label">AI Memory</span>
        <strong id="header-ai-memory-value">—</strong>
        <span class="header-insight-detail" id="header-ai-memory-detail">No evidence</span>
      </div>

      <div class="header-insight-card" id="header-kb" title="Knowledge Base evidence across latest task runs">
        <span class="header-storage-label">KB</span>
        <strong id="header-kb-value">—</strong>
        <span class="header-insight-detail" id="header-kb-detail">No evidence</span>
      </div>

      <div class="header-insight-card" id="header-context-graph" title="Manager Context Graph usage and repository graph size">
        <span class="header-storage-label">Context Graph</span>
        <strong id="header-context-graph-value">—</strong>
        <span class="header-insight-detail" id="header-context-graph-detail">No evidence</span>
      </div>

      <button class="header-insight-card" id="header-needfix" type="button" title="Open the durable NeedFix intake and triage registry">
        <span class="header-storage-label">NeedFix</span>
        <strong id="header-needfix-value">—</strong>
        <span class="header-insight-detail" id="header-needfix-detail">No entries</span>
      </button>

      <button class="header-insight-card" id="header-roadmap" type="button" title="Open repository Roadmap outcomes and Task-DAG links">
        <span class="header-storage-label">Roadmap</span>
        <strong id="header-roadmap-value">—</strong>
        <span class="header-insight-detail" id="header-roadmap-detail">No outcomes</span>
      </button>

      <button class="header-insight-card" id="header-mail" type="button" aria-haspopup="dialog" aria-controls="mail-dialog" title="Open WorkHub Mail and the connected LAN machines">
        <span class="header-storage-label">Mail</span>
        <strong id="header-mail-value">Open</strong>
        <span class="header-insight-detail" id="header-mail-detail">Inbox and machines</span>
      </button>

      <div class="header-insight-card" id="header-preflight" title="Unified repository, policy, Source Graph and provider preflight">
        <span class="header-storage-label">Preflight</span>
        <strong id="header-preflight-value">Checking</strong>
        <span class="header-insight-detail" id="header-preflight-detail">No evidence</span>
      </div>

      <button class="header-insight-card" id="header-history" type="button" title="Open the canonical-store history charts">
        <span class="header-storage-label">History</span>
        <strong id="header-history-value">Loading</strong>
        <span class="header-insight-detail" id="header-history-detail">not carried by the summary snapshot</span>
      </button>
      ${codingFoundationHeaderMarkup()}
    </div>
  </header>

  <main>
    <section aria-label="Live tasks">
    <div class="summary-group">
    <span class="summary-group-label" aria-hidden="true">Pipeline</span>
    <div class="summary-strip" aria-label="Live task counts">
      <div class="summary-item status-all">
        <span class="summary-label">Active</span>
        <strong id="metric-active">0</strong>
      </div>
      <div class="summary-item status-pending">
        <span class="summary-label">Pending</span>
        <strong id="metric-pending">0</strong>
      </div>
      <div class="summary-item status-processing">
        <span class="summary-label">Processing</span>
        <strong id="metric-processing">0</strong>
      </div>
      <div class="summary-item status-review">
        <span class="summary-label">Review</span>
        <strong id="metric-review">0</strong>
      </div>
      <div class="summary-item status-blocked">
        <span class="summary-label">Blocked</span>
        <strong id="metric-blocked">0</strong>
      </div>
      <div class="summary-item status-stale">
        <span class="summary-label">Stale</span>
        <strong id="metric-stale">0</strong>
      </div>
    </div>
    </div>
    </section>

    <section aria-label="Task outcomes">
    <div class="summary-group">
    <span class="summary-group-label" aria-hidden="true">Outcomes</span>
    <div class="summary-strip" aria-label="Task outcome counts">
      <div class="summary-item" title="Distinct work cards whose latest decision is accepted (reviewer-child cards excluded)"><span class="summary-label">Accepted</span><strong id="metric-accepted">0</strong></div>
      <div class="summary-item" title="Distinct work cards whose latest decision is rejected (reviewer-child cards excluded)"><span class="summary-label">Rejected</span><strong id="metric-rejected">0</strong></div>
      <div class="summary-item" title="Cards archived (current card count)"><span class="summary-label">Archived</span><strong id="metric-archived">0</strong></div>
      <div class="summary-item" title="Cards superseded by a newer card (current card count)"><span class="summary-label">Superseded</span><strong id="metric-superseded">0</strong></div>
      <div class="summary-item status-finished" title="accepted cards not yet archived"><span class="summary-label">Awaiting archive</span><strong id="metric-finished">0</strong></div>
      <div class="summary-item usage-total">
        <span class="summary-label">Usage</span>
        <strong id="metric-tokens">—</strong>
        <span class="summary-note" id="metric-cost">Cost unavailable</span>
      </div>
    </div>
    </div>
    </section>

    <section class="source-alert" id="source-alert" aria-live="polite" hidden>
      <strong id="source-alert-title">Partial data</strong>
      <span id="source-alert-message"></span>
    </section>

    <section class="source-alert offline-alert" id="offline-alert" aria-live="polite" hidden>
      <strong id="offline-alert-title">MCP connection unavailable</strong>
      <span id="offline-alert-message"></span>
      <button class="primary-button" id="offline-retry-button" type="button">Retry</button>
    </section>

    <section class="source-alert reload-alert" id="reload-alert" aria-live="polite" hidden>
      <strong id="reload-alert-title">MCP runtime degraded</strong>
      <span id="reload-alert-message"></span>
    </section>

    <section class="source-alert uninitialized-alert" id="uninitialized-alert" aria-live="polite" hidden>
      <strong>AIWorkHub is not initialized for this repository</strong>
      <span id="uninitialized-alert-message"></span>
      <button class="primary-button" id="initialize-button" type="button">Initialize AIWorkHub</button>
    </section>

    <section class="source-alert owner-escalation-alert" id="owner-escalation-alert" aria-live="polite" hidden></section>

    <section class="source-alert identity-alert" id="identity-alert" aria-live="polite" hidden>
      <strong id="identity-alert-title">Manager coordination</strong>
      <div class="identity-status-list" aria-label="Manager coordination status">
        <span class="identity-check" id="identity-manager-check">Manager</span>
        <span class="identity-check" id="identity-route-check">Route</span>
        <span class="identity-check" id="identity-callback-check">Callback</span>
        <span class="identity-badge" id="identity-role-badge">role: unknown</span>
        <span class="identity-badge" id="identity-provider-badge">provider: unknown</span>
      </div>
      <details class="identity-info" id="identity-info">
        <summary class="identity-info-button" aria-label="Show manager route identifiers" title="Manager route details">i</summary>
        <div class="identity-info-panel">
          <strong>Manager route details</strong>
          <dl>
            <dt>Window ID</dt><dd id="identity-window-id">Not available</dd>
            <dt>Thread ID</dt><dd id="identity-thread-id">Not available</dd>
            <dt>Session ID</dt><dd id="identity-session-id">Not available</dd>
            <dt>Route state</dt><dd id="identity-route-state">unknown</dd>
            <dt>Callback state</dt><dd id="identity-callback-state">unknown</dd>
            <dt>Repository ID</dt><dd id="identity-repo-id">Not available</dd>
            <dt>Diagnostics</dt><dd id="identity-diagnostics">none</dd>
          </dl>
        </div>
      </details>
      <details class="wave-mini-roadmap-info" id="wave-mini-roadmap-info">
        <summary class="wave-mini-roadmap-button" aria-label="Show wave mini-roadmap" title="Wave mini-roadmap">◈</summary>
        <div class="wave-mini-roadmap-panel" id="wave-mini-roadmap-content" role="region" aria-label="Wave mini-roadmap"></div>
      </details>
    </section>

    <section class="callback-observability" id="callback-observability" aria-label="Callback delivery telemetry">
      <span><small>Backlog</small><strong id="callback-backlog">0</strong></span>
      <span><small>Last delivery</small><strong id="callback-delivery">Never</strong></span>
      <span><small>Retries</small><strong id="callback-retries">0</strong></span>
      <span><small>Delivery state</small><strong id="callback-degraded">Unknown</strong></span>
    </section>

    <section class="activity-peek" aria-label="Repository diagnostics">
      <span class="activity-peek-label">Last log</span>
      <span class="activity-peek-message" id="last-system-log">No system events yet</span>
      <span class="context-view-actions" aria-label="Repository context viewers">
        <button class="diagnostic-icon-button" type="button" id="open-system-log" title="Open system logs" aria-label="Open system logs">
          <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 5.5h16v13H4zM7 9l2.5 2.5L7 14m5 0h5"/></svg><span>Logs</span>
        </button>
        <button class="diagnostic-icon-button" type="button" id="open-sessions" title="Open Session Manager" aria-label="Open Session Manager">
          <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M6 4v5m0 6v5m12-16v5m0 6v5M6 9h12M6 15h12M9 9v6m6-6v6"/></svg><span>Sessions</span>
        </button>
        <button class="diagnostic-icon-button" type="button" id="open-ai-memory" title="Open AI Memory" aria-label="Open AI Memory">
          <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M9 5.5A3 3 0 0 0 4.5 8v1.2A3.5 3.5 0 0 0 5 16v.5A3.5 3.5 0 0 0 9 20m6-14.5A3 3 0 0 1 19.5 8v1.2A3.5 3.5 0 0 1 19 16v.5a3.5 3.5 0 0 1-4 3.5M9 5.5V20m6-14.5V20M9 10h2m2 4h2"/></svg><span>Memory</span>
        </button>
        <button class="diagnostic-icon-button" type="button" id="open-kb" title="Open Knowledge Base" aria-label="Open Knowledge Base">
          <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 5.5A2.5 2.5 0 0 1 6.5 3H11v16H6.5A2.5 2.5 0 0 0 4 21.5zm16 0A2.5 2.5 0 0 0 17.5 3H13v16h4.5a2.5 2.5 0 0 1 2.5 2.5z"/></svg><span>KB</span>
        </button>
        <button class="diagnostic-icon-button" type="button" id="open-needfix" title="Open NeedFix inbox" aria-label="Open NeedFix inbox">
          <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 3v10m0 4v1M5 5h14v16H5zM8 8h8M8 12h8"/></svg><span>NeedFix</span>
        </button>
        <button class="diagnostic-icon-button" type="button" id="open-roadmap" title="Open repository Roadmap" aria-label="Open repository Roadmap">
          <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M5 4h14v16H5zM8 8h8M8 12h8M8 16h5"/></svg><span>Roadmap</span>
        </button>
        <button class="diagnostic-icon-button" type="button" id="open-operations" title="Open repository operations" aria-label="Open repository operations">
          <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 19V11h3v8zm6 0V5h3v14zm6 0V8h3v11M2 21h20"/></svg><span>Operations</span>
        </button>
        <button class="diagnostic-icon-button" type="button" id="open-history" title="Open canonical-store history charts" aria-label="Open canonical-store history charts">
          <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M3 20h18M4 16l4-5 4 3 5-8 3 4"/></svg><span>History</span>
        </button>
        <button class="diagnostic-icon-button" type="button" id="open-tool-use" title="Open model tool-use telemetry" aria-label="Open model tool-use telemetry">
          <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 19V9m5 10V5m6 14v-7m5 7V3M2 21h20"/></svg><span>Telemetry</span>
        </button>
        <button class="diagnostic-icon-button" type="button" id="open-settings" title="Open repository settings" aria-label="Open repository settings">
          <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 8.5a3.5 3.5 0 1 0 0 7 3.5 3.5 0 0 0 0-7zM19 12l2-1-2-3-2 .5-1.5-1L15 5h-6L8 7.5l-1.5 1L4 8l-1 3 2 1v2l-2 1 1 3 2.5-.5 1.5 1L9 21h6l1-2.5 1.5-1L20 18l1-3-2-1z"/></svg><span>Settings</span>
        </button>
      </span>
    </section>


    <div class="workspace">
      <section class="task-workspace" aria-labelledby="task-heading">
        <div class="section-heading">
          <div>
            <h2 id="task-heading">Tasks</h2>
            <span class="section-count" id="filtered-count">0 shown</span>
          </div>
          <div class="status-filters" id="status-filters" aria-label="Filter by status">
            <button class="status-filter is-active" type="button" data-status="all" aria-pressed="true">All</button>
            <button class="status-filter" type="button" data-status="pending" aria-pressed="false">Pending</button>
            <button class="status-filter" type="button" data-status="processing" aria-pressed="false">Processing</button>
            <button class="status-filter" type="button" data-status="review" aria-pressed="false">Review</button>
            <button class="status-filter" type="button" data-status="blocked" aria-pressed="false">Blocked</button>
            <button class="status-filter" type="button" data-status="finished" aria-pressed="false">Finished</button>
            <button class="status-filter" type="button" data-status="archived" aria-pressed="false">Archived</button>
            <button class="status-filter" type="button" data-status="stale" aria-pressed="false">Stale</button>
          </div>
        </div>

        <div class="filter-bar">
          <label class="search-field">
            <span class="sr-only">Search tasks</span>
            <input id="task-search" type="search" placeholder="Search task, topic, runner" autocomplete="off">
          </label>
          <label>
            <span class="sr-only">Topic</span>
            <select id="topic-filter">
              <option value="all">All topics</option>
            </select>
          </label>
          <label>
            <span class="sr-only">Runner</span>
            <select id="runner-filter">
              <option value="all">All runners</option>
            </select>
          </label>
          <label>
            <span class="sr-only">Sort tasks</span>
            <select id="sort-order">
              <option value="status">Status order</option>
              <option value="updated">Latest activity</option>
              <option value="task">Task ID</option>
              <option value="topic">Topic</option>
            </select>
          </label>
        </div>

        <div class="table-shell" id="task-table" tabindex="-1">
          <table>
            <thead>
              <tr>
                <th scope="col">Status</th>
                <th scope="col">Task</th>
                <th scope="col">Topic</th>
                <th scope="col">Runner</th>
                <th scope="col">Model</th>
                <th scope="col">Effort</th>
                <th scope="col">Activity</th>
                <th scope="col">Signal</th>
              </tr>
            </thead>
            <tbody id="task-table-body"></tbody>
          </table>
          <div class="table-empty" id="table-empty" hidden>No matching tasks</div>
          <div class="table-loading" id="table-loading">Loading queue</div>
        </div>
      </section>

      <aside class="inspector" aria-label="Task inspector and queue statistics">
        <section class="detail-panel" aria-labelledby="detail-heading">
          <div class="panel-heading">
            <div>
              <span class="eyebrow">Selected task</span>
              <h2 id="detail-heading">No task selected</h2>
            </div>
            <span id="detail-status" class="status-badge" hidden></span>
          </div>
          <div id="detail-loading" class="panel-state" hidden>Loading task</div>
          <div id="detail-error" class="panel-state error-state" hidden></div>
          <div id="detail-empty" class="detail-empty">No task selected</div>
          <div id="detail-content" hidden>
            <p class="task-objective" id="detail-objective"></p>
            <div class="task-retention-actions" id="detail-task-actions">
              <button id="detail-archive-task" class="secondary-button" type="button" hidden>Archive task</button>
              <button id="detail-restart-task" class="secondary-button" type="button" hidden>Restart task</button>
              <button id="detail-restore-task" class="secondary-button" type="button" hidden>Restore task</button>
            </div>
            <dl class="metadata-grid" id="detail-metadata"></dl>
            <div class="result-block">
              <div class="subheading-row">
                <h3>Result and validation</h3>
                <span id="detail-validation" class="validation-label"></span>
              </div>
              <pre id="detail-result"></pre>
            </div>
            <!-- Live Output container (B855): host-side wiring (the
                 requestLiveOutput/liveOutput message contract and the
                 aiworkhub_dashboard_task_live_output MCP tool call) plus the
                 media/app.js renderer/poller for the selected task's stdout
                 tail and stderr tail below. -->
            <div class="result-block" id="detail-live-output-block" hidden>
              <div class="subheading-row">
                <h3>Live Output</h3>
                <span id="detail-live-output-state" class="validation-label"></span>
              </div>
              <div id="detail-live-output-container" class="live-output-summary"></div>
              <pre id="detail-live-output-stderr" hidden></pre>
              <details id="detail-live-output-raw" class="live-output-raw" hidden>
                <summary>Raw provider output</summary>
                <pre id="detail-live-output-raw-content"></pre>
              </details>
            </div>
            <div class="result-block" id="detail-ai-infra-block" hidden>
              <h3>AI context</h3>
              <div class="ai-infra-grid" id="detail-ai-infra"></div>
            </div>
            <details class="result-block" id="detail-evidence-block" hidden>
              <summary>Portable review evidence</summary>
              <div class="review-evidence" id="detail-evidence"></div>
            </details>
            <div class="result-block" id="detail-writes-block">
              <h3>Allowed writes</h3>
              <ul class="path-list" id="detail-writes"></ul>
            </div>
          </div>
        </section>

        <dialog class="diagnostic-dialog operations-dialog" id="operations-dialog">
        <section class="operations-panel" aria-labelledby="operations-heading">
          <div class="panel-heading tabs-heading">
            <div class="operations-heading-row">
              <div><h2 id="operations-heading">Operations</h2><span>Repository KPIs, planning, workforce, telemetry and retention</span></div>
              <button type="button" class="dialog-close" data-close-dialog="operations-dialog">Close</button>
            </div>
            <div class="tab-list" role="tablist" aria-label="Operational views">
              <button type="button" role="tab" aria-selected="true" aria-controls="panel-kpis" id="tab-kpis" data-tab="kpis">KPIs</button>
              <button type="button" role="tab" tabindex="-1" aria-selected="false" aria-controls="panel-topics" id="tab-topics" data-tab="topics">Topics</button>
              <button type="button" role="tab" tabindex="-1" aria-selected="false" aria-controls="panel-runners" id="tab-runners" data-tab="runners">Runners</button>
              <button type="button" role="tab" tabindex="-1" aria-selected="false" aria-controls="panel-plan" id="tab-plan" data-tab="plan">Plan DAG</button>
              <button type="button" role="tab" tabindex="-1" aria-selected="false" aria-controls="panel-workforce" id="tab-workforce" data-tab="workforce">Workforce</button>
              <button type="button" role="tab" tabindex="-1" aria-selected="false" aria-controls="panel-usage" id="tab-usage" data-tab="usage">Usage</button>
              <button type="button" role="tab" tabindex="-1" aria-selected="false" aria-controls="panel-tool-use" id="tab-tool-use" data-tab="tool-use">Tool Use</button>
              <button type="button" role="tab" tabindex="-1" aria-selected="false" aria-controls="panel-storage" id="tab-storage" data-tab="storage">Storage</button>
              <button type="button" role="tab" tabindex="-1" aria-selected="false" aria-controls="panel-returns" id="tab-returns" data-tab="returns">Returns</button>
              <button type="button" role="tab" tabindex="-1" aria-selected="false" aria-controls="panel-runs" id="tab-runs" data-tab="runs">Runs</button>
              <button type="button" role="tab" tabindex="-1" aria-selected="false" aria-controls="panel-warnings" id="tab-warnings" data-tab="warnings">Warnings</button>
            </div>
          </div>

          <div class="tab-panel" role="tabpanel" id="panel-kpis" aria-labelledby="tab-kpis">
            <div id="kpi-dashboard" aria-live="polite"></div>
          </div>
          <div class="tab-panel" role="tabpanel" id="panel-topics" aria-labelledby="tab-topics" hidden>
            <div class="stat-list" id="topic-stats"></div>
          </div>
          <div class="tab-panel" role="tabpanel" id="panel-runners" aria-labelledby="tab-runners" hidden>
            <div class="stat-list" id="runner-stats"></div>
          </div>
          <div class="tab-panel" role="tabpanel" id="panel-plan" aria-labelledby="tab-plan" hidden>
            <div id="plan-dag"></div>
          </div>
          <div class="tab-panel" role="tabpanel" id="panel-workforce" aria-labelledby="tab-workforce" hidden>
            <div id="workforce-list"></div>
          </div>
          <div class="tab-panel" role="tabpanel" id="panel-usage" aria-labelledby="tab-usage" hidden>
            <div class="stat-list" id="usage-list"></div>
          </div>
          <div class="tab-panel" role="tabpanel" id="panel-tool-use" aria-labelledby="tab-tool-use" hidden>
            <div class="stat-list" id="tool-use-list"></div>
          </div>
          <div class="tab-panel" role="tabpanel" id="panel-storage" aria-labelledby="tab-storage" hidden>
            <div class="storage-action-bar">
              <button id="storage-cleanup-preview" type="button" title="Recompute the repository-scoped retention preview and quarantine eligible worktrees after confirmation">Preview &amp; Quarantine</button>
              <button id="storage-registration-prune" type="button" title="Preview and prune stale Git registrations owned by this repository; no checkout files are deleted">Prune Registrations</button>
              <button id="terminal-log-cleanup-preview" type="button" title="Preview and quarantine only policy-aged terminal run logs; canonical ledgers and active work remain protected">Terminal Logs</button>
              <button id="task-cleanup-preview" type="button" title="Choose an age, preview old archived tasks, and move only eligible tasks into seven-day undo quarantine">Archived Tasks</button>
              <button id="runtime-cleanup-preview" type="button" title="Preview and quarantine obsolete extension runtime generations; current, rollback and live leased generations stay protected">Runtime Cache</button>
            </div>
            <div class="stat-list" id="storage-list"></div>
          </div>
          <div class="tab-panel" role="tabpanel" id="panel-returns" aria-labelledby="tab-returns" hidden>
            <div class="return-toolbar">
              <input id="return-search" type="search" placeholder="Search returns" aria-label="Search worker returns">
              <select id="return-topic" aria-label="Filter returns by topic"><option value="all">All topics</option></select>
              <select id="return-runner" aria-label="Filter returns by runner"><option value="all">All runners</option></select>
              <span class="return-pagination"><button type="button" id="return-previous" aria-label="Previous return page">Prev</button><span id="return-page">0 / 0</span><button type="button" id="return-next" aria-label="Next return page">Next</button></span>
            </div>
            <div class="signal-list" id="return-list"></div>
          </div>
          <div class="tab-panel" role="tabpanel" id="panel-runs" aria-labelledby="tab-runs" hidden>
            <div class="signal-list" id="run-list"></div>
          </div>
          <div class="tab-panel" role="tabpanel" id="panel-warnings" aria-labelledby="tab-warnings" hidden>
            <div class="signal-list" id="warning-list"></div>
          </div>
        </section>
        </dialog>
      </aside>
    </div>
  </main>
    </div>
    <aside class="manager-chat-sidebar" id="manager-chat-sidebar" aria-label="Manager chat">
      <div class="manager-chat-frame">
        <div class="dialog-heading">
          <div class="manager-chat-title"><h2>Manager</h2><span id="manager-chat-summary">No active session</span></div>
          <span class="connection-state" id="manager-chat-status" role="status" aria-live="polite">
            <span class="connection-dot" aria-hidden="true"></span>
            <span id="manager-chat-status-label">Idle</span>
          </span>
          <details class="manager-chat-menu" id="manager-chat-menu">
            <summary aria-label="Session actions" title="Session actions">…</summary>
            <div class="manager-chat-menu-panel">
              <button type="button" id="manager-chat-rotate" disabled>Rotate…</button>
              <button type="button" id="manager-chat-rename-session">Rename</button>
              <button type="button" id="manager-chat-new-session">New</button>
              <button type="button" id="manager-chat-close" disabled>Close</button>
              <hr class="manager-chat-menu-separator">
              <button type="button" id="manager-chat-delete-session">Delete</button>
            </div>
          </details>
          <button type="button" class="dialog-close" id="manager-chat-collapse" aria-controls="manager-chat-sidebar" aria-expanded="true">Collapse</button>
        </div>
        <form class="manager-chat-rotate-form" id="manager-chat-rotate-form" aria-label="Rotate session" hidden>
          <label>Keep verbatim (decisions / open)
            <input type="text" id="manager-chat-rotate-keep" maxlength="500" autocomplete="off">
          </label>
          <label>Move to archive (refs only)
            <input type="text" id="manager-chat-rotate-drop" maxlength="500" autocomplete="off">
          </label>
          <div class="manager-chat-rotate-actions">
            <button type="submit" id="manager-chat-rotate-submit">Rotate</button>
            <button type="button" id="manager-chat-rotate-cancel">Cancel</button>
          </div>
        </form>
        <div class="needfix-toolbar">
          <select id="manager-chat-backend" class="compact-select" aria-label="Manager backend" hidden>
            <option value="claude_cli">claude_cli</option>
            <option value="codex_cli">codex_cli</option>
            <option value="opencode_cli">opencode_cli</option>
          </select>
          <div class="manager-chat-session-line" id="manager-chat-session-line">
            <select id="manager-chat-session" class="compact-select" aria-label="Manager session">
              <option value="">Saved sessions</option>
            </select>
            <span class="mc-mono" id="manager-chat-context" aria-label="Manager context percent"></span>
            <button type="button" class="mc-budget mc-mono" id="manager-chat-budget" aria-label="Manager Chat spend: open the budget settings" hidden></button>
            <span id="manager-chat-session-id" hidden></span>
            <span id="manager-chat-session-backend" hidden></span>
          </div>
          <select id="manager-chat-model" class="compact-select" aria-label="Model for this session"></select>
          <select id="manager-chat-reasoning" class="compact-select" aria-label="Reasoning depth">
            <option value="">Default</option>
            <option value="low">Low</option>
            <option value="medium">Medium</option>
            <option value="high">High</option>
            <option value="xhigh">Extra high</option>
            <option value="max">Max</option>
          </select>
        </div>
        <div class="mc-hairline" id="manager-chat-hairline" role="meter" aria-label="Manager context use" aria-valuemin="0" aria-valuemax="100" hidden><span></span></div>
        <div class="manager-chat-transcript" id="manager-chat-transcript">
          <div class="panel-list-empty compact" id="manager-chat-empty">Write on the selected model to open the first session</div>
        </div>
        <button type="button" class="mc-latest" id="manager-chat-latest" hidden>↓ latest</button>
        <div class="sr-only" id="manager-chat-announcer" aria-live="polite"></div>
        <div class="manager-chat-notice" id="manager-chat-notice" role="alert" hidden></div>
        <ul class="manager-chat-attachments" id="manager-chat-attachments" aria-label="Attached images" hidden></ul>
        <div class="manager-chat-provider-banner" id="manager-chat-provider-banner" role="alert" hidden></div>
        <div class="manager-chat-strip-slot">
          <div class="manager-chat-status-strip" id="manager-chat-strip" hidden>
            <span id="manager-chat-strip-phase"></span>
            <span id="manager-chat-strip-age"></span>
            <span id="manager-chat-strip-queued"></span>
          </div>
        </div>
        <form class="manager-chat-composer" id="manager-chat-composer">
          <textarea id="manager-chat-input" rows="2" placeholder="Message the manager" aria-label="Message the manager"></textarea>
          <button type="button" id="manager-chat-attach" title="Attach PNG, JPEG, GIF or WebP images (or paste or drop them)">Attach</button>
          <input type="file" id="manager-chat-file" accept="image/png,image/jpeg,image/gif,image/webp" multiple hidden>
          <button type="button" id="manager-chat-stop" disabled>Stop</button>
          <button type="submit" class="primary-button" id="manager-chat-send">Send</button>
        </form>
      </div>
    </aside>
  </div>

  <dialog class="diagnostic-dialog history-dialog" id="history-dialog">
    <section class="history-frame" aria-labelledby="history-heading">
      <div class="dialog-heading">
        <div><h2 id="history-heading">History</h2><span>Eight canonical-store series. Failure modes, coverage gaps and retry cost first; the baseline outcome gets one number.</span></div>
        <span class="history-heading-actions">
          <label class="history-population-label" for="history-population">Population</label>
          <select id="history-population" class="compact-select" aria-label="Card population">
            <option value="work_card" selected>Work cards</option>
            <option value="reviewer_child">Reviewer children</option>
            <option value="unknown_topic">Unknown topic</option>
            <option value="all">All populations</option>
          </select>
          <button type="button" class="dialog-close" data-close-dialog="history-dialog">Close</button>
        </span>
      </div>
      <div class="history-body" id="history-body" aria-live="polite"></div>
    </section>
  </dialog>

  <dialog class="diagnostic-dialog" id="system-log-dialog">
    <div class="dialog-heading">
      <div><h2>System Log</h2><span>Newest first · max 1 MB · retained up to 7 days</span></div>
      <button type="button" class="dialog-close" data-close-dialog="system-log-dialog">Close</button>
    </div>
    <div class="system-log-toolbar">
      <span id="system-log-count">0 events</span>
      <span><button type="button" id="system-log-copy">Copy</button><button type="button" id="system-log-clear">Clear</button></span>
    </div>
    <div class="system-log-terminal" id="system-log-list" role="log" aria-live="polite"></div>
  </dialog>

  <dialog class="diagnostic-dialog" id="ai-memory-dialog">
    <div class="dialog-heading">
      <div><h2>AI Memory</h2><span id="ai-memory-summary">Loading repository memory</span></div>
      <button type="button" class="dialog-close" data-close-dialog="ai-memory-dialog">Close</button>
    </div>
    <input class="dialog-search" id="ai-memory-search" type="search" placeholder="Filter key, value or tags" aria-label="Filter AI Memory">
    <div class="memory-list" id="ai-memory-list"></div>
  </dialog>

  <dialog class="diagnostic-dialog" id="sessions-dialog">
    <div class="dialog-heading">
      <div><h2>Session Manager</h2><span id="sessions-summary">Loading repository sessions</span></div>
      <button type="button" class="dialog-close" data-close-dialog="sessions-dialog">Close</button>
    </div>
    <input class="dialog-search" id="sessions-search" type="search" placeholder="Filter source, kind or content" aria-label="Filter Session Manager entries">
    <div class="memory-list" id="sessions-list"></div>
  </dialog>

  <dialog class="diagnostic-dialog" id="kb-dialog">
    <div class="dialog-heading">
      <div><h2>Knowledge Base</h2><span id="kb-summary">Loading repository knowledge</span></div>
      <button type="button" class="dialog-close" data-close-dialog="kb-dialog">Close</button>
    </div>
    <input class="dialog-search" id="kb-search" type="search" placeholder="Filter key, title, category, tags or body" aria-label="Filter Knowledge Base entries">
    <div class="memory-list" id="kb-list"></div>
  </dialog>

  <dialog class="diagnostic-dialog needfix-dialog" id="needfix-dialog">
    <div class="dialog-heading">
      <div><h2>NeedFix</h2><span id="needfix-summary">Durable intake for bugs, ideas and deferred work</span></div>
      <button type="button" class="dialog-close" data-close-dialog="needfix-dialog">Close</button>
    </div>
    <form id="needfix-capture-form" class="needfix-capture-form">
      <label>Title<input id="needfix-title" required maxlength="240" placeholder="What needs attention?"></label>
      <label>Kind<select id="needfix-kind"><option value="bug">Bug</option><option value="improvement">Improvement</option><option value="idea">Idea</option><option value="technical_debt">Technical debt</option><option value="optimization">Optimization</option><option value="benchmark_gap">Benchmark gap</option><option value="documentation_drift">Documentation drift</option><option value="security_risk">Security risk</option><option value="investigation">Investigation</option><option value="roadmap_candidate">Roadmap candidate</option><option value="other">Other</option></select></label>
      <label>Severity<select id="needfix-severity"><option value="medium">Medium</option><option value="critical">Critical</option><option value="high">High</option><option value="low">Low</option></select></label>
      <label class="needfix-wide">Description<textarea id="needfix-description" maxlength="8000" rows="3" placeholder="Observed behavior and why it matters"></textarea></label>
      <label class="needfix-wide">Scope<input id="needfix-scope" maxlength="4000" placeholder="Components, files or symbols"></label>
      <label class="needfix-wide">Tags<input id="needfix-tags" maxlength="1000" placeholder="comma, separated"></label>
      <button class="primary-button" type="submit">Capture</button>
    </form>
    <div class="needfix-toolbar">
      <input id="needfix-search" type="search" placeholder="Filter NeedFix entries" aria-label="Filter NeedFix entries">
      <select id="needfix-status-filter" aria-label="Filter NeedFix status"><option value="">All statuses</option><option value="captured">Captured</option><option value="triaged">Triaged</option><option value="accepted">Accepted</option><option value="deferred">Deferred</option><option value="rejected">Rejected</option><option value="duplicate">Duplicate</option><option value="task_planned">Task planned</option><option value="task_created">Task created</option><option value="resolved">Resolved</option></select>
      <select id="needfix-kind-filter" aria-label="Filter NeedFix kind"><option value="">All kinds</option><option value="bug">Bug</option><option value="improvement">Improvement</option><option value="idea">Idea</option><option value="technical_debt">Technical debt</option><option value="optimization">Optimization</option><option value="benchmark_gap">Benchmark gap</option><option value="documentation_drift">Documentation drift</option><option value="security_risk">Security risk</option><option value="investigation">Investigation</option><option value="roadmap_candidate">Roadmap candidate</option></select>
      <select id="needfix-severity-filter" aria-label="Filter NeedFix severity"><option value="">All severities</option><option value="critical">Critical</option><option value="high">High</option><option value="medium">Medium</option><option value="low">Low</option></select>
      <select id="needfix-sort" aria-label="Sort NeedFix entries"><option value="difficulty">Estimated difficulty: easy to hard</option><option value="severity">Impact: critical to low</option><option value="readiness">Readiness: high to low</option><option value="newest">Newest first</option><option value="oldest">Oldest first</option></select>
      <label class="needfix-archived-toggle"><input id="needfix-include-archived" type="checkbox"> Archived</label>
      <button id="needfix-refresh" type="button">Refresh</button>
    </div>
    <div class="needfix-workspace">
      <div class="needfix-list" id="needfix-list" aria-live="polite"></div>
      <section class="needfix-detail" id="needfix-detail" aria-live="polite">
        <div class="panel-list-empty">Select a NeedFix entry</div>
      </section>
    </div>
  </dialog>

  <dialog class="diagnostic-dialog needfix-dialog" id="roadmap-dialog">
    <div class="dialog-heading">
      <div><h2>Roadmap</h2><span id="roadmap-summary">Durable outcomes between NeedFix and the Task DAG</span></div>
      <button type="button" class="dialog-close" data-close-dialog="roadmap-dialog">Close</button>
    </div>
    <div class="needfix-toolbar">
      <input id="roadmap-search" type="search" placeholder="Filter Roadmap outcomes" aria-label="Filter Roadmap outcomes">
      <select id="roadmap-status-filter" aria-label="Filter Roadmap status"><option value="">All statuses</option><option value="proposed">Proposed</option><option value="approved">Approved</option><option value="in_progress">In progress</option><option value="blocked">Blocked</option><option value="deferred">Deferred</option><option value="completed">Completed</option></select>
      <label class="needfix-archived-toggle"><input id="roadmap-include-archived" type="checkbox"> Archived</label>
      <button id="roadmap-refresh" type="button">Refresh</button>
    </div>
    <div class="needfix-workspace">
      <div class="needfix-list" id="roadmap-list" aria-live="polite"></div>
      <section class="needfix-detail" id="roadmap-detail-panel" aria-live="polite">
        <div class="panel-list-empty">Select a Roadmap outcome</div>
      </section>
    </div>
  </dialog>

  <dialog class="diagnostic-dialog needfix-dialog" id="mail-dialog">
    <div class="dialog-heading">
      <div><h2>WorkHub Mail</h2><span id="mail-summary">Signed hub mail and paired LAN machines</span></div>
      <button type="button" class="dialog-close" data-close-dialog="mail-dialog">Close</button>
    </div>
    <div class="needfix-toolbar">
      <span class="mail-listener" id="mail-listener">Listener: unknown</span>
      <label class="needfix-archived-toggle"><input id="mail-include-archived" type="checkbox"> Archived</label>
      <button id="mail-refresh" type="button">Refresh</button>
    </div>
    <div class="needfix-toolbar mail-controls">
      <button id="mail-discover" type="button">Find machines</button>
      <label class="mail-field">Or enter a machine <input id="mail-pair-address" type="text" placeholder="host:port" spellcheck="false" autocomplete="off"></label>
      <button id="mail-pair-manual" type="button">Pair</button>
      <span class="mail-action-result" id="mail-peers-result" aria-live="polite"></span>
    </div>
    <div class="needfix-workspace mail-workspace">
      <div class="mail-column">
        <h3 class="mail-column-title">Inbox</h3>
        <div class="needfix-list" id="mail-inbox-list" aria-live="polite"></div>
        <h3 class="mail-column-title">Machines found</h3>
        <div class="needfix-list mail-peers-list" id="mail-found-list" aria-live="polite"><div class="panel-list-empty">Use Find machines, or enter host:port</div></div>
        <h3 class="mail-column-title">Pairing requests</h3>
        <div class="needfix-list mail-peers-list" id="mail-requests-list" aria-live="polite"></div>
        <h3 class="mail-column-title">Connected machines</h3>
        <div class="needfix-list mail-peers-list" id="mail-peers-list" aria-live="polite"></div>
      </div>
      <section class="needfix-detail" id="mail-detail-panel" aria-live="polite">
        <div class="panel-list-empty">Select a mail</div>
      </section>
    </div>
  </dialog>

  <dialog class="diagnostic-dialog settings-dialog" id="settings-dialog">
    <div class="settings-frame">
      <div class="dialog-heading">
        <div><h2>Repository Settings</h2><span id="settings-summary">Loading repository feature settings</span></div>
        <button type="button" class="dialog-close" data-close-dialog="settings-dialog">Close</button>
      </div>
      <div class="settings-list" id="settings-list">
        <div class="panel-state">Loading settings</div>
      </div>
      <div class="settings-footnote">Stored only in this repository's <code>.aiworkhub/config/features.json</code>, <code>.aiworkhub/config/source_graph.json</code> and <code>.aiworkhub/config/models.json</code>. Task orchestration and callback routing remain protected core services.</div>
    </div>
  </dialog>

  <dialog class="diagnostic-dialog coding-foundation-dialog" id="coding-foundation-dialog" aria-labelledby="coding-foundation-dialog-title">
    <div class="dialog-heading">
      <div><h2 id="coding-foundation-dialog-title">Skills</h2><span id="coding-foundation-dialog-summary"></span></div>
      <button type="button" class="dialog-close" data-close-dialog="coding-foundation-dialog">Close</button>
    </div>
    <div class="coding-foundation-dialog-body" id="coding-foundation-dialog-body"></div>
  </dialog>

  <div class="toast" id="toast" role="status" aria-live="polite" hidden></div>
  <script nonce="${nonceValue}">${codingFoundationDashboardSource()}</script>${modernScriptTag}
  <script nonce="${nonceValue}" src="${consoleScriptUri}"></script>
  <script nonce="${nonceValue}" src="${scriptUri}"></script>
</body>
</html>`;
}

class TaskOperationsViewProvider {
  constructor(extensionUri) {
    this.extensionUri = extensionUri;
  }

  resolveWebviewView(webviewView) {
    sidebarView = webviewView;
    applyWebviewOptions(webviewView.webview, this.extensionUri);
    webviewView.webview.html = getHtmlForNavigatorWebview(webviewView.webview, this.extensionUri);

    const navigatorView = {
      postMessage: (msg) => {
        if (sidebarView === webviewView) {
          webviewView.webview.postMessage(msg);
        }
      },
    };
    webviewView.__aiworkhubNavigator = navigatorView;

    const pushRepoInfo = () => {
      pushRepositoryInfo(navigatorView, activeRepoIdentity);
    };

    webviewView.webview.onDidReceiveMessage((message) => {
      if (!message || typeof message !== "object") {
        return;
      }
      if (message.type === "ready") {
        pushRepoInfo();
      } else if (message.type === "openDashboard") {
        openDashboardCommand(this.extensionUri);
      } else if (message.type === "selectRepository") {
        selectRepositoryCommand();
      }
    });

    if (typeof webviewView.onDidDispose === "function") {
      webviewView.onDidDispose(() => {
        if (sidebarView === webviewView) {
          sidebarView = null;
        }
      });
    }
  }
}

function getHtmlForNavigatorWebview(webview, extensionUri) {
  const logoUri = webview.asWebviewUri(
    vscode.Uri.joinPath(extensionUri, "media", "aiworkhub-icon.png"),
  );
  const nonceValue = nonce();
  const csp = [
    "default-src 'none'",
    `style-src 'nonce-${nonceValue}'`,
    `script-src 'nonce-${nonceValue}'`,
    `img-src ${webview.cspSource} data:`,
    "frame-src 'none'",
    "connect-src 'none'",
    "object-src 'none'",
    "base-uri 'none'",
    "form-action 'none'",
  ].join("; ");
  return `<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="${csp}">
<meta name="viewport" content="width=device-width, initial-scale=1">
<style nonce="${nonceValue}">
body{margin:0;padding:12px;color:var(--vscode-foreground);background:var(--vscode-sideBar-background);font:var(--vscode-font-size) var(--vscode-font-family)}
.mark{display:block;width:28px;height:28px;margin-bottom:8px;object-fit:contain}
h1{font-size:13px;margin:0 0 4px}p{margin:0 0 10px;color:var(--vscode-descriptionForeground);line-height:1.4}
button{width:100%;height:30px;margin:0 0 8px;color:var(--vscode-button-foreground);background:var(--vscode-button-background);border:0;border-radius:4px;font:inherit}
button.secondary{color:var(--vscode-button-secondaryForeground);background:var(--vscode-button-secondaryBackground)}
#repo{font-size:11px;word-break:break-word}
</style></head><body>
<img class="mark" src="${logoUri}" alt="" aria-hidden="true">
<h1>AIWorkHub</h1><p id="repo">Repository not selected</p>
<button id="open" type="button">Open Dashboard</button>
<button id="select" class="secondary" type="button">Select Repository</button>
<script nonce="${nonceValue}">
const vscode=acquireVsCodeApi();
document.getElementById("open").addEventListener("click",()=>vscode.postMessage({type:"openDashboard"}));
document.getElementById("select").addEventListener("click",()=>vscode.postMessage({type:"selectRepository"}));
window.addEventListener("message",(event)=>{const m=event.data||{};if(m.type==="repositoryInfo"){document.getElementById("repo").textContent=(m.repoName||m.label||"Repository")+" - "+(m.storageReady?"ready":m.storageStatus||"not ready");}});
vscode.postMessage({type:"ready"});
</script></body></html>`;
}

async function openDashboardCommand(extensionUri) {
  if (panel) {
    // Rebuild the document before reveal so a retained Webview cannot keep
    // extension assets from an older installed build.
    applyWebviewOptions(panel.webview, extensionUri);
    panel.webview.html = getHtmlForWebview(panel.webview, extensionUri);
    panel.reveal(vscode.ViewColumn.Active, false);
    return;
  }
  const ownedPanel = vscode.window.createWebviewPanel(
    PANEL_VIEW_TYPE,
    "AIWorkHub",
    vscode.ViewColumn.Active,
    // enableFindWidget lets Ctrl+F search the transcript; only the panel API has it.
    { retainContextWhenHidden: true, enableFindWidget: true }
  );
  panel = ownedPanel;
  recordSystemLog("[webview] dashboard panel opened");
  applyWebviewOptions(ownedPanel.webview, extensionUri);
  ownedPanel.webview.html = getHtmlForWebview(ownedPanel.webview, extensionUri);

  const view = new ViewState((msg) => {
    if (ownedPanel.__aiworkhubViewState === view) {
      ownedPanel.webview.postMessage(msg);
    }
  });
  ownedPanel.__aiworkhubViewState = view;

  // A newly created visible panel likewise may not emit a view-state change.
  // Start its host-side polling schedule at creation time.
  view.setVisible(ownedPanel.visible);

  ownedPanel.webview.onDidReceiveMessage((message) => handleInboundMessage(view, message));

  // Push the active repository label once the Webview reports ready.
  ownedPanel.webview.onDidReceiveMessage((message) => {
    if (message && message.type === "ready") {
      pushRepositoryInfo(view, activeRepoIdentity);
      runBackgroundTask("dashboard runtime info", () => pushRuntimeInfo(view));
      pushCoordinatorTargets(view);
    }
  });

  ownedPanel.onDidChangeViewState(() => {
    view.setVisible(ownedPanel.visible);
    if (ownedPanel.visible) {
      runBackgroundTask("dashboard visibility refresh", () => pushSnapshot(view));
    }
  });
  ownedPanel.onDidDispose(() => {
    if (ownedPanel.__aiworkhubViewState === view) {
      ownedPanel.__aiworkhubViewState = null;
      view.dispose();
    }
    if (panel === ownedPanel) {
      panel = null;
    }
  });

  runBackgroundTask("dashboard initial snapshot", () => pushSnapshot(view));
}

function reviveDashboardPanel(webviewPanel, extensionUri, context) {
  // Dispose any stale controller (poll timer + McpStdioClient binding) from a
  // previous panel of this same PANEL_VIEW_TYPE before adopting the new one,
  // so a reload/deserialize cycle -- however many times it repeats -- never
  // leaves two live pollers or an orphaned ViewState running in the
  // background. See test_aiworkhub_vscode_reload_restore_b855.py.
  const ownedPanel = webviewPanel;
  if (panel && panel !== ownedPanel && panel.__aiworkhubViewState) {
    panel.__aiworkhubViewState.dispose();
    panel.__aiworkhubViewState = null;
  }
  if (ownedPanel.__aiworkhubViewState) {
    ownedPanel.__aiworkhubViewState.dispose();
    ownedPanel.__aiworkhubViewState = null;
  }
  panel = ownedPanel;
  recordSystemLog("[webview] dashboard panel revived");
  applyWebviewOptions(ownedPanel.webview, extensionUri);
  ownedPanel.webview.html = getHtmlForWebview(ownedPanel.webview, extensionUri);
  // Re-create a fresh dashboard-process binding for the revived panel -- the
  // extension host, not the Webview, owns identity/session state, and a
  // deserialized panel starts with none of it until this call.
  const client = getDashboardClient(context);
  const view = new ViewState((msg) => {
    if (ownedPanel.__aiworkhubViewState === view) {
      ownedPanel.webview.postMessage(msg);
    }
  });
  view.bindClient(client);
  ownedPanel.__aiworkhubViewState = view;
  view.setVisible(ownedPanel.visible);
  ownedPanel.webview.onDidReceiveMessage((message) => handleInboundMessage(view, message));
  ownedPanel.webview.onDidReceiveMessage((message) => {
    if (message && message.type === "ready") {
      pushRepositoryInfo(view, activeRepoIdentity);
      runBackgroundTask("revived dashboard runtime info", () => pushRuntimeInfo(view));
      pushCoordinatorTargets(view);
    }
  });
  ownedPanel.onDidChangeViewState(() => {
    view.setVisible(ownedPanel.visible);
    if (ownedPanel.visible) {
      runBackgroundTask("revived dashboard visibility refresh", () => pushSnapshot(view));
    }
  });
  ownedPanel.onDidDispose(() => {
    if (ownedPanel.__aiworkhubViewState === view) {
      ownedPanel.__aiworkhubViewState = null;
      view.dispose();
    }
    if (panel === ownedPanel) {
      panel = null;
    }
  });
  runBackgroundTask("revived dashboard snapshot", () => pushSnapshot(view));
}

// NF-2026-02628: recovery for a dashboard orphaned by an extension-host restart
// without a window reload (measured: host 7924 exited, the new host 15160 never
// ran deserializeWebviewPanel, so the webview kept running with no listener).
// What VS Code's public API (engines.vscode ^1.93) allows -- read from the API
// surface, not exercised live in a restarting host here:
// * A host obtains a WebviewPanel handle only by creating a new panel or from the
//   serializer's deserializeWebviewPanel. There is no API to enumerate or adopt a
//   panel a previous host created, so the surviving panel cannot be rebound.
// * Messages the surviving webview posts are routed to the dead host's panel
//   handle, so a webview-initiated hello/rebind never reaches this host's
//   handleInboundMessage; that path is not available.
// * vscode.window.tabGroups does expose the tab (TabInputWebview carries only its
//   viewType) and can close it.
// So: once this host has no dashboard panel and a dashboard tab is the active tab
// of its group past a grace bound, close that tab and open a fresh panel through
// openDashboardCommand, which re-creates the ViewState wiring and pushes a
// snapshot. A tab restored lazily after a window reload is deserialized as soon as
// it is shown, which sets `panel` well inside the bound, so it is never touched;
// background tabs are ignored until they become active.
const ORPHANED_DASHBOARD_GRACE_MS = 5000;

function isDashboardWebviewTab(tab) {
  const input = tab && tab.input;
  if (!input || !(input instanceof vscode.TabInputWebview)) return false;
  // The reported viewType may carry VS Code's "mainThreadWebview-" prefix.
  const viewType = String(input.viewType || "");
  return viewType === PANEL_VIEW_TYPE || viewType.endsWith(`-${PANEL_VIEW_TYPE}`);
}

function startOrphanedDashboardRecovery(context) {
  const tabGroups = vscode.window.tabGroups;
  if (!tabGroups || typeof tabGroups.onDidChangeTabs !== "function" || typeof vscode.TabInputWebview !== "function") {
    debugTrace("activation.orphaned_dashboard_recovery.unsupported");
    return { dispose() {} };
  }
  let timer = null;
  let recovering = false;
  const check = () => {
    timer = null;
    if (panel || recovering) return;
    const orphans = [];
    for (const group of tabGroups.all) {
      for (const tab of group.tabs) {
        if (tab.isActive && isDashboardWebviewTab(tab)) orphans.push(tab);
      }
    }
    if (orphans.length === 0) return;
    recovering = true;
    recordSystemLog(`[webview] reopening ${orphans.length} dashboard tab(s) orphaned by an extension-host restart`);
    Promise.resolve(tabGroups.close(orphans))
      .then(() => (panel ? undefined : openDashboardCommand(context.extensionUri)))
      .catch((err) => recordSystemLog(`[webview] orphaned dashboard recovery failed ${sanitizeErrorMessage(err)}`))
      .finally(() => { recovering = false; });
  };
  const schedule = () => {
    if (panel || timer !== null) return;
    timer = setTimeout(check, ORPHANED_DASHBOARD_GRACE_MS);
  };
  const subscription = tabGroups.onDidChangeTabs(schedule);
  schedule();
  return {
    dispose() {
      subscription.dispose();
      if (timer !== null) {
        clearTimeout(timer);
        timer = null;
      }
    },
  };
}

function refreshDashboardCommand() {
  if (panel && panel.__aiworkhubViewState) {
    runBackgroundTask("dashboard command refresh", () => pushSnapshot(panel.__aiworkhubViewState));
  }
}

async function restartMcpConnectionCommand() {
  const client = getMcpClient();
  client.stop({ restart: true });
  try {
    await client.ensureStarted();
    // Confirm the fresh session actually answers, not just that the child
    // spawned -- the cheap health tool, never the full snapshot payload.
    const health = await client.callTool(DASHBOARD_TOOLS.health, {});
    if (health && health.ok) {
      vscode.window.setStatusBarMessage("AIWorkHub MCP connection restarted.", 3000);
    } else {
      vscode.window.setStatusBarMessage("AIWorkHub MCP restarted but reported degraded health.", 5000);
    }
  } catch (err) {
    vscode.window.setStatusBarMessage(
      `AIWorkHub MCP restart failed: ${sanitizeErrorMessage(err)}`,
      5000
    );
  }
  refreshDashboardCommand();
}

// ── Repository selection (multi-root) ─────────────────────────────────────
// In a single-folder workspace this command is a no-op (already auto-bound).
// In a multi-root workspace it shows a QuickPick and, on selection, stops the
// old MCP child, clears pending state, persists the new workspace-folder URI,
// and starts one new repo-bound child. Never silently uses folders[0].

async function selectRepositoryCommand() {
  const ctx = extensionContext;
  if (!ctx) {
    vscode.window.showErrorMessage("AIWorkHub: extension not activated.");
    return;
  }
  const folders = vscode.workspace.workspaceFolders;
  if (!folders || folders.length === 0) {
    vscode.window.showErrorMessage("AIWorkHub: no workspace folder is open.");
    return;
  }
  if (folders.length === 1) {
    const repo = getActiveRepositoryRoot(ctx);
    activeRepoLabel = repositoryLabel(folders, repo.uriStr);
    activeRepoIdentity = { ...repo, label: activeRepoLabel };
    bindSystemLogRepository(repo.root);
    vscode.window.showInformationMessage(`AIWorkHub: bound to "${activeRepoLabel}" (single-folder workspace).`);
    return;
  }
  // Multi-root: show QuickPick with disambiguating labels.
  const items = folders.map((f) => {
    const sameName = folders.filter((ff) => ff.name === f.name);
    const displayLabel = sameName.length > 1
      ? `${f.name} — ${f.uri.fsPath.replace(/[\\/]+$/, "").split(/[\\/]/).filter(Boolean).slice(-2, -1)[0] || f.uri.fsPath}`
      : f.name;
    return { label: displayLabel, uriStr: f.uri.toString(), folder: f };
  });
  const choice = await vscode.window.showQuickPick(items, {
    placeHolder: "Select the repository to bind AIWorkHub to",
    title: "AIWorkHub: Select Repository",
  });
  if (!choice) {
    return; // user dismissed
  }
  // Persist the choice.
  ctx.workspaceState.update(WSP_STATE_KEY_REPO_URI, choice.uriStr);

  // Stop the old dispatcher (never orphaning a nested app-server
  // subprocess) and the old MCP child, then clear state. Remove ONLY this
  // window's own route record for the repository being left -- another
  // window still bound to that repository keeps its own file untouched.
  const previousRepoIdentity = activeRepoIdentity;
  if (vscodeLmBridgeHost) {
    vscodeLmBridgeHost.stop();
  }
  if (mcpClient) {
    const oldClient = mcpClient;
    mcpClient = null;
    await oldClient.stopDispatcherThenTerminate({ restart: false });
  }
  await disposeManagerLoopMcpClient();
  removeWindowRouteRecord(previousRepoIdentity);
  activeRepoIdentity = null;
  activeRepoLabel = "Switching repository";

  // Update the active label.
  activeRepoLabel = repositoryLabel(folders, choice.uriStr);
  const selectedRepo = getActiveRepositoryRoot(ctx);
  activeRepoIdentity = { ...selectedRepo, label: activeRepoLabel };
  bindSystemLogRepository(selectedRepo.root);
  seedClaudeAdvisorSetting(activeRepoIdentity);
  joinSharedExchange(activeRepoIdentity);
  if (vscodeLmBridgeHost) {
    await vscodeLmBridgeHost.start(activeRepoIdentity);
  }

  // Start the new client and refresh.
  try {
    const client = getMcpClient();
    await client.ensureStarted();
    vscode.window.setStatusBarMessage(`AIWorkHub: bound to "${activeRepoLabel}".`, 3000);
  } catch (err) {
    vscode.window.setStatusBarMessage(
      `AIWorkHub: repository bind failed: ${sanitizeErrorMessage(err)}`,
      5000
    );
  }
  // Push the new identity after getMcpClient has generated the replacement
  // claim episode for this selected repository.
  if (sidebarView && sidebarView.__aiworkhubNavigator) {
    pushRepositoryInfo(sidebarView.__aiworkhubNavigator, activeRepoIdentity);
  }
  if (panel && panel.__aiworkhubViewState) {
    pushRepositoryInfo(panel.__aiworkhubViewState, activeRepoIdentity);
    runBackgroundTask("repository switch runtime info", () => pushRuntimeInfo(panel.__aiworkhubViewState));
  }
  refreshDashboardCommand();
}

async function activate(context) {
  noteDashboardActivationStart();
  extensionContext = context;
  // NF-154: VS Code drops NODE_OPTIONS for the shared extension host, so the flag must be set at runtime.
  if (typeof net.setDefaultAutoSelectFamilyAttemptTimeout === "function") {
    net.setDefaultAutoSelectFamilyAttemptTimeout(1000);
  }
  initializeDebugTracing(context);
  debugTrace("activation.begin", { version: EXPECTED_MCP_PACKAGE_VERSION });
  startHostStallProbe();
  outputChannel = createManagedOutputChannel();
  context.subscriptions.push(outputChannel);
  const vscodeLmBridgeEnabled = aiworkhubFeatureEnabled("enableVscodeLmBridge");
  debugTrace("activation.features", { vscodeLmBridgeEnabled });
  vscodeLmBridgeHost = vscodeLmBridgeEnabled ? new VscodeLmBridgeHost(context) : null;
  if (vscodeLmBridgeHost) context.subscriptions.push(vscodeLmBridgeHost);
  // NF-2026-02963: no workspace-folder listener here. The identity caches are
  // keyed by the workspace folder's path, so a changed folder is a cache miss
  // on the next poll; invalidateRepositoryIdentityCaches() stays exported.
  if (typeof vscode.workspace.onDidChangeConfiguration === "function") {
    context.subscriptions.push(vscode.workspace.onDidChangeConfiguration(async (event) => {
      // A user-global setting change reaches every window: it only seeds a
      // bound repository with no claude_advisor.json yet (NF-2026-01075).
      claudeAdvisorConfigurationChanged(event);
      if (!event.affectsConfiguration(`${EXT_ID}.enableVscodeLmBridge`)) return;
      const enabled = aiworkhubFeatureEnabled("enableVscodeLmBridge");
      debugTrace("vscode_lm_bridge.configuration", { enabled });
      if (!enabled) {
        if (vscodeLmBridgeHost) vscodeLmBridgeHost.stop();
        return;
      }
      if (!vscodeLmBridgeHost) {
        vscodeLmBridgeHost = new VscodeLmBridgeHost(context);
        context.subscriptions.push(vscodeLmBridgeHost);
      }
      if (activeRepoIdentity && activeRepoIdentity.root) {
        await vscodeLmBridgeHost.start(activeRepoIdentity);
      }
    }));
  }

  // AIWorkHub never points Codex at a launcher of its own. Reset a
  // chatgpt.cliExecutable that still names the retired App Server mux --
  // written by an older release on this or another host -- so Codex runs
  // natively; any other value is the user's and stays untouched.
  debugTrace("activation.restore_native_codex.begin");
  await restoreNativeCodexExecutable();
  debugTrace("activation.restore_native_codex.end");

  // Publish this extension-host PID before changing the Codex executable. A
  // newly launched mux waits
  // on this exact repo/PID binding before it starts the real App Server.
  try {
    debugTrace("activation.repository_bind.begin");
    const repo = getActiveRepositoryRoot(context);
    activeRepoLabel = repositoryLabel(vscode.workspace.workspaceFolders || [], repo.uriStr);
    activeRepoIdentity = { ...repo, label: activeRepoLabel };
    bindSystemLogRepository(repo.root);
    refreshCoordinatorRouteOwnership(activeRepoIdentity);
    seedClaudeAdvisorSetting(activeRepoIdentity);
    joinSharedExchange(activeRepoIdentity);
    debugTrace("activation.repository_bind.end", { repo_id: repo.repoId });
  } catch (err) {
    debugTrace("activation.repository_bind.error", debugErrorFields(err));
    if (err.message === "no_repository_selected") {
      activeRepoLabel = "Select a repository";
    } else {
      activeRepoLabel = "No workspace";
    }
  }

  // Native Codex is restored and the repo route is published.  Only now
  // materialize the heavier content-addressed runtime generation.
  let stableRuntime;
  try {
    debugTrace("activation.runtime_materialize.begin");
    stableRuntime = materializeStableRuntimeGeneration(context);
    debugTrace("activation.runtime_materialize.end", { generation: path.basename(stableRuntime.generationRoot || "") });
  } catch (err) {
    debugTrace("activation.runtime_materialize.error", debugErrorFields(err));
    stableRuntime = bundledRuntimeFallback(context);
    outputChannel.appendLine(
      `[runtime] immutable generation unavailable; using packaged runtime for this activation: ${sanitizeErrorMessage(err)}`,
    );
  }
  extensionRuntimeDir = stableRuntime.runtimeDir;
  try {
    startStableRuntimeLease(stableRuntime);
    scheduleRuntimeAutoPrune(context, stableRuntime);
  } catch (err) {
    stableRuntimeInfo = stableRuntime;
    runtimeRetentionCache = {
      cached_at: Date.now(),
      payload: { ok: false, error: `runtime_lease_unavailable:${sanitizeErrorMessage(err)}`, candidates: [], quarantine_batches: [] },
    };
    outputChannel.appendLine(`[runtime] retention lease unavailable; cleanup disabled: ${sanitizeErrorMessage(err)}`);
  }
  const runtimeLabel = stableRuntime.generationRoot
    ? `immutable generation ${path.basename(stableRuntime.generationRoot)}`
    : "packaged runtime fallback";
  outputChannel.appendLine(`[runtime] using ${runtimeLabel}`);
  debugTrace("activation.config_repair.begin");
  ensureCodexStableMcpRegistered(context);
  ensureOpencodeMcpRegistered(context);
  ensureWorkspaceMcpConfigsRepaired(context);
  debugTrace("activation.config_repair.end");

  // Sidebar view provider (uses legacy view ID for backward compatibility).
  context.subscriptions.push(
    vscode.window.registerWebviewPanelSerializer(PANEL_VIEW_TYPE, {
      async deserializeWebviewPanel(webviewPanel, state) {
        // `state` is the bounded presentation state VS Code persisted from
        // the webview's own getState()/setState() (selected task id,
        // filters, refresh interval) -- reviveDashboardPanel re-establishes
        // the live controller (ViewState + McpStdioClient) unconditionally;
        // replaying `state` into the Webview itself is left to media/app.js
        // (out of this task's allowed_writes), so a reloaded tab always
        // reaches Live (fresh snapshot) even before that replay lands.
        reviveDashboardPanel(webviewPanel, context.extensionUri, context);
      },
    }),
    vscode.window.registerWebviewViewProvider(
      "aiworkhub.view",
      new TaskOperationsViewProvider(context.extensionUri),
      { webviewOptions: { retainContextWhenHidden: true } }
    ),
    vscode.commands.registerCommand(`${EXT_ID}.openDashboard`, () => openDashboardCommand(context.extensionUri)),
    vscode.commands.registerCommand(`${EXT_ID}.refreshDashboard`, () => refreshDashboardCommand()),
    vscode.commands.registerCommand(`${EXT_ID}.restartDashboard`, () => restartMcpConnectionCommand()),
    vscode.commands.registerCommand(`${EXT_ID}.selectRepository`, () => selectRepositoryCommand())
  );
  debugTrace("activation.providers_registered");
  // NF-2026-02935: the exchange token command writes the bound repository's own
  // client.json (setExchangeTokenCommand); no setting, secret store or folder
  // event feeds a repository's exchange settings.
  context.subscriptions.push(
    vscode.commands.registerCommand(`${EXT_ID}.exchangeSetToken`, () => setExchangeTokenCommand()),
  );
  // After the serializer: a dashboard tab this host never revived is orphaned.
  context.subscriptions.push(startOrphanedDashboardRecovery(context));
  context.subscriptions.push(startHubMailRequestWatcher());

  // NF-2026-00643: this bridge start used to sit ABOVE the registration block
  // and be awaited.  The first thing it does is ask VS Code for the language
  // model catalog, measured over 40 activations at a median of 6.870 s, a p90
  // of 12.893 s and a maximum of 31.619 s.  Until that resolved no aiworkhub.*
  // command existed and no dashboard panel could be created -- in an extension
  // host shared with every other extension in the window.  Nothing above needs
  // the catalog, so commands and providers are registered first and the
  // catalog is resolved by the bridge's own background heartbeat.
  if (vscodeLmBridgeHost && activeRepoIdentity && activeRepoIdentity.root) {
    debugTrace("activation.vscode_lm_bridge.deferred");
    vscodeLmBridgeHost.start(activeRepoIdentity).catch((err) => {
      recordSystemLog(`[vscode lm bridge] start failed ${sanitizeErrorMessage(err)}`);
    });
  }

  // Startup activation is the callback lifecycle owner.  An initialized
  // repository must start its MCP child and dispatcher even when the user
  // never opens the dashboard during this window/session.
  if (vscodeLmBridgeEnabled && activeRepoIdentity && activeRepoIdentity.root) {
    // B1017: publish route_pending first (fail-closed), then immediately
    // re-run route convergence after the MCP child and dispatcher are both
    // alive so a ready/fresh mux descriptor publishes capability_state=
    // available now instead of waiting for the 4-minute renewal tick.
    getMcpClient().ensureStarted().then(() => {
      refreshCoordinatorRouteOwnership(activeRepoIdentity);
      startStartupRouteConvergence(activeRepoIdentity);
    }).catch((err) => {
      outputChannel.appendLine(
        `[mcp] startup dispatcher activation failed: ${sanitizeErrorMessage(err)}`,
      );
    });
  }

  // B905: start the bounded lease-renewal timer once activation has settled
  // -- disposed in deactivate() and always restarted (never doubled) here,
  // so a reload cycle (deactivate -> activate) never leaves two intervals
  // ticking and never leaves the current window's lease to lapse silently.
  startWindowRouteRenewalTimer();
  startDispatcherWatchdog();
  startBackgroundConvergenceTimer();
  debugTrace("activation.end");
}

// NF-2026-01644: one failed shutdown step must never skip the ones after it. A
// rejected dispatcher stop used to leave the editor-worker MCP child running,
// both logs unflushed and this window's route record behind.
async function runDeactivateStep(name, step) {
  try {
    await step();
  } catch (err) {
    const line = `[shutdown] ${name} failed: ${sanitizeErrorMessage(err)}`;
    if (outputChannel) outputChannel.appendLine(line);
    else recordSystemLog(line);
  }
}

// NF-2026-00303: each dashboard surface's ViewState owns a setInterval refresh
// poller that only its panel/view onDidDispose cleared. A host deactivate does
// not guarantee those dispose events fire first, so deactivate disposes every
// live controller itself -- never leaving an orphan refresh interval behind.
function disposeDashboardViewStates() {
  for (const surface of [panel, sidebarView]) {
    const view = surface && surface.__aiworkhubViewState;
    if (!view) continue;
    surface.__aiworkhubViewState = null;
    view.dispose();
  }
}

async function deactivate() {
  stopHostStallProbe();
  stopStableRuntimeLease();
  stopDispatcherWatchdog();
  stopWindowRouteRenewalTimer();
  stopStartupRouteConvergence();
  stopBackgroundConvergenceTimer();
  await runDeactivateStep("dashboard view dispose", () => disposeDashboardViewStates());
  if (vscodeLmBridgeHost) {
    vscodeLmBridgeHost.dispose();
    vscodeLmBridgeHost = null;
  }
  // NF-2026-02113: the three owners shut down concurrently, each with a
  // bounded dispatcher-stop budget. Serial unbounded awaits let the host's
  // deactivate deadline expire before the later owners' children were killed.
  const oldClient = mcpClient;
  mcpClient = null;
  await Promise.all([
    // Stop dispatcher before child termination to prevent reload orphans.
    oldClient
      ? runDeactivateStep("dispatcher stop", () => oldClient.stopDispatcherThenTerminate({
        restart: false,
        timeoutMs: MCP_DEACTIVATE_STOP_TIMEOUT_MS,
      }))
      : Promise.resolve(),
    // Call syntax, not bare references: source guards count each teardown call site.
    runDeactivateStep("manager-loop client dispose", () => settleWithin(
      disposeManagerLoopMcpClient(),
      MCP_DEACTIVATE_STOP_TIMEOUT_MS,
    )),
    runDeactivateStep("worker client dispose", () => disposeVscodeLmWorkerMcpClient()),
    runDeactivateStep("dashboard process dispose", () => disposeDashboardProcessClient()),
  ]);
  // Last line of defence: any owned server child still alive (a startup that
  // raced this shutdown, a failed tree kill) is tree-killed before return.
  await runDeactivateStep("owned MCP child sweep", () => terminateAllOwnedMcpChildren("deactivate"));
  await runDeactivateStep("system log flush", () => flushSystemLogs());
  // The trace writer buffers; a reload cycle must not lose the tail that
  // explains why this window was reloaded.
  await runDeactivateStep("debug trace flush", () => flushDebugTrace(true));
  // Remove ONLY this window's own route record -- never another window's.
  await runDeactivateStep("route record removal", () => removeWindowRouteRecord(activeRepoIdentity));
  activeRepoIdentity = null;
  extensionContext = null;
}

module.exports = {
  activate,
  deactivate,
  __testInternals: {
    // NF-2026-02963: the cached repository identity resolution the 400 ms poll uses.
    getActiveRepositoryRoot, readRepositoryManifestInfo, invalidateRepositoryIdentityCaches,
    claudeAdvisorModelSetting, claudeAdvisorSettingFile, readClaudeAdvisorSettingFile,
    claudeAdvisorRepositoryModel, seedClaudeAdvisorSetting, claudeAdvisorConfigurationChanged,
    updateClaudeAdvisorModel,
    // NF-2026-03005: the per-repository timeouts.json reader/writer and update path.
    timeoutSettingFile, readTimeoutSettings, writeTimeoutSettingFile, updateTimeoutSettings,
    // NF-2026-03156: the per-repository manager_chat.json (budget limits and rotation threshold).
    MANAGER_CHAT_SETTING_SCHEMA_ID, MANAGER_CHAT_SETTING_PARTS, MANAGER_CHAT_SETTING_MAX_BYTES,
    MANAGER_CHAT_LIMIT_USD_MIN, MANAGER_CHAT_LIMIT_USD_MAX, MANAGER_CHAT_ROTATE_MIN, MANAGER_CHAT_ROTATE_MAX,
    readManagerChatSettings, writeManagerChatSettings, updateManagerChatSettings,
    // NF-2026-02935: the per-repository exchange client.json -- the B850 guard it
    // shares with claude_advisor.json, its one writer, the dashboard's reader, its
    // url/label update and "Set API key" paths, the token command, the URL, token and
    // label rules, the win32 ACL step the node test probes once to recognize the
    // validation lane, the hook that swaps the owner-only step, and the file
    // vocabulary the shared fixture records.
    initializedRepositoryRoot, writeExchangeClientConfig, exchangeDashboardSettings,
    updateExchangeSettings, exchangeSetTokenFromDashboard, setExchangeTokenCommand,
    exchangeUrlUsable, exchangeTokenValid, exchangeLabelValid,
    restrictExchangeFileAcl, joinSharedExchange,
    EXCHANGE_DIR_PARTS, EXCHANGE_CLIENT_FILE_NAME, EXCHANGE_CLIENT_FILE_MODE,
    EXCHANGE_CLIENT_MAX_BYTES, EXCHANGE_ACL_TIMEOUT_MS,
    EXCHANGE_MACHINE_DIR_PARTS, EXCHANGE_SHARED_KEY,
    setExchangeAclStepForTest: (step) => {
      const previous = exchangeAclStep;
      exchangeAclStep = step;
      return previous;
    },
    // NF-2026-02953: the per-repository workspace checkout row -- the project.json
    // reader, its one writer, the dashboard payload and the update path.
    checkoutDashboardSettings, writeCheckoutConfig, updateCheckoutSettings,
    CHECKOUT_CONFIG_PARTS, WORKER_CHECKOUT_VALUES, VALIDATION_CHECKOUT_VALUES,
    // NF-2026-01075: each simulated window binds its own repository.
    routeRecordWriteStats: () => ({ ...routeRecordWriteStats }),
    bindActiveRepoIdentityForTest: (identity) => {
      activeRepoIdentity = identity || null;
      return activeRepoIdentity;
    },
    createVscodeLmActivityJournal, vscodeLmThinkingPartText, collectVscodeLmResponseText,
    vscodeLmRequiredCreateError, vscodeLmStagedOutputsReady,
    vscodeLmIsDataOnlyTurn, vscodeLmForcedStageRegrounds, vscodeLmRecoveryCallReground,
    VSCODE_LM_MAX_STALE_COORDINATE_RETRIES,
  vscodeLmActivityRedactText,
    vscodeLmActivityPreview,
    sanitizeLiveOutputPayload,
    CODING_FOUNDATION_CARD_KEYS,
    CODING_FOUNDATION_SCHEMAS,
    codingFoundationCardModel,
    codingFoundationSkillRowModel,
    codingFoundationSkillReason,
    codingFoundationSkillStatus,
    codingFoundationSkillSentence,
    codingFoundationSkillKpis,
    codingFoundationSkillUsed,
    codingFoundationSkillsWindow,
    codingFoundationRecipeRowModel,
    codingFoundationRecipeStatus,
    codingFoundationRecipeReason,
    codingFoundationRecipeRuns,
    codingFoundationRecipeActors,
    codingFoundationRecipeSentence,
    codingFoundationRecipeKpis,
    codingFoundationRecipesWindow,
    codingFoundationRulesModel,
    codingFoundationRulesWindow,
    renderCodingFoundationCards,
    bindCodingFoundationDashboard,
    headerInsightsStateStore,
    applyHeaderInsightsCollapsed,
    bindHeaderInsightsToggle,
    codingFoundationHeaderMarkup,
    codingFoundationDashboardSource,
    getHtmlForWebview,
    DASHBOARD_VIEW_STATE_KEY,
    DASHBOARD_VIEWS,
    storedDashboardView,
    applyDashboardViewChoice,
    bindDashboardViewToggle,
    bindExtensionContextForTest: (context) => {
      extensionContext = context || null;
      return extensionContext;
    },
    McpStdioClient,
    runDispatcherWatchdogTimerTick,
    liveOwnedMcpChildCount,
    terminateAllOwnedMcpChildren,
    getManagerLoopMcpClient,
    getVscodeLmWorkerMcpClient,
    ViewState,
    pushSnapshot,
    pushSnapshotOnce,
    pushSnapshotNoRetry,
    DASHBOARD_FIRST_CONNECT_MARKS,
    noteDashboardActivationStart,
    lastDashboardFirstConnectReceipt: () => lastDashboardFirstConnectReceipt,
    bindDashboardFirstConnectClockForTest: (clock) => {
      dashboardFirstConnectClock = clock || monotonicNowMs;
    },
    runRuntimeCleanup,
    runtimeRetentionSnapshot,
    invalidateRuntimeRetentionCache,
    runtimeRetentionScanForTest: () => runtimeRetentionScanPromise,
    runtimeRetentionCacheForTest: () => runtimeRetentionCache,
    bindStableRuntimeInfoForTest: (info) => {
      stableRuntimeInfo = info || null;
      invalidateRuntimeRetentionCache();
      runtimeRetentionScanPromise = null;
      return stableRuntimeInfo;
    },
    startHostStallProbe,
    stopHostStallProbe,
    isHostStallProbeActive: () => Boolean(hostStallProbeTimer),
    canonicalSnapshotJson,
    snapshotSectionDigest,
    mergeSnapshotDelta,
    // NF-2026-02966: per-slice digests and the background convergence timer.
    setSnapshotSliceSanitizeObserver,
    runBackgroundConvergenceTick,
    startBackgroundConvergenceTimer,
    stopBackgroundConvergenceTimer,
    isBackgroundConvergenceTimerActive: () => backgroundConvergenceTimer.isActive(),
    backgroundConvergenceTimer,
    noteDashboardSnapshotPainted,
    createRearmingTimer,
    callFullSnapshot,
    pushSettings,
    pushRuntimeInfo,
    readRepositoryManifestInfo,
    runBackgroundTask,
    findPythonCommand,
    findPythonCommandForLaunch,
    setPythonDiscoverySeamsForTest,
    rememberWorkingPython,
  _parseRegistryPythonInstalls,
  _findExecutableOnPath,
    PYTHON_MEMORY_FILE,
    MANAGED_PYTHON_DIRNAME,
    resolveWorkerWorktreeRootEnv,
    _preflightPythonCandidate,
    _preflightPythonCandidateAsync,
    preflightTimeoutMs,
    PYTHON_PREFLIGHT_TIMEOUT_ENV,
    DEFAULT_PYTHON_PREFLIGHT_TIMEOUT_MS,
    _buildPreflightDiagnostic,
    getMcpClient,
    getDashboardClient,
    disposeDashboardProcessClient,
    DashboardProcessClient,
    DASHBOARD_PROCESS_TOOLS,
    dashboardProcessClientForTest: () => dashboardProcessClient,
    dashboardReaderSlots,
    dashboardReaderSlotKey,
    claimDashboardReaderSlot,
    retireDashboardReaderFor,
    pushTaskDetail,
    pushLiveOutput,
    pushMemory,
    pushSessions,
    pushKb,
    pushNeedfixList,
    pushNeedfixDetail,
    pushRoadmapList,
    pushRoadmapDetail,
    pushHubMail,
    pushHubMailDetail,
    runHubMailAction,
    runNeedfixAction,
    updateFeatureSetting,
    updateModelSetting,
    updateSourceGraphLanguage,
    pushInitializeStorage,
    handleInboundMessage,
    runStorageCleanup,
    runTerminalLogCleanup,
    sanitizeErrorMessage,
    sanitizeWebviewPayload,
    codexConfigTomlPath,
    resolveCodexConfigTomlPath,
    resolveExtensionRuntimeDir,
    materializeStableRuntimeGeneration,
    bundledRuntimeFallback,
    repairCodexConfigTomlText,
    ensureCodexManagerGatesTomlText,
    restoreNativeCodexExecutable,
    aiworkhubFeatureEnabled,
    isAiWorkHubMuxExecutable,
    isLegacyAiWorkHubMuxPath,
    recordSystemLog,
    systemLogSnapshot,
    systemLogDelta,
    clearSystemLogs,
    bindSystemLogRepository,
    flushSystemLogs,
    flushSystemLogsAsync,
    systemLogWriteSettled,
    systemLogStats,
    migrateCodexConfigTomlText,
    migrateCodexConfigTomlRuntimePath,
    repairWorkspaceMcpConfigObject,
    repairClaudeMcpConfigObject,
    portableWorkspaceMcpCommand,
    containsUnexpandedVsCodeVariable,
    findUnexpandedVsCodeVariables,
    assertMcpConfigConsumable,
    ensureWorkspaceMcpConfigsRepaired,
    ensureCodexMcpRegistrationTomlText,
    ensureCodexMcpRegistered,
    ensureCodexStableMcpRegistrationTomlText,
    materializeStableMcpLauncher,
    stableMcpLauncherLayoutOk,
    ensureCodexStableMcpRegistered,
    resolveOpencodeConfigJsonPath,
    opencodeConfigJsonPath,
    isOwnedOpencodeMcpEntry,
    repairOpencodeConfigJsonObject,
    readOpencodeConfigDocument,
    atomicWriteJsonPreservingMode,
    ensureOpencodeMcpRegistered,
    splitCodexPythonPathValue,
    ensureCodexConfigTomlRepaired,
    CODEX_OWNED_RUNTIME_SEGMENT_RE,
    windowRouteStatePath,
    removeWindowRouteRecord,
    renewWindowRouteLease,
    startWindowRouteRenewalTimer,
    stopWindowRouteRenewalTimer,
    runDispatcherWatchdogTick,
    startDispatcherWatchdog,
    stopDispatcherWatchdog,
    isDispatcherWatchdogTimerActive: () => dispatcherWatchdogTimer.isActive(),
    dispatcherWatchdogTimer,
    startStartupRouteConvergence,
    stopStartupRouteConvergence,
    isWindowRouteRenewalTimerActive: () => Boolean(windowRouteRenewalTimer),
    refreshCoordinatorRouteOwnership,
    readCoordinatorTargets,
    sanitizeCoordinatorTargetRoute,
    routeStatePath,
    sharedRepoRouteDir,
    readSharedRepoRouteRecord,
    writeSharedRepoRouteRecord,
    appServerMuxSidebandDir,
    appServerMuxInstancesDir,
    readMuxInstanceDescriptor,
    findVerifiedMuxThreadId,
    VscodeLmBridgeHost,
    vscodeLmBridgeRoot,
    vscodeLmModelFields,
    isCallableVscodeLmProvider,
    vscodeLmDiscoverCallableNames,
    isGlm52LanguageModel,
    selectGlm52LanguageModel,
    isVscodeLanguageModel,
    vscodeLmModelSelectionRank,
    selectVscodeLanguageModel,
    vscodeLmAccessState,
    vscodeLmPermissionStorageKey,
    validateVscodeLmRequest,
    runVscodeLmAgent,
    runVscodeLmTextProtocol,
    parseVscodeLmJsonEnvelope,
    validateVscodeLmFinalEnvelope,
    createVscodeLmStagedEditCollector,
    invokeVscodeLmProtocolTool,
    createVscodeLmSourceGraphGuard,
    createVscodeLmProgressWatchdog,
    invokeVscodeLmPrivateTool,
    vscodeLmIsLineOnePin,
    vscodeLmNoteLineOnePin,
    vscodeLmNoteInvalidJson,
    armVscodeLmProviderBridgeReadiness,
    bindVscodeLmProviderBridgeForTest,
    resetVscodeLmWorkerSourceGraphReadinessForTest,
    awaitVscodeLmWorkerSourceGraphReadinessOnce,
    disposeDashboardViewStates,
    repoBoundPythonChildEnv,
    setVscodeLmWorkerSourceGraphReadyTimeoutMsForTest,
    vscodeLmProtocolToolTransport,
    vscodeLmPathMatchesPattern,
    vscodeLmToolsForRequest,
    glmTextToolProtocolPrompt,
    atomicWriteOwnerJson,
    debugTrace,
    initializeDebugTracing,
    debugTraceAppend,
    flushDebugTrace,
    pruneDebugTraces,
    debugTraceBufferedLineCount: () => debugTraceBuffer.length,
    disposeManagerLoopMcpClient,
    disposeVscodeLmWorkerMcpClient,
    bindDebugTraceFileForTest: (filePath) => {
      flushDebugTrace(false);
      extensionDebugTraceBase = filePath ? String(filePath).replace(/\.jsonl$/, "") : "";
      extensionDebugTraceFile = filePath ? String(filePath) : "";
      extensionDebugTracePart = 0;
      extensionDebugTraceBytes = 0;
      debugTraceBuffer = [];
      debugTraceBufferBytes = 0;
      return extensionDebugTraceFile;
    },
    currentDebugTraceFileForTest: () => extensionDebugTraceFile,
    ownerOnlyRegularFile,
    vscodeLmRequestPathFromClaim,
    vscodeLmRequestClaimableByThisWindow,
    readVscodeLmCancelDecision,
    atomicWriteOwnerJsonExclusive,
    VSCODE_LM_PRIVATE_TOOLS,
    filterOutToolCallParts,
    isLanguageModelToolCallPart,
    validateProviderHistory,
    canonicalizeVscodeLmMessages,
    canonicalizeVscodeLmOptions,
    vscodeLmDeclaredEffortControl,
    vscodeLmReasoningEffortReceipt,
    vscodeLmModelContextReceipt,
    vscodeLmLanguageModelRequestOptions,
    synthesizeVscodeLmProviderCallId,
    dedupeVscodeLmSendRequest,
    createVscodeLmSendReceiptRecorder,
    vscodeLmInFlightCallsSize: () => vscodeLmInFlightCalls.size,
    clearVscodeLmInFlightCalls: () => vscodeLmInFlightCalls.clear(),
    constants: {
      MCP_REQUEST_TIMEOUT_MS,
      MCP_INITIALIZE_TIMEOUT_MS,
      MCP_DASHBOARD_SNAPSHOT_TIMEOUT_MS,
      DASHBOARD_REQUEST_TIMEOUT_REASON,
      DASHBOARD_PROCESS_COLD_START_TIMEOUT_MS,
      DASHBOARD_LATE_REPLY_CAP_MS,
      MCP_TIMER_LAG_TOLERANCE_MS,
      MCP_TIMER_LAG_GRACE_MS,
      HOST_STALL_PROBE_INTERVAL_MS,
      HOST_STALL_REPORT_MS,
      RUNTIME_RETENTION_CACHE_MS,
      VSCODE_LM_WORKER_TOOL_TIMEOUT_MS,
      VSCODE_LM_WORKER_SOURCE_GRAPH_READY_TIMEOUT_MS,
      MCP_SNAPSHOT_RECOVERY_ATTEMPTS,
      MCP_MAX_RUNTIME_REPAIR_ATTEMPTS,
      EXPECTED_MCP_PACKAGE_VERSION,
      WINDOW_ROUTE_LEASE_TTL_MS,
      WINDOW_ROUTE_RENEWAL_INTERVAL_MS,
      DISPATCHER_WATCHDOG_INTERVAL_MS,
      STARTUP_ROUTE_CONVERGENCE_INTERVAL_MS,
      STARTUP_ROUTE_CONVERGENCE_MAX_ATTEMPTS,
      APP_SERVER_MUX_SIDEBAND_DIR_ENV,
      REAL_THREAD_ID_RE,
      VSCODE_LM_MODEL,
      VSCODE_LM_SUPPORTED_MODELS,
      VSCODE_LM_REQUEST_SCHEMA,
      VSCODE_LM_HOST_SCHEMA,
      VSCODE_LM_RESPONSE_SCHEMA,
      VSCODE_LM_EDIT_RESPONSE_SCHEMA_V1,
      VSCODE_LM_EDIT_RESPONSE_SCHEMA_V2,
      VSCODE_LM_EDIT_RESPONSE_SCHEMA,
      VSCODE_LM_TOOL_REQUEST_SCHEMA,
      VSCODE_LM_TOOL_RESULT_SCHEMA,
      VSCODE_LM_PROGRESS_SCHEMA,
      VSCODE_LM_PROGRESS_PHASES,
      VSCODE_LM_CANCEL_DECISION_SCHEMA,
      VSCODE_LM_CANCEL_POLL_MS,
      VSCODE_LM_REASONING_CONTEXT_ATTEMPT_SCHEMA,
      VSCODE_LM_ATTEMPT_MAX_SEND_TURNS,
      WINDOW_SCOPE_ID,
      DEBUG_TRACE_MAX_FILE_BYTES,
      DEBUG_TRACE_FLUSH_MS,
      DEBUG_TRACE_FLUSH_BYTES,
      DEBUG_TRACE_MAX_AGE_MS,
      DEBUG_TRACE_KEEP_FILES,
      DEBUG_TRACE_MAX_TOTAL_BYTES,
      DEBUG_TRACE_ACTIVE_MS,
      DEBUG_TRACE_DURABLE_EVENTS,
      VSCODE_LM_STALL_TURNS,
      VSCODE_LM_NO_ENDGAME_STALL_TURNS,
      VSCODE_LM_QUALITY_REVIEW_STALL_TURNS,
      VSCODE_LM_MAX_SOURCE_GRAPH_WITHOUT_EDIT,
      VSCODE_LM_MAX_IDENTICAL_SOURCE_GRAPH_REPEATS,
    },
  },
};
