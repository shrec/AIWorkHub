const assert = require("assert");
const fs = require("fs");
const os = require("os");
const path = require("path");
const Module = require("module");

const extensionPath = path.resolve(__dirname, "..", "extension.js");
const fakeCancellationSources = [];
class FakeCancellationTokenSource {
  constructor() {
    let resolveCancellation;
    const cancelled = new Promise((resolve) => { resolveCancellation = resolve; });
    this.token = { isCancellationRequested: false, cancelled };
    this.cancelCount = 0;
    this._resolveCancellation = resolveCancellation;
    fakeCancellationSources.push(this);
  }
  cancel() {
    this.cancelCount += 1;
    if (!this.token.isCancellationRequested) {
      this.token.isCancellationRequested = true;
      this._resolveCancellation();
    }
  }
  dispose() {}
}

async function nf1380TextActivityRows() {
  assert.strictEqual(typeof internals.createVscodeLmActivityJournal, "function", "createVscodeLmActivityJournal must be on internals");
  assert.strictEqual(typeof internals.vscodeLmThinkingPartText, "function", "vscodeLmThinkingPartText must be on internals");
  assert.strictEqual(typeof internals.collectVscodeLmResponseText, "function", "collectVscodeLmResponseText must be on internals");
  const previousThinkingPart = fakeVscode.LanguageModelThinkingPart;
  const previousTextPart = fakeVscode.LanguageModelTextPart;
  fakeVscode.LanguageModelThinkingPart = class { constructor(value) { this.value = value; } };
  fakeVscode.LanguageModelTextPart = class { constructor(value) { this.value = value; } };
  const base = fs.mkdtempSync(path.join(os.tmpdir(), "nf1380-"));
  try {
    const plainText = new fakeVscode.LanguageModelTextPart("plain");
    assert.strictEqual(internals.vscodeLmThinkingPartText(new fakeVscode.LanguageModelThinkingPart(["th", "ink"])), "think");
    assert.strictEqual(internals.vscodeLmThinkingPartText(new fakeVscode.LanguageModelThinkingPart("single")), "single");
    assert.strictEqual(internals.vscodeLmThinkingPartText(plainText), "");
    const seen = [];
    const streamed = new fakeVscode.LanguageModelTextPart("spy text");
    const response = { stream: (async function* () { yield streamed; }()) };
    const collected = await internals.collectVscodeLmResponseText(response, (part) => seen.push(part));
    assert.strictEqual(collected, "spy text");
    assert.strictEqual(seen.length, 1);
    assert.strictEqual(seen[0], streamed);
    const requestId = "a".repeat(32);
    const home = path.join(base, requestId, "home");
    fs.mkdirSync(home, { recursive: true, mode: 0o700 });
    const journal = internals.createVscodeLmActivityJournal({
      workspaceHome: home, requestId, repo_id: "repo_test", activity_capture: true,
    });
    const journalFile = path.join(home, ".aiworkhub_vscode_lm_activity.jsonl");
    journal.recordText("assistant_text", "hello");
    journal.recordText("assistant_text", " world");
    journal.recordText("reasoning", "think sk-abcdefghijklmnop");
    journal.record("read", { tool_state: "completed" });
    journal.finish();
    const rows = fs.readFileSync(journalFile, "utf8").split("\n").filter(Boolean).map((line) => JSON.parse(line));
    assert.deepStrictEqual(rows.map((event) => event.kind),
      ["status", "assistant_text", "reasoning", "tool", "status"]);
    assert.strictEqual(rows[1].text, "hello world");
    assert.strictEqual(rows[2].text, "think [redacted]");
    assert.strictEqual(rows[2].preview_truncated, false);
    assert.strictEqual(rows[3].tool_name, "read");
    assert.strictEqual(rows[4].capture_end, true);
    assert.strictEqual(rows[4].dropped_events, 0);
    const capRequestId = "b".repeat(32);
    const capHome = path.join(base, capRequestId, "home");
    fs.mkdirSync(capHome, { recursive: true, mode: 0o700 });
    const capJournal = internals.createVscodeLmActivityJournal({
      workspaceHome: capHome, requestId: capRequestId, repo_id: "repo_test", activity_capture: true,
    });
    const capFile = path.join(capHome, ".aiworkhub_vscode_lm_activity.jsonl");
    let guard = 0;
    while (capJournal.status() !== "limited" && guard < 10000) {
      capJournal.recordText("assistant_text", "x".repeat(300 * 1024));
      guard += 1;
    }
    assert(guard < 10000, "journal must reach the kept-size budget");
    capJournal.recordText("assistant_text", "x".repeat(300 * 1024));
    capJournal.finish();
    const capText = fs.readFileSync(capFile, "utf8");
    const capRows = capText.split("\n").filter(Boolean).map((line) => JSON.parse(line));
    assert.ok(Buffer.byteLength(capText, "utf8") <= 1024 * 1024, "1 MiB journal cap must hold");
    assert.strictEqual(capRows[capRows.length - 1].kind, "status");
    assert.strictEqual(capRows[capRows.length - 1].capture_end, true);
    assert.ok(capRows[capRows.length - 1].dropped_events > 0, "skipped text must increment dropped_events");
  } finally {
    if (previousThinkingPart === undefined) delete fakeVscode.LanguageModelThinkingPart;
    else fakeVscode.LanguageModelThinkingPart = previousThinkingPart;
    if (previousTextPart === undefined) delete fakeVscode.LanguageModelTextPart;
    else fakeVscode.LanguageModelTextPart = previousTextPart;
    assert(path.resolve(base).startsWith(path.resolve(os.tmpdir()) + path.sep));
    fs.rmSync(base, { recursive: true, force: true });
  }
}

const fakeVscode = {
  workspace: { workspaceFolders: [], getConfiguration: () => ({ get: (_key, fallback) => fallback }) },
  LanguageModelChatToolMode: { Auto: 1, Required: 2 },
  LanguageModelToolResultPart: class LanguageModelToolResultPart {
    constructor(callId, content) { this.callId = callId; this.content = content; }
  },
  LanguageModelChatMessage: {
    User: (content) => ({ role: "user", content }),
    Assistant: (content) => ({ role: "assistant", content }),
  },
  CancellationTokenSource: FakeCancellationTokenSource,
};
const originalLoad = Module._load;
Module._load = function patchedLoad(request, parent, isMain) {
  if (request === "vscode") return fakeVscode;
  return originalLoad.call(this, request, parent, isMain);
};
let internals;
let extensionModule;
try {
  delete require.cache[extensionPath];
  extensionModule = require(extensionPath);
  internals = extensionModule.__testInternals;
} finally {
  Module._load = originalLoad;
}

const exact = { id: "glm-5.2", family: "glm-5.2", name: "GLM-5.2", vendor: "customendpoint", version: "1.0.0", capabilities: { toolCalling: true } };
const unrelated = { id: "gpt-5.4", family: "gpt-5.4", name: "GPT-5.4", vendor: "copilot", version: "1", capabilities: { toolCalling: true } };
const deepseek = { id: "deepseek-v4-pro", family: "deepseek-v4-pro", name: "DeepSeek V4 Pro", vendor: "copilot", version: "1", capabilities: { toolCalling: true } };
const internalClaude = { id: "claude-haiku-4.5", family: "claude-haiku-4.5", name: "Claude Haiku 4.5", vendor: "copilotcli", version: "1", capabilities: { toolCalling: false } };
const firstPartyClaudeExtensionModel = { id: "claude-sonnet-5", family: "claude-sonnet-5", name: "Claude Sonnet 5", vendor: "claude-code", version: "1", capabilities: { toolCalling: false } };
const publicClaude = { id: "auto", family: "claude-sonnet-4.6", name: "Auto", vendor: "copilot", version: "claude-sonnet-4.6", capabilities: { toolCalling: false } };
const aliasedGlm = { id: "custom-auto", family: "glm52", name: "GLM 5.2", vendor: "customendpoint", version: "latest", capabilities: { toolCalling: true } };
const aliasedDeepseek = { id: "auto", family: "deepseek-v4pro", name: "DeepSeek V4 Pro", vendor: "copilot", version: "latest", capabilities: { toolCalling: true } };
const internalDeepseekUtility = { id: "copilot-utility", family: "copilot-utility", name: "DeepSeek V4 Flash", vendor: "copilot", version: "v4", capabilities: { toolCalling: false } };
const publicDeepseekFlash = { id: "deepseek-v4-flash", family: "deepseek", name: "DeepSeek V4 Flash", vendor: "deepseek", version: "v4", capabilities: { toolCalling: false } };
assert.strictEqual(internals.selectGlm52LanguageModel([unrelated, exact]), exact);
assert.strictEqual(internals.selectGlm52LanguageModel([unrelated]), null);
assert.strictEqual(internals.selectVscodeLanguageModel([unrelated, deepseek], "deepseek-v4-pro"), deepseek);
assert.strictEqual(internals.selectVscodeLanguageModel([unrelated], "deepseek-v4-pro"), null);
assert.strictEqual(internals.selectVscodeLanguageModel([aliasedGlm], "glm-5.2"), aliasedGlm);
assert.strictEqual(internals.selectVscodeLanguageModel([aliasedDeepseek], "deepseek-v4-pro"), aliasedDeepseek);
assert.strictEqual(internals.isCallableVscodeLmProvider(internalDeepseekUtility), false);
assert.strictEqual(
  internals.selectVscodeLanguageModel([internalDeepseekUtility, publicDeepseekFlash], "deepseek-v4-flash"),
  publicDeepseekFlash,
);
assert.ok(
  internals.vscodeLmModelSelectionRank(publicDeepseekFlash, "deepseek-v4-flash") <
    internals.vscodeLmModelSelectionRank(internalDeepseekUtility, "deepseek-v4-flash"),
);
assert.strictEqual(internals.isCallableVscodeLmProvider(internalClaude), false);
assert.strictEqual(internals.isCallableVscodeLmProvider(firstPartyClaudeExtensionModel), false);
assert.strictEqual(internals.isCallableVscodeLmProvider(publicClaude), true);
assert.strictEqual(internals.isCallableVscodeLmProvider(null), false);
assert.strictEqual(internals.isCallableVscodeLmProvider(undefined), false);
fakeVscode.lm = { accessInformation: { canSendRequest: (model) => model === exact } };
assert.strictEqual(internals.vscodeLmAccessState(exact), "granted");
assert.strictEqual(internals.vscodeLmAccessState(deepseek), "not_granted");
fakeVscode.lm = {};
assert.strictEqual(internals.vscodeLmAccessState(exact), "unknown");
assert.strictEqual(internals.vscodeLmPermissionStorageKey(exact), internals.vscodeLmPermissionStorageKey(exact));
assert.notStrictEqual(internals.vscodeLmPermissionStorageKey(exact), internals.vscodeLmPermissionStorageKey(deepseek));
// NF134: Verify both manager-scoped and worker-scoped aliases exist in the central registry.
assert.ok(internals.VSCODE_LM_PRIVATE_TOOLS.some((tool) => tool.name === "aiworkhub_manager_source_graph_query"));
assert.ok(internals.VSCODE_LM_PRIVATE_TOOLS.some((tool) => tool.name === "aiworkhub_worker_source_graph_query"));
assert.ok(internals.VSCODE_LM_PRIVATE_TOOLS.some((tool) => tool.name === "aiworkhub_manager_semantic_edit_prepare"));
assert.ok(internals.VSCODE_LM_PRIVATE_TOOLS.some((tool) => tool.name === "aiworkhub_manager_semantic_edit_stage"));
assert.ok(internals.VSCODE_LM_PRIVATE_TOOLS.some((tool) => tool.name === "aiworkhub_manager_semantic_edit_finalize"));
assert.ok(internals.VSCODE_LM_PRIVATE_TOOLS.some((tool) => tool.name === "aiworkhub_worker_semantic_edit_prepare"));
assert.ok(internals.VSCODE_LM_PRIVATE_TOOLS.some((tool) => tool.name === "aiworkhub_worker_semantic_edit_apply"));
{
  const pins = { count: 0 };
  internals.vscodeLmNoteLineOnePin(pins, { operation: "replace_range", start_line: 1, end_line: 1 }, [], "");
  internals.vscodeLmNoteLineOnePin(pins, { operation: "replace_range", start_line: 1, end_line: 1 }, [], "");
  assert.throws(
    () => internals.vscodeLmNoteLineOnePin(pins, { operation: "replace_range", start_line: 1, end_line: 1 }, [], ""),
    /vscode_lm_semantic_edit_no_progress/,
  );
  const invalid = { count: 0 };
  internals.vscodeLmNoteInvalidJson(invalid, [], "");
  assert.throws(
    () => internals.vscodeLmNoteInvalidJson(invalid, [], ""),
    /vscode_lm_text_protocol_invalid_json/,
  );
}
const stageTool = internals.VSCODE_LM_PRIVATE_TOOLS.find((tool) => tool.name === "aiworkhub_manager_semantic_edit_stage");
assert.ok(Array.isArray(stageTool.inputSchema && stageTool.inputSchema.oneOf), "stage tool schema must be oneOf");
assert.strictEqual(stageTool.inputSchema.oneOf.length, 2);
assert.ok(stageTool.inputSchema.oneOf.every((schema) => schema.additionalProperties === false));
assert.notStrictEqual(stageTool.inputSchema.additionalProperties, false, "outer oneOf schema must not reject branch properties");
const schemaMatches = (schema, value) => {
  if (!schema || schema.type !== "object" || !value || typeof value !== "object" || Array.isArray(value)) return false;
  if (Array.isArray(schema.oneOf)) return schema.oneOf.filter((branch) => schemaMatches(branch, value)).length === 1;
  const properties = schema.properties || {};
  if ((schema.required || []).some((key) => !Object.prototype.hasOwnProperty.call(value, key))) return false;
  if (schema.additionalProperties === false && Object.keys(value).some((key) => !Object.prototype.hasOwnProperty.call(properties, key))) return false;
  return Object.entries(value).every(([key, field]) => {
    const rule = properties[key];
    if (!rule) return schema.additionalProperties !== false;
    if (Object.prototype.hasOwnProperty.call(rule, "const") && field !== rule.const) return false;
    if (rule.type === "string" && typeof field !== "string") return false;
    if (rule.type === "integer" && (!Number.isInteger(field) || field < (rule.minimum || Number.MIN_SAFE_INTEGER))) return false;
    if (rule.type === "boolean" && typeof field !== "boolean") return false;
    return true;
  });
};
assert.strictEqual(schemaMatches(stageTool.inputSchema, {
  operation: "create", file_path: "new.js", content: "export {};\n",
}), true);
{
  const anchoredStage = {
    operation: "replace_range", file_path: "old.js", start_line: 1, end_line: 1,
    expected_first_line: "export const a = 1;", expected_last_line: "export const a = 1;", new: "export {};",
  };
  const stageWithout = (omitted) => Object.fromEntries(Object.entries(anchoredStage).filter(([key]) => key !== omitted));
  assert.strictEqual(schemaMatches(stageTool.inputSchema, anchoredStage), true);
  for (const invalidStageInput of [
    { operation: "create", file_path: "new.js" },
    stageWithout("new"),
    stageWithout("expected_first_line"),
    stageWithout("expected_last_line"),
    { ...anchoredStage, expected_first_line: 1 },
    { ...anchoredStage, expected_last_line: null },
    { operation: "move", file_path: "old.js", start_line: 1, end_line: 1, new: "x" },
    { operation: "create", file_path: "new.js", content: "x", start_line: 1 },
    { operation: "create", file_path: "new.js", content: "x", expected_first_line: "x" },
    { ...anchoredStage, content: "y" },
  ]) assert.strictEqual(schemaMatches(stageTool.inputSchema, invalidStageInput), false);
}
assert.ok(internals.VSCODE_LM_PRIVATE_TOOLS.some((tool) => tool.name === "aiworkhub_worker_session_current_state"));
assert.ok(internals.VSCODE_LM_PRIVATE_TOOLS.some((tool) => tool.name === "aiworkhub_worker_ai_memory_search"));
assert.ok(internals.VSCODE_LM_PRIVATE_TOOLS.some((tool) => tool.name === "aiworkhub_worker_kb_search"));
// Worker routes must expose only worker-scoped MCP tools (plus bridge-internal stage/finalize).
const workerVisibleTools = internals.vscodeLmToolsForRequest({ request_kind: "worker" }, true);
assert.ok(!workerVisibleTools.some((tool) => tool.name === "aiworkhub_manager_semantic_edit_prepare"));
assert.ok(!workerVisibleTools.some((tool) => tool.name === "aiworkhub_manager_source_graph_query"));
assert.ok(!workerVisibleTools.some((tool) => tool.name === "aiworkhub_manager_session_current_state"));
assert.ok(workerVisibleTools.some((tool) => tool.name === "aiworkhub_worker_source_graph_query"));
assert.ok(workerVisibleTools.some((tool) => tool.name === "aiworkhub_worker_session_current_state"));
assert.ok(workerVisibleTools.some((tool) => tool.name === "aiworkhub_worker_ai_memory_search"));
assert.ok(workerVisibleTools.some((tool) => tool.name === "aiworkhub_worker_kb_search"));
assert.ok(workerVisibleTools.some((tool) => tool.name === "aiworkhub_manager_semantic_edit_stage"));
assert.ok(workerVisibleTools.some((tool) => tool.name === "aiworkhub_manager_semantic_edit_finalize"));
assert.ok(!workerVisibleTools.some((tool) => tool.name === "aiworkhub_worker_quality_review_submit"));
// Manager routes expose manager-scoped MCP tools.
const managerVisibleTools = internals.vscodeLmToolsForRequest({ request_kind: "manager" }, true);
assert.ok(managerVisibleTools.some((tool) => tool.name === "aiworkhub_manager_source_graph_query"));
assert.ok(managerVisibleTools.some((tool) => tool.name === "aiworkhub_manager_session_current_state"));
assert.ok(!managerVisibleTools.some((tool) => tool.name === "aiworkhub_worker_source_graph_query"));
assert.ok(!managerVisibleTools.some((tool) => tool.name === "aiworkhub_worker_session_current_state"));
assert.ok(!internals.VSCODE_LM_PRIVATE_TOOLS.some((tool) => /grep|find|shell/.test(tool.name)));
assert.strictEqual(
  internals.sanitizeWebviewPayload("failed at C:\\Users\\owner\\secret.txt"),
  "failed at <redacted-host-path>",
);
assert.strictEqual(
  internals.sanitizeWebviewPayload("failed at /home/owner/secret.txt"),
  "failed at <redacted-host-path>",
);
assert.strictEqual(
  internals.sanitizeWebviewPayload("failed at \\\\server\\share\\secret.txt"),
  "failed at <redacted-host-path>",
);
assert.strictEqual(internals.vscodeLmPathMatchesPattern("research/result.json", "research/*.json"), true);
assert.strictEqual(internals.vscodeLmPathMatchesPattern("../escape.json", "research/*.json"), false);
assert.ok(internals.glmTextToolProtocolPrompt("bounded", ["src/app.py"]).includes("mode=file with query and target both equal"));
assert.ok(internals.glmTextToolProtocolPrompt("bounded", ["src/app.py"]).includes("mode=body with query equal to the exact indexed symbol name"));
assert.ok(internals.glmTextToolProtocolPrompt("bounded", ["src/app.py"]).includes("Use mode=focus only for broad orientation"));
assert.ok(internals.glmTextToolProtocolPrompt("bounded", ["src/app.py"]).includes("Never coerce or repeat mode=focus for an exact file/body lookup"));
assert.ok(!internals.glmTextToolProtocolPrompt("bounded", ["src/app.py"]).includes("For every tool call output ONLY: {\"schema_id\":\"aiworkhub.vscode_lm.tool_request.v1\",\"name\":\"aiworkhub_worker_source_graph_query\",\"input\":{\"mode\":\"focus\""));
for (const prompt of [
  internals.glmTextToolProtocolPrompt("bounded", ["src/app.py"]),
]) {
  assert.ok(prompt.includes("Worker semantic-edit prepare/apply are provider-callable"));
  assert.ok(!prompt.includes("not provider-callable"));
  assert.ok(prompt.includes("does not expose aiworkhub_worker_validation_run"));
  assert.ok(prompt.includes("aiworkhub_worker_exit_preflight"));
  assert.ok(prompt.includes("never call them or fabricate their results"));
  assert.ok(prompt.includes("supervisor performs the exact card validation and exit gates before review"));
}
assert.ok(!internals.glmTextToolProtocolPrompt("bounded", ["src/app.py"]).includes('"aiworkhub_manager_semantic_edit_prepare"'));
assert.ok(internals.glmTextToolProtocolPrompt("bounded", ["src/app.py"]).includes("semantic_edit_stage"));
assert.ok(internals.glmTextToolProtocolPrompt("bounded", ["src/app.py"]).includes("For an existing file the bridge executes authenticated worker prepare/apply"));
assert.ok(internals.glmTextToolProtocolPrompt("bounded", ["src/app.py"]).includes('"operation":"replace_range","file_path":"<allowed-path>","start_line"'));
assert.ok(internals.glmTextToolProtocolPrompt("bounded", ["src/app.py"]).includes("absence of native toolCalling does not mean tools are unavailable"));
assert.ok(internals.glmTextToolProtocolPrompt("bounded", ["src/app.py"]).includes("never report that MCP/callable tools are missing"));
const nf97Prompt = internals.glmTextToolProtocolPrompt("bounded", ["src/app.py"]);
assert.ok(nf97Prompt.includes("complete, substantive replacement"));
assert.ok(nf97Prompt.includes("Every path_contract whose action is create MUST appear"));
assert.ok(!nf97Prompt.includes('"summary":"..."'));
assert.ok(!nf97Prompt.includes('"new":"replacement code only"'));
const qualityReviewTextPrompt = internals.glmTextToolProtocolPrompt(
  "bounded review", [], true, {}, "quality_review",
);
assert.ok(qualityReviewTextPrompt.includes("MUST finish by calling aiworkhub_worker_quality_review_submit"));
assert.ok(!qualityReviewTextPrompt.includes("aiworkhub_manager_semantic_edit_apply"));
assert.ok(!qualityReviewTextPrompt.includes("Output ONLY one final aiworkhub.vscode_lm.edit_response"));
assert.ok(internals.glmTextToolProtocolPrompt("bounded", ["src/app.py"]).includes("Canonical stage request"));
assert.ok(internals.glmTextToolProtocolPrompt("bounded", ["src/app.py"]).includes("Canonical stage request (create)"));
assert.ok(internals.glmTextToolProtocolPrompt("bounded", ["src/app.py"]).includes("Canonical stage request (replace_range)"));
assert.ok(internals.glmTextToolProtocolPrompt("bounded", ["src/app.py"]).includes("Canonical finalize request"));
assert.strictEqual(
  internals.validateVscodeLmFinalEnvelope({
    schema_id: internals.constants.VSCODE_LM_EDIT_RESPONSE_SCHEMA,
    summary: "v2",
    edits: [{
      path: "src/app.py",
      current_sha256: "a".repeat(64),
      ranges: [{ start_line: 10, end_line: 12, new: "after", preserve_trailing_newline: true }],
    }],
    creates: [],
  }, ["src/*.py"]),
  "",
);
assert.strictEqual(
  internals.validateVscodeLmFinalEnvelope({
    schema_id: internals.constants.VSCODE_LM_EDIT_RESPONSE_SCHEMA_V1,
    summary: "v1",
    files: [{ path: "src/app.py", content: "complete\n" }],
  }, ["src/*.py"]),
  "",
);
assert.match(
  internals.validateVscodeLmFinalEnvelope({
    schema_id: internals.constants.VSCODE_LM_EDIT_RESPONSE_SCHEMA,
    summary: "bad",
    edits: [{ path: "src/app.py", current_sha256: "A".repeat(64), ranges: [] }],
    creates: [],
  }, ["src/*.py"]),
  /final_hash_invalid/,
);

for (const sentinel of ["…", "replacement code only", "file content", "TODO", "# FIXME", "implementation omitted"]) {
  assert.match(
    internals.validateVscodeLmFinalEnvelope({
      schema_id: internals.constants.VSCODE_LM_EDIT_RESPONSE_SCHEMA,
      summary: "actual change",
      edits: [{
        path: "src/app.py",
        current_sha256: "a".repeat(64),
        ranges: [{ start_line: 1, end_line: 1, new: sentinel }],
      }],
      creates: [],
    }, ["src/*.py"]),
    /final_edit_fidelity_rejected/,
  );
}
let deeplyNestedSentinel = "replacement code only";
for (let depth = 0; depth < 8; depth += 1) {
  const fence = depth % 2 === 0 ? "```" : "~~~";
  deeplyNestedSentinel = `${fence}\n${deeplyNestedSentinel}\n${fence}`;
}
for (const wrappedSentinel of [
  "```text\nreplacement code only\n```",
  "```\n...\n```",
  "```\nreplacement code only\n````",
  "```python title=generated replacement\nfile content\n```",
  "~~~text title=generated replacement\nTODO\n~~~~",
  "```text\nreplacement code only\n   ```",
  "~~~text\nfile content\n  ~~~",
  "   ```text\nreplacement code only\n   ````",
  "  ~~~text\nfile content\n ~~~~",
  "```text\r\nreplacement code only\r\n   ```",
  deeplyNestedSentinel,
  "/* file content */",
  "<!-- implementation omitted -->",
  "/// FIXME: implement this",
  "// …",
  "．．．",
  "ｒｅｐｌａｃｅｍｅｎｔ　ｃｏｄｅ　ｏｎｌｙ",
]) {
  assert.match(
    internals.validateVscodeLmFinalEnvelope({
      schema_id: internals.constants.VSCODE_LM_EDIT_RESPONSE_SCHEMA,
      summary: "actual change",
      edits: [{
        path: "src/app.py",
        current_sha256: "a".repeat(64),
        ranges: [{ start_line: 1, end_line: 1, new: wrappedSentinel }],
      }],
      creates: [],
    }, ["src/*.py"]),
    /final_edit_fidelity_rejected/,
  );
}
for (const nonWrapperFence of [
  "    ```text\nreplacement code only\n```",
  "```text\nreplacement code only\n    ```",
  "```text\nreplacement code only\n~~~",
  "````text\nreplacement code only\n```",
  "<!--\n    ```text\nreplacement code only\n```\n-->",
]) {
  assert.strictEqual(
    internals.validateVscodeLmFinalEnvelope({
      schema_id: internals.constants.VSCODE_LM_EDIT_RESPONSE_SCHEMA,
      summary: "literal non-wrapper fence content",
      edits: [{
        path: "src/app.py",
        current_sha256: "a".repeat(64),
        ranges: [{ start_line: 1, end_line: 1, new: nonWrapperFence }],
      }],
      creates: [],
    }, ["src/*.py"]),
    "",
  );
}
assert.strictEqual(
  internals.validateVscodeLmFinalEnvelope({
    schema_id: internals.constants.VSCODE_LM_EDIT_RESPONSE_SCHEMA,
    summary: "possible abstract stub",
    edits: [{
      path: "src/app.py",
      current_sha256: "a".repeat(64),
      ranges: [{ start_line: 1, end_line: 1, new: "..." }],
    }],
    creates: [],
  }, ["src/*.py"]),
  "",
);
assert.strictEqual(
  internals.validateVscodeLmFinalEnvelope({
    schema_id: internals.constants.VSCODE_LM_EDIT_RESPONSE_SCHEMA,
    summary: "document markers",
    edits: [{
      path: "src/app.js",
      current_sha256: "a".repeat(64),
      ranges: [{ start_line: 1, end_line: 2, new: 'const note = "TODO";\n// FIXME is supported documentation\nreturn note;' }],
    }],
    creates: [],
  }, ["src/*.js"]),
  "",
);
for (const substantiveFence of [
  "```python title=reviewed replacement\n# TODO is documented\nreturn 1\n   ````",
  "  ~~~python title=reviewed replacement\n# TODO is documented\nreturn 1\n ~~~~",
  "   ```python title=reviewed replacement\r\n# TODO is documented\r\nreturn 1\r\n  ```",
]) {
  assert.strictEqual(
    internals.validateVscodeLmFinalEnvelope({
      schema_id: internals.constants.VSCODE_LM_EDIT_RESPONSE_SCHEMA,
      summary: "substantive fenced code",
      edits: [{
        path: "src/app.py",
        current_sha256: "a".repeat(64),
        ranges: [{ start_line: 1, end_line: 2, new: substantiveFence }],
      }],
      creates: [],
    }, ["src/*.py"]),
    "",
  );
}
assert.strictEqual(
  internals.validateVscodeLmFinalEnvelope({
    schema_id: internals.constants.VSCODE_LM_EDIT_RESPONSE_SCHEMA,
    summary: "inline fence text",
    edits: [{
      path: "src/app.py",
      current_sha256: "a".repeat(64),
      ranges: [{ start_line: 1, end_line: 2, new: 'const marker = "```not a whole fence```";\nreturn marker;' }],
    }],
    creates: [],
  }, ["src/*.py"]),
  "",
);
assert.strictEqual(
  internals.validateVscodeLmFinalEnvelope({
    schema_id: internals.constants.VSCODE_LM_EDIT_RESPONSE_SCHEMA,
    summary: "type stub",
    edits: [{
      path: "src/api.pyi",
      current_sha256: "a".repeat(64),
      ranges: [{ start_line: 1, end_line: 1, new: "..." }],
    }],
    creates: [],
  }, ["src/*.pyi"]),
  "",
);
const requiredCreateContract = {
  "tests/new.py": { action: "create", current_sha256: "", line_count: 0, parent_existed: false },
};
const requiredCreateCases = [
  {
    missing: { schema_id: internals.constants.VSCODE_LM_EDIT_RESPONSE_SCHEMA_V1, summary: "missing v1", files: [] },
    empty: { schema_id: internals.constants.VSCODE_LM_EDIT_RESPONSE_SCHEMA_V1, summary: "empty v1", files: [{ path: "tests/new.py", content: " \n" }] },
    valid: { schema_id: internals.constants.VSCODE_LM_EDIT_RESPONSE_SCHEMA_V1, summary: "valid v1", files: [{ path: "tests/new.py", content: "VALUE = 1\n" }] },
  },
  {
    missing: { schema_id: internals.constants.VSCODE_LM_EDIT_RESPONSE_SCHEMA_V2, summary: "missing v2", edits: [], creates: [] },
    empty: { schema_id: internals.constants.VSCODE_LM_EDIT_RESPONSE_SCHEMA_V2, summary: "empty v2", edits: [], creates: [{ path: "tests/new.py", content: " \n" }] },
    valid: { schema_id: internals.constants.VSCODE_LM_EDIT_RESPONSE_SCHEMA_V2, summary: "valid v2", edits: [], creates: [{ path: "tests/new.py", content: "VALUE = 1\n" }] },
  },
  {
    missing: { schema_id: internals.constants.VSCODE_LM_EDIT_RESPONSE_SCHEMA, summary: "missing v3", edits: [], creates: [] },
    empty: { schema_id: internals.constants.VSCODE_LM_EDIT_RESPONSE_SCHEMA, summary: "empty v3", edits: [], creates: [{ path: "tests/new.py", content: " \n" }] },
    valid: { schema_id: internals.constants.VSCODE_LM_EDIT_RESPONSE_SCHEMA, summary: "valid v3", edits: [], creates: [{ path: "tests/new.py", content: "VALUE = 1\n" }] },
  },
];
for (const createCase of requiredCreateCases) {
  assert.match(
    internals.validateVscodeLmFinalEnvelope(createCase.missing, ["tests/*.py"], requiredCreateContract),
    /missing_required_create/,
  );
  assert.match(
    internals.validateVscodeLmFinalEnvelope(createCase.empty, ["tests/*.py"], requiredCreateContract),
    /empty_required_create/,
  );
  assert.strictEqual(
    internals.validateVscodeLmFinalEnvelope(createCase.valid, ["tests/*.py"], requiredCreateContract),
    "",
  );
}
const pyiCreateContract = {
  "tests/new.pyi": { action: "create", current_sha256: "", line_count: 0, parent_existed: false },
};
const pyiCreateCases = [
  (content) => ({
    schema_id: internals.constants.VSCODE_LM_EDIT_RESPONSE_SCHEMA_V1,
    summary: "v1 pyi create",
    files: [{ path: "tests\\new.pyi", content }],
  }),
  (content) => ({
    schema_id: internals.constants.VSCODE_LM_EDIT_RESPONSE_SCHEMA_V2,
    summary: "v2 pyi create",
    edits: [],
    creates: [{ path: "tests/new.pyi", content }],
  }),
  (content) => ({
    schema_id: internals.constants.VSCODE_LM_EDIT_RESPONSE_SCHEMA,
    summary: "v3 pyi create",
    edits: [],
    creates: [{ path: "tests/new.pyi", content }],
  }),
];
for (const makePyiCreate of pyiCreateCases) {
  for (const ellipsis of ["...", "…", "．．．"]) {
    assert.match(
      internals.validateVscodeLmFinalEnvelope(
        makePyiCreate(ellipsis), ["tests/*.pyi"], pyiCreateContract,
      ),
      /ellipsis_only/,
    );
  }
  for (const wrappedEmpty of [
    "```python title=generated stub\n\n````",
    "~~~text title=generated stub\n\n~~~~",
  ]) {
    assert.match(
      internals.validateVscodeLmFinalEnvelope(
        makePyiCreate(wrappedEmpty), ["tests/*.pyi"], pyiCreateContract,
      ),
      /empty_required_create/,
    );
  }
}
assert.strictEqual(
  internals.validateVscodeLmFinalEnvelope(
    pyiCreateCases[0]("class Created:\n    value: int\n"),
    ["tests/*.pyi"],
    pyiCreateContract,
  ),
  "",
);

async function textProtocolChecks() {
  const toolRequest = JSON.stringify({
    schema_id: internals.constants.VSCODE_LM_TOOL_REQUEST_SCHEMA,
    name: "aiworkhub_manager_source_graph_query",
    input: { mode: "focus", query: "model", budget: 48 },
  });
  const finalResponse = JSON.stringify({
    schema_id: internals.constants.VSCODE_LM_EDIT_RESPONSE_SCHEMA,
    summary: "bounded",
    edits: [],
    creates: [{ path: "out/result.json", content: "{}\n" }],
  });
  const queued = [toolRequest, finalResponse];
  const options = [];
  const model = {
    capabilities: { toolCalling: false },
    sendRequest: async (_messages, requestOptions) => {
      options.push(requestOptions);
      const value = queued.shift();
      return { stream: (async function* stream() { yield { value }; }()) };
    },
  };
  const calls = [];
  const result = await internals.runVscodeLmTextProtocol(
    model,
    { prompt: "bounded", allowedWrites: ["out/result.json"], path_contracts: { "out/result.json": { action: "create", parent_existed: true } } },
    undefined,
    async (call) => { calls.push(call); return { ok: true, content: "graph" }; },
  );
  assert.strictEqual(result, finalResponse);
  assert.strictEqual(calls.length, 1);
  assert.strictEqual(calls[0].name, "aiworkhub_manager_source_graph_query");
  assert.ok(options.every((entry) => !Object.prototype.hasOwnProperty.call(entry, "tools")));

  const reviewSubmit = JSON.stringify({
    schema_id: internals.constants.VSCODE_LM_TOOL_REQUEST_SCHEMA,
    name: "aiworkhub_worker_quality_review_submit",
    input: { packet_sha256: "a".repeat(64), lens: "correctness", findings: [] },
  });
  const reviewSubmissionId = "b".repeat(64);
  const reviewQueued = [reviewSubmit];
  const reviewCalls = [];
  const reviewModel = {
    capabilities: { toolCalling: false },
    sendRequest: async () => ({
      stream: (async function* stream() { yield { value: reviewQueued.shift() }; }()),
    }),
  };
  const reviewResult = await internals.runVscodeLmTextProtocol(
    reviewModel,
    { prompt: "bounded review", request_kind: "quality_review", allowedWrites: [] },
    undefined,
    async (call) => {
      reviewCalls.push(call);
      return { ok: true, durable: true, submission_id: reviewSubmissionId };
    },
  );
  assert.deepStrictEqual(JSON.parse(reviewResult), {
    schema_id: internals.constants.VSCODE_LM_EDIT_RESPONSE_SCHEMA,
    summary: `quality review submitted:${reviewSubmissionId}`,
    edits: [],
    creates: [],
  });
  assert.deepStrictEqual(reviewCalls.map((call) => call.name), [
    "aiworkhub_worker_quality_review_submit",
  ]);

  // NF-2026-00168 / NF166: a substantive GLM correctness-review response may
  // omit the tool-request wrapper and emit the findings object directly. Both
  // failure shapes below previously threw vscode_lm_text_protocol_invalid_json;
  // they must now normalize to aiworkhub_worker_quality_review_submit.
  const substantiveFindings = [
    {
      id: "NF166-1",
      severity: "high",
      summary: "correctness reviewer dropped the mandatory submit call",
      evidence: "extension.js parseVscodeLmJsonEnvelope",
    },
  ];
  const substantiveReviewText = JSON.stringify({
    packet_sha256: "c".repeat(64),
    lens: "correctness",
    findings: substantiveFindings,
  });
  assert.deepStrictEqual(
    internals.parseVscodeLmJsonEnvelope(substantiveReviewText, { preferFinal: true }),
    {
      schema_id: internals.constants.VSCODE_LM_TOOL_REQUEST_SCHEMA,
      name: "aiworkhub_worker_quality_review_submit",
      input: {
        packet_sha256: "c".repeat(64),
        lens: "correctness",
        findings: substantiveFindings,
      },
    },
  );
  assert.deepStrictEqual(
    internals.parseVscodeLmJsonEnvelope(JSON.stringify({
      summary: "Correctness review complete",
      findings: substantiveFindings,
    }), { preferFinal: true }),
    {
      schema_id: internals.constants.VSCODE_LM_TOOL_REQUEST_SCHEMA,
      name: "aiworkhub_worker_quality_review_submit",
      input: { findings: substantiveFindings },
    },
  );

  const substantiveSubmissionId = "d".repeat(64);
  const substantiveQueued = [substantiveReviewText];
  const substantiveReviewCalls = [];
  const substantiveReviewModel = {
    capabilities: { toolCalling: false },
    sendRequest: async () => ({
      stream: (async function* stream() { yield { value: substantiveQueued.shift() }; }()),
    }),
  };
  const substantiveReviewResult = await internals.runVscodeLmTextProtocol(
    substantiveReviewModel,
    { prompt: "bounded correctness review", request_kind: "quality_review", allowedWrites: [] },
    undefined,
    async (call) => {
      substantiveReviewCalls.push(call);
      return { ok: true, durable: true, submission_id: substantiveSubmissionId };
    },
  );
  assert.deepStrictEqual(JSON.parse(substantiveReviewResult), {
    schema_id: internals.constants.VSCODE_LM_EDIT_RESPONSE_SCHEMA,
    summary: `quality review submitted:${substantiveSubmissionId}`,
    edits: [],
    creates: [],
  });
  assert.deepStrictEqual(substantiveReviewCalls.map((call) => call.name), [
    "aiworkhub_worker_quality_review_submit",
  ]);
  assert.deepStrictEqual(substantiveReviewCalls[0].input.findings, substantiveFindings);

  // Manager/worker authority must remain fail-closed: a non-quality_review
  // route emitting the same findings object is rejected before invocation.
  const wrongRoleCalls = [];
  const wrongRoleModel = {
    capabilities: { toolCalling: false },
    sendRequest: async () => ({
      stream: (async function* stream() { yield { value: substantiveReviewText }; }()),
    }),
  };
  await assert.rejects(
    internals.runVscodeLmTextProtocol(
      wrongRoleModel,
      { prompt: "worker edit", request_kind: "worker", allowedWrites: ["out/result.json"] },
      undefined,
      async (call) => {
        wrongRoleCalls.push(call);
        return { ok: true, durable: true, submission_id: "e".repeat(64) };
      },
    ),
    /vscode_lm_tool_not_allowed:aiworkhub_worker_quality_review_submit/,
  );
  assert.strictEqual(wrongRoleCalls.length, 0);

  let proseOnlyTurns = 0;
  const proseOnlyReview = {
    capabilities: { toolCalling: false },
    sendRequest: async () => {
      proseOnlyTurns += 1;
      return { stream: (async function* stream() { yield { value: finalResponse }; }()) };
    },
  };
  await assert.rejects(
    internals.runVscodeLmTextProtocol(
      proseOnlyReview,
      { prompt: "bounded review", request_kind: "quality_review", allowedWrites: [] },
      undefined,
      async () => ({ ok: true }),
    ),
    /vscode_lm_quality_review_submit_required/,
  );
  assert.strictEqual(proseOnlyTurns, 1);

  const premature = {
    capabilities: { toolCalling: false },
    sendRequest: async () => ({ stream: (async function* stream() { yield { value: finalResponse }; }()) }),
  };
  await assert.rejects(
    internals.runVscodeLmTextProtocol(
      premature,
      { prompt: "bounded", allowedWrites: ["out/result.json"] },
      undefined,
      async () => ({ ok: true }),
    ),
    /source_graph_not_acknowledged/,
  );

  const fencedEnvelope = `Here is the requested object:\n\`\`\`json\n${toolRequest}\n\`\`\``;
  assert.deepStrictEqual(
    internals.parseVscodeLmJsonEnvelope(fencedEnvelope),
    JSON.parse(toolRequest),
  );
  assert.deepStrictEqual(
    internals.parseVscodeLmJsonEnvelope(`${toolRequest}\n${finalResponse}`),
    JSON.parse(toolRequest),
  );
  assert.deepStrictEqual(
    internals.parseVscodeLmJsonEnvelope(`${toolRequest}\n${toolRequest}`),
    JSON.parse(toolRequest),
  );
  assert.deepStrictEqual(
    internals.parseVscodeLmJsonEnvelope(`${toolRequest}\n${finalResponse}`, { preferFinal: true }),
    JSON.parse(finalResponse),
  );
  const laterFinal = JSON.stringify({
    schema_id: internals.constants.VSCODE_LM_EDIT_RESPONSE_SCHEMA,
    summary: "actual final",
    edits: [],
    creates: [{ path: "out/result.json", content: '{"ok":true}\n' }],
  });
  assert.deepStrictEqual(
    internals.parseVscodeLmJsonEnvelope(`${finalResponse}\nreasoning\n${laterFinal}`, { preferFinal: true }),
    JSON.parse(laterFinal),
  );
  assert.deepStrictEqual(
    internals.parseVscodeLmJsonEnvelope(JSON.stringify({
      name: "aiworkhub_manager_source_graph_query",
      arguments: JSON.stringify({ mode: "focus", query: "model" }),
    })),
    {
      schema_id: internals.constants.VSCODE_LM_TOOL_REQUEST_SCHEMA,
      name: "aiworkhub_manager_source_graph_query",
      input: { mode: "focus", query: "model" },
    },
  );
  assert.deepStrictEqual(
    internals.parseVscodeLmJsonEnvelope(JSON.stringify({
      tool_calls: [{ function: { name: "aiworkhub_manager_kb_search", arguments: '{"query":"contract"}' } }],
    })),
    {
      schema_id: internals.constants.VSCODE_LM_TOOL_REQUEST_SCHEMA,
      name: "aiworkhub_manager_kb_search",
      input: { query: "contract" },
    },
  );
  assert.throws(
    () => internals.parseVscodeLmJsonEnvelope('{"name":"shell","arguments":{"cmd":"pwd"}}'),
    /invalid_json/,
  );

  const wrappedQueued = [fencedEnvelope, `Completed:\n\`\`\`json\n${finalResponse}\n\`\`\``];
  const wrappedModel = {
    capabilities: { toolCalling: false },
    sendRequest: async () => {
      const value = wrappedQueued.shift();
      return { stream: (async function* stream() { yield { value }; }()) };
    },
  };
  const wrappedResult = await internals.runVscodeLmTextProtocol(
    wrappedModel,
    { prompt: "bounded", allowedWrites: ["out/result.json"], path_contracts: { "out/result.json": { action: "create", parent_existed: true } } },
    undefined,
    async () => ({ ok: true, content: "graph" }),
  );
  assert.strictEqual(wrappedResult, finalResponse);

  const prefetchedOptions = [];
  const prefetchedCalls = [];
  const prefetchedModel = {
    capabilities: { toolCalling: false },
    sendRequest: async (messages, requestOptions) => {
      prefetchedOptions.push({ messages, requestOptions });
      return { stream: (async function* stream() { yield { value: finalResponse }; }()) };
    },
  };
  const prefetchedResult = await internals.runVscodeLmTextProtocol(
    prefetchedModel,
    {
      prompt: "bounded",
      allowedWrites: ["out/result.json"],
      allowed_writes: ["out/result.json"],
      path_contracts: {
        "out/result.json": {
          action: "create",
          current_sha256: "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
          parent_existed: false,
        },
      },
      initial_source_graph_request: { mode: "focus", query: "model", budget: 48 },
    },
    undefined,
    async (call) => { prefetchedCalls.push(call); return { ok: true, content: "live graph" }; },
  );
  assert.strictEqual(prefetchedResult, finalResponse);
  assert.strictEqual(prefetchedCalls.length, 1);
  assert.strictEqual(prefetchedCalls[0].name, "aiworkhub_manager_source_graph_query");
  // NF389/r6: the launch-time fallback prefetch tags itself provenance="prefetch"
  // so the worker bridge binds it as auditable-but-never-live.
  assert.strictEqual(prefetchedCalls[0].input.provenance, "prefetch");
  assert.ok(String(prefetchedOptions[0].messages[0].content).includes("INITIAL_SOURCE_GRAPH_RESULT"));
  assert.ok(String(prefetchedOptions[0].messages[0].content).includes('"action":"create"'));
  assert.ok(String(prefetchedOptions[0].messages[0].content).includes("e3b0c44298fc1c149"));

  const coordinatorPrefetchCalls = [];
  const coordinatorPrefetchedResult = await internals.runVscodeLmTextProtocol(
    prefetchedModel,
    {
      prompt: "bounded",
      allowedWrites: ["out/result.json"],
      allowed_writes: ["out/result.json"],
      path_contracts: { "out/result.json": { action: "create", parent_existed: true } },
      initial_source_graph_request: { mode: "focus", query: "model", budget: 48 },
      initial_source_graph_result: {
        ok: true,
        tool: "source_graph",
        mode: "focus",
        workflow_stage: "orientation",
        content: "prefetched graph",
      },
    },
    undefined,
    async (call) => {
      coordinatorPrefetchCalls.push(call);
      throw new Error("coordinator_prefetch_must_not_requery_transport");
    },
  );
  assert.strictEqual(coordinatorPrefetchedResult, finalResponse);
  assert.strictEqual(coordinatorPrefetchCalls.length, 0);

  await assert.rejects(
    internals.runVscodeLmTextProtocol(
      prefetchedModel,
      {
        prompt: "bounded",
        allowedWrites: [],
        initial_source_graph_request: {
          mode: "focus", query: "DBAccountStatus", budget: 48,
        },
      },
      undefined,
      async () => { throw new Error("database is locked"); },
    ),
    (error) => {
      assert.strictEqual(error.message, "vscode_lm_initial_source_graph_failed");
      assert.strictEqual(error.protocolPhase, "initial_source_graph");
      assert.match(error.protocolCause, /database is locked/);
      assert.strictEqual(error.protocolRequest.query, "DBAccountStatus");
      assert.strictEqual(error.protocolTrace[0].phase, "initial_source_graph");
      return true;
    },
  );

  const wrongPath = JSON.stringify({
    schema_id: internals.constants.VSCODE_LM_EDIT_RESPONSE_SCHEMA,
    summary: "placeholder",
    edits: [],
    creates: [{ path: "repo/relative", content: "bad" }],
  });
  const correctedQueued = [wrongPath, finalResponse];
  const correctingModel = {
    capabilities: { toolCalling: false },
    sendRequest: async () => ({
      stream: (async function* stream() { yield { value: correctedQueued.shift() }; }()),
    }),
  };
  const correctedResult = await internals.runVscodeLmTextProtocol(
    correctingModel,
    {
      prompt: "bounded",
      allowedWrites: ["out/result.json"], path_contracts: { "out/result.json": { action: "create", parent_existed: true } },
      initial_source_graph_request: { mode: "focus", query: "model" },
    },
    undefined,
    async () => ({ ok: true, content: "graph" }),
  );
  assert.strictEqual(correctedResult, finalResponse);

  const editContract = {
    "src/app.py": { action: "edit", current_sha256: "a".repeat(64), line_count: 2, parent_existed: true },
  };
  const appAnchors = { expected_first_line: "return 1", expected_last_line: "return 1" };
  const staleV3 = JSON.stringify({
    schema_id: internals.constants.VSCODE_LM_EDIT_RESPONSE_SCHEMA,
    summary: "stale v3",
    edits: [{ path: "src/app.py", current_sha256: "b".repeat(64), ranges: [{ start_line: 2, end_line: 2, new: "stale" }] }],
    creates: [],
  });
  const freshV3 = JSON.stringify({
    schema_id: internals.constants.VSCODE_LM_EDIT_RESPONSE_SCHEMA,
    summary: "fresh v3",
    edits: [{ path: "src/app.py", current_sha256: "a".repeat(64), ranges: [{ start_line: 2, end_line: 2, new: "fresh" }] }],
    creates: [],
  });
  const v3HashTurns = [staleV3, freshV3];
  const v3HashMessages = [];
  const v3HashModel = {
    capabilities: { toolCalling: false },
    sendRequest: async (messages) => {
      v3HashMessages.push(JSON.stringify(messages));
      return { stream: (async function* stream() { yield { value: v3HashTurns.shift() }; }()) };
    },
  };
  const v3HashResult = await internals.runVscodeLmTextProtocol(
    v3HashModel,
    {
      prompt: "bounded hash retry",
      allowedWrites: ["src/app.py"],
      path_contracts: editContract,
      initial_source_graph_request: { mode: "focus", query: "hash contract" },
      initial_source_graph_result: { ok: true, content: "prefetched graph" },
    },
    undefined,
    nf1291MockEditor({ path_contracts: editContract }, async () => { throw new Error("prefetched_source_graph_must_not_requery"); }),
  );
  assert.deepStrictEqual(JSON.parse(v3HashResult).edits, []);
  assert.strictEqual(v3HashMessages.length, 2);
  assert.ok(v3HashMessages[1].includes("final_hash_stale:src/app.py"));

  const stagedTextTurns = [
    JSON.stringify({
      schema_id: internals.constants.VSCODE_LM_TOOL_REQUEST_SCHEMA,
      name: "aiworkhub_manager_semantic_edit_stage",
      input: {
        operation: "replace_range",
        file_path: "src/app.py",
        start_line: 2,
        end_line: 2,
        ...appAnchors,
        new: "return 2",
      },
    }),
    JSON.stringify({
      schema_id: internals.constants.VSCODE_LM_TOOL_REQUEST_SCHEMA,
      name: "aiworkhub_manager_semantic_edit_stage",
      input: {
        operation: "create",
        file_path: "tests/test_app.py",
        content: "def test_app():\n    assert True\n",
      },
    }),
    JSON.stringify({
      schema_id: internals.constants.VSCODE_LM_TOOL_REQUEST_SCHEMA,
      name: "aiworkhub_manager_semantic_edit_finalize",
      input: { summary: "Updated app and added its focused test." },
    }),
  ];
  const stagedTextModel = {
    capabilities: { toolCalling: false },
    sendRequest: async () => ({
      stream: (async function* stream() { yield { value: stagedTextTurns.shift() }; }()),
    }),
  };
  const stagedTextCalls = [];
  const stagedTextResult = JSON.parse(await internals.runVscodeLmTextProtocol(
    stagedTextModel,
    {
      requestId: "1".repeat(32),
      prompt: "stage bounded edits",
      allowedWrites: ["src/app.py", "tests/test_app.py"],
      path_contracts: {
        ...editContract,
        "tests/test_app.py": {
          action: "create",
          current_sha256: "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
          line_count: 0,
          parent_existed: false,
        },
      },
      initial_source_graph_request: { mode: "focus", query: "staged edit", budget: 48 },
      initial_source_graph_result: { ok: true, content: "prefetched graph" },
    },
    undefined,
    nf1291MockEditor({ path_contracts: editContract }, async (call) => {
      stagedTextCalls.push(call);
      throw new Error("prefetched graph must not require another read");
    }),
  ));
  assert.strictEqual(stagedTextCalls.length, 0);
  assert.strictEqual(stagedTextResult.summary, "Updated app and added its focused test.");
  assert.deepStrictEqual(stagedTextResult.edits, []);
  assert.deepStrictEqual(stagedTextResult.creates, [{
    path: "tests/test_app.py",
    content: "def test_app():\n    assert True\n",
  }]);

  assert.strictEqual(
    internals.vscodeLmProtocolToolTransport(" aiworkhub_manager_semantic_edit_stage "),
    "offline_staged",
  );
  assert.strictEqual(
    internals.vscodeLmProtocolToolTransport("aiworkhub_manager_source_graph_query"),
    "mcp",
  );

  const atomicCollector = internals.createVscodeLmStagedEditCollector({
    allowedWrites: ["src/app.py"],
    path_contracts: editContract,
  });
  assert.strictEqual((await atomicCollector.stage({
    operation: "replace_range",
    file_path: "src/app.py",
    start_line: 2,
    end_line: 2,
    ...appAnchors,
    new: "return 4",
  })).ok, true);
  const rejectedOverlap = await atomicCollector.stage({
    operation: "replace_range",
    file_path: "src/app.py",
    start_line: 1,
    end_line: 2,
    expected_first_line: "def app():",
    expected_last_line: "return 1",
    new: "corrupt overlap",
  });
  assert.strictEqual(rejectedOverlap.ok, false);
  assert.match(rejectedOverlap.reason, /range_overlap/);
  const atomicFinal = atomicCollector.finalize("Kept only the verified staged range.");
  assert.strictEqual(atomicFinal.ok, true);
  assert.strictEqual(atomicFinal.__finalEnvelope.edits[0].ranges.length, 1);
  assert.strictEqual(atomicFinal.__finalEnvelope.edits[0].ranges[0].new, "return 4");
  assert.ok(!Object.prototype.hasOwnProperty.call(atomicFinal, "required_output_count"));
  assert.ok(!Object.prototype.hasOwnProperty.call(atomicFinal, "completed_outputs"));
  assert.ok(!Object.prototype.hasOwnProperty.call(atomicFinal, "missing_outputs"));
  assert.ok(!Object.prototype.hasOwnProperty.call(atomicFinal, "completion_rate"));
  const mixedCollector = internals.createVscodeLmStagedEditCollector({
    allowedWrites: ["src/app.py", "tests/created.py"],
    path_contracts: {
      ...editContract,
      "tests/created.py": {
        action: "create",
        current_sha256: "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
        line_count: 0,
        parent_existed: false,
      },
    },
  });
  assert.strictEqual((await mixedCollector.stage({
    operation: "replace_range",
    file_path: "src/app.py",
    start_line: 2,
    end_line: 2,
    ...appAnchors,
    new: "return 10",
  })).ok, true);
  const stringLineCollector = internals.createVscodeLmStagedEditCollector({
    allowedWrites: ["src/app.py"],
    path_contracts: editContract,
  });
  const stringLine = await stringLineCollector.stage({
    action: "replace_range",
    path: "src/app.py",
    start_line: "2",
    end_line: "2",
    ...appAnchors,
    new: "return 10",
  });
  assert.strictEqual(stringLine.ok, true);
  const fractionalLine = await stringLineCollector.stage({
    operation: "replace_range",
    file_path: "src/app.py",
    start_line: "2.5",
    end_line: "2",
    ...appAnchors,
    new: "no",
  });
  assert.strictEqual(fractionalLine.ok, false);
  assert.match(fractionalLine.reason, /range_invalid/);
  assert.strictEqual((await mixedCollector.stage({
    operation: "create",
    file_path: "tests/created.py",
    content: "def created():\n    return True\n",
  })).ok, true);
  const mixedReplaceMissingNew = await mixedCollector.stage({
    operation: "replace_range", file_path: "src/app.py", start_line: 1, end_line: 1,
    expected_first_line: "def app():", expected_last_line: "def app():",
  });
  assert.strictEqual(mixedReplaceMissingNew.ok, false);
  assert.match(mixedReplaceMissingNew.reason, /range_invalid/);
  const mixedReplaceExtra = await mixedCollector.stage({
    operation: "replace_range", file_path: "src/app.py", start_line: 2, end_line: 2,
    ...appAnchors, new: "replace_extra", content: "forbidden",
  });
  assert.strictEqual(mixedReplaceExtra.ok, false);
  assert.match(mixedReplaceExtra.reason, /stage_payload_extra_fields/);
  const mixedCreateMissingContent = await mixedCollector.stage({
    operation: "create", file_path: "tests/created.py",
  });
  assert.strictEqual(mixedCreateMissingContent.ok, false);
  assert.match(mixedCreateMissingContent.reason, /content_invalid/);
  const mixedCreateExtra = await mixedCollector.stage({
    operation: "create", file_path: "tests/created.py", content: "ok",
    start_line: 1, end_line: 1, new: "bad",
  });
  assert.strictEqual(mixedCreateExtra.ok, false);
  assert.match(mixedCreateExtra.reason, /stage_payload_extra_fields/);
  const mixedOperationInvalid = await mixedCollector.stage({
    operation: "move_block", file_path: "src/app.py", start_line: 1, end_line: 1, new: "bad",
  });
  assert.strictEqual(mixedOperationInvalid.ok, false);
  assert.match(mixedOperationInvalid.reason, /operation_invalid/);

  const requiredContracts = {
    ...editContract,
    "tests/created.py": {
      action: "create",
      current_sha256: "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
      line_count: 0,
      parent_existed: false,
    },
  };
  const requiredCollector = internals.createVscodeLmStagedEditCollector({
    allowedWrites: ["src/app.py", "tests/created.py"],
    path_contracts: requiredContracts,
    required_outputs: ["src/app.py", "tests\\created.py", "src/app.py", ""],
  });
  const requiredStage1 = await requiredCollector.stage({
    operation: "replace_range",
    file_path: "src/app.py",
    start_line: 2,
    end_line: 2,
    ...appAnchors,
    new: "return 10",
  });
  assert.strictEqual(requiredStage1.ok, true);
  assert.strictEqual(requiredStage1.required_output_count, 2);
  assert.deepStrictEqual(requiredStage1.completed_outputs, ["src/app.py"]);
  assert.deepStrictEqual(requiredStage1.missing_outputs, ["tests/created.py"]);
  assert.strictEqual(requiredStage1.completion_rate, 0.5);
  const incompleteFinal = requiredCollector.finalize("missing required create");
  assert.strictEqual(incompleteFinal.ok, false);
  assert.strictEqual(incompleteFinal.reason, "semantic_edit_required_outputs_incomplete");
  assert.strictEqual(incompleteFinal.required_output_count, 2);
  assert.deepStrictEqual(incompleteFinal.completed_outputs, ["src/app.py"]);
  assert.deepStrictEqual(incompleteFinal.missing_outputs, ["tests/created.py"]);
  assert.strictEqual(incompleteFinal.completion_rate, 0.5);
  assert.ok(!Object.prototype.hasOwnProperty.call(incompleteFinal, "__finalEnvelope"));
  const requiredStage2 = await requiredCollector.stage({
    operation: "create",
    file_path: "tests/created.py",
    content: "def created():\n    return True\n",
  });
  assert.strictEqual(requiredStage2.ok, true);
  assert.strictEqual(requiredStage2.required_output_count, 2);
  assert.deepStrictEqual(requiredStage2.completed_outputs, ["src/app.py", "tests/created.py"]);
  assert.deepStrictEqual(requiredStage2.missing_outputs, []);
  assert.strictEqual(requiredStage2.completion_rate, 1);
  const completeRequiredFinal = requiredCollector.finalize("complete required outputs");
  assert.strictEqual(completeRequiredFinal.ok, true);
  assert.strictEqual(completeRequiredFinal.required_output_count, 2);
  assert.deepStrictEqual(completeRequiredFinal.completed_outputs, ["src/app.py", "tests/created.py"]);
  assert.deepStrictEqual(completeRequiredFinal.missing_outputs, []);
  assert.strictEqual(completeRequiredFinal.completion_rate, 1);
  assert.strictEqual(completeRequiredFinal.__finalEnvelope.edits.length, 1);
  assert.strictEqual(completeRequiredFinal.__finalEnvelope.creates.length, 1);
  assert.strictEqual(completeRequiredFinal.__finalEnvelope.edits[0].ranges[0].new, "return 10");

  const extraPathCollector = internals.createVscodeLmStagedEditCollector({
    allowedWrites: ["src/app.py", "tests/created.py"],
    path_contracts: editContract,
    required_outputs: ["src/app.py"],
  });
  assert.strictEqual((await extraPathCollector.stage({
    operation: "replace_range",
    file_path: "src/app.py",
    start_line: 2,
    end_line: 2,
    ...appAnchors,
    new: "return 11",
  })).ok, true);
  const extraPathConflict = await extraPathCollector.stage({
    operation: "create",
    file_path: "src/app.py",
    content: "conflict",
  });
  assert.strictEqual(extraPathConflict.ok, false);
  assert.match(extraPathConflict.reason, /action_mismatch|path_conflict/);
  const extraReplay = await extraPathCollector.stage({
    operation: "replace_range",
    file_path: "src/app.py",
    start_line: 2,
    end_line: 2,
    ...appAnchors,
    new: "return 12",
  });
  assert.strictEqual(extraReplay.ok, false);
  assert.match(extraReplay.reason, /range_conflict/);
  const extraPathStage = await extraPathCollector.stage({
    operation: "create",
    file_path: "tests/created.py",
    content: "def created():\n    return True\n",
  });
  assert.strictEqual(extraPathStage.ok, false);
  assert.match(extraPathStage.reason, /action_mismatch/);
  assert.strictEqual(extraPathStage.required_output_count, 1);
  assert.deepStrictEqual(extraPathStage.completed_outputs, ["src/app.py"]);
  assert.deepStrictEqual(extraPathStage.missing_outputs, []);
  const extraPathFinal = extraPathCollector.finalize("required path complete without extra create");
  assert.strictEqual(extraPathFinal.ok, true);
  assert.strictEqual(extraPathFinal.required_output_count, 1);
  assert.deepStrictEqual(extraPathFinal.completed_outputs, ["src/app.py"]);
  assert.deepStrictEqual(extraPathFinal.missing_outputs, []);
  assert.strictEqual(extraPathFinal.completion_rate, 1);
  assert.strictEqual(extraPathFinal.__finalEnvelope.creates.length, 0);

  const boundedCorrectionCollector = internals.createVscodeLmStagedEditCollector({
    allowedWrites: ["src/app.py", "tests/created.py"],
    path_contracts: requiredContracts,
    required_outputs: ["src/app.py", "tests/created.py"],
  });
  assert.strictEqual((await boundedCorrectionCollector.stage({
    operation: "replace_range",
    file_path: "src/app.py",
    start_line: 2,
    end_line: 2,
    ...appAnchors,
    new: "return 13",
  })).ok, true);
  const firstIncomplete = boundedCorrectionCollector.finalize("first incomplete");
  assert.strictEqual(firstIncomplete.ok, false);
  assert.strictEqual(firstIncomplete.reason, "semantic_edit_required_outputs_incomplete");
  const secondIncomplete = boundedCorrectionCollector.finalize("second incomplete");
  assert.strictEqual(secondIncomplete.ok, false);
  assert.strictEqual(secondIncomplete.reason, "semantic_edit_required_outputs_correction_exhausted");
  assert.ok(!Object.prototype.hasOwnProperty.call(secondIncomplete, "__finalEnvelope"));
  const lateStage = await boundedCorrectionCollector.stage({
    operation: "create",
    file_path: "tests/created.py",
    content: "def created():\n    return True\n",
  });
  assert.strictEqual(lateStage.ok, false);
  assert.match(lateStage.reason, /required_outputs_correction_exhausted/);
  const terminalFinal = boundedCorrectionCollector.finalize("after exhausted");
  assert.strictEqual(terminalFinal.ok, false);
  assert.strictEqual(terminalFinal.reason, "semantic_edit_required_outputs_correction_exhausted");

  const copiedSentinelV3 = JSON.stringify({
    schema_id: internals.constants.VSCODE_LM_EDIT_RESPONSE_SCHEMA,
    summary: "attempted bounded change",
    edits: [{ path: "src/app.py", current_sha256: "a".repeat(64), ranges: [{ start_line: 2, end_line: 2, new: deeplyNestedSentinel }] }],
    creates: [],
  });
  const substantiveV3 = JSON.stringify({
    schema_id: internals.constants.VSCODE_LM_EDIT_RESPONSE_SCHEMA,
    summary: "implemented bounded change",
    edits: [{ path: "src/app.py", current_sha256: "a".repeat(64), ranges: [{ start_line: 2, end_line: 2, new: "return 2" }] }],
    creates: [],
  });
  const fidelityTurns = [copiedSentinelV3, substantiveV3];
  const fidelityMessages = [];
  const fidelityModel = {
    capabilities: { toolCalling: false },
    sendRequest: async (messages) => {
      fidelityMessages.push(JSON.stringify(messages));
      return { stream: (async function* stream() { yield { value: fidelityTurns.shift() }; }()) };
    },
  };
  const fidelityResult = await internals.runVscodeLmTextProtocol(
    fidelityModel,
    {
      prompt: "bounded fidelity retry",
      allowedWrites: ["src/app.py"],
      path_contracts: editContract,
      initial_source_graph_request: { mode: "focus", query: "fidelity contract" },
      initial_source_graph_result: { ok: true, content: "prefetched graph" },
    },
    undefined,
    nf1291MockEditor({ path_contracts: editContract }, async () => { throw new Error("prefetched_source_graph_must_not_requery"); }),
  );
  assert.deepStrictEqual(JSON.parse(fidelityResult).edits, []);
  assert.strictEqual(fidelityMessages.length, 2);
  assert.ok(fidelityMessages[1].includes("final_edit_fidelity_rejected"));

  const invalidThenFinal = ["I should inspect the project first.", finalResponse];
  const recoveringTextModel = {
    capabilities: { toolCalling: false },
    sendRequest: async () => ({
      stream: (async function* stream() { yield { value: invalidThenFinal.shift() }; }()),
    }),
  };
  const recoveredTextResult = await internals.runVscodeLmTextProtocol(
    recoveringTextModel,
    {
      prompt: "bounded",
      allowedWrites: ["out/result.json"], path_contracts: { "out/result.json": { action: "create", parent_existed: true } },
      initial_source_graph_request: { mode: "focus", query: "model" },
    },
    undefined,
    async () => ({ ok: true, content: "graph" }),
  );
  assert.strictEqual(recoveredTextResult, finalResponse);

  const textChannelModel = {
    capabilities: { toolCalling: false },
    sendRequest: async () => ({
      text: (async function* text() { yield finalResponse; }()),
    }),
  };
  const textChannelResult = await internals.runVscodeLmTextProtocol(
    textChannelModel,
    {
      prompt: "bounded",
      allowedWrites: ["out/result.json"], path_contracts: { "out/result.json": { action: "create", parent_existed: true } },
      initial_source_graph_request: { mode: "focus", query: "model" },
    },
    undefined,
    async () => ({ ok: true, content: "graph" }),
  );
  assert.strictEqual(textChannelResult, finalResponse);

  const emptyTextChannelModel = {
    capabilities: { toolCalling: false },
    sendRequest: async () => ({
      text: (async function* text() {})(),
      stream: (async function* stream() { yield { value: finalResponse }; }()),
    }),
  };
  const streamFallbackResult = await internals.runVscodeLmTextProtocol(
    emptyTextChannelModel,
    {
      prompt: "bounded",
      allowedWrites: ["out/result.json"], path_contracts: { "out/result.json": { action: "create", parent_existed: true } },
      initial_source_graph_request: { mode: "focus", query: "model", budget: 48 },
    },
    undefined,
    async () => ({ ok: true, content: "graph" }),
  );
  assert.strictEqual(streamFallbackResult, finalResponse);

  const unsupportedPartModel = {
    capabilities: { toolCalling: false },
    sendRequest: async () => ({
      text: (async function* text() { yield { metadata: true }; }()),
      stream: (async function* stream() { yield { value: { nested: true }, marker: "opaque" }; }()),
    }),
  };
  await assert.rejects(
    internals.runVscodeLmTextProtocol(
      unsupportedPartModel,
      {
        prompt: "bounded",
        allowedWrites: [],
        initial_source_graph_request: { mode: "focus", query: "model", budget: 48 },
      },
      undefined,
      async () => ({ ok: true, content: "graph" }),
    ),
    (error) => {
      assert.match(error.message, /vscode_lm_finalization_limit/);
      const first = error.protocolTrace[0];
      assert.strictEqual(first.outcome, "empty");
      assert.strictEqual(first.response.text_channel_available, true);
      assert.strictEqual(first.response.stream_channel_available, true);
      assert.deepStrictEqual(first.response.text_parts, []);
      assert.strictEqual(first.response.stream_parts[0].value_type, "object");
      return true;
    },
  );
}

async function malformedCatalogChecks() {
  const temp = fs.mkdtempSync(path.join(os.tmpdir(), "aiworkhub-lm-null-catalog-"));
  const previousRoot = process.env.AIWORKHUB_VSCODE_LM_BRIDGE_ROOT;
  try {
    process.env.AIWORKHUB_VSCODE_LM_BRIDGE_ROOT = temp;
    fakeVscode.lm = {
      selectChatModels: async () => [null, undefined, internalClaude, exact],
      accessInformation: { canSendRequest: () => false },
    };
    const host = new internals.VscodeLmBridgeHost({ globalState: { get: () => false } });
    const repoInfo = { root: temp, repoId: `repo_${"e".repeat(32)}` };
    await host.start(repoInfo);
    // NF-2026-00643: start() no longer blocks on the VS Code language-model
    // catalog, so the first heartbeat is published in the background.
    // `initialHeartbeat` is that publication.
    await host.initialHeartbeat;
    const hostsDir = path.join(temp, "hosts", repoInfo.repoId);
    const files = fs.readdirSync(hostsDir);
    assert.strictEqual(files.length, 1);
    const heartbeat = JSON.parse(fs.readFileSync(path.join(hostsDir, files[0]), "utf8"));
    assert.ok(heartbeat.models.includes("glm-5.2"));
    assert.ok(heartbeat.model_metadata.every((entry) => entry && typeof entry.id === "string"));
    assert.strictEqual(heartbeat.max_parallel_requests, 3);
    assert.strictEqual(heartbeat.active_request_count, 0);
    host.dispose();

    fakeVscode.lm.selectChatModels = async () => { throw new Error("provider catalog failed"); };
    const degraded = new internals.VscodeLmBridgeHost({ globalState: { get: () => false } });
    await degraded.start(repoInfo);
    // A provider catalog that throws must degrade in the background heartbeat,
    // never surface out of start() and never abort the caller.
    await degraded.initialHeartbeat;
    degraded.dispose();
  } finally {
    if (previousRoot === undefined) delete process.env.AIWORKHUB_VSCODE_LM_BRIDGE_ROOT;
    else process.env.AIWORKHUB_VSCODE_LM_BRIDGE_ROOT = previousRoot;
    fs.rmSync(temp, { recursive: true, force: true });
  }
}

async function permissionPersistenceChecks() {
  const remembered = new Map();
  let prompts = 0;
  fakeVscode.lm = { accessInformation: { canSendRequest: () => false } };
  fakeVscode.window = {
    showInformationMessage: async () => {
      prompts += 1;
      return "Allow VS Code models";
    },
  };
  const host = new internals.VscodeLmBridgeHost({
    globalState: {
      get: (key, fallback) => remembered.has(key) ? remembered.get(key) : fallback,
      update: async (key, value) => { remembered.set(key, value); },
    },
  });

  assert.strictEqual(await host.ensurePermission(exact), true);
  assert.strictEqual(host.modelAccessState(exact), "granted_remembered");
  assert.strictEqual(await host.ensurePermission(exact), true);
  assert.strictEqual(prompts, 1, "explicit approval must survive provider failure/retry");

  let resolvePrompt;
  fakeVscode.window.showInformationMessage = () => new Promise((resolve) => { resolvePrompt = resolve; });
  const cancelledRemembered = new Map();
  const cancelledHost = new internals.VscodeLmBridgeHost({
    globalState: {
      get: (key, fallback) => cancelledRemembered.has(key) ? cancelledRemembered.get(key) : fallback,
      update: async (key, value) => { cancelledRemembered.set(key, value); },
    },
  });
  const permissionSource = new FakeCancellationTokenSource();
  const permission = cancelledHost.ensurePermission(exact, permissionSource.token);
  await new Promise((resolve) => setImmediate(resolve));
  permissionSource.cancel();
  await assert.rejects(permission, /vscode_lm_request_cancelled/);
  resolvePrompt("Allow VS Code models");
  await new Promise((resolve) => setImmediate(resolve));
  assert.strictEqual(cancelledRemembered.size, 0, "cancelled permission must not persist later approval");
}

async function boundedParallelBridgeChecks() {
  const temp = fs.mkdtempSync(path.join(os.tmpdir(), "aiworkhub-lm-parallel-"));
  const previousRoot = process.env.AIWORKHUB_VSCODE_LM_BRIDGE_ROOT;
  try {
    process.env.AIWORKHUB_VSCODE_LM_BRIDGE_ROOT = temp;
    const oldRepoInfo = { root: path.join(temp, "old"), repoId: `repo_${"1".repeat(32)}` };
    const newRepoInfo = { root: path.join(temp, "new"), repoId: `repo_${"2".repeat(32)}` };
    const requestDir = path.join(temp, "requests", oldRepoInfo.repoId);
    fs.mkdirSync(requestDir, { recursive: true });
    for (const suffix of ["a", "b", "c", "d"]) {
      fs.writeFileSync(path.join(requestDir, `${suffix.repeat(32)}.json`), "{}\n", { mode: 0o600 });
    }

    const host = new internals.VscodeLmBridgeHost({});
    host.repoInfo = oldRepoInfo;
    const releases = [];
    const observedRepos = [];
    host.processClaim = async (_claimPath, repoInfo) => {
      observedRepos.push(repoInfo.repoId);
      await new Promise((resolve) => releases.push(resolve));
    };

    const firstWave = [host.poll(), host.poll(), host.poll()];
    await new Promise((resolve) => setImmediate(resolve));
    assert.strictEqual(host.activeClaims.size, 3);
    assert.strictEqual(releases.length, 3);
    assert.strictEqual(fs.readdirSync(requestDir).filter((name) => name.endsWith(".json")).length, 1);

    await host.poll();
    assert.strictEqual(releases.length, 3, "the configured concurrency bound must hold");

    host.repoInfo = newRepoInfo;
    releases.splice(0).forEach((resolve) => resolve());
    await Promise.all(firstWave);
    assert.deepStrictEqual(observedRepos, [oldRepoInfo.repoId, oldRepoInfo.repoId, oldRepoInfo.repoId]);
    assert.strictEqual(host.activeClaims.size, 0);
  } finally {
    if (previousRoot === undefined) delete process.env.AIWORKHUB_VSCODE_LM_BRIDGE_ROOT;
    else process.env.AIWORKHUB_VSCODE_LM_BRIDGE_ROOT = previousRoot;
    fs.rmSync(temp, { recursive: true, force: true });
  }
}

function windowTargetClaimChecks() {
  const temp = fs.mkdtempSync(path.join(os.tmpdir(), "aiworkhub-lm-window-target-"));
  try {
    const legacy = path.join(temp, "legacy.json");
    const targeted = path.join(temp, "targeted.json");
    const other = path.join(temp, "other.json");
    fs.writeFileSync(legacy, JSON.stringify({ schema_id: internals.constants.VSCODE_LM_REQUEST_SCHEMA }), { mode: 0o600 });
    fs.writeFileSync(targeted, JSON.stringify({
      schema_id: internals.constants.VSCODE_LM_REQUEST_SCHEMA,
      target_window_id: internals.constants.WINDOW_SCOPE_ID,
    }), { mode: 0o600 });
    fs.writeFileSync(other, JSON.stringify({
      schema_id: internals.constants.VSCODE_LM_REQUEST_SCHEMA,
      target_window_id: "window_other",
    }), { mode: 0o600 });
    assert.strictEqual(internals.vscodeLmRequestClaimableByThisWindow(legacy), true);
    assert.strictEqual(internals.vscodeLmRequestClaimableByThisWindow(targeted), true);
    assert.strictEqual(internals.vscodeLmRequestClaimableByThisWindow(other), false);
  } finally {
    fs.rmSync(temp, { recursive: true, force: true });
  }
}

async function nativeProtocolChecks() {
  const finalResponse = JSON.stringify({
    schema_id: internals.constants.VSCODE_LM_EDIT_RESPONSE_SCHEMA,
    summary: "bounded native",
    edits: [],
    creates: [{ path: "out/result.json", content: "{}\n" }],
  });
  const turns = [
    [{ callId: "call-1", name: "aiworkhub_manager_source_graph_query", input: { mode: "focus", query: "model" } }],
    [],
    [{ value: `Completed:\n\`\`\`json\n${finalResponse}\n\`\`\`` }],
  ];
  const model = {
    capabilities: { toolCalling: true },
    sendRequest: async () => {
      const parts = turns.shift();
      return { stream: (async function* stream() { for (const part of parts) yield part; }()) };
    },
  };
  const originalInvoke = internals.VSCODE_LM_PRIVATE_TOOLS;
  const result = await internals.runVscodeLmAgent(
    model,
    { requestId: "a".repeat(32), prompt: "bounded", allowedWrites: ["out/result.json"], path_contracts: { "out/result.json": { action: "create", parent_existed: true } } },
    undefined,
    async () => ({ ok: true, content: "graph" }),
  );
  assert.strictEqual(result, finalResponse);
  assert.ok(originalInvoke.length > 0);

  const stagedNativeTurns = [
    [{
      callId: "stage-1",
      name: "aiworkhub_manager_semantic_edit_stage",
      input: {
        operation: "replace_range",
        file_path: "src/app.py",
        start_line: 2,
        end_line: 2,
        expected_first_line: "return 2",
        expected_last_line: "return 2",
        new: "return 3",
      },
    }],
    [{
      callId: "finalize-1",
      name: "aiworkhub_manager_semantic_edit_finalize",
      input: { summary: "Applied one staged native edit." },
    }],
  ];
  const stagedNativeModel = {
    capabilities: { toolCalling: true },
    sendRequest: async () => ({
      stream: (async function* stream() {
        for (const part of stagedNativeTurns.shift()) yield part;
      }()),
    }),
  };
  const stagedNativeCalls = [];
  const stagedNativeResult = JSON.parse(await internals.runVscodeLmAgent(
    stagedNativeModel,
    {
      requestId: "2".repeat(32),
      prompt: "stage native edit",
      allowedWrites: ["src/app.py"],
      path_contracts: {
        "src/app.py": {
          action: "edit",
          current_sha256: "a".repeat(64),
          line_count: 2,
          parent_existed: true,
        },
      },
      initial_source_graph_result: { ok: true, content: "prefetched graph" },
    },
    undefined,
    nf1291MockEditor({ path_contracts: { "src/app.py": { action: "edit", current_sha256: "a".repeat(64) } } }, async (call) => {
      stagedNativeCalls.push(call);
      throw new Error("prefetched graph must not require another read");
    }),
  ));
  assert.strictEqual(stagedNativeCalls.length, 0);
  assert.strictEqual(stagedNativeResult.summary, "Applied one staged native edit.");
  assert.deepStrictEqual(stagedNativeResult.edits, []);

  const nativePrefetchCalls = [];
  const nativePrefetchMessages = [];
  const nativePrefetchOptions = [];
  const nativePrefetchModel = {
    capabilities: { toolCalling: true },
    sendRequest: async (messages, options) => {
      nativePrefetchMessages.push(messages);
      nativePrefetchOptions.push(options);
      return { stream: (async function* stream() { yield { value: finalResponse }; }()) };
    },
  };
  const nativePrefetched = await internals.runVscodeLmAgent(
    nativePrefetchModel,
    {
      requestId: "9".repeat(32),
      prompt: "bounded",
      allowedWrites: ["out/result.json"], path_contracts: { "out/result.json": { action: "create", parent_existed: true } },
      initial_source_graph_request: { mode: "focus", query: "model" },
      initial_source_graph_result: {
        ok: true,
        tool: "source_graph",
        mode: "focus",
        workflow_stage: "orientation",
        content: "prefetched native graph",
      },
    },
    undefined,
    async (call) => { nativePrefetchCalls.push(call); return { ok: true }; },
  );
  assert.strictEqual(nativePrefetched, finalResponse);
  assert.strictEqual(nativePrefetchCalls.length, 0);
  assert.ok(String(nativePrefetchMessages[0][0].content).includes("INITIAL_SOURCE_GRAPH_RESULT"));
  assert.strictEqual(nativePrefetchOptions[0].toolMode, fakeVscode.LanguageModelChatToolMode.Required);
  assert.deepStrictEqual(
    internals.vscodeLmToolsForRequest(
      { request_kind: "code" }, true, true,
    ).map((tool) => tool.name),
    ["aiworkhub_manager_semantic_edit_stage"],
  );

  const editContract = {
    "src/app.py": { action: "edit", current_sha256: "a".repeat(64), line_count: 2, parent_existed: true },
  };
  const staleV2 = JSON.stringify({
    schema_id: internals.constants.VSCODE_LM_EDIT_RESPONSE_SCHEMA_V2,
    summary: "stale v2",
    edits: [{ path: "src/app.py", current_sha256: "b".repeat(64), replacements: [{ old: "before", new: "stale", expected_count: 1 }] }],
    creates: [],
  });
  const freshV2 = JSON.stringify({
    schema_id: internals.constants.VSCODE_LM_EDIT_RESPONSE_SCHEMA_V2,
    summary: "fresh v2",
    edits: [{ path: "src/app.py", current_sha256: "a".repeat(64), replacements: [{ old: "before", new: "fresh", expected_count: 1 }] }],
    creates: [],
  });
  const v2HashTurns = [staleV2, freshV2];
  const v2HashMessages = [];
  const v2HashModel = {
    capabilities: { toolCalling: true },
    sendRequest: async (messages) => {
      v2HashMessages.push(JSON.stringify(messages));
      const value = v2HashTurns.shift();
      return { stream: (async function* stream() { yield { value }; }()) };
    },
  };
  const v2HashResult = await internals.runVscodeLmAgent(
    v2HashModel,
    {
      requestId: "7".repeat(32),
      prompt: "bounded hash retry",
      allowedWrites: ["src/app.py"],
      path_contracts: editContract,
      initial_source_graph_result: { ok: true, content: "prefetched graph" },
    },
    undefined,
    async () => { throw new Error("prefetched_source_graph_must_not_requery"); },
  );
  assert.strictEqual(v2HashResult, freshV2);
  assert.strictEqual(v2HashMessages.length, 2);
  assert.ok(v2HashMessages[1].includes("final_hash_stale:src/app.py"));

  let reviewTurn = 0;
  const nativeReviewSubmissionId = "c".repeat(64);
  const nativeReviewCalls = [];
  const nativeReviewOptions = [];
  const nativeReviewModel = {
    capabilities: { toolCalling: true },
    sendRequest: async (_messages, options) => {
      nativeReviewOptions.push(options);
      reviewTurn += 1;
      if (reviewTurn === 1) {
        return {
          stream: (async function* stream() {
            yield {
              callId: "review-submit-1",
              name: "aiworkhub_worker_quality_review_submit",
              input: { packet_sha256: "a".repeat(64), lens: "security", findings: [] },
            };
          }()),
        };
      }
      throw new Error("durable review submit must end without another provider turn");
    },
  };
  const nativeReview = await internals.runVscodeLmAgent(
    nativeReviewModel,
    {
      requestId: "8".repeat(32),
      request_kind: "quality_review",
      prompt: "bounded review",
      allowedWrites: [],
      path_contracts: {},
    },
    undefined,
    async (call) => {
      nativeReviewCalls.push(call);
      return { ok: true, durable: true, submission_id: nativeReviewSubmissionId };
    },
  );
  assert.deepStrictEqual(JSON.parse(nativeReview), {
    schema_id: internals.constants.VSCODE_LM_EDIT_RESPONSE_SCHEMA,
    summary: `quality review submitted:${nativeReviewSubmissionId}`,
    edits: [],
    creates: [],
  });
  assert.strictEqual(reviewTurn, 1);
  assert.strictEqual(nativeReviewCalls[0].name, "aiworkhub_worker_quality_review_submit");
  assert.strictEqual(nativeReviewOptions[0].toolMode, fakeVscode.LanguageModelChatToolMode.Required);
  assert.deepStrictEqual(
    nativeReviewOptions[0].tools.map((tool) => tool.name),
    ["aiworkhub_worker_source_graph_query", "aiworkhub_worker_quality_review_submit"],
  );

  let nativeProseOnlyTurns = 0;
  const nativeProseOnlyReview = {
    capabilities: { toolCalling: true },
    sendRequest: async () => {
      nativeProseOnlyTurns += 1;
      return {
        stream: (async function* stream() {
          yield { value: finalResponse };
        }()),
      };
    },
  };
  await assert.rejects(
    internals.runVscodeLmAgent(
      nativeProseOnlyReview,
      {
        requestId: "9".repeat(32),
        request_kind: "quality_review",
        prompt: "bounded review",
        allowedWrites: [],
        path_contracts: {},
      },
      undefined,
      async () => ({ ok: true }),
    ),
    /vscode_lm_quality_review_submit_required/,
  );
  assert.strictEqual(nativeProseOnlyTurns, 1);

  let boundedTurns = 0;
  const boundedOptions = [];
  const loopingModel = {
    capabilities: { toolCalling: true },
    sendRequest: async (_messages, options) => {
      boundedOptions.push(options);
      boundedTurns += 1;
      if (!Object.prototype.hasOwnProperty.call(options, "tools")) {
        return { stream: (async function* stream() { yield { value: finalResponse }; }()) };
      }
      const lastMessage = _messages[_messages.length - 1];
      const lastUserText = lastMessage && lastMessage.role === "user" &&
        typeof lastMessage.content === "string" ? lastMessage.content : "";
      if (lastUserText.includes("The bounded discovery phase is complete")) {
        return {
          stream: (async function* stream() {
            yield {
              callId: `stage-${boundedTurns}`,
              name: "aiworkhub_manager_semantic_edit_stage",
              input: { operation: "create", file_path: "out/result.json", content: "{}\n" },
            };
          }()),
        };
      }
      return {
        stream: (async function* stream() {
          yield {
            callId: `loop-${boundedTurns}`,
            name: "aiworkhub_manager_source_graph_query",
            input: { mode: "focus", query: `model-${boundedTurns}` },
          };
        }()),
      };
    },
  };
  const forcedFinal = await internals.runVscodeLmAgent(
    loopingModel,
    {
      requestId: "b".repeat(32),
      prompt: "bounded",
      allowedWrites: ["out/result.json"],
      path_contracts: {
        "out/result.json": {
          action: "create",
          current_sha256: "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
          line_count: 0,
          parent_existed: false,
        },
      },
    },
    undefined,
    async () => ({ ok: true, content: "graph" }),
  );
  assert.deepStrictEqual(JSON.parse(forcedFinal), {
    schema_id: internals.constants.VSCODE_LM_EDIT_RESPONSE_SCHEMA,
    summary: "Applied validated staged semantic edits.",
    edits: [],
    creates: [{ path: "out/result.json", content: "{}\n" }],
  });
  assert.strictEqual(boundedTurns, 14);
  const boundedStageNames = boundedOptions[13].tools.map((tool) => tool.name);
  assert.deepStrictEqual(boundedStageNames, ["aiworkhub_manager_semantic_edit_stage"]);
  assert.strictEqual(
    boundedOptions[13].toolMode,
    fakeVscode.LanguageModelChatToolMode.Required,
  );

  let emptyTurns = 0;
  const emptyOptions = [];
  const emptyLoopModel = {
    capabilities: { toolCalling: true },
    sendRequest: async (_messages, options) => {
      emptyOptions.push(options);
      emptyTurns += 1;
      if (emptyTurns === 1) {
        return {
          stream: (async function* stream() {
            yield { callId: "source", name: "aiworkhub_manager_source_graph_query", input: { mode: "focus", query: "model" } };
          }()),
        };
      }
      const lastMessage = _messages[_messages.length - 1];
      const lastUserText = lastMessage && lastMessage.role === "user" &&
        typeof lastMessage.content === "string" ? lastMessage.content : "";
      if (lastUserText.includes("The bounded discovery phase is complete")) {
        return {
          stream: (async function* stream() {
            yield {
              callId: "stage",
              name: "aiworkhub_manager_semantic_edit_stage",
              input: {
                operation: "create",
                file_path: "out/result.json",
                content: "{}\n",
              },
            };
          }()),
        };
      }
      if (!Object.prototype.hasOwnProperty.call(options, "tools")) {
        return { stream: (async function* stream() { yield { value: finalResponse }; }()) };
      }
      return { stream: (async function* stream() {})() };
    },
  };
  const emptyForcedFinal = await internals.runVscodeLmAgent(
    emptyLoopModel,
    {
      requestId: "c".repeat(32),
      prompt: "bounded",
      allowedWrites: ["out/result.json"],
      path_contracts: {
        "out/result.json": {
          action: "create",
          current_sha256: "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
          line_count: 0,
          parent_existed: false,
        },
      },
    },
    undefined,
    async () => ({ ok: true, content: "graph" }),
  );
  assert.deepStrictEqual(JSON.parse(emptyForcedFinal), {
    schema_id: internals.constants.VSCODE_LM_EDIT_RESPONSE_SCHEMA,
    summary: "Applied validated staged semantic edits.",
    edits: [],
    creates: [{ path: "out/result.json", content: "{}\n" }],
  });
  assert.strictEqual(emptyTurns, 14);
  const emptyStageNames = emptyOptions[13].tools.map((tool) => tool.name);
  assert.deepStrictEqual(emptyStageNames, ["aiworkhub_manager_semantic_edit_stage"]);
  assert.strictEqual(
    emptyOptions[13].toolMode,
    fakeVscode.LanguageModelChatToolMode.Required,
  );

  // During forced staging only the offline stage tool is advertised; prior
  // assistant/tool-result history remains valid independently of advertisement.
  let historyCompatTurns = 0;
  const historyCompatModel = {
    capabilities: { toolCalling: true },
    sendRequest: async (_messages, options) => {
      historyCompatTurns += 1;
      if (!Object.prototype.hasOwnProperty.call(options, "tools")) {
        return { stream: (async function* stream() { yield { value: finalResponse }; }()) };
      }
      const lastMessage = _messages[_messages.length - 1];
      const lastUserText = lastMessage && lastMessage.role === "user" &&
        typeof lastMessage.content === "string" ? lastMessage.content : "";
      if (lastUserText.includes("The bounded discovery phase is complete")) {
        const availableNames = options.tools.map((tool) => tool.name);
        if (availableNames.length !== 1 ||
            availableNames[0] !== "aiworkhub_manager_semantic_edit_stage") {
          throw new Error("forced_stage_unexpected_tool_set");
        }
        return {
          stream: (async function* stream() {
            yield {
              callId: "stage-compat",
              name: "aiworkhub_manager_semantic_edit_stage",
              input: { operation: "create", file_path: "out/result.json", content: "{}\n" },
            };
          }()),
        };
      }
      return {
        stream: (async function* stream() {
          yield {
            callId: `history-${historyCompatTurns}`,
            name: "aiworkhub_manager_source_graph_query",
            input: { mode: "focus", query: `model-${historyCompatTurns}` },
          };
        }()),
      };
    },
  };
  const historyCompatResult = await internals.runVscodeLmAgent(
    historyCompatModel,
    {
      requestId: "d".repeat(32),
      prompt: "bounded",
      allowedWrites: ["out/result.json"],
      path_contracts: {
        "out/result.json": {
          action: "create",
          current_sha256: "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
          line_count: 0,
          parent_existed: false,
        },
      },
    },
    undefined,
    async () => ({ ok: true, content: "graph" }),
  );
  assert.deepStrictEqual(JSON.parse(historyCompatResult), {
    schema_id: internals.constants.VSCODE_LM_EDIT_RESPONSE_SCHEMA,
    summary: "Applied validated staged semantic edits.",
    edits: [],
    creates: [{ path: "out/result.json", content: "{}\n" }],
  });

  // NF988: after bounded discovery, the first wrong non-stage call receives a
  // call-ID-paired structured correction, never reaches MCP, and can recover by staging.
  let correctiveTurns = 0;
  let correctiveNonStageSent = false;
  let correctiveRetryMessages = null;
  const correctiveExecutedCalls = [];
  const correctiveModel = {
    capabilities: { toolCalling: true },
    sendRequest: async (_messages, options) => {
      correctiveTurns += 1;
      if (!Object.prototype.hasOwnProperty.call(options, "tools")) {
        return { stream: (async function* stream() { yield { value: finalResponse }; }()) };
      }
      const lastMessage = _messages[_messages.length - 1];
      const lastUserText = lastMessage && lastMessage.role === "user" &&
        typeof lastMessage.content === "string" ? lastMessage.content : "";
      const correctiveResultMessage = [..._messages].reverse().find(
        (message) => message && message.role === "user" && Array.isArray(message.content) &&
          message.content.some((part) => part.callId === "forbidden-non-stage"),
      );
      const correctiveToolResult = correctiveResultMessage
        ? correctiveResultMessage.content.find((part) => part.callId === "forbidden-non-stage")
        : null;
      const forcedStagePrompt = lastUserText.includes("The bounded discovery phase is complete")
        || lastUserText.includes("is still missing");
      if (correctiveNonStageSent && correctiveToolResult && forcedStagePrompt) {
        correctiveRetryMessages = _messages.slice();
        return {
          stream: (async function* stream() {
            yield {
              callId: "stage-after-correction",
              name: "aiworkhub_manager_semantic_edit_stage",
              input: { operation: "create", file_path: "out/result.json", content: "{}\n" },
            };
          }()),
        };
      }
      if (forcedStagePrompt) {
        correctiveNonStageSent = true;
        return {
          stream: (async function* stream() {
            yield {
              callId: "forbidden-non-stage",
              name: "aiworkhub_manager_source_graph_query",
              input: { mode: "focus", query: "forbidden-non-stage" },
            };
          }()),
        };
      }
      return {
        stream: (async function* stream() {
          yield {
            callId: `pre-${correctiveTurns}`,
            name: "aiworkhub_manager_source_graph_query",
            input: { mode: "focus", query: `model-${correctiveTurns}` },
          };
        }()),
      };
    },
  };
  const correctiveResult = await internals.runVscodeLmAgent(
    correctiveModel,
    {
      requestId: "e".repeat(32),
      prompt: "bounded",
      allowedWrites: ["out/result.json"],
      required_outputs: ["out/result.json"],
      path_contracts: {
        "out/result.json": {
          action: "create",
          current_sha256: "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
          line_count: 0,
          parent_existed: false,
        },
      },
    },
    undefined,
    async (call) => {
      correctiveExecutedCalls.push(call.name + ":" + (call.input && call.input.query || ""));
      return { ok: true, content: "graph" };
    },
  );
  assert.deepStrictEqual(JSON.parse(correctiveResult), {
    schema_id: internals.constants.VSCODE_LM_EDIT_RESPONSE_SCHEMA,
    summary: "Applied validated staged semantic edits.",
    edits: [],
    creates: [{ path: "out/result.json", content: "{}\n" }],
  });
  assert.strictEqual(correctiveTurns, 15);
  assert.ok(!correctiveExecutedCalls.some((entry) => entry.includes("forbidden-non-stage")));
  assert.ok(correctiveRetryMessages);
  const correctiveAssistantIndex = correctiveRetryMessages.findIndex(
    (message) => message.role === "assistant" && Array.isArray(message.content) &&
      message.content.some((part) => part.callId === "forbidden-non-stage"),
  );
  assert.ok(correctiveAssistantIndex >= 0);
  const correctiveUserMessage = correctiveRetryMessages[correctiveAssistantIndex + 1];
  const correctivePromptMessage = correctiveRetryMessages[correctiveAssistantIndex + 2];
  const pairedCorrection = correctiveUserMessage.content.find(
    (part) => part.callId === "forbidden-non-stage",
  );
  assert.ok(pairedCorrection);
  assert.deepStrictEqual(JSON.parse(pairedCorrection.content[0].value), {
    ok: false,
    error: "vscode_lm_semantic_edit_stage_required",
    corrective: true,
    allowed_tool: "aiworkhub_manager_semantic_edit_stage",
    next_missing_path: "out/result.json",
    next_missing_action: "create",
  });
  assert.strictEqual(correctivePromptMessage.role, "user");
  assert.ok(correctivePromptMessage.content.includes("is still missing"));
  assert.ok(correctivePromptMessage.content.includes("aiworkhub_manager_semantic_edit_stage"));

  // NF164: a repeated non-stage call fails structurally with
  // vscode_lm_semantic_edit_stage_required after one bounded corrective turn.
  let repeatedViolationTurns = 0;
  const repeatedViolationModel = {
    capabilities: { toolCalling: true },
    sendRequest: async (_messages, options) => {
      repeatedViolationTurns += 1;
      if (!Object.prototype.hasOwnProperty.call(options, "tools")) {
        return { stream: (async function* stream() { yield { value: finalResponse }; }()) };
      }
      const lastMessage = _messages[_messages.length - 1];
      const lastUserText = lastMessage && lastMessage.role === "user" &&
        typeof lastMessage.content === "string" ? lastMessage.content : "";
      if (lastUserText.includes("bounded semantic-edit stage") ||
          lastUserText.includes("The bounded discovery phase is complete")) {
        return {
          stream: (async function* stream() {
            yield {
              callId: `bad-${repeatedViolationTurns}`,
              name: "aiworkhub_manager_source_graph_query",
              input: { mode: "focus", query: "again-non-stage" },
            };
          }()),
        };
      }
      return {
        stream: (async function* stream() {
          yield {
            callId: `pre-${repeatedViolationTurns}`,
            name: "aiworkhub_manager_source_graph_query",
            input: { mode: "focus", query: `model-${repeatedViolationTurns}` },
          };
        }()),
      };
    },
  };
  await assert.rejects(
    internals.runVscodeLmAgent(
      repeatedViolationModel,
      {
        requestId: "f".repeat(32),
        prompt: "bounded",
        allowedWrites: ["out/result.json"],
        path_contracts: {
          "out/result.json": {
            action: "create",
            current_sha256: "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
            line_count: 0,
            parent_existed: false,
          },
        },
      },
      undefined,
      async () => ({ ok: true, content: "graph" }),
    ),
    /vscode_lm_semantic_edit_stage_required/,
  );

  // NF164: the exact stage tool is always handled offline; an MCP stub that
  // throws mcp_unavailable must never be invoked for it.
  let mcpUnavailableTurns = 0;
  const mcpUnavailableCalls = [];
  const mcpUnavailableModel = {
    capabilities: { toolCalling: true },
    sendRequest: async (_messages, options) => {
      mcpUnavailableTurns += 1;
      if (!Object.prototype.hasOwnProperty.call(options, "tools")) {
        return { stream: (async function* stream() { yield { value: finalResponse }; }()) };
      }
      const lastMessage = _messages[_messages.length - 1];
      const lastUserText = lastMessage && lastMessage.role === "user" &&
        typeof lastMessage.content === "string" ? lastMessage.content : "";
      if (lastUserText.includes("The bounded discovery phase is complete")) {
        return {
          stream: (async function* stream() {
            yield {
              callId: "stage-offline",
              name: "aiworkhub_manager_semantic_edit_stage",
              input: { operation: "create", file_path: "out/result.json", content: "{}\n" },
            };
          }()),
        };
      }
      return {
        stream: (async function* stream() {
          yield {
            callId: `sg-${mcpUnavailableTurns}`,
            name: "aiworkhub_manager_source_graph_query",
            input: { mode: "focus", query: `model-${mcpUnavailableTurns}` },
          };
        }()),
      };
    },
  };
  const mcpUnavailableResult = await internals.runVscodeLmAgent(
    mcpUnavailableModel,
    {
      requestId: "g".repeat(32),
      prompt: "bounded",
      allowedWrites: ["out/result.json"],
      path_contracts: {
        "out/result.json": {
          action: "create",
          current_sha256: "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
          line_count: 0,
          parent_existed: false,
        },
      },
    },
    undefined,
    async (call) => {
      mcpUnavailableCalls.push(call.name);
      if (call.name === "aiworkhub_manager_semantic_edit_stage") throw new Error("mcp_unavailable");
      return { ok: true, content: "graph" };
    },
  );
  assert.deepStrictEqual(JSON.parse(mcpUnavailableResult), {
    schema_id: internals.constants.VSCODE_LM_EDIT_RESPONSE_SCHEMA,
    summary: "Applied validated staged semantic edits.",
    edits: [],
    creates: [{ path: "out/result.json", content: "{}\n" }],
  });
  assert.ok(!mcpUnavailableCalls.some((name) => name === "aiworkhub_manager_semantic_edit_stage"));
}

const temp = fs.mkdtempSync(path.join(os.tmpdir(), "aiworkhub-glm-bridge-test-"));
try {
  const repo = path.join(temp, "repo");
  const requestId = "d".repeat(32);
  const workspacePath = path.join(temp, requestId, "worktree");
  const workspaceHome = path.join(temp, requestId, "home");
  fs.mkdirSync(repo);
  fs.mkdirSync(workspacePath, { recursive: true });
  fs.mkdirSync(workspaceHome);
  const repoInfo = { root: repo, repoId: `repo_${"a".repeat(32)}` };
  const validated = internals.validateVscodeLmRequest({
    schema_id: internals.constants.VSCODE_LM_REQUEST_SCHEMA,
    request_id: requestId,
    repo_id: repoInfo.repoId,
    repo_root: repo,
    workspace_path: workspacePath,
    workspace_home: workspaceHome,
    response_path: path.join(workspaceHome, ".aiworkhub_vscode_lm_response.json"),
    model: "glm-5.2",
    prompt: "bounded task",
    allowed_writes: ["out/*.json"],
    deadline: new Date(Date.now() + 60000).toISOString(),
  }, repoInfo);
  assert.strictEqual(validated.requestId, requestId);
  assert.strictEqual(validated.request_kind, "worker");
  assert.strictEqual(
    internals.validateVscodeLmRequest(
      { ...validated, request_kind: "quality_review" }, repoInfo,
    ).request_kind,
    "quality_review",
  );
  assert.throws(
    () => internals.validateVscodeLmRequest({ ...validated, request_kind: "other" }, repoInfo),
    /request_kind_invalid/,
  );
  assert.strictEqual(internals.validateVscodeLmRequest({ ...validated, model: "deepseek-v4-pro" }, repoInfo).model, "deepseek-v4-pro");
  assert.throws(() => internals.validateVscodeLmRequest({ ...validated, repo_id: `repo_${"b".repeat(32)}` }, repoInfo), /repo_id_mismatch/);
  assert.throws(() => internals.validateVscodeLmRequest({ ...validated, response_path: path.join(repo, "escape.json") }, repoInfo), /response_path_invalid/);
} finally {
  fs.rmSync(temp, { recursive: true, force: true });
}

// NF-2026-00168: strict fake-provider history validation — verify that corrective
// retry never leaves unmatched assistant tool-call parts in the provider history.
async function nf168ProviderHistoryValidation() {
  const finalResponse = JSON.stringify({
    schema_id: internals.constants.VSCODE_LM_EDIT_RESPONSE_SCHEMA,
    summary: "Applied validated staged semantic edits.",
    edits: [],
    creates: [{ path: "out/result.json", content: "{}\n" }],
  });

  // Track invokeCount for cross-role enforcement: manager request must not invoke
  // worker-prefixed tools, and vice versa.
  const invokeCalls = [];
  const invokeCountByRole = { manager: 0, worker: 0 };

  // Track the message history the fake model receives on the corrective retry turn.
  // Retain raw message arrays from the actual corrective forced-stage sendRequest
  // turn. Never reconstruct synthetic contentParts — the raw content is already
  // in provider-compatible format (VS Code LanguageModelChatMessage content arrays).
  let retryMessages = null;
  let forceStagedViolationTurns = 0;
  let nf168NonStageSent = false;
  const historyValidatorModel = {
    capabilities: { toolCalling: true },
    sendRequest: async (_messages, options) => {
      forceStagedViolationTurns += 1;
      if (!Object.prototype.hasOwnProperty.call(options, "tools")) {
        return { stream: (async function* stream() { yield { value: finalResponse }; }()) };
      }
      const lastMessage = _messages[_messages.length - 1];
      const lastUserText = lastMessage && lastMessage.role === "user" &&
        typeof lastMessage.content === "string" ? lastMessage.content : "";
      if (lastUserText.includes("The bounded discovery phase is complete")
          || lastUserText.includes("is still missing")) {
        if (nf168NonStageSent) {
          retryMessages = _messages.map((msg) => ({
            role: msg.role,
            content: msg.content,
          }));
          return {
            stream: (async function* stream() {
              yield {
                callId: "stage-after-nf168",
                name: "aiworkhub_manager_semantic_edit_stage",
                input: { operation: "create", file_path: "out/result.json", content: "{}\n" },
              };
            }()),
          };
        }
        nf168NonStageSent = true;
        return {
          stream: (async function* stream() {
            yield {
              callId: "forbidden-non-stage-nf168",
              name: "aiworkhub_manager_source_graph_query",
              input: { mode: "focus", query: "forbidden-non-stage" },
            };
          }()),
        };
      }
      return {
        stream: (async function* stream() {
          yield {
            callId: `pre-${forceStagedViolationTurns}`,
            name: "aiworkhub_manager_source_graph_query",
            input: { mode: "focus", query: `model-${forceStagedViolationTurns}` },
          };
        }()),
      };
    },
  };

  const nf168Result = await internals.runVscodeLmAgent(
    historyValidatorModel,
    {
      requestId: "h".repeat(32),
      request_kind: "manager",
      prompt: "bounded",
      allowedWrites: ["out/result.json"],
      path_contracts: {
        "out/result.json": {
          action: "create",
          current_sha256: "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
          line_count: 0,
          parent_existed: false,
        },
      },
    },
    undefined,
    async (call) => {
      invokeCalls.push({ name: call.name, input: call.input });
      if (call.name.startsWith("aiworkhub_worker_")) invokeCountByRole.worker += 1;
      if (call.name.startsWith("aiworkhub_manager_")) invokeCountByRole.manager += 1;
      return { ok: true, content: "graph" };
    },
  );
  assert.deepStrictEqual(JSON.parse(nf168Result), {
    schema_id: internals.constants.VSCODE_LM_EDIT_RESPONSE_SCHEMA,
    summary: "Applied validated staged semantic edits.",
    edits: [],
    creates: [{ path: "out/result.json", content: "{}\n" }],
  });
  assert.ok(retryMessages !== null, "corrective retry must have been triggered");

  // NF-2026-00168: invokeCount=0 cross-role. A manager request must never
  // invoke worker-prefixed tools.
  assert.strictEqual(invokeCountByRole.worker, 0,
    "manager request must have zero worker tool invocations");
  assert.ok(invokeCountByRole.manager > 0,
    "manager request must have invoked manager tools");

  // NF-2026-00168: directly validate raw message history with exact callId sets.
  // The raw content arrays are VS Code LanguageModelChatMessage parts — already
  // in provider-compatible format. Assistant content arrays contain tool-call
  // parts ({callId, name, input}) and text parts ({value}). User result content
  // arrays contain LanguageModelToolResultPart-compatible parts ({callId, content}).
  // Verify exact adjacent assistant callId ↔ user result callId set equality.
  let lastAssistantHadToolCalls = false;
  for (let i = 0; i < retryMessages.length; i += 1) {
    const msg = retryMessages[i];
    if (msg.role === "assistant" && Array.isArray(msg.content)) {
      const toolCallParts = msg.content.filter(
        (p) => typeof p === "object" && p !== null &&
          Object.prototype.hasOwnProperty.call(p, "callId") &&
          Object.prototype.hasOwnProperty.call(p, "name"),
      );
      if (toolCallParts.length > 0) {
        if (lastAssistantHadToolCalls) {
          assert.fail("consecutive assistant messages with tool-call parts — unmatched");
        }
        lastAssistantHadToolCalls = true;
        const next = retryMessages[i + 1];
        assert.ok(
          next && next.role === "user" && Array.isArray(next.content),
          `assistant[${i}] tool-calls must be followed by user with tool-result parts`,
        );
        const toolCallIds = new Set(toolCallParts.map((tc) => tc.callId));
        // Detect LanguageModelToolResultPart-compatible parts: must have
        // both callId (string) and content (not undefined).
        const resultParts = next.content.filter(
          (p) => p && typeof p.callId === "string" && p.content !== undefined,
        );
        const resultCallIds = new Set(resultParts.map((rp) => rp.callId));
        // NF-2026-00168: exact callId set equality — every tool-call must have
        // a matching LanguageModelToolResultPart-compatible result, and every
        // result must match a tool-call (no orphaned results).
        for (const cid of toolCallIds) {
          assert.ok(resultCallIds.has(cid),
            `assistant[${i}] callId=${cid}:unmatched — no result part in user[${i + 1}]`);
        }
        for (const cid of resultCallIds) {
          assert.ok(toolCallIds.has(cid),
            `user[${i + 1}] callId=${cid}:orphaned_result — no tool-call in assistant[${i}]`);
        }
        // NF-2026-00168: each result part must have concrete content (not undefined).
        for (const rp of resultParts) {
          assert.ok(rp.content !== undefined && rp.content !== null,
            `user[${i + 1}] callId=${rp.callId} result content must be concrete`);
        }
      } else {
        lastAssistantHadToolCalls = false;
      }
    } else if (msg.role === "user") {
      lastAssistantHadToolCalls = false;
    }
  }
  assert.strictEqual(lastAssistantHadToolCalls, false,
    "final assistant message must not have unmatched tool-call parts");

  // NF-2026-00168: direct validateProviderHistory call on the raw captured
  // message history. The raw messages are already in provider-compatible format
  // — no synthetic reconstruction needed.
  const unmatched = internals.validateProviderHistory(retryMessages);
  assert.deepStrictEqual(unmatched, [],
    `validateProviderHistory found unmatched parts: ${unmatched.join("; ")}`);
}

// NF-2026-00168: validateProviderHistory unit test — direct validation of
// the fake-provider history validator with known good and bad histories.
async function nf168ValidateProviderHistoryUnit() {
  const { validateProviderHistory } = internals;

  // Valid: empty history, no tool calls.
  assert.deepStrictEqual(validateProviderHistory([]), []);

  // Valid: assistant text-only message (no unmatched parts).
  assert.deepStrictEqual(validateProviderHistory([
    { role: "assistant", content: [{ value: "hello" }] },
    { role: "user", content: "reply" },
  ]), []);

  // Valid: assistant tool-call followed by user with matching callId + content
  // (LanguageModelToolResultPart-compatible) result part.
  assert.deepStrictEqual(validateProviderHistory([
    { role: "assistant", content: [{ callId: "abc", name: "test", input: {} }] },
    { role: "user", content: [{ callId: "abc", content: [{ type: "text", text: "ok" }] }] },
  ]), []);

  // Valid: consecutive assistants without tool-calls.
  assert.deepStrictEqual(validateProviderHistory([
    { role: "assistant", content: [{ value: "first" }] },
    { role: "user", content: "middle" },
    { role: "assistant", content: [{ value: "second" }] },
  ]), []);

  // Invalid: assistant tool-call with no subsequent user message.
  const noUser = validateProviderHistory([
    { role: "assistant", content: [{ callId: "orphan", name: "orphan", input: {} }] },
  ]);
  assert.strictEqual(noUser.length, 1);
  assert.ok(noUser[0].includes("no_user_result"), `expected no_user_result, got ${noUser[0]}`);

  // Invalid: assistant tool-call followed by non-user role.
  const badRole = validateProviderHistory([
    { role: "assistant", content: [{ callId: "abc", name: "t", input: {} }] },
    { role: "assistant", content: [{ value: "oops" }] },
  ]);
  assert.strictEqual(badRole.length, 1);
  assert.ok(badRole[0].includes("no_user_result"));

  // Invalid: assistant tool-call with user that has no matching callId.
  // NF-2026-00168: exact callId set equality — tool-call "abc" is unmatched
  // AND result "xyz" is orphaned, producing two errors.
  const unmatched = validateProviderHistory([
    { role: "assistant", content: [{ callId: "abc", name: "t", input: {} }] },
    { role: "user", content: [{ callId: "xyz", content: [{ type: "text", text: "ok" }] }] },
  ]);
  assert.strictEqual(unmatched.length, 2);
  assert.ok(unmatched.some((e) => e.includes("unmatched")), `expected unmatched, got ${unmatched.join(";")}`);

  // Invalid: user result part missing content (not LanguageModelToolResultPart-compatible).
  const missingContent = validateProviderHistory([
    { role: "assistant", content: [{ callId: "abc", name: "t", input: {} }] },
    { role: "user", content: [{ callId: "abc", name: "result", value: "ok" }] },
  ]);
  assert.strictEqual(missingContent.length, 1);
  assert.ok(missingContent[0].includes("unmatched"),
    `expected unmatched (no content), got ${missingContent[0]}`);

  // Invalid: standalone user result without preceding assistant — must fail.
  // NF-2026-00168: validateProviderHistory rejects orphan result-only histories.
  const orphanedResult = validateProviderHistory([
    { role: "user", content: [{ callId: "ghost", content: [{ type: "text", text: "??" }] }] },
  ]);
  assert.strictEqual(orphanedResult.length, 1);
  assert.ok(orphanedResult[0].includes("orphaned_no_tool_call"),
    `expected orphaned_no_tool_call, got ${orphanedResult[0]}`);
  // NF-2026-00168: third pass — orphan result part in a user message whose
  // immediately preceding assistant turn lacks the exact matching callId,
  // even when other valid call/result pairs exist in the same history.
  const orphanWithValid = validateProviderHistory([
    { role: "assistant", content: [{ callId: "callA", name: "good", input: {} }] },
    { role: "user", content: [{ callId: "callA", content: [{ type: "text", text: "ok" }] },
                              { callId: "callB", content: [{ type: "text", text: "orphan" }] }] },
  ]);
  assert.strictEqual(orphanWithValid.length, 1,
    `expected 1 orphaned_result, got ${JSON.stringify(orphanWithValid)}`);
  assert.ok(orphanWithValid[0].includes("orphaned_result"),
    `expected orphaned_result, got ${orphanWithValid[0]}`);
  // NF-2026-00168: result with non-assistant predecessor (e.g., system turns)
  // is flagged by the secondary pass (no tool-call exists anywhere).
  const orphanAfterSystem = validateProviderHistory([
    { role: "system", content: "boot" },
    { role: "user", content: [{ callId: "orphanSys", content: [{ type: "text", text: "?" }] }] },
  ]);
  assert.strictEqual(orphanAfterSystem.length, 1,
    `expected 1 orphaned_no_tool_call after system, got ${JSON.stringify(orphanAfterSystem)}`);
  assert.ok(orphanAfterSystem[0].includes("orphaned_no_tool_call"),
    `expected orphaned_no_tool_call, got ${orphanAfterSystem[0]}`);
  // Invalid: non-array messages.
  const bad = validateProviderHistory({});
  assert.deepStrictEqual(bad, ["messages_must_be_array"]);
}

// NF-2026-00169: worker Source Graph acknowledgement in both native and fallback
// text protocol paths. A worker-scoped source graph tool must trigger
// sourceGraphAcknowledged without accepting manager tools in worker authority.
async function nf169WorkerSourceGraphAck() {
  // Native protocol: worker source_graph_query tool call.
  const nativeFinal = JSON.stringify({
    schema_id: internals.constants.VSCODE_LM_EDIT_RESPONSE_SCHEMA,
    summary: "native worker sg",
    edits: [],
    creates: [{ path: "out/result.json", content: "{}\n" }],
  });
  let nativeWorkerSgTurns = 0;
  const workerSgModel = {
    capabilities: { toolCalling: true },
    sendRequest: async (_messages, options) => {
      nativeWorkerSgTurns += 1;
      if (!Object.prototype.hasOwnProperty.call(options, "tools")) {
        return { stream: (async function* stream() { yield { value: nativeFinal }; }()) };
      }
      const lastMessage = _messages[_messages.length - 1];
      const lastUserText = lastMessage && lastMessage.role === "user" &&
        typeof lastMessage.content === "string" ? lastMessage.content : "";
      if (lastUserText.includes("The bounded discovery phase is complete")) {
        return {
          stream: (async function* stream() {
            yield {
              callId: "stage-nf169",
              name: "aiworkhub_manager_semantic_edit_stage",
              input: { operation: "create", file_path: "out/result.json", content: "{}\n" },
            };
          }()),
        };
      }
      return {
        stream: (async function* stream() {
          yield {
            callId: `wsg-${nativeWorkerSgTurns}`,
            name: "aiworkhub_worker_source_graph_query",
            input: { mode: "focus", query: `worker-sg-${nativeWorkerSgTurns}` },
          };
        }()),
      };
    },
  };
  const workerNativeResult = await internals.runVscodeLmAgent(
    workerSgModel,
    {
      requestId: "i".repeat(32),
      request_kind: "worker",
      prompt: "bounded",
      allowedWrites: ["out/result.json"],
      path_contracts: {
        "out/result.json": {
          action: "create",
          current_sha256: "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
          line_count: 0,
          parent_existed: false,
        },
      },
    },
    undefined,
    async (call) => {
      // NF-2026-00169: invokeCount=0 cross-role. Worker must never invoke
      // manager-scoped tools; manager tools are rejected at the authority gate.
      assert.ok(
        call.name === "aiworkhub_worker_source_graph_query" ||
        call.name === "aiworkhub_manager_semantic_edit_stage",
        `worker invokeTool must only invoke worker or bridge tools, got: ${call.name}`,
      );
      assert.ok(
        !call.name.startsWith("aiworkhub_manager_") ||
        call.name === "aiworkhub_manager_semantic_edit_stage",
        `worker must not invoke manager-scoped tools: ${call.name}`,
      );
      return { ok: true, content: "graph" };
    },
  );
  assert.deepStrictEqual(JSON.parse(workerNativeResult), {
    schema_id: internals.constants.VSCODE_LM_EDIT_RESPONSE_SCHEMA,
    summary: "Applied validated staged semantic edits.",
    edits: [],
    creates: [{ path: "out/result.json", content: "{}\n" }],
  });

  // Text protocol fallback: worker source_graph_query in JSON envelope.
  const workerToolRequest = JSON.stringify({
    schema_id: internals.constants.VSCODE_LM_TOOL_REQUEST_SCHEMA,
    name: "aiworkhub_worker_source_graph_query",
    input: { mode: "focus", query: "worker-text", budget: 48 },
  });
  const textFinal = JSON.stringify({
    schema_id: internals.constants.VSCODE_LM_EDIT_RESPONSE_SCHEMA,
    summary: "text worker sg",
    edits: [],
    creates: [{ path: "out/result.json", content: "{}\n" }],
  });
  const textQueued = [workerToolRequest, textFinal];
  const workerTextCalls = [];
  const workerTextModel = {
    capabilities: { toolCalling: false },
    sendRequest: async () => ({
      stream: (async function* stream() { yield { value: textQueued.shift() }; }()),
    }),
  };
  const workerTextResult = await internals.runVscodeLmTextProtocol(
    workerTextModel,
    { prompt: "bounded", request_kind: "worker", allowedWrites: ["out/result.json"], path_contracts: { "out/result.json": { action: "create", parent_existed: true } } },
    undefined,
    async (call) => {
      workerTextCalls.push(call);
      return { ok: true, content: "graph" };
    },
  );
  assert.strictEqual(workerTextResult, textFinal);
  assert.strictEqual(workerTextCalls.length, 1);
  assert.strictEqual(workerTextCalls[0].name, "aiworkhub_worker_source_graph_query");

  // Contextless worker fallback: a worker request with NO initial source graph
  // context should still acknowledge the worker tool and not throw
  // source_graph_not_acknowledged.
  const contextlessFinal = JSON.stringify({
    schema_id: internals.constants.VSCODE_LM_EDIT_RESPONSE_SCHEMA,
    summary: "contextless fallback",
    edits: [],
    creates: [],
  });
  const contextlessCalls = [];
  const contextlessModel = {
    capabilities: { toolCalling: false },
    sendRequest: async () => ({
      stream: (async function* stream() {
        yield { value: JSON.stringify({
          schema_id: internals.constants.VSCODE_LM_TOOL_REQUEST_SCHEMA,
          name: "aiworkhub_worker_source_graph_query",
          input: { mode: "focus", query: "contextless", budget: 48 },
        }) };
        yield { value: contextlessFinal };
      }()),
    }),
  };
  const contextlessResult = await internals.runVscodeLmTextProtocol(
    contextlessModel,
    { prompt: "contextless worker", request_kind: "worker", allowedWrites: [] },
    undefined,
    async (call) => {
      contextlessCalls.push(call);
      return { ok: true, content: "graph" };
    },
  );
  assert.strictEqual(contextlessResult, contextlessFinal);
  assert.strictEqual(contextlessCalls.length, 1);
  assert.strictEqual(contextlessCalls[0].name, "aiworkhub_worker_source_graph_query");
}

async function nf383McpFirstCallReadinessChecks() {
  const requestId = "e".repeat(32);
  const durableReceipt = { ok: true, durable: true, content: "graph" };
  const finalResponse = JSON.stringify({
    schema_id: internals.constants.VSCODE_LM_EDIT_RESPONSE_SCHEMA,
    summary: "readiness",
    edits: [],
    creates: [],
  });
  const workerSg = "aiworkhub_worker_source_graph_query";
  const bindReady = () => internals.bindVscodeLmProviderBridgeForTest({
    mcpClient: { repositoryRoot: "/tmp/nf383-repo" },
    activeRepoIdentity: { root: "/tmp/nf383-repo" },
  });
  const collector = () => internals.createVscodeLmStagedEditCollector({
    allowedWrites: ["out/result.json"],
    path_contracts: {
      "out/result.json": {
        action: "create",
        current_sha256: "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
        line_count: 0,
        parent_existed: false,
      },
    },
  });
  const runProtocol = async (kind, toolName, input, invokeTool, requestKind = "worker", extra = {}) => {
    const request = {
      requestId,
      request_kind: requestKind,
      prompt: "readiness",
      allowedWrites: extra.allowedWrites || [],
      path_contracts: extra.path_contracts || {},
      initial_source_graph_request: extra.initial_source_graph_request,
      initial_source_graph_result: extra.initial_source_graph_result,
    };
    if (kind === "text") {
      const queued = [
        JSON.stringify({
          schema_id: internals.constants.VSCODE_LM_TOOL_REQUEST_SCHEMA,
          name: toolName,
          input,
        }),
        extra.finalResponse || finalResponse,
      ];
      const model = {
        capabilities: { toolCalling: false },
        sendRequest: async () => ({
          stream: (async function* stream() { yield { value: queued.shift() }; }()),
        }),
      };
      return internals.runVscodeLmTextProtocol(model, request, undefined, invokeTool);
    }
    let turn = 0;
    const model = {
      capabilities: { toolCalling: true },
      sendRequest: async () => {
        turn += 1;
        if (turn === 1) {
          return {
            stream: (async function* stream() {
              yield { callId: "nf383-1", name: toolName, input };
            }()),
          };
        }
        return {
          stream: (async function* stream() { yield { value: extra.finalResponse || finalResponse }; }()),
        };
      },
    };
    return internals.runVscodeLmAgent(model, request, undefined, invokeTool);
  };

  try {
    for (const kind of ["native", "text"]) {
      internals.resetVscodeLmWorkerSourceGraphReadinessForTest();
      internals.armVscodeLmProviderBridgeReadiness({ forceWaitForTest: true });
      internals.setVscodeLmWorkerSourceGraphReadyTimeoutMsForTest(200);
      const successCalls = [];
      const bindTimer = setTimeout(bindReady, 15);
      const successResult = await runProtocol(
        kind,
        workerSg,
        { mode: "focus", query: `nf383-${kind}-success` },
        async (call) => {
          successCalls.push(call.name);
          return durableReceipt;
        },
      );
      clearTimeout(bindTimer);
      assert.strictEqual(successResult, finalResponse);
      assert.deepStrictEqual(successCalls, [workerSg]);

      internals.resetVscodeLmWorkerSourceGraphReadinessForTest();
      internals.armVscodeLmProviderBridgeReadiness({ forceWaitForTest: true });
      internals.setVscodeLmWorkerSourceGraphReadyTimeoutMsForTest(50);
      const failCalls = [];
      const failStarted = Date.now();
      await assert.rejects(
        runProtocol(
          kind,
          workerSg,
          { mode: "focus", query: `nf383-${kind}-fail` },
          async (call) => {
            failCalls.push(call.name);
            return durableReceipt;
          },
        ),
        /vscode_lm_(mcp_unavailable|source_graph_not_acknowledged)/,
      );
      assert.deepStrictEqual(failCalls, []);
      assert.ok(Date.now() - failStarted >= 40);

      const laterCalls = [];
      const laterStarted = Date.now();
      await assert.rejects(
        internals.invokeVscodeLmProtocolTool(
          { name: workerSg, input: { mode: "focus", query: `nf383-${kind}-later` } },
          requestId,
          async (call) => {
            laterCalls.push(call.name);
            return durableReceipt;
          },
          collector(),
        ),
        /vscode_lm_mcp_unavailable/,
      );
      assert.deepStrictEqual(laterCalls, []);
      assert.ok(Date.now() - laterStarted < 40);

      internals.resetVscodeLmWorkerSourceGraphReadinessForTest();
      internals.armVscodeLmProviderBridgeReadiness({ forceWaitForTest: true });
      internals.setVscodeLmWorkerSourceGraphReadyTimeoutMsForTest(200);
      const writePrefetch = {
        initial_source_graph_request: { mode: "focus", query: `nf383-${kind}-prefetch` },
        initial_source_graph_result: { ok: true, content: "prefetched graph" },
      };
      for (const [toolName, requestKind, input, extra] of [
        ["aiworkhub_manager_source_graph_query", "manager", { mode: "focus", query: `nf383-${kind}-manager` }, {}],
        ["aiworkhub_worker_session_write_intent", "worker", { action: "upsert", content: "x", idempotency_key: "k", provenance: "test" }, writePrefetch],
      ]) {
        const exclusionCalls = [];
        const exclusionStarted = Date.now();
        await runProtocol(
          kind,
          toolName,
          input,
          async (call) => {
            exclusionCalls.push(call.name);
            return durableReceipt;
          },
          requestKind,
          extra,
        );
        assert.ok(Date.now() - exclusionStarted < 80, `${kind} ${toolName} waited for worker SG readiness`);
        assert.deepStrictEqual(exclusionCalls, [toolName]);
      }
      const stageCalls = [];
      const stageStarted = Date.now();
      await internals.invokeVscodeLmProtocolTool(
        {
          name: "aiworkhub_manager_semantic_edit_stage",
          input: { operation: "create", file_path: "out/result.json", content: "{}\n" },
        },
        requestId,
        async (call) => {
          stageCalls.push(call.name);
          return durableReceipt;
        },
        collector(),
      );
      assert.ok(Date.now() - stageStarted < 80, `${kind} stage waited for worker SG readiness`);
      assert.deepStrictEqual(stageCalls, []);
    }

    internals.resetVscodeLmWorkerSourceGraphReadinessForTest();
    internals.armVscodeLmProviderBridgeReadiness({ forceWaitForTest: true });
    internals.setVscodeLmWorkerSourceGraphReadyTimeoutMsForTest(50);
    await assert.rejects(
      internals.invokeVscodeLmProtocolTool(
        { name: workerSg, input: { mode: "focus", query: "nf383-direct-fail" } },
        requestId,
        async () => durableReceipt,
        collector(),
      ),
      /vscode_lm_mcp_unavailable/,
    );

    internals.resetVscodeLmWorkerSourceGraphReadinessForTest();
    let privateCalls = 0;
    internals.bindVscodeLmProviderBridgeForTest({
      mcpClient: {
        repositoryRoot: "/tmp/nf383-a",
        callTool: async () => {
          privateCalls += 1;
          return durableReceipt;
        },
      },
      activeRepoIdentity: { root: "/tmp/nf383-b" },
    });
    await assert.rejects(
      internals.invokeVscodeLmProtocolTool(
        { name: workerSg, input: { mode: "focus", query: "nf383-mismatch" } },
        requestId,
        internals.invokeVscodeLmPrivateTool,
        collector(),
      ),
      /vscode_lm_mcp_repo_mismatch/,
    );
    assert.strictEqual(privateCalls, 0);

    internals.resetVscodeLmWorkerSourceGraphReadinessForTest();
    const host = new internals.VscodeLmBridgeHost({});
    await host.start({ repoId: `repo_${"a".repeat(32)}`, root: "/tmp/nf383-host" });
    internals.armVscodeLmProviderBridgeReadiness({ forceWaitForTest: true });
    internals.setVscodeLmWorkerSourceGraphReadyTimeoutMsForTest(200);
    const hostCalls = [];
    const hostTimer = setTimeout(bindReady, 15);
    const hostResult = await internals.invokeVscodeLmProtocolTool(
      { name: workerSg, input: { mode: "focus", query: "nf383-host-arm" } },
      requestId,
      async (call) => {
        hostCalls.push(call.name);
        return durableReceipt;
      },
      collector(),
    );
    clearTimeout(hostTimer);
    host.stop();
    assert.deepStrictEqual(hostResult, durableReceipt);
    assert.deepStrictEqual(hostCalls, [workerSg]);
  } finally {
    internals.resetVscodeLmWorkerSourceGraphReadinessForTest();
  }
}

// NF-2026-00169: contextless worker native protocol regression test.
// A worker request with no initial source graph context (null prefetch)
// must correctly acknowledge the worker SG tool on the native path,
// without accepting manager tools in worker authority.
async function nf169ContextlessWorkerNative() {
  let nativeTurns = 0;
  let acknowledged = false;
  let wrongRoleSeen = false;
  const invokeCalls = [];
  const invokeCountByRole = { manager: 0, worker: 0 };
  const finalResponse = JSON.stringify({
    schema_id: internals.constants.VSCODE_LM_EDIT_RESPONSE_SCHEMA,
    summary: "contextless native ok",
    edits: [],
    creates: [],
  });
  const model = {
    capabilities: { toolCalling: true },
    sendRequest: async (_messages, options) => {
      nativeTurns += 1;
      if (!Object.prototype.hasOwnProperty.call(options, "tools")) {
        return { stream: (async function* stream() { yield { value: finalResponse }; }()) };
      }
      // Contextless worker: first turn with tools — acknowledge worker SG.
      acknowledged = true;
      return {
        stream: (async function* stream() {
          yield {
            callId: `ctxless-native-${nativeTurns}`,
            name: "aiworkhub_worker_source_graph_query",
            input: { mode: "focus", query: `contextless-native-${nativeTurns}`, budget: 48, workflow_stage: "orientation" },
          };
        }()),
      };
    },
  };
  // No initial_source_graph_result in request — truly contextless.
  // invokeTool is a mock that returns ok for any tool call.
  const result = await internals.runVscodeLmAgent(
    model,
    {
      requestId: "m".repeat(32),
      request_kind: "worker",
      prompt: "contextless worker native",
      allowedWrites: [],
      path_contracts: {},
    },
    undefined,
    async (call) => {
      invokeCalls.push({ name: call.name, input: call.input });
      if (call.name.startsWith("aiworkhub_worker_")) invokeCountByRole.worker += 1;
      if (call.name.startsWith("aiworkhub_manager_")) invokeCountByRole.manager += 1;
      // Acknowledge worker SG, reject manager SG (authority gate).
      if (call.name === "aiworkhub_worker_source_graph_query") {
        return { ok: true, content: "graph" };
      }
      if (call.name === "aiworkhub_manager_source_graph_query") {
        wrongRoleSeen = true;
        return { ok: false, error: "manager_sg_rejected_in_worker" };
      }
      return { ok: true, content: "done" };
    },
  );
  const parsed = JSON.parse(result);
  assert.strictEqual(parsed.summary, "contextless native ok");
  assert.ok(acknowledged, "worker SG tool must have been acknowledged on contextless native path");
  assert.strictEqual(wrongRoleSeen, false, "manager SG must not appear on contextless worker native path");
  assert.ok(invokeCalls.length > 0, "must have at least one tool invocation");
  assert.strictEqual(invokeCountByRole.manager, 0, "invokeCountByRole.manager must be 0 for worker request");
  assert.ok(invokeCountByRole.worker > 0, "invokeCountByRole.worker must be > 0 for worker request");
}

// NF-2026-00168: force-final callId pairing two-strikes test.
// First force-final violation gets one corrective retry; second violation
// must throw vscode_lm_finalization_tool_violation structurally.
async function nf168ForceFinalCallIdPairing() {
  let forceFinalTurns = 0;
  const invokeCountByRole = { manager: 0, worker: 0 };
  const finalResponse = JSON.stringify({
    schema_id: internals.constants.VSCODE_LM_EDIT_RESPONSE_SCHEMA,
    summary: "ok",
    edits: [],
    creates: [],
  });
  let correctiveTurnMessages = null;
  const violatorModel = {
    capabilities: { toolCalling: true },
    sendRequest: async (_messages, options) => {
      forceFinalTurns += 1;
      // Capture raw messages on the corrective-retry turn (when forceFinal is on).
      if (!Object.prototype.hasOwnProperty.call(options, "tools") && forceFinalTurns > 1) {
        correctiveTurnMessages = _messages.map((msg) => ({
          role: msg.role,
          content: msg.content,
        }));
      }
      // Always return tool calls — this triggers the force-final violation path
      // which produces tool_call_rejected protocolTrace entries.
      return {
        stream: (async function* stream() {
          yield {
            callId: `fv-${forceFinalTurns}`,
            name: "aiworkhub_worker_source_graph_query",
            input: { mode: "focus", query: `fv-sg-${forceFinalTurns}` },
          };
        }()),
      };
    },
  };
  try {
    await internals.runVscodeLmAgent(
      violatorModel,
      {
        requestId: "j".repeat(32),
        request_kind: "worker",
        prompt: "bounded finalization violator",
        allowedWrites: [],
        path_contracts: {},
      },
      undefined,
      async (call) => {
        if (call.name.startsWith("aiworkhub_manager_")) invokeCountByRole.manager += 1;
        if (call.name.startsWith("aiworkhub_worker_")) invokeCountByRole.worker += 1;
        return { ok: true, content: "graph" };
      },
    );
    assert.fail("expected vscode_lm_finalization_tool_violation");
  } catch (err) {
    assert.match(String(err.message || err), /vscode_lm_finalization_tool_violation/,
      "second force-final violation must throw");
    assert.ok(forceFinalTurns >= 2, "must have had at least one turn before corrective retry");
    assert.strictEqual(invokeCountByRole.manager, 0, "invokeCountByRole.manager must be 0 for worker requests");
    // NF-2026-00168: protocolTrace must capture exact rejectedCallIds.
    const traceEntries = err.protocolTrace || [];
    const rejectedEntries = traceEntries.filter((e) => e.outcome === "tool_call_rejected");
    assert.ok(rejectedEntries.length > 0,
      `must have at least one tool_call_rejected trace entry, got ${JSON.stringify(traceEntries)}`);
    const expectedRejectedIds = rejectedEntries.flatMap((e) => e.rejectedCallIds || []);
    assert.ok(expectedRejectedIds.length > 0,
      "rejectedCallIds must be nonempty");
    assert.deepStrictEqual(expectedRejectedIds, ["fv-14", "fv-15"],
      `exact rejectedCallIds must be ["fv-14","fv-15"], got ${JSON.stringify(expectedRejectedIds)}`);
    // NF-2026-00168: verify corrective retry turn history is provider-valid.
    assert.ok(correctiveTurnMessages !== null,
      "correctiveTurnMessages must be non-null");
    // Directly validate raw concrete result parts with exact callId+content
    // and both directions of adjacent assistant-call/user-result ID-set equality.
    for (let mi = 0; mi < correctiveTurnMessages.length; mi += 1) {
      const msg = correctiveTurnMessages[mi];
      if (msg.role === "assistant" && Array.isArray(msg.content)) {
        const tcParts = msg.content.filter(
          (p) => p && typeof p.callId === "string" && typeof p.name === "string",
        );
        if (tcParts.length > 0) {
          const next = correctiveTurnMessages[mi + 1];
          assert.ok(next && next.role === "user" && Array.isArray(next.content),
            `assistant[${mi}] tool-calls must be followed by user with result parts`);
          const tcIds = new Set(tcParts.map((tc) => tc.callId));
          const rpParts = next.content.filter(
            (p) => p && typeof p.callId === "string" && p.content !== undefined,
          );
          const rpIds = new Set(rpParts.map((rp) => rp.callId));
          assert.deepStrictEqual([...tcIds].sort(), [...rpIds].sort(),
            `assistant[${mi}]↔user[${mi + 1}] callId sets must match exactly`);
          for (const rp of rpParts) {
            assert.ok(rp.content !== undefined && rp.content !== null,
              `user[${mi + 1}] callId=${rp.callId} result content must be concrete`);
          }
        }
      }
    }
    const historyErrors = internals.validateProviderHistory(correctiveTurnMessages);
    assert.deepStrictEqual(historyErrors, [],
      `corrective retry history invalid: ${historyErrors.join("; ")}`);
  }
}

// NF-2026-00168: force-final text protocol two-strikes regression test.
// Verify text protocol force-final violation follows bounded two-strikes:
// first violation gets corrective retry, second throws structurally.
async function nf168ForceFinalTextProtocol() {
  let textTurns = 0;
  const invokeCountByRole = { manager: 0, worker: 0 };
  let correctiveTurnMessages = null;
  const finalResponse = JSON.stringify({
    schema_id: internals.constants.VSCODE_LM_EDIT_RESPONSE_SCHEMA,
    summary: "should not succeed",
    edits: [],
    creates: [],
  });
  // Model always returns tool requests (never finalizes) to trigger force-final.
  const toolName = "aiworkhub_worker_source_graph_query";
  const model = {
    capabilities: { toolCalling: false },
    sendRequest: async (_messages) => {
      textTurns += 1;
      if (textTurns > 1) {
        correctiveTurnMessages = _messages.map((msg) => ({
          role: msg.role,
          content: msg.content,
        }));
      }
      return {
        stream: (async function* stream() {
          yield { value: JSON.stringify({
            schema_id: internals.constants.VSCODE_LM_TOOL_REQUEST_SCHEMA,
            name: toolName,
            input: { mode: "focus", query: `fv-text-${textTurns}`, budget: 48 },
          }) };
        }()),
      };
    },
  };
  try {
    await internals.runVscodeLmTextProtocol(
      model,
      { prompt: "force final text violator", request_kind: "worker", allowedWrites: [] },
      undefined,
      async (call) => {
        if (call.name.startsWith("aiworkhub_manager_")) invokeCountByRole.manager += 1;
        if (call.name.startsWith("aiworkhub_worker_")) invokeCountByRole.worker += 1;
        return { ok: true, content: "graph" };
      },
    );
    assert.fail("text protocol force-final second violation must throw");
  } catch (err) {
    const msg = String(err.message || err);
    assert.match(msg, /vscode_lm_finalization_tool_violation/,
      "second force-final violation must throw in text protocol");
    assert.ok(textTurns >= 2, `must have at least 2 turns (had ${textTurns})`);
    assert.strictEqual(invokeCountByRole.manager, 0, "invokeCountByRole.manager must be 0 for worker text protocol");
    // NF-2026-00168: protocolTrace must capture exact rejectedTool name.
    const traceEntries = err.protocolTrace || [];
    const rejectedEntries = traceEntries.filter((e) => e.outcome === "tool_request_rejected");
    assert.ok(rejectedEntries.length > 0,
      `must have at least one tool_request_rejected trace entry, got ${JSON.stringify(traceEntries)}`);
    const expectedRejectedTools = rejectedEntries.map((e) => e.rejectedTool).filter(Boolean);
    assert.ok(expectedRejectedTools.length > 0,
      "rejectedTool must be nonempty");
    assert.deepStrictEqual(expectedRejectedTools,
      ["aiworkhub_worker_source_graph_query", "aiworkhub_worker_source_graph_query"],
      `exact rejectedTools must be ["aiworkhub_worker_source_graph_query","aiworkhub_worker_source_graph_query"], got ${JSON.stringify(expectedRejectedTools)}`);
    // NF-2026-00168: verify corrective retry turn history is provider-valid.
    assert.ok(correctiveTurnMessages !== null,
      "correctiveTurnMessages must be non-null");
    // Directly validate raw concrete result parts with exact callId+content
    // and both directions of adjacent assistant-call/user-result ID-set equality.
    for (let mi = 0; mi < correctiveTurnMessages.length; mi += 1) {
      const msg = correctiveTurnMessages[mi];
      if (msg.role === "assistant" && Array.isArray(msg.content)) {
        const tcParts = msg.content.filter(
          (p) => p && typeof p.callId === "string" && typeof p.name === "string",
        );
        if (tcParts.length > 0) {
          const next = correctiveTurnMessages[mi + 1];
          assert.ok(next && next.role === "user" && Array.isArray(next.content),
            `assistant[${mi}] tool-calls must be followed by user with result parts`);
          const tcIds = new Set(tcParts.map((tc) => tc.callId));
          const rpParts = next.content.filter(
            (p) => p && typeof p.callId === "string" && p.content !== undefined,
          );
          const rpIds = new Set(rpParts.map((rp) => rp.callId));
          assert.deepStrictEqual([...tcIds].sort(), [...rpIds].sort(),
            `assistant[${mi}]↔user[${mi + 1}] callId sets must match exactly`);
          for (const rp of rpParts) {
            assert.ok(rp.content !== undefined && rp.content !== null,
              `user[${mi + 1}] callId=${rp.callId} result content must be concrete`);
          }
        }
      }
    }
    const historyErrors = internals.validateProviderHistory(correctiveTurnMessages);
    assert.deepStrictEqual(historyErrors, [],
      `corrective retry history invalid: ${historyErrors.join("; ")}`);
  }
}

// NF-2026-00169: authority rejection — worker must not acknowledge manager SG,
// manager must not acknowledge worker SG, in both native and text protocol paths.
async function nf169AuthorityRejection() {
  const finalResponse = JSON.stringify({
    schema_id: internals.constants.VSCODE_LM_EDIT_RESPONSE_SCHEMA,
    summary: "should not reach",
    edits: [],
    creates: [],
  });
  // Native: worker request calling manager SG must fail with zero onToolTurn/invoke.
  // NF-2026-00169: use invocation counters, assert exactly zero.
  let nativeTurn = 0;
  let nativeOnToolTurns = 0;
  const nativeInvokeCalls = [];
  const nativeWrongRoleModel = {
    capabilities: { toolCalling: true },
    sendRequest: async (_messages, options) => {
      nativeTurn += 1;
      if (!Object.prototype.hasOwnProperty.call(options, "tools")) {
        return { stream: (async function* stream() { yield { value: finalResponse }; }()) };
      }
      return {
        stream: (async function* stream() {
          yield {
            callId: `wrong-${nativeTurn}`,
            name: "aiworkhub_manager_source_graph_query",
            input: { mode: "focus", query: `wrong-role-${nativeTurn}` },
          };
        }()),
      };
    },
  };
  try {
    await internals.runVscodeLmAgent(
      nativeWrongRoleModel,
      {
        requestId: "k".repeat(32),
        request_kind: "worker",
        prompt: "worker with manager SG",
        allowedWrites: [],
        path_contracts: {},
      },
      undefined,
      async (call) => { nativeInvokeCalls.push(call); return { ok: true, content: "graph" }; },
      (name, _state) => { nativeOnToolTurns += 1; },
    );
    assert.fail("worker must not acknowledge manager SG in native path");
  } catch (err) {
    // NF-2026-00169: authority gate rejects wrong-role calls before invocation.
    // Zero onToolTurn/invoke calls for the worker→manager SG path.
    assert.strictEqual(nativeOnToolTurns, 0,
      "worker→manager SG must produce zero onToolTurn calls");
    assert.strictEqual(nativeInvokeCalls.length, 0,
      "worker→manager SG must produce zero invokeTool calls");
    const msg = String(err.message || err);
    assert.ok(
      /vscode_lm_agent_turn_limit/.test(msg) || /source_graph_not_acknowledged/.test(msg) || /authority_gate/.test(msg),
      `worker native must reject manager SG, got: ${msg}`,
    );
  }
  // Text protocol: worker request with manager SG must also fail.
  const managerSgRequest = JSON.stringify({
    schema_id: internals.constants.VSCODE_LM_TOOL_REQUEST_SCHEMA,
    name: "aiworkhub_manager_source_graph_query",
    input: { mode: "focus", query: "manager-in-worker", budget: 48 },
  });
  const textQueued = [managerSgRequest, finalResponse];
  const wrongRoleTextInvokeCalls = [];
  const wrongRoleTextModel = {
    capabilities: { toolCalling: false },
    sendRequest: async () => ({
      stream: (async function* stream() { yield { value: textQueued.shift() }; }()),
    }),
  };
  try {
    await internals.runVscodeLmTextProtocol(
      wrongRoleTextModel,
      { prompt: "worker text wrong role", request_kind: "worker", allowedWrites: [] },
      undefined,
      async (call) => { wrongRoleTextInvokeCalls.push(call); return { ok: true, content: "graph" }; },
    );
    assert.fail("worker text must not acknowledge manager SG");
  } catch (err) {
    // NF-2026-00169: text protocol rejects wrong-role tools by name (not_allowed)
    // before invocation. Zero invokeTool calls for worker→manager SG in text path.
    assert.strictEqual(wrongRoleTextInvokeCalls.length, 0,
      "worker→manager SG text path must produce zero invokeTool calls");
    const msg = String(err.message || err);
    assert.ok(
      /source_graph_not_acknowledged/.test(msg) || /vscode_lm_tool_not_allowed/.test(msg),
      `worker text protocol must reject manager SG, got: ${msg}`,
    );
  }

  // Native: manager request calling worker SG must fail with zero onToolTurn/invoke.
  // NF-2026-00169: use invocation counters, assert exactly zero.
  let mgrNativeTurn = 0;
  let mgrOnToolTurns = 0;
  const mgrInvokeCalls = [];
  const mgrWrongRoleModel = {
    capabilities: { toolCalling: true },
    sendRequest: async (_messages, options) => {
      mgrNativeTurn += 1;
      if (!Object.prototype.hasOwnProperty.call(options, "tools")) {
        return { stream: (async function* stream() { yield { value: finalResponse }; }()) };
      }
      return {
        stream: (async function* stream() {
          yield {
            callId: `mgr-wrong-${mgrNativeTurn}`,
            name: "aiworkhub_worker_source_graph_query",
            input: { mode: "focus", query: `worker-in-manager-${mgrNativeTurn}` },
          };
        }()),
      };
    },
  };
  try {
    await internals.runVscodeLmAgent(
      mgrWrongRoleModel,
      {
        requestId: "l".repeat(32),
        request_kind: "manager",
        prompt: "manager with worker SG",
        allowedWrites: [],
        path_contracts: {},
      },
      undefined,
      async (call) => { mgrInvokeCalls.push(call); return { ok: true, content: "graph" }; },
      (name, _state) => { mgrOnToolTurns += 1; },
    );
    assert.fail("manager must not acknowledge worker SG in native path");
  } catch (err) {
    // NF-2026-00169: authority gate rejects wrong-role calls before invocation.
    // Zero onToolTurn/invoke calls for the manager→worker SG path.
    assert.strictEqual(mgrOnToolTurns, 0,
      "manager→worker SG must produce zero onToolTurn calls");
    assert.strictEqual(mgrInvokeCalls.length, 0,
      "manager→worker SG must produce zero invokeTool calls");
    const msg = String(err.message || err);
    assert.ok(
      /vscode_lm_agent_turn_limit/.test(msg) || /source_graph_not_acknowledged/.test(msg) || /authority_gate/.test(msg),
      `manager native must reject worker SG, got: ${msg}`,
    );
  }
}


async function nf202600229QualityReviewSubmitBoundaryChecks() {
  const reviewRequest = (requestId) => ({
    requestId,
    request_kind: "quality_review",
    prompt: "bounded review",
    allowedWrites: [],
    path_contracts: {},
  });
  const sgRequestText = (query) => JSON.stringify({
    schema_id: internals.constants.VSCODE_LM_TOOL_REQUEST_SCHEMA,
    name: "aiworkhub_worker_source_graph_query",
    input: { mode: "focus", query, workflow_stage: "review" },
  });
  const submitRequestText = () => JSON.stringify({
    schema_id: internals.constants.VSCODE_LM_TOOL_REQUEST_SCHEMA,
    name: "aiworkhub_worker_quality_review_submit",
    input: { packet_sha256: "e".repeat(64), lens: "correctness", findings: [] },
  });
  const sealedReview = (submissionId) => ({
    schema_id: internals.constants.VSCODE_LM_EDIT_RESPONSE_SCHEMA,
    summary: `quality review submitted:${submissionId}`,
    edits: [],
    creates: [],
  });
  const sgInput = (query) => ({ mode: "focus", query, workflow_stage: "review" });
  const submitInput = () => ({ packet_sha256: "e".repeat(64), lens: "correctness", findings: [] });

  // NF-2026-00229 (GLM text path): after three Source Graph work turns, one
  // more Source Graph request receives a single corrective, non-executing
  // result; the next authenticated submit succeeds exactly once.
  const textCalls = [];
  let textTurn = 0;
  const textModel = {
    capabilities: { toolCalling: false },
    sendRequest: async () => {
      textTurn += 1;
      const value = textTurn <= 4 ? sgRequestText(`review-${textTurn}`) : submitRequestText();
      return { stream: (async function* stream() { yield { value }; }()) };
    },
  };
  const textResult = await internals.runVscodeLmTextProtocol(
    textModel,
    reviewRequest("f".repeat(32)),
    undefined,
    async (call) => {
      textCalls.push(call.name);
      return call.name === "aiworkhub_worker_quality_review_submit"
        ? { ok: true, durable: true, submission_id: "a".repeat(64) }
        : { ok: true, content: "graph" };
    },
  );
  assert.deepStrictEqual(JSON.parse(textResult), sealedReview("a".repeat(64)));
  assert.deepStrictEqual(textCalls, [
    "aiworkhub_worker_source_graph_query",
    "aiworkhub_worker_source_graph_query",
    "aiworkhub_worker_source_graph_query",
    "aiworkhub_worker_quality_review_submit",
  ]);
  assert.strictEqual(textTurn, 5);

  // NF-2026-00229 (GLM text path): a repeated non-submit violation terminalizes
  // with bounded vscode_lm_quality_review_submit_required diagnostics.
  const repeatCalls = [];
  let repeatTurn = 0;
  const repeatModel = {
    capabilities: { toolCalling: false },
    sendRequest: async () => {
      repeatTurn += 1;
      const value = sgRequestText(`repeat-${repeatTurn}`);
      return { stream: (async function* stream() { yield { value }; }()) };
    },
  };
  await assert.rejects(
    internals.runVscodeLmTextProtocol(
      repeatModel,
      reviewRequest("g".repeat(32)),
      undefined,
      async (call) => { repeatCalls.push(call.name); return { ok: true, content: "graph" }; },
    ),
    /vscode_lm_quality_review_submit_required/,
  );
  assert.strictEqual(repeatTurn, 5);
  assert.deepStrictEqual(repeatCalls, [
    "aiworkhub_worker_source_graph_query",
    "aiworkhub_worker_source_graph_query",
    "aiworkhub_worker_source_graph_query",
  ]);

  // NF-2026-00229 (GLM native path): one corrective, non-executing tool turn
  // (paired by callId) followed by a sealed submit.
  const nativeCalls = [];
  let nativeTurn = 0;
  const nativeModel = {
    capabilities: { toolCalling: true },
    sendRequest: async () => {
      nativeTurn += 1;
      const part = nativeTurn <= 4
        ? { callId: `sg-${nativeTurn}`, name: "aiworkhub_worker_source_graph_query", input: sgInput(`review-${nativeTurn}`) }
        : { callId: "submit-final", name: "aiworkhub_worker_quality_review_submit", input: submitInput() };
      return { stream: (async function* stream() { yield part; }()) };
    },
  };
  const nativeResult = await internals.runVscodeLmAgent(
    nativeModel,
    reviewRequest("a".repeat(32)),
    undefined,
    async (call) => {
      nativeCalls.push(call.name);
      return call.name === "aiworkhub_worker_quality_review_submit"
        ? { ok: true, durable: true, submission_id: "b".repeat(64) }
        : { ok: true, content: "graph" };
    },
  );
  assert.deepStrictEqual(JSON.parse(nativeResult), sealedReview("b".repeat(64)));
  assert.deepStrictEqual(nativeCalls, [
    "aiworkhub_worker_source_graph_query",
    "aiworkhub_worker_source_graph_query",
    "aiworkhub_worker_source_graph_query",
    "aiworkhub_worker_quality_review_submit",
  ]);
  assert.strictEqual(nativeTurn, 5);

  // NF-2026-00229 (GLM native path): a repeated non-submit violation fails
  // truthfully with no infinite loop.
  const nativeRepeatCalls = [];
  let nativeRepeatTurn = 0;
  const nativeRepeatModel = {
    capabilities: { toolCalling: true },
    sendRequest: async () => {
      nativeRepeatTurn += 1;
      return {
        stream: (async function* stream() {
          yield { callId: `sg-${nativeRepeatTurn}`, name: "aiworkhub_worker_source_graph_query", input: sgInput(`review-${nativeRepeatTurn}`) };
        }()),
      };
    },
  };
  await assert.rejects(
    internals.runVscodeLmAgent(
      nativeRepeatModel,
      reviewRequest("b".repeat(32)),
      undefined,
      async (call) => { nativeRepeatCalls.push(call.name); return { ok: true, content: "graph" }; },
    ),
    /vscode_lm_quality_review_submit_required/,
  );
  assert.strictEqual(nativeRepeatTurn, 5);
  assert.deepStrictEqual(nativeRepeatCalls, [
    "aiworkhub_worker_source_graph_query",
    "aiworkhub_worker_source_graph_query",
    "aiworkhub_worker_source_graph_query",
  ]);

  // NF-2026-00229 (DeepSeek native path): the same phase truth holds on the
  // DeepSeek-compatible protocol route.
  const dsCalls = [];
  let dsTurn = 0;
  const dsModel = {
    ...deepseek,
    sendRequest: async () => {
      dsTurn += 1;
      const part = dsTurn <= 4
        ? { callId: `sg-${dsTurn}`, name: "aiworkhub_worker_source_graph_query", input: sgInput(`review-${dsTurn}`) }
        : { callId: "submit-final", name: "aiworkhub_worker_quality_review_submit", input: submitInput() };
      return { stream: (async function* stream() { yield part; }()) };
    },
  };
  const dsResult = await internals.runVscodeLmAgent(
    dsModel,
    reviewRequest("d".repeat(32)),
    undefined,
    async (call) => {
      dsCalls.push(call.name);
      return call.name === "aiworkhub_worker_quality_review_submit"
        ? { ok: true, durable: true, submission_id: "c".repeat(64) }
        : { ok: true, content: "graph" };
    },
  );
  assert.deepStrictEqual(JSON.parse(dsResult), sealedReview("c".repeat(64)));
  assert.deepStrictEqual(dsCalls, [
    "aiworkhub_worker_source_graph_query",
    "aiworkhub_worker_source_graph_query",
    "aiworkhub_worker_source_graph_query",
    "aiworkhub_worker_quality_review_submit",
  ]);
  assert.strictEqual(dsTurn, 5);

  // NF-2026-00229: a Source Graph mcp_unavailable result is recoverable tool
  // evidence, never terminalized and never turned into a candidate finding —
  // all three work turns fail with mcp_unavailable yet the review still seals.
  const mcpCalls = [];
  let mcpTurn = 0;
  const mcpModel = {
    capabilities: { toolCalling: true },
    sendRequest: async () => {
      mcpTurn += 1;
      const part = mcpTurn <= 3
        ? { callId: `sg-${mcpTurn}`, name: "aiworkhub_worker_source_graph_query", input: sgInput(`review-${mcpTurn}`) }
        : { callId: "submit-final", name: "aiworkhub_worker_quality_review_submit", input: submitInput() };
      return { stream: (async function* stream() { yield part; }()) };
    },
  };
  const mcpResult = await internals.runVscodeLmAgent(
    mcpModel,
    reviewRequest("e".repeat(32)),
    undefined,
    async (call) => {
      mcpCalls.push(call.name);
      if (call.name === "aiworkhub_worker_quality_review_submit") {
        return { ok: true, durable: true, submission_id: "d".repeat(64) };
      }
      throw new Error("mcp_unavailable");
    },
  );
  assert.deepStrictEqual(JSON.parse(mcpResult), sealedReview("d".repeat(64)));
  assert.deepStrictEqual(mcpCalls, [
    "aiworkhub_worker_source_graph_query",
    "aiworkhub_worker_source_graph_query",
    "aiworkhub_worker_source_graph_query",
    "aiworkhub_worker_quality_review_submit",
  ]);

  await assert.rejects(
    internals.invokeVscodeLmPrivateTool(
      { name: "aiworkhub_worker_quality_review_submit", input: submitInput() },
      "c".repeat(32),
    ),
    (err) => {
      const msg = String(err && err.message || err);
      assert.ok(!/mcp_unavailable/.test(msg), msg);
      assert.match(msg, /vscode_lm_quality_review_submit_runtime_unavailable/);
      return true;
    },
  );

  let forwardedSubmit = null;
  const submitIdentity = { root: "/tmp/nf723-submit", repoId: "repo_" + "4".repeat(32) };
  internals.bindVscodeLmProviderBridgeForTest({
    mcpClient: { repositoryRoot: submitIdentity.root, repositoryIdentity: submitIdentity },
    workerMcpClient: {
      repositoryRoot: submitIdentity.root, repositoryIdentity: submitIdentity,
      callTool: async (name, args) => {
        forwardedSubmit = { name, args };
        return { ok: true, durable: true, submission_id: "f".repeat(64) };
      },
    },
    activeRepoIdentity: submitIdentity,
  });
  const authenticated = await internals.invokeVscodeLmPrivateTool(
    { name: "aiworkhub_worker_quality_review_submit", input: submitInput() },
    "c".repeat(32),
    "pci_submit1",
  );
  assert.deepStrictEqual(authenticated, { ok: true, durable: true, submission_id: "f".repeat(64) });
  assert.strictEqual(forwardedSubmit.name, "aiworkhub_vscode_lm_worker_tool");
  assert.strictEqual(forwardedSubmit.args.tool_name, "aiworkhub_worker_quality_review_submit");
  assert.strictEqual(forwardedSubmit.args.request_id, "c".repeat(32));
  assert.strictEqual(forwardedSubmit.args.tool_input.provider_call_id, "pci_submit1");
  internals.resetVscodeLmWorkerSourceGraphReadinessForTest();

  const textFailCalls = [];
  let textFailTurn = 0;
  let textFailUser = "";
  const textFailModel = {
    capabilities: { toolCalling: false },
    sendRequest: async (messages) => {
      textFailTurn += 1;
      const last = messages[messages.length - 1];
      textFailUser = typeof last.content === "string" ? last.content : "";
      return { stream: (async function* stream() { yield { value: submitRequestText() }; }()) };
    },
  };
  await assert.rejects(
    internals.runVscodeLmTextProtocol(
      textFailModel,
      reviewRequest("1".repeat(32)),
      undefined,
      async (call) => {
        textFailCalls.push(call.name);
        throw new Error("mcp_unavailable");
      },
    ),
    (err) => {
      const msg = String(err && err.message || err);
      assert.match(msg, /vscode_lm_quality_review_submit_required/);
      assert.ok(!/vscode_lm_agent_turn_limit/.test(msg), msg);
      return true;
    },
  );
  assert.strictEqual(textFailTurn, 2);
  assert.deepStrictEqual(textFailCalls, [
    "aiworkhub_worker_quality_review_submit",
    "aiworkhub_worker_quality_review_submit",
  ]);
  assert.ok(textFailUser.includes("vscode_lm_quality_review_submit_runtime_unavailable"));
  assert.ok(!textFailUser.includes("mcp_unavailable"));

  const nativeFailCallIds = [];
  let nativeFailTurn = 0;
  const nativeFailModel = {
    capabilities: { toolCalling: true },
    sendRequest: async (messages) => {
      nativeFailTurn += 1;
      if (nativeFailTurn === 2) {
        const last = messages[messages.length - 1];
        const parts = Array.isArray(last.content) ? last.content : [];
        for (const part of parts) {
          if (part && typeof part.callId === "string") nativeFailCallIds.push(part.callId);
        }
      }
      return {
        stream: (async function* stream() {
          yield {
            callId: `submit-${nativeFailTurn}`,
            name: "aiworkhub_worker_quality_review_submit",
            input: submitInput(),
          };
        }()),
      };
    },
  };
  await assert.rejects(
    internals.runVscodeLmAgent(
      nativeFailModel,
      reviewRequest("2".repeat(32)),
      undefined,
      async () => { throw new Error("mcp_unavailable"); },
    ),
    (err) => {
      const msg = String(err && err.message || err);
      assert.match(msg, /vscode_lm_quality_review_submit_required/);
      assert.ok(!/vscode_lm_agent_turn_limit/.test(msg), msg);
      return true;
    },
  );
  assert.strictEqual(nativeFailTurn, 2);
  assert.deepStrictEqual(nativeFailCallIds, ["submit-1"]);

  let glmAttempt = 0;
  let glmTurn = 0;
  const glmModel = {
    capabilities: { toolCalling: false },
    sendRequest: async () => {
      glmTurn += 1;
      return { stream: (async function* stream() { yield { value: submitRequestText() }; }()) };
    },
  };
  await assert.rejects(
    internals.runVscodeLmTextProtocol(
      glmModel,
      reviewRequest("3".repeat(32)),
      undefined,
      async () => {
        glmAttempt += 1;
        return glmAttempt === 1
          ? { ok: false, reason: "quality_review_finding_invalid", corrections_remaining: 1, terminal: false }
          : { ok: false, reason: "quality_review_correction_retry_exhausted", corrections_remaining: 0, terminal: true };
      },
    ),
    /vscode_lm_quality_review_submit_required/,
  );
  assert.strictEqual(glmTurn, 2);
  assert.strictEqual(glmAttempt, 2);

  const kimiCalls = [];
  const kimiModel = {
    capabilities: { toolCalling: true },
    sendRequest: async () => ({
      stream: (async function* stream() {
        yield { callId: "submit-a", name: "aiworkhub_worker_quality_review_submit", input: submitInput() };
        yield { callId: "submit-b", name: "aiworkhub_worker_quality_review_submit", input: submitInput() };
      }()),
    }),
  };
  const kimiResult = await internals.runVscodeLmAgent(
    kimiModel,
    reviewRequest("4".repeat(32)),
    undefined,
    async (call) => {
      kimiCalls.push(call.name);
      if (kimiCalls.length === 1) throw new Error("mcp_unavailable");
      return { ok: true, durable: true, submission_id: "e".repeat(64) };
    },
  );
  assert.deepStrictEqual(JSON.parse(kimiResult), sealedReview("e".repeat(64)));
  assert.deepStrictEqual(kimiCalls, [
    "aiworkhub_worker_quality_review_submit",
    "aiworkhub_worker_quality_review_submit",
  ]);

  let nativeGlmAttempt = 0;
  let nativeGlmTurn = 0;
  const nativeGlmModel = {
    capabilities: { toolCalling: true },
    sendRequest: async () => {
      nativeGlmTurn += 1;
      return {
        stream: (async function* stream() {
          yield {
            callId: `glm-submit-${nativeGlmTurn}`,
            name: "aiworkhub_worker_quality_review_submit",
            input: submitInput(),
          };
        }()),
      };
    },
  };
  await assert.rejects(
    internals.runVscodeLmAgent(
      nativeGlmModel,
      reviewRequest("5".repeat(32)),
      undefined,
      async () => {
        nativeGlmAttempt += 1;
        return nativeGlmAttempt === 1
          ? { ok: false, reason: "quality_review_finding_invalid", corrections_remaining: 1, terminal: false }
          : { ok: false, reason: "quality_review_correction_retry_exhausted", corrections_remaining: 0, terminal: true };
      },
    ),
    (err) => {
      const msg = String(err && err.message || err);
      assert.match(msg, /vscode_lm_quality_review_submit_required/);
      assert.ok(!/vscode_lm_agent_turn_limit/.test(msg), msg);
      return true;
    },
  );
  assert.strictEqual(nativeGlmTurn, 2);
  assert.strictEqual(nativeGlmAttempt, 2);
}

async function nf968InvalidJsonOneCorrectionChecks() {
  const reviewRequest = (requestId) => ({
    requestId,
    request_kind: "quality_review",
    prompt: "bounded review",
    allowedWrites: [],
    path_contracts: {},
  });
  const submitRequestText = () => JSON.stringify({
    schema_id: internals.constants.VSCODE_LM_TOOL_REQUEST_SCHEMA,
    name: "aiworkhub_worker_quality_review_submit",
    input: { packet_sha256: "e".repeat(64), lens: "correctness", findings: [] },
  });
  const sealedReview = (submissionId) => ({
    schema_id: internals.constants.VSCODE_LM_EDIT_RESPONSE_SCHEMA,
    summary: `quality review submitted:${submissionId}`,
    edits: [],
    creates: [],
  });
  const lastUserText = (messages) => {
    const last = messages[messages.length - 1];
    return last && last.role === "user" && typeof last.content === "string" ? last.content : "";
  };
  const proseReply = (n) =>
    `I'm a read-only quality reviewer for the correctness lens. Let me analyze the candidate code, attempt ${n}.`;

  // NF-2026-00968: a prose-only reply with no JSON object at all gets one
  // corrective turn restating the same envelope text this phase already
  // uses below for a supported-transport violation; a valid submit on the
  // next turn then completes normally.
  let onceTurn = 0;
  let onceSecondMessages = null;
  const onceModel = {
    capabilities: { toolCalling: false },
    sendRequest: async (messages) => {
      onceTurn += 1;
      if (onceTurn === 1) {
        return { stream: (async function* stream() { yield { value: proseReply(1) }; }()) };
      }
      onceSecondMessages = messages;
      return { stream: (async function* stream() { yield { value: submitRequestText() }; }()) };
    },
  };
  const onceResult = await internals.runVscodeLmTextProtocol(
    onceModel,
    reviewRequest("j".repeat(32)),
    undefined,
    async (call) => (call.name === "aiworkhub_worker_quality_review_submit"
      ? { ok: true, durable: true, submission_id: "c".repeat(64) }
      : { ok: true, content: "graph" }),
  );
  assert.deepStrictEqual(JSON.parse(onceResult), sealedReview("c".repeat(64)));
  assert.strictEqual(onceTurn, 2);
  const correctiveText = lastUserText(onceSecondMessages);
  assert.ok(correctiveText.includes("not a supported transport envelope"));
  assert.ok(correctiveText.includes(internals.constants.VSCODE_LM_EDIT_RESPONSE_SCHEMA));
  assert.ok(correctiveText.includes(internals.constants.VSCODE_LM_TOOL_REQUEST_SCHEMA));

  // A second consecutive invalid-JSON reply still fails exactly as before:
  // one correction only, recorded in the turn trace, then the same
  // structured vscode_lm_quality_review_submit_required failure and preview.
  let twiceTurn = 0;
  const twiceModel = {
    capabilities: { toolCalling: false },
    sendRequest: async () => {
      twiceTurn += 1;
      const value = proseReply(twiceTurn);
      return { stream: (async function* stream() { yield { value }; }()) };
    },
  };
  let twiceError = null;
  try {
    await internals.runVscodeLmTextProtocol(
      twiceModel,
      reviewRequest("k".repeat(32)),
      undefined,
      async () => ({ ok: true, content: "graph" }),
    );
  } catch (err) {
    twiceError = err;
  }
  assert.ok(twiceError, "expected runVscodeLmTextProtocol to reject");
  assert.ok(/vscode_lm_quality_review_submit_required/.test(String(twiceError.message)));
  assert.ok(twiceError.protocolPreview && twiceError.protocolPreview.length > 0);
  assert.ok(Array.isArray(twiceError.protocolTrace));
  assert.strictEqual(
    twiceError.protocolTrace.filter((entry) => entry.outcome === "invalid_json_corrected").length,
    1,
  );
  assert.strictEqual(
    twiceError.protocolTrace.filter((entry) => entry.outcome === "vscode_lm_text_protocol_invalid_json").length,
    2,
  );
  assert.strictEqual(twiceTurn, 2);

  // Ambiguous JSON is a different failure than "no JSON object at all", and
  // this fix never touches the parser: two distinct final-shaped candidates
  // with no single winner still throw the unrelated ambiguous_json error.
  const ambiguousText = `First option ${JSON.stringify({
    schema_id: internals.constants.VSCODE_LM_EDIT_RESPONSE_SCHEMA,
    summary: "first candidate",
    edits: [],
    creates: [],
  })} or second option ${JSON.stringify({
    schema_id: internals.constants.VSCODE_LM_EDIT_RESPONSE_SCHEMA,
    summary: "second candidate",
    edits: [],
    creates: [],
  })}`;
  assert.throws(
    () => internals.parseVscodeLmJsonEnvelope(ambiguousText, { preferFinal: false }),
    /vscode_lm_text_protocol_ambiguous_json/,
  );
}

async function nf179ForcedStageRecoveryChecks() {
  // NF1303: exercise complete-create authorization through emulated dispatch.
  const createTool = "aiworkhub_manager_semantic_edit_stage";
  const createInput = { operation: "create", file_path: "out/large.json", content: "" };
  const inputBytes = input => Buffer.byteLength(JSON.stringify(input), "utf8");
  const createRequest = {
    requestId: "1303".repeat(8), request_kind: "worker", prompt: "complete create",
    allowedWrites: [createInput.file_path], required_outputs: [createInput.file_path],
    path_contracts: { [createInput.file_path]: { action: "create", line_count: 0,
      current_sha256: "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
      parent_existed: false } },
    initial_source_graph_request: { mode: "focus", query: "complete create" },
    initial_source_graph_result: { ok: true, content: "graph" },
  };
  const runCreate = async (input, override = {}) => {
    let turns = 0;
    const results = [];
    const calls = [];
    const model = { capabilities: { toolCalling: false }, sendRequest: async () => {
      turns += 1;
      const value = JSON.stringify({ schema_id: internals.constants.VSCODE_LM_TOOL_REQUEST_SCHEMA,
        name: createTool, input });
      return { stream: (async function* () { yield { value }; }()) };
    } };
    let value;
    let error;
    try {
      value = await internals.runVscodeLmAgent(model, { ...createRequest, ...override }, undefined,
        async call => { calls.push(call); throw new Error("unexpected external create"); },
        (_name, event) => { if (event.tool_result) results.push(event.tool_result); });
    } catch (cause) { error = cause; }
    return { value, error, turns, results, calls };
  };
  for (const measured of [16988, 19503]) {
    const input = { ...createInput, content: "x".repeat(measured - inputBytes(createInput)) };
    assert.strictEqual(inputBytes(input), measured);
    const run = await runCreate(input);
    assert.ifError(run.error);
    assert.strictEqual(JSON.parse(run.value).creates[0].content, input.content);
    assert.strictEqual(run.calls.length, 0, "create remains pending canonical acceptance");
  }
  const bound = 256 * 1024 - 1024;
  const unicode = { ...createInput, content: "é\n\"".repeat(5000) };
  unicode.content += "x".repeat(bound - inputBytes(unicode));
  assert.strictEqual(inputBytes(unicode), bound);
  const boundary = await runCreate(unicode);
  assert.ifError(boundary.error);
  assert.strictEqual(JSON.parse(boundary.value).creates[0].content, unicode.content);
  const tooLarge = await runCreate({ ...unicode, content: unicode.content + "é" });
  assert.ok(tooLarge.error);
  assert.strictEqual(tooLarge.turns, 2);
  assert.strictEqual(tooLarge.calls.length, 0);
  assert.ok(tooLarge.results.every(result => result.max_bytes === bound));
  const large = { ...createInput, content: "x".repeat(19000) };
  for (const input of [ { ...large, extra: true }, { ...large, operation: "unknown" },
      { ...large, operation: "replace_range", new: large.content },
      { ...large, file_path: "out/unallowed.json" } ]) {
    const run = await runCreate(input);
    assert.ok(run.error);
    assert.strictEqual(run.calls.length, 0);
    assert.ok(run.results.every(result => result.max_bytes === 16 * 1024));
  }
  const editContract = await runCreate(large, { path_contracts: {
    [createInput.file_path]: { action: "edit", current_sha256: "a".repeat(64), line_count: 1 } } });
  assert.ok(editContract.error);
  assert.strictEqual(editContract.calls.length, 0);
  assert.ok(editContract.results.every(result => result.max_bytes === 16 * 1024));
  const request = {
    requestId: "7".repeat(32),
    request_kind: "worker",
    prompt: "bounded NF179 stage recovery",
    allowedWrites: ["out/result.json"],
    path_contracts: {
      "out/result.json": {
        action: "create",
        current_sha256: "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
        line_count: 0,
        parent_existed: false,
      },
    },
    initial_source_graph_result: { ok: true, content: "prefetched graph" },
  };
  const toolRequest = (name, input) => JSON.stringify({
    schema_id: internals.constants.VSCODE_LM_TOOL_REQUEST_SCHEMA,
    name,
    input,
  });
  const lastUserText = (messages) => {
    const last = messages[messages.length - 1];
    return last && last.role === "user" && typeof last.content === "string" ? last.content : "";
  };

  const textRequest = {
    ...request,
    allowedWrites: ["out/first.json", "out/result.json"],
    required_outputs: ["out/first.json", "out/result.json"],
    path_contracts: {
      "out/first.json": {
        action: "create",
        current_sha256: "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
        line_count: 0,
        parent_existed: false,
      },
      ...request.path_contracts,
    },
  };
  let textTurns = 0;
  let textFirstStaged = false;
  let textNonStageSent = false;
  const textInvocations = [];
  const textModel = {
    capabilities: { toolCalling: false },
    sendRequest: async () => {
      textTurns += 1;
      let value;
      // NF-2026-01632: the first stage is progress, so forced staging begins only
      // after the stalled discovery window that follows it.
      if (!textFirstStaged && textTurns >= 2) {
        textFirstStaged = true;
        value = toolRequest("aiworkhub_manager_semantic_edit_stage", {
          operation: "create", file_path: "out/first.json", content: "{}\n",
        });
      } else if (textFirstStaged && textTurns <= internals.constants.VSCODE_LM_STALL_TURNS + 2) {
        value = toolRequest("aiworkhub_worker_source_graph_query", {
          mode: "focus",
          query: `work-${textTurns}`,
          workflow_stage: "implementation",
        });
      } else if (textFirstStaged && !textNonStageSent) {
        textNonStageSent = true;
        value = toolRequest("aiworkhub_worker_session_current_state", {
          mode: "focus",
          query: "forced-stage-corrective",
          workflow_stage: "implementation",
        });
      } else if (textFirstStaged) {
        value = toolRequest("aiworkhub_manager_semantic_edit_stage", {
          operation: "create", file_path: "out/result.json", content: "{}\n",
        });
      } else {
        value = toolRequest("aiworkhub_worker_source_graph_query", {
          mode: "focus",
          query: `work-${textTurns}`,
          workflow_stage: "implementation",
        });
      }
      return { stream: (async function* stream() { yield { value }; }()) };
    },
  };
  const textResult = await internals.runVscodeLmTextProtocol(
    textModel,
    textRequest,
    undefined,
    async (call) => {
      textInvocations.push(call);
      if (call.name === "aiworkhub_manager_semantic_edit_stage") throw new Error("mcp_unavailable");
      return { ok: true, content: "graph" };
    },
  );
  assert.ok(JSON.parse(textResult).creates.some((entry) => entry.path === "out/result.json"));
  assert.ok(!textInvocations.some((call) => call.name === "aiworkhub_worker_session_current_state"));
  assert.ok(!textInvocations.some((call) => call.input && call.input.query === "forced-stage-corrective"));

  let repeatedTurns = 0;
  const repeatedModel = {
    capabilities: { toolCalling: false },
    sendRequest: async () => {
      repeatedTurns += 1;
      return {
        stream: (async function* stream() {
          yield { value: toolRequest("aiworkhub_worker_source_graph_query", {
            mode: "focus", query: `repeat-${repeatedTurns}`, workflow_stage: "implementation",
          }) };
        }()),
      };
    },
  };
  // NF-2026-01179: this scenario is the pure discovery spin. A writable request
  // that stages nothing is never forced into a phase change, so before the
  // without-edit budget existed the only thing that could stop it was the agent
  // turn limit, which named the wrong cause. The scenario is unchanged and still
  // fails closed with the truthful outcome. NF-2026-01632: the acknowledging read
  // counts against the 16-call without-edit budget, which refuses the 17th read one
  // turn before the no-endgame stall watchdog would end the spin.
  await assert.rejects(
    internals.runVscodeLmTextProtocol(
      repeatedModel, request, undefined, async () => ({ ok: true, content: "graph" }),
    ),
    /vscode_lm_source_graph_no_progress/,
  );
  assert.strictEqual(repeatedTurns, internals.constants.VSCODE_LM_MAX_SOURCE_GRAPH_WITHOUT_EDIT + 1,
    `the repeated-discovery spin must stop at the without-edit budget (stopped at turn ${repeatedTurns})`);

  let nativeWrongNonStageSent = false;
  let nativeWrongTurn = 0;
  const nativeWrongStageModel = {
    capabilities: { toolCalling: true },
    sendRequest: async (messages, options) => {
      nativeWrongTurn += 1;
      const instruction = lastUserText(messages);
      if (!Object.prototype.hasOwnProperty.call(options, "tools")) {
        return { stream: (async function* stream() { yield { value: finalResponse }; }()) };
      }
      if (instruction.includes("bounded discovery phase") || instruction.includes("is still missing")) {
        if (nativeWrongNonStageSent) {
          return { stream: (async function* stream() {
            yield { callId: "nf179-native-stage", name: "aiworkhub_manager_semantic_edit_stage", input: { operation: "create", file_path: "out/result.json", content: "{}\n" } };
          }()) };
        }
        nativeWrongNonStageSent = true;
        return { stream: (async function* stream() {
          yield { callId: "nf179-native-wrong", name: "aiworkhub_worker_session_current_state", input: {} };
        }()) };
      }
      return { stream: (async function* stream() {
        yield { callId: "nf179-native-source", name: "aiworkhub_worker_source_graph_query", input: { mode: "focus", query: `work-${nativeWrongTurn}`, workflow_stage: "implementation" } };
      }()) };
    },
  };
  const nativeWrongCalls = [];
  const nativeWrongResult = await internals.runVscodeLmAgent(
    nativeWrongStageModel,
    request,
    undefined,
    async (call) => {
      nativeWrongCalls.push(call);
      if (call.name === "aiworkhub_manager_semantic_edit_stage") return { ok: true, content: "graph" };
      throw new Error("mcp_unavailable");
    },
  );
  assert.strictEqual(JSON.parse(nativeWrongResult).creates[0].path, "out/result.json");
  assert.ok(!nativeWrongCalls.some((call) => call.name === "aiworkhub_worker_session_current_state"));

  const nativeInvocations = [];
  const forcedToolSets = [];
  let nativeNonStageSent = false;
  const nativeModel = {
    capabilities: { toolCalling: true },
    sendRequest: async (messages, options) => {
      const instruction = lastUserText(messages);
      if ((instruction.includes("bounded discovery phase") || instruction.includes("is still missing"))
          && Array.isArray(options.tools)) {
        if (nativeNonStageSent) {
          return { stream: (async function* stream() {
            yield {
              callId: "nf179-stage",
              name: "aiworkhub_manager_semantic_edit_stage",
              input: { operation: "create", file_path: "out/result.json", content: "{}\n" },
            };
          }()) };
        }
        nativeNonStageSent = true;
        forcedToolSets.push(options.tools.map((tool) => tool.name));
        return { stream: (async function* stream() {
          yield {
            callId: "nf179-corrective",
            name: "aiworkhub_worker_source_graph_query",
            input: { mode: "focus", query: "forced-stage-corrective", workflow_stage: "implementation" },
          };
        }()) };
      }
      return { stream: (async function* stream() {
        yield {
          callId: `nf179-work-${nativeInvocations.length}`,
          name: "aiworkhub_worker_source_graph_query",
          input: { mode: "focus", query: `work-${nativeInvocations.length}`, workflow_stage: "implementation" },
        };
      }()) };
    },
  };
  const nativeResult = await internals.runVscodeLmAgent(
    nativeModel,
    request,
    undefined,
    async (call) => {
      nativeInvocations.push(call);
      if (call.name === "aiworkhub_manager_semantic_edit_stage") throw new Error("mcp_unavailable");
      return { ok: true, content: "graph" };
    },
  );
  assert.strictEqual(JSON.parse(nativeResult).creates[0].path, "out/result.json");
  assert.ok(forcedToolSets.length > 0);
  assert.ok(forcedToolSets.every((names) =>
    names.length === 1 && names[0] === "aiworkhub_manager_semantic_edit_stage"));
  assert.ok(!nativeInvocations.some((call) => call.name === "aiworkhub_manager_semantic_edit_stage"));
  assert.ok(!nativeInvocations.some((call) => call.input && call.input.query === "forced-stage-corrective"));
}

async function nf723StagedFinalizationCompletenessChecks() {
  const editPath = "src/existing.js";
  const createPath = "src/created.js";
  const editAnchors = { expected_first_line: "const existing = false;", expected_last_line: "const existing = false;" };
  const request = {
    requestId: "a".repeat(32),
    request_kind: "worker",
    prompt: "edit plus create",
    allowedWrites: ["src/*.js"],
    required_outputs: [editPath, createPath],
    path_contracts: {
      [editPath]: {
        action: "edit",
        current_sha256: "a".repeat(64),
        line_count: 2,
        parent_existed: true,
      },
      [createPath]: {
        action: "create",
        current_sha256: "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
        line_count: 0,
        parent_existed: false,
      },
    },
    initial_source_graph_result: { ok: true, content: "prefetched graph" },
  };
  const stageName = "aiworkhub_manager_semantic_edit_stage";
  const toolRequest = (name, input) => JSON.stringify({
    schema_id: internals.constants.VSCODE_LM_TOOL_REQUEST_SCHEMA,
    name,
    input,
  });
  const lastUserText = (messages) => {
    const last = messages[messages.length - 1];
    return last && last.role === "user" && typeof last.content === "string" ? last.content : "";
  };
  const collector = internals.createVscodeLmStagedEditCollector(request);
  const partial = await collector.stage({
    operation: "replace_range",
    file_path: editPath,
    start_line: 1,
    end_line: 1,
    ...editAnchors,
    new: "const edited = true;\n",
  });
  assert.strictEqual(partial.ok, true);
  assert.strictEqual(partial.next_missing_path, createPath);
  assert.strictEqual(partial.next_missing_action, "create");
  assert.ok(!Object.prototype.hasOwnProperty.call(partial, "content"));
  const created = await collector.stage({
    operation: "create",
    file_path: createPath,
    content: "module.exports = {};\n",
  });
  assert.strictEqual(created.ok, true);
  assert.strictEqual(created.next_missing_path, undefined);
  const finalized = collector.finalize("Applied validated staged semantic edits.");
  assert.strictEqual(finalized.ok, true);
  assert.strictEqual(finalized.__finalEnvelope.edits[0].path, editPath);
  assert.strictEqual(finalized.__finalEnvelope.creates[0].path, createPath);

  const runText = (model) => internals.runVscodeLmTextProtocol(model, request, undefined, nf1291MockEditor(request));
  const runNative = (model) => internals.runVscodeLmAgent(model, request, undefined, nf1291MockEditor(request));

  const textTurns = [];
  let textEditStaged = false;
  const textSuccess = {
    capabilities: { toolCalling: false },
    sendRequest: async (messages) => {
      const instruction = lastUserText(messages);
      textTurns.push(instruction);
      let value;
      if (instruction.includes("is still missing") && instruction.includes("operation create")) {
        value = toolRequest(stageName, {
          operation: "create", file_path: createPath, content: "module.exports = {};\n",
        });
      } else if (
        instruction.includes("is still missing")
        || instruction.includes("bounded discovery phase")
        || instruction.includes(`Only ${stageName}`)
      ) {
        textEditStaged = true;
        value = toolRequest(stageName, {
          operation: "replace_range",
          file_path: editPath,
          start_line: 1,
          end_line: 1,
          ...editAnchors,
          new: "const edited = true;\n",
        });
      } else {
        value = toolRequest("aiworkhub_worker_source_graph_query", {
          mode: "focus", query: "work", workflow_stage: "implementation",
        });
      }
      return { stream: (async function* stream() { yield { value }; }()) };
    },
  };
  const textResult = JSON.parse(await runText(textSuccess));
  assert.deepStrictEqual(textResult.edits, []);
  assert.strictEqual(textResult.creates[0].path, createPath);
  assert.ok(textEditStaged);
  const createInstructions = textTurns.filter((instruction) =>
    instruction.includes("is still missing") && instruction.includes("operation create"));
  assert.strictEqual(createInstructions.length, 1, "stage receipt must not be masked by a second bare instruction");
  const textAfterEdit = createInstructions[0];
  assert.match(textAfterEdit, /operation create/);
  const stagedReceipt = JSON.parse(textAfterEdit);
  assert.strictEqual(stagedReceipt.schema_id, "aiworkhub.vscode_lm.tool_result.v1");
  assert.strictEqual(stagedReceipt.name, stageName);
  assert.strictEqual(stagedReceipt.result.ok, true);
  assert.strictEqual(stagedReceipt.result.next_missing_path, createPath);
  assert.ok(!/Output ONLY one final /.test(textAfterEdit));
  assert.ok(!textTurns.some((instruction) => instruction.includes("The bounded tool/reasoning phase is complete")));

  // NF-2026-01632: the edit is progress, so forced staging begins only after the
  // stalled window that follows it. The edit receipt must still name the next
  // missing output, and forced staging must not mask the latest tool result with
  // a second bare instruction when it begins.
  let forcedTurn = 0;
  let forcedEditStaged = false;
  let forcedEditReceipt = "";
  let forcedCreateInput = "";
  const forcedTextModel = {
    capabilities: { toolCalling: false },
    sendRequest: async (messages) => {
      const instruction = lastUserText(messages);
      let value;
      if (!forcedEditStaged && forcedTurn >= 1) {
        forcedEditStaged = true;
        value = toolRequest(stageName, {
          operation: "replace_range", file_path: editPath,
          start_line: 1, end_line: 1, ...editAnchors, new: "const edited = true;\n",
        });
      } else if (forcedEditStaged && forcedTurn <= internals.constants.VSCODE_LM_STALL_TURNS) {
        if (!forcedEditReceipt) forcedEditReceipt = instruction;
        value = toolRequest("aiworkhub_worker_source_graph_query", {
          mode: "focus", query: `forced-${forcedTurn++}`, workflow_stage: "implementation",
        });
      } else if (forcedEditStaged) {
        forcedCreateInput = instruction;
        value = toolRequest(stageName, {
          operation: "create", file_path: createPath, content: "module.exports = {};\n",
        });
      } else {
        value = toolRequest("aiworkhub_worker_source_graph_query", {
          mode: "focus", query: `forced-${forcedTurn++}`, workflow_stage: "implementation",
        });
      }
      return { stream: (async function* stream() { yield { value }; }()) };
    },
  };
  const forcedResult = JSON.parse(await runText(forcedTextModel));
  assert.deepStrictEqual(forcedResult.edits, []);
  assert.strictEqual(forcedResult.creates[0].path, createPath);
  const forcedReceipt = JSON.parse(forcedEditReceipt);
  assert.strictEqual(forcedReceipt.schema_id, "aiworkhub.vscode_lm.tool_result.v1");
  assert.strictEqual(forcedReceipt.result.next_missing_path, createPath);
  const forcedCreateReceipt = JSON.parse(forcedCreateInput);
  assert.strictEqual(forcedCreateReceipt.schema_id, "aiworkhub.vscode_lm.tool_result.v1",
    "forced staging must not mask the latest tool result with a bare instruction");
  assert.ok(forcedCreateReceipt.instruction.includes(`Required output ${createPath} is still missing`));
  assert.ok(forcedCreateReceipt.instruction.includes("operation create"));

  let textRefuseTurns = 0;
  let textRefuseEditStaged = false;
  const textRefuse = {
    capabilities: { toolCalling: false },
    sendRequest: async (messages) => {
      const instruction = lastUserText(messages);
      let value;
      if (!textRefuseEditStaged && (
        instruction.includes("is still missing")
        || instruction.includes("bounded discovery phase")
        || instruction.includes(`Only ${stageName}`)
      )) {
        textRefuseEditStaged = true;
        textRefuseTurns += 1;
        value = toolRequest(stageName, {
          operation: "replace_range",
          file_path: editPath,
          start_line: 1,
          end_line: 1,
          ...editAnchors,
          new: "const edited = true;\n",
        });
      } else {
        textRefuseTurns += 1;
        value = toolRequest("aiworkhub_worker_source_graph_query", {
          mode: "focus", query: `refuse-${textRefuseTurns}`, workflow_stage: "implementation",
        });
      }
      return { stream: (async function* stream() { yield { value }; }()) };
    },
  };
  await assert.rejects(
    runText(textRefuse),
    (err) => {
      const msg = String(err && err.message || err);
      assert.match(msg, /vscode_lm_semantic_edit_stage_required/);
      assert.doesNotMatch(msg, /vscode_lm_finalization_limit/);
      assert.doesNotMatch(msg, /vscode_lm_agent_turn_limit/);
      return true;
    },
  );

  const nativeTurns = [];
  let nativeEditStaged = false;
  const nativeSuccess = {
    capabilities: { toolCalling: true },
    sendRequest: async (messages, options) => {
      const instruction = lastUserText(messages);
      const toolNames = Array.isArray(options.tools) ? options.tools.map((tool) => tool.name) : [];
      nativeTurns.push({
        hasTools: Object.prototype.hasOwnProperty.call(options, "tools"),
        toolNames,
        toolMode: options.toolMode,
        instruction,
      });
      if (toolNames.length === 1 && toolNames[0] === stageName) {
        if (!nativeEditStaged) {
          nativeEditStaged = true;
          return { stream: (async function* stream() {
            yield {
              callId: "nf723-edit",
              name: stageName,
              input: {
                operation: "replace_range",
                file_path: editPath,
                start_line: 1,
                end_line: 1,
                ...editAnchors,
                new: "const edited = true;\n",
              },
            };
          }()) };
        }
        return { stream: (async function* stream() {
          yield {
            callId: "nf723-create",
            name: stageName,
            input: { operation: "create", file_path: createPath, content: "module.exports = {};\n" },
          };
        }()) };
      }
      return { stream: (async function* stream() {
        yield {
          callId: `nf723-sg-${nativeTurns.length}`,
          name: "aiworkhub_worker_source_graph_query",
          input: { mode: "focus", query: `work-${nativeTurns.length}`, workflow_stage: "implementation" },
        };
      }()) };
    },
  };
  const nativeResult = JSON.parse(await runNative(nativeSuccess));
  assert.deepStrictEqual(nativeResult.edits, []);
  assert.strictEqual(nativeResult.creates[0].path, createPath);
  const nativeAfterEdit = nativeTurns.find((turn) =>
    turn.hasTools
    && turn.toolNames.length === 1
    && turn.toolNames[0] === stageName
    && nativeEditStaged
    && turn.instruction.includes(createPath));
  assert.ok(nativeAfterEdit, "native protocol must keep the stage tool after the required edit");
  assert.strictEqual(nativeAfterEdit.toolMode, fakeVscode.LanguageModelChatToolMode.Required);
  assert.match(nativeAfterEdit.instruction, /operation create/);
  assert.ok(nativeTurns.every((turn) => turn.hasTools));
  assert.strictEqual(nativeTurns[nativeTurns.length - 1].toolNames[0], stageName);

  let nativeRefuseTurns = 0;
  let nativeRefuseEditStaged = false;
  const nativeRefuse = {
    capabilities: { toolCalling: true },
    sendRequest: async (_messages, options) => {
      nativeRefuseTurns += 1;
      const toolNames = Array.isArray(options.tools) ? options.tools.map((tool) => tool.name) : [];
      if (toolNames.length === 1 && toolNames[0] === stageName && !nativeRefuseEditStaged) {
        nativeRefuseEditStaged = true;
        return { stream: (async function* stream() {
          yield {
            callId: "nf723-refuse-edit",
            name: stageName,
            input: {
              operation: "replace_range",
              file_path: editPath,
              start_line: 1,
              end_line: 1,
              ...editAnchors,
              new: "const edited = true;\n",
            },
          };
        }()) };
      }
      return { stream: (async function* stream() {
        yield {
          callId: `nf723-refuse-sg-${nativeRefuseTurns}`,
          name: "aiworkhub_worker_source_graph_query",
          input: { mode: "focus", query: `refuse-${nativeRefuseTurns}`, workflow_stage: "implementation" },
        };
      }()) };
    },
  };
  await assert.rejects(
    runNative(nativeRefuse),
    (err) => {
      const msg = String(err && err.message || err);
      assert.match(msg, /vscode_lm_semantic_edit_stage_required/);
      assert.doesNotMatch(msg, /vscode_lm_finalization_limit/);
      assert.doesNotMatch(msg, /vscode_lm_agent_turn_limit/);
      return true;
    },
  );

  let textEarlyCount = 0;
  let textEarlyEdit = false;
  const textEarly = {
    capabilities: { toolCalling: false },
    sendRequest: async (messages) => {
      textEarlyCount += 1;
      const instruction = lastUserText(messages);
      let value;
      if (instruction.includes("is still missing") && instruction.includes("operation create")) {
        value = toolRequest(stageName, {
          operation: "create", file_path: createPath, content: "module.exports = {};\n",
        });
      } else if (
        instruction.includes("is still missing")
        || instruction.includes("bounded discovery phase")
        || instruction.includes(`Only ${stageName}`)
      ) {
        textEarlyEdit = true;
        value = toolRequest(stageName, {
          operation: "replace_range",
          file_path: editPath,
          start_line: 1,
          end_line: 1,
          ...editAnchors,
          new: "const edited = true;\n",
        });
      } else {
        value = toolRequest("aiworkhub_worker_source_graph_query", {
          mode: "focus", query: "early", workflow_stage: "implementation",
        });
      }
      return { stream: (async function* stream() { yield { value }; }()) };
    },
  };
  const textEarlyResult = JSON.parse(await runText(textEarly));
  assert.deepStrictEqual(textEarlyResult.edits, []);
  assert.strictEqual(textEarlyResult.creates[0].path, createPath);
  assert.ok(textEarlyEdit);
  // NF-2026-01378: readiness finalizes after the first non-progress turn, not on the staging turn.
  assert.strictEqual(textEarlyCount, 4);

  let nativeEarlyCount = 0;
  const nativeEarly = {
    capabilities: { toolCalling: true },
    sendRequest: async () => {
      nativeEarlyCount += 1;
      if (nativeEarlyCount === 1) {
        return { stream: (async function* stream() {
          yield {
            callId: "nf723-early-edit",
            name: stageName,
            input: {
              operation: "replace_range",
              file_path: editPath,
              start_line: 1,
              end_line: 1,
              ...editAnchors,
              new: "const edited = true;\n",
            },
          };
        }()) };
      }
      return { stream: (async function* stream() {
        yield {
          callId: "nf723-early-create",
          name: stageName,
          input: { operation: "create", file_path: createPath, content: "module.exports = {};\n" },
        };
      }()) };
    },
  };
  const nativeEarlyResult = JSON.parse(await runNative(nativeEarly));
  assert.deepStrictEqual(nativeEarlyResult.edits, []);
  assert.strictEqual(nativeEarlyResult.creates[0].path, createPath);
  assert.strictEqual(nativeEarlyCount, 3); // NF-2026-01378: the replayed create is the stall turn.

  let textProgressTurns = 0;
  let textProgressEdit = false;
  let textProgressCreate = false;
  let textProgressRefusedCreate = false;
  let textProgressCreateCorrection = "";
  const textProgress = {
    capabilities: { toolCalling: false },
    sendRequest: async (messages) => {
      textProgressTurns += 1;
      const instruction = lastUserText(messages);
      let value;
      // NF-2026-01632: the edit is progress, so forced staging begins only after
      // the stalled window that follows it.
      if (!textProgressEdit && textProgressTurns >= 2) {
        textProgressEdit = true;
        value = toolRequest(stageName, {
          operation: "replace_range",
          file_path: editPath,
          start_line: 1,
          end_line: 1,
          ...editAnchors,
          new: "const edited = true;\n",
        });
      } else if (textProgressEdit && textProgressTurns <= internals.constants.VSCODE_LM_STALL_TURNS + 2) {
        value = toolRequest("aiworkhub_worker_source_graph_query", {
          mode: "focus", query: `progress-${textProgressTurns}`, workflow_stage: "implementation",
        });
      } else if (textProgressEdit && !textProgressRefusedCreate) {
        textProgressRefusedCreate = true;
        value = toolRequest("aiworkhub_worker_source_graph_query", {
          mode: "focus", query: "refuse-create", workflow_stage: "implementation",
        });
      } else if (textProgressEdit) {
        textProgressCreate = true;
        textProgressCreateCorrection = instruction;
        value = toolRequest(stageName, {
          operation: "create", file_path: createPath, content: "module.exports = {};\n",
        });
      } else {
        value = toolRequest("aiworkhub_worker_source_graph_query", {
          mode: "focus", query: `progress-${textProgressTurns}`, workflow_stage: "implementation",
        });
      }
      return { stream: (async function* stream() { yield { value }; }()) };
    },
  };
  const textProgressResult = JSON.parse(await runText(textProgress));
  assert.deepStrictEqual(textProgressResult.edits, []);
  assert.strictEqual(textProgressResult.creates[0].path, createPath);
  assert.ok(textProgressEdit);
  assert.ok(textProgressRefusedCreate && textProgressCreate);
  assert.deepStrictEqual(JSON.parse(textProgressCreateCorrection), {
    schema_id: internals.constants.VSCODE_LM_TOOL_RESULT_SCHEMA,
    name: "aiworkhub_worker_source_graph_query",
    result: {
      ok: false,
      error: "vscode_lm_semantic_edit_stage_required",
      corrective: true,
      allowed_tool: "aiworkhub_manager_semantic_edit_stage",
      next_missing_path: createPath,
      next_missing_action: "create",
    },
    instruction: `Required output ${createPath} is still missing. Do not emit a final edit envelope. ` +
      `Output ONLY one ${internals.constants.VSCODE_LM_TOOL_REQUEST_SCHEMA} request for ${stageName} ` +
      `with operation create (action v3_create) for ${createPath}. If you must first see the exact current ` +
      `content of a file this task may write, you may instead request one read-only Source Graph lookup with ` +
      `mode "file" and query and target both set to that exact path; such reads are strictly limited.`,
  });

  let nativeProgressTurns = 0;
  let nativeProgressEdit = false;
  let nativeProgressCreate = false;
  let nativeProgressRefusedEdit = false;
  let nativeProgressRefusedCreate = false;
  let nativeProgressEditCorrection = "";
  let nativeProgressCreateCorrection = "";
  const nativeProgress = {
    capabilities: { toolCalling: true },
    sendRequest: async (messages, options) => {
      nativeProgressTurns += 1;
      const instruction = lastUserText(messages);
      const toolNames = Array.isArray(options.tools) ? options.tools.map((tool) => tool.name) : [];
      const stageOnly = toolNames.length === 1 && toolNames[0] === stageName;
      if (stageOnly && !nativeProgressEdit) {
        if (!nativeProgressRefusedEdit) {
          nativeProgressRefusedEdit = true;
          return { stream: (async function* stream() {
            yield {
              callId: `nf723-progress-refuse-edit-${nativeProgressTurns}`,
              name: "aiworkhub_worker_source_graph_query",
              input: { mode: "focus", query: "refuse-edit", workflow_stage: "implementation" },
            };
          }()) };
        }
        nativeProgressEdit = true;
        nativeProgressEditCorrection = instruction;
        return { stream: (async function* stream() {
          yield {
            callId: "nf723-progress-edit",
            name: stageName,
            input: {
              operation: "replace_range",
              file_path: editPath,
              start_line: 1,
              end_line: 1,
              ...editAnchors,
              new: "const edited = true;\n",
            },
          };
        }()) };
      }
      if (stageOnly) {
        if (!nativeProgressRefusedCreate) {
          nativeProgressRefusedCreate = true;
          return { stream: (async function* stream() {
            yield {
              callId: `nf723-progress-refuse-create-${nativeProgressTurns}`,
              name: "aiworkhub_worker_source_graph_query",
              input: { mode: "focus", query: "refuse-create", workflow_stage: "implementation" },
            };
          }()) };
        }
        nativeProgressCreate = true;
        nativeProgressCreateCorrection = instruction;
        return { stream: (async function* stream() {
          yield {
            callId: "nf723-progress-create",
            name: stageName,
            input: { operation: "create", file_path: createPath, content: "module.exports = {};\n" },
          };
        }()) };
      }
      return { stream: (async function* stream() {
        yield {
          callId: `nf723-progress-sg-${nativeProgressTurns}`,
          name: "aiworkhub_worker_source_graph_query",
          input: { mode: "focus", query: `progress-${nativeProgressTurns}`, workflow_stage: "implementation" },
        };
      }()) };
    },
  };
  const nativeProgressResult = JSON.parse(await runNative(nativeProgress));
  assert.deepStrictEqual(nativeProgressResult.edits, []);
  assert.strictEqual(nativeProgressResult.creates[0].path, createPath);
  assert.ok(nativeProgressRefusedEdit && nativeProgressEdit);
  assert.ok(nativeProgressRefusedCreate && nativeProgressCreate);
  assert.ok(nativeProgressEditCorrection.includes(editPath));
  assert.ok(nativeProgressEditCorrection.includes("operation replace_range"));
  assert.ok(nativeProgressCreateCorrection.includes(createPath));
  assert.ok(nativeProgressCreateCorrection.includes("operation create"));

  const assertStageRequired = (err) => {
    const msg = String(err && err.message || err);
    assert.match(msg, /vscode_lm_semantic_edit_stage_required/);
    assert.doesNotMatch(msg, /vscode_lm_finalization_limit/);
    assert.doesNotMatch(msg, /vscode_lm_agent_turn_limit/);
    return true;
  };
  const emptyStream = () => ({ stream: (async function* stream() {})() });
  const stageEdit = () => toolRequest(stageName, {
    operation: "replace_range",
    file_path: editPath,
    start_line: 1,
    end_line: 1,
    ...editAnchors,
    new: "const edited = true;\n",
  });
  const rejectedCreate = () => toolRequest(stageName, { operation: "create", file_path: createPath });
  const shouldStageEdit = (instruction, alreadyStaged) => !alreadyStaged && (
    instruction.includes("is still missing")
    || instruction.includes("bounded discovery phase")
    || instruction.includes(`Only ${stageName}`)
  );

  let textEmptyEditStaged = false;
  let textEmptyFailedOnce = false;
  let textEmptyTurns = 0;
  const textEmptyMalformed = {
    capabilities: { toolCalling: false },
    sendRequest: async (messages) => {
      textEmptyTurns += 1;
      const instruction = lastUserText(messages);
      if (shouldStageEdit(instruction, textEmptyEditStaged)) {
        textEmptyEditStaged = true;
        return { stream: (async function* stream() { yield { value: stageEdit() }; }()) };
      }
      if (textEmptyEditStaged && !textEmptyFailedOnce) {
        textEmptyFailedOnce = true;
        return emptyStream();
      }
      if (textEmptyEditStaged) {
        return { stream: (async function* stream() { yield { value: "{" }; }()) };
      }
      return { stream: (async function* stream() {
        yield { value: toolRequest("aiworkhub_worker_source_graph_query", {
          mode: "focus", query: `empty-${textEmptyTurns}`, workflow_stage: "implementation",
        }) };
      }()) };
    },
  };
  await assert.rejects(runText(textEmptyMalformed), assertStageRequired);

  let textRejectEditStaged = false;
  let textRejectTurns = 0;
  const textRejectedStage = {
    capabilities: { toolCalling: false },
    sendRequest: async (messages) => {
      textRejectTurns += 1;
      const instruction = lastUserText(messages);
      let value;
      if (shouldStageEdit(instruction, textRejectEditStaged)) {
        textRejectEditStaged = true;
        value = stageEdit();
      } else if (textRejectEditStaged) {
        value = rejectedCreate();
      } else {
        value = toolRequest("aiworkhub_worker_source_graph_query", {
          mode: "focus", query: `reject-${textRejectTurns}`, workflow_stage: "implementation",
        });
      }
      return { stream: (async function* stream() { yield { value }; }()) };
    },
  };
  await assert.rejects(runText(textRejectedStage), assertStageRequired);

  let nativeEmptyEditStaged = false;
  const nativeEmpty = {
    capabilities: { toolCalling: true },
    sendRequest: async (_messages, options) => {
      const toolNames = Array.isArray(options.tools) ? options.tools.map((tool) => tool.name) : [];
      if (toolNames.length === 1 && toolNames[0] === stageName && !nativeEmptyEditStaged) {
        nativeEmptyEditStaged = true;
        return { stream: (async function* stream() {
          yield {
            callId: "nf723-empty-edit",
            name: stageName,
            input: {
              operation: "replace_range",
              file_path: editPath,
              start_line: 1,
              end_line: 1,
              ...editAnchors,
              new: "const edited = true;\n",
            },
          };
        }()) };
      }
      return emptyStream();
    },
  };
  await assert.rejects(runNative(nativeEmpty), assertStageRequired);

  let nativeRejectEditStaged = false;
  let nativeRejectTurns = 0;
  const nativeRejectedStage = {
    capabilities: { toolCalling: true },
    sendRequest: async (_messages, options) => {
      nativeRejectTurns += 1;
      const toolNames = Array.isArray(options.tools) ? options.tools.map((tool) => tool.name) : [];
      if (toolNames.length === 1 && toolNames[0] === stageName && !nativeRejectEditStaged) {
        nativeRejectEditStaged = true;
        return { stream: (async function* stream() {
          yield {
            callId: "nf723-reject-edit",
            name: stageName,
            input: {
              operation: "replace_range",
              file_path: editPath,
              start_line: 1,
              end_line: 1,
              ...editAnchors,
              new: "const edited = true;\n",
            },
          };
        }()) };
      }
      if (toolNames.length === 1 && toolNames[0] === stageName) {
        return { stream: (async function* stream() {
          yield {
            callId: `nf723-reject-create-${nativeRejectTurns}`,
            name: stageName,
            input: { operation: "create", file_path: createPath },
          };
        }()) };
      }
      return { stream: (async function* stream() {
        yield {
          callId: `nf723-reject-sg-${nativeRejectTurns}`,
          name: "aiworkhub_worker_source_graph_query",
          input: { mode: "focus", query: `reject-${nativeRejectTurns}`, workflow_stage: "implementation" },
        };
      }()) };
    },
  };
  await assert.rejects(runNative(nativeRejectedStage), assertStageRequired);

  let textNonStageEditStaged = false;
  let textNonStageWrongSent = false;
  let textNonStageCorrection = "";
  const textNonStageAfterEdit = {
    capabilities: { toolCalling: false },
    sendRequest: async (messages) => {
      const instruction = lastUserText(messages);
      if (textNonStageWrongSent && !textNonStageCorrection) textNonStageCorrection = instruction;
      let value;
      if (
        textNonStageWrongSent
        && instruction.includes("is still missing")
        && instruction.includes("operation create")
      ) {
        value = toolRequest(stageName, {
          operation: "create", file_path: createPath, content: "module.exports = {};\n",
        });
      } else if (shouldStageEdit(instruction, textNonStageEditStaged)) {
        textNonStageEditStaged = true;
        value = stageEdit();
      } else if (textNonStageEditStaged && !textNonStageWrongSent) {
        textNonStageWrongSent = true;
        value = toolRequest("aiworkhub_worker_source_graph_query", {
          mode: "focus", query: "non-stage", workflow_stage: "implementation",
        });
      } else {
        value = toolRequest("aiworkhub_worker_source_graph_query", {
          mode: "focus", query: "work", workflow_stage: "implementation",
        });
      }
      return { stream: (async function* stream() { yield { value }; }()) };
    },
  };
  const textNonStageResult = JSON.parse(await runText(textNonStageAfterEdit));
  assert.deepStrictEqual(textNonStageResult.edits, []);
  assert.strictEqual(textNonStageResult.creates[0].path, createPath);
  assert.ok(
    textNonStageCorrection.includes(createPath),
    "text non-stage correction must name the remaining required path",
  );
  assert.match(textNonStageCorrection, /operation create/);

  let nativeNonStageEditStaged = false;
  let nativeNonStageWrongSent = false;
  let nativeNonStageCorrection = "";
  let nativeNonStageTurns = 0;
  const nativeNonStageAfterEdit = {
    capabilities: { toolCalling: true },
    sendRequest: async (messages, options) => {
      nativeNonStageTurns += 1;
      const instruction = lastUserText(messages);
      const toolNames = Array.isArray(options.tools) ? options.tools.map((tool) => tool.name) : [];
      if (nativeNonStageWrongSent && !nativeNonStageCorrection) nativeNonStageCorrection = instruction;
      if (toolNames.length === 1 && toolNames[0] === stageName && !nativeNonStageEditStaged) {
        nativeNonStageEditStaged = true;
        return { stream: (async function* stream() {
          yield {
            callId: "nf723-nonstage-edit",
            name: stageName,
            input: {
              operation: "replace_range",
              file_path: editPath,
              start_line: 1,
              end_line: 1,
              ...editAnchors,
              new: "const edited = true;\n",
            },
          };
        }()) };
      }
      if (toolNames.length === 1 && toolNames[0] === stageName && nativeNonStageWrongSent) {
        return { stream: (async function* stream() {
          yield {
            callId: "nf723-nonstage-create",
            name: stageName,
            input: { operation: "create", file_path: createPath, content: "module.exports = {};\n" },
          };
        }()) };
      }
      if (toolNames.length === 1 && toolNames[0] === stageName) {
        nativeNonStageWrongSent = true;
        return { stream: (async function* stream() {
          yield {
            callId: `nf723-nonstage-wrong-${nativeNonStageTurns}`,
            name: "aiworkhub_worker_source_graph_query",
            input: { mode: "focus", query: "non-stage", workflow_stage: "implementation" },
          };
        }()) };
      }
      return { stream: (async function* stream() {
        yield {
          callId: `nf723-nonstage-sg-${nativeNonStageTurns}`,
          name: "aiworkhub_worker_source_graph_query",
          input: { mode: "focus", query: `work-${nativeNonStageTurns}`, workflow_stage: "implementation" },
        };
      }()) };
    },
  };
  const nativeNonStageResult = JSON.parse(await runNative(nativeNonStageAfterEdit));
  assert.deepStrictEqual(nativeNonStageResult.edits, []);
  assert.strictEqual(nativeNonStageResult.creates[0].path, createPath);
  assert.ok(
    nativeNonStageCorrection.includes(createPath),
    "native non-stage correction must name the remaining required path",
  );
  assert.match(nativeNonStageCorrection, /operation create/);
}

const NF831_EDIT_PATH = "pkg/existing-module.js";
const NF831_CREATE_PATH = "pkg/new-module.js";
const NF831_EDIT_SHA = "1f".repeat(32);

function nf831Request() {
  return {
    requestId: "nf831-request",
    request_kind: "worker",
    prompt: "complete the two required outputs",
    allowedWrites: [NF831_EDIT_PATH, NF831_CREATE_PATH],
    path_contracts: {
      [NF831_EDIT_PATH]: {
        action: "edit", current_sha256: NF831_EDIT_SHA, line_count: 20, parent_existed: true,
      },
      [NF831_CREATE_PATH]: { action: "create", parent_existed: false },
    },
    required_outputs: [NF831_EDIT_PATH, NF831_CREATE_PATH],
    initial_source_graph_request: { mode: "focus", query: "nf831" },
    initial_source_graph_result: { ok: true, hit_count: 1 },
  };
}

function nf831Envelope(edits, creates) {
  return JSON.stringify({
    schema_id: internals.constants.VSCODE_LM_EDIT_RESPONSE_SCHEMA,
    summary: "nf831 bounded direct final",
    edits,
    creates,
  });
}

function nf831Edit() {
  return {
    path: NF831_EDIT_PATH,
    current_sha256: NF831_EDIT_SHA,
    ranges: [{
      start_line: 2,
      end_line: 2,
      new: "// preserved nf831 edit",
      preserve_trailing_newline: true,
    }],
  };
}

function nf831Model(toolCalling, responses) {
  const state = { turns: 0, requests: [] };
  return {
    state,
    model: {
      capabilities: { toolCalling },
      sendRequest: async (messages) => {
        state.requests.push(messages);
        const value = responses[Math.min(state.turns, responses.length - 1)];
        state.turns += 1;
        return { stream: (async function* stream() { yield { value }; })() };
      },
    },
  };
}

function nf831LastUserText(messages) {
  for (let index = messages.length - 1; index >= 0; index -= 1) {
    const message = messages[index];
    if (!message || message.role !== "user") continue;
    if (typeof message.content === "string") return message.content;
    if (Array.isArray(message.content)) return message.content.map(String).join("\n");
    return String(message.content);
  }
  return "";
}

async function nf831DirectFinalSubsetChecks() {
  const editOnly = nf831Envelope([nf831Edit()], []);
  const createOnly = nf831Envelope([], [{
    path: NF831_CREATE_PATH,
    content: "export const nf831 = true;\n",
  }]);
  const complete = nf831Envelope([nf831Edit()], [{
    path: NF831_CREATE_PATH,
    content: "export const nf831 = true;\n",
  }]);

  for (const [name, run, native] of [
    ["text", internals.runVscodeLmTextProtocol, false],
    ["native", internals.runVscodeLmAgent, true],
  ]) {
    const partialThenCreate = nf831Model(native, [editOnly, createOnly]);
    const combined = JSON.parse(await run(
      partialThenCreate.model, nf831Request(), undefined, nf1291MockEditor(nf831Request()),
    ));
    assert.strictEqual(partialThenCreate.state.turns, 2, `${name}: use one bounded correction turn`);
    assert.deepStrictEqual(combined.edits, [], `${name}: prior authenticated edit is not emitted twice`);
    assert.strictEqual(combined.creates[0].path, NF831_CREATE_PATH, `${name}: add missing create`);
    const correction = nf831LastUserText(partialThenCreate.state.requests[1]);
    assert.ok(correction.includes(NF831_CREATE_PATH), `${name}: name exact missing path`);
    assert.match(correction, /create/, `${name}: name exact missing action`);
    assert.ok(!correction.includes(NF831_EDIT_PATH), `${name}: never request completed edit again`);

    const onePass = nf831Model(native, [complete]);
    const onePassResult = JSON.parse(await run(
      onePass.model, nf831Request(), undefined, nf1291MockEditor(nf831Request()),
    ));
    assert.strictEqual(onePass.state.turns, 1, `${name}: complete envelope stays one-pass`);
    assert.deepStrictEqual(onePassResult.edits, [], `${name}: applied edit is not emitted twice`);
    assert.strictEqual(onePassResult.creates[0].path, NF831_CREATE_PATH);

    const repeated = nf831Model(native, [editOnly]);
    await assert.rejects(
      () => run(repeated.model, nf831Request(), undefined, nf1291MockEditor(nf831Request())),
      (error) => {
        assert.match(String(error && error.message || error), /vscode_lm_finalization_nonprogress/);
        assert.strictEqual(error.nonprogressReason, "repeated_missing_required_create");
        assert.strictEqual(error.missingCreatePath, NF831_CREATE_PATH);
        assert.strictEqual(error.missingCreateAction, "v3_create");
        return true;
      },
      `${name}: repeated partial must terminate with the existing typed reason`,
    );
    assert.strictEqual(repeated.state.turns, 2, `${name}: nonprogress termination stays bounded`);
  }
}

async function nf897EffortContextChecks() {
  const highDecision = {
    schema_id: "aiworkhub.reasoning_policy.decision.v1",
    profile: "canonical_high",
    request: {
      role: "implementer",
      risk_tier: "medium",
      work_kind: "repository_coding",
      difficulty: "standard",
      provider_family: "glm",
    },
    route_effort: { status: "unsupported", applied: false, applied_key: null },
  };
  const maxDecision = {
    schema_id: "aiworkhub.reasoning_policy.decision.v1",
    profile: "canonical_maximum",
    request: {
      role: "reviewer",
      risk_tier: "critical",
      work_kind: "correctness_review",
      difficulty: "complex",
      provider_family: "glm",
    },
    route_effort: { status: "unsupported", applied: false, applied_key: null },
  };
  const supported = {
    maxInputTokens: 128000,
    capabilities: {
      toolCalling: false,
      effortOptionKey: "reasoningEffort",
      effortKeys: ["low", "medium", "high", "xhigh"],
    },
  };
  const unsupported = { maxInputTokens: 8000, capabilities: { toolCalling: false } };
  const workerReq = {
    request_kind: "worker",
    reasoning_decision: highDecision,
    model_context: { capacity_tokens: 128000, prompt_byte_cap: 100, pad_prompt: false, token_spend_cap_tokens: null },
    token_budget: { cap_tokens: 32 },
  };
  const reviewReq = { request_kind: "quality_review", reasoning_decision: maxDecision };

  const workerApplied = internals.vscodeLmReasoningEffortReceipt(supported, workerReq);
  assert.strictEqual(workerApplied.applied, true);
  assert.strictEqual(workerApplied.status, "applied");
  assert.strictEqual(workerApplied.applied_key, "high");
  assert.strictEqual(workerApplied.option_key, "reasoningEffort");
  assert.deepStrictEqual(workerApplied.model_options, { reasoningEffort: "high" });
  const workerOptions = internals.vscodeLmLanguageModelRequestOptions(supported, workerReq);
  assert.deepStrictEqual(workerOptions.modelOptions, { reasoningEffort: "high" });
  assert.ok(!Object.prototype.hasOwnProperty.call(
    internals.vscodeLmLanguageModelRequestOptions(unsupported, workerReq),
    "modelOptions",
  ));
  const unsupportedReceipt = internals.vscodeLmReasoningEffortReceipt(unsupported, workerReq);
  assert.strictEqual(unsupportedReceipt.applied, false);
  assert.strictEqual(unsupportedReceipt.status, "unsupported");
  assert.strictEqual(unsupportedReceipt.applied_key, null);

  const reviewApplied = internals.vscodeLmReasoningEffortReceipt(supported, reviewReq);
  assert.strictEqual(reviewApplied.profile, "canonical_maximum");
  assert.strictEqual(reviewApplied.applied_key, "xhigh");
  assert.deepStrictEqual(
    internals.vscodeLmLanguageModelRequestOptions(supported, reviewReq).modelOptions,
    { reasoningEffort: "xhigh" },
  );

  const staleHighLiveXhigh = internals.vscodeLmReasoningEffortReceipt(supported, {
    request_kind: "quality_review",
    reasoning_decision: {
      ...maxDecision,
      route_effort: { status: "applied", applied: true, applied_key: "high" },
    },
  });
  assert.strictEqual(staleHighLiveXhigh.profile, "canonical_maximum");
  assert.strictEqual(staleHighLiveXhigh.applied_key, "xhigh");
  assert.deepStrictEqual(staleHighLiveXhigh.model_options, { reasoningEffort: "xhigh" });

  const staleLowCanonicalHigh = internals.vscodeLmReasoningEffortReceipt(supported, {
    request_kind: "worker",
    reasoning_decision: {
      ...highDecision,
      route_effort: { status: "applied", applied: true, applied_key: "low" },
    },
  });
  assert.strictEqual(staleLowCanonicalHigh.profile, "canonical_high");
  assert.strictEqual(staleLowCanonicalHigh.applied_key, "high");
  assert.deepStrictEqual(staleLowCanonicalHigh.model_options, { reasoningEffort: "high" });

  const context = internals.vscodeLmModelContextReceipt(supported, workerReq);
  assert.strictEqual(context.capacity_tokens, 128000);
  assert.strictEqual(context.capacity_source, "model.maxInputTokens");
  assert.strictEqual(context.pad_prompt, false);
  assert.strictEqual(context.token_spend_cap_tokens, null);

  const fallbackContext = internals.vscodeLmModelContextReceipt(
    { capabilities: { toolCalling: false } },
    workerReq,
  );
  assert.strictEqual(fallbackContext.capacity_tokens, 128000);
  assert.strictEqual(fallbackContext.capacity_source, "request.model_context");
  assert.notStrictEqual(fallbackContext.capacity_source, "model.maxInputTokens");
  assert.strictEqual(fallbackContext.pad_prompt, false);
  assert.strictEqual(fallbackContext.token_spend_cap_tokens, null);

  const constructorLow = {
    capabilities: {
      toolCalling: false,
      effortOptionKey: "reasoningEffort",
      effortKeys: ["constructor", "low"],
    },
  };
  const constructorLowReceipt = internals.vscodeLmReasoningEffortReceipt(constructorLow, workerReq);
  assert.strictEqual(constructorLowReceipt.applied, false);
  assert.notStrictEqual(constructorLowReceipt.applied_key, "constructor");
  assert.ok(!Object.prototype.hasOwnProperty.call(
    internals.vscodeLmLanguageModelRequestOptions(constructorLow, workerReq),
    "modelOptions",
  ));

  const constructorHigh = {
    capabilities: {
      toolCalling: false,
      effortOptionKey: "reasoningEffort",
      effortKeys: ["constructor", "high"],
    },
  };
  const constructorHighReceipt = internals.vscodeLmReasoningEffortReceipt(constructorHigh, workerReq);
  assert.strictEqual(constructorHighReceipt.applied, true);
  assert.strictEqual(constructorHighReceipt.applied_key, "high");
  assert.deepStrictEqual(
    internals.vscodeLmLanguageModelRequestOptions(constructorHigh, workerReq).modelOptions,
    { reasoningEffort: "high" },
  );

  for (const inherited of ["toString", "__proto__"]) {
    const inheritedOnly = {
      capabilities: {
        toolCalling: false,
        effortOptionKey: "reasoningEffort",
        effortKeys: [inherited],
      },
    };
    const inheritedReceipt = internals.vscodeLmReasoningEffortReceipt(inheritedOnly, workerReq);
    assert.strictEqual(inheritedReceipt.applied, false, inherited);
    assert.notStrictEqual(inheritedReceipt.applied_key, inherited, inherited);
    assert.ok(!Object.prototype.hasOwnProperty.call(
      internals.vscodeLmLanguageModelRequestOptions(inheritedOnly, workerReq),
      "modelOptions",
    ), inherited);
  }

  const defaultKeys = {
    capabilities: { toolCalling: false, effortOptionKey: "reasoningEffort", effortKeys: [] },
  };
  const defaultReceipt = internals.vscodeLmReasoningEffortReceipt(defaultKeys, workerReq);
  assert.strictEqual(defaultReceipt.applied, false);
  assert.strictEqual(defaultReceipt.status, "provider_default");
  assert.ok(!Object.prototype.hasOwnProperty.call(
    internals.vscodeLmLanguageModelRequestOptions(defaultKeys, workerReq),
    "modelOptions",
  ));

  const finalResponse = JSON.stringify({
    schema_id: internals.constants.VSCODE_LM_EDIT_RESPONSE_SCHEMA,
    summary: "nf897",
    edits: [],
    creates: [{ path: "out/result.json", content: "{}\n" }],
  });
  const captured = [];
  const execModel = {
    ...supported,
    sendRequest: async (_messages, options) => {
      captured.push(options);
      return { stream: (async function* stream() { yield { value: finalResponse }; }()) };
    },
  };
  const textResult = await internals.runVscodeLmTextProtocol(
    execModel,
    {
      prompt: "bounded",
      allowedWrites: ["out/result.json"],
      path_contracts: { "out/result.json": { action: "create", parent_existed: true } },
      request_kind: "worker",
      reasoning_decision: highDecision,
      initial_source_graph_request: { mode: "focus", query: "nf897", workflow_stage: "orientation" },
      initial_source_graph_result: { ok: true, content: "graph" },
    },
    undefined,
    async () => ({ ok: true, content: "graph" }),
  );
  assert.deepStrictEqual(JSON.parse(textResult), JSON.parse(finalResponse));
  assert.ok(captured.length >= 1);
  assert.deepStrictEqual(captured[0].modelOptions, { reasoningEffort: "high" });
  assert.ok(!Object.prototype.hasOwnProperty.call(captured[0], "tools"));

  const reviewSubmit = JSON.stringify({
    schema_id: internals.constants.VSCODE_LM_TOOL_REQUEST_SCHEMA,
    name: "aiworkhub_worker_quality_review_submit",
    input: { packet_sha256: "a".repeat(64), lens: "correctness", findings: [] },
  });
  const reviewCaptured = [];
  const reviewModel = {
    ...supported,
    sendRequest: async (_messages, options) => {
      reviewCaptured.push(options);
      return { stream: (async function* stream() { yield { value: reviewSubmit }; }()) };
    },
  };
  await internals.runVscodeLmTextProtocol(
    reviewModel,
    {
      prompt: "bounded review",
      request_kind: "quality_review",
      allowedWrites: [],
      reasoning_decision: maxDecision,
    },
    undefined,
    async () => ({ ok: true, durable: true, submission_id: "b".repeat(64) }),
  );
  assert.ok(reviewCaptured.length >= 1);
  assert.deepStrictEqual(reviewCaptured[0].modelOptions, { reasoningEffort: "xhigh" });

  const nativeFinal = JSON.stringify({
    schema_id: internals.constants.VSCODE_LM_EDIT_RESPONSE_SCHEMA,
    summary: "nf897 native",
    edits: [],
    creates: [{ path: "out/result.json", content: "{}\n" }],
  });
  const nativeCaptured = [];
  const nativeModel = {
    maxInputTokens: 128000,
    capabilities: {
      toolCalling: true,
      effortOptionKey: "reasoningEffort",
      effortKeys: ["low", "medium", "high", "xhigh"],
    },
    sendRequest: async (_messages, options) => {
      nativeCaptured.push(options);
      return { stream: (async function* stream() { yield { value: nativeFinal }; }()) };
    },
  };
  const nativeResult = await internals.runVscodeLmAgent(
    nativeModel,
    {
      requestId: "e".repeat(32),
      prompt: "bounded native",
      allowedWrites: ["out/result.json"],
      path_contracts: { "out/result.json": { action: "create", parent_existed: true } },
      request_kind: "worker",
      reasoning_decision: highDecision,
      initial_source_graph_request: { mode: "focus", query: "nf897", workflow_stage: "orientation" },
      initial_source_graph_result: { ok: true, content: "graph" },
    },
    undefined,
    async () => ({ ok: true, content: "graph" }),
  );
  assert.ok(nativeCaptured.length >= 1);
  assert.deepStrictEqual(nativeCaptured[0].modelOptions, { reasoningEffort: "high" });
  assert.ok(String(nativeResult).length > 0);
  await nf925ReasoningContextAttemptChecks();
}

async function nf925ReasoningContextAttemptChecks() {
  const schemaId = "aiworkhub.reasoning_context_attempt.v1";
  assert.strictEqual(internals.constants.VSCODE_LM_REASONING_CONTEXT_ATTEMPT_SCHEMA, schemaId);
  const policyDecision = (profile) => ({
    schema_id: "aiworkhub.reasoning_policy.decision.v1",
    profile,
    request: {
      role: "implementer",
      risk_tier: "medium",
      work_kind: "repository_coding",
      difficulty: "standard",
      provider_family: "glm",
    },
    route_effort: { status: "unsupported", applied: false, applied_key: null },
  });
  const highDecision = policyDecision("canonical_high");
  const effort = { effortOptionKey: "reasoningEffort", effortKeys: ["low", "medium", "high", "xhigh"] };
  const finalResponse = JSON.stringify({
    schema_id: internals.constants.VSCODE_LM_EDIT_RESPONSE_SCHEMA,
    summary: "nf925 receipt",
    edits: [],
    creates: [],
  });
  const toolEnvelope = JSON.stringify({
    schema_id: internals.constants.VSCODE_LM_TOOL_REQUEST_SCHEMA,
    name: "aiworkhub_worker_session_current_state",
    input: { limit: 1 },
  });
  const streamOf = (...parts) => ({
    stream: (async function* stream() { for (const part of parts) yield part; }()),
  });
  const settle = () => new Promise((resolve) => setImmediate(resolve));
  const glmIdentity = { id: "glm-5.2", family: "glm-5.2", name: "GLM-5.2", vendor: "customendpoint", version: "1.0.0" };
  const boundaryModel = { ...glmIdentity, maxInputTokens: 128000, capabilities: { toolCalling: false, ...effort } };
  const boundaryRequest = { requestId: "a".repeat(32), request_kind: "worker", reasoning_decision: highDecision };
  const boundaryIdentity = { requestId: "a".repeat(32), repoId: `repo_${"a".repeat(32)}`, requestedModel: "glm-5.2" };
  const newRecorder = (model = boundaryModel, request = boundaryRequest, identity = boundaryIdentity) =>
    internals.createVscodeLmSendReceiptRecorder(request, model, identity);
  const expectedReceipt = (overrides = {}) => ({
    schema_id: schemaId,
    request_id: boundaryIdentity.requestId,
    repo_id: boundaryIdentity.repoId,
    requested_model: "glm-5.2",
    host_model: glmIdentity,
    requested_profile: "canonical_high",
    send_state: "sent",
    send_turn_count: 1,
    provider_request_acknowledged: true,
    option_status: "applied",
    option_key: "reasoningEffort",
    option_value: "high",
    context_capacity_tokens: 128000,
    context_capacity_source: "model.maxInputTokens",
    provider_internal_state: "unknown",
    unknown_reason: null,
    ...overrides,
  });
  const notSentReceipt = (overrides = {}) => expectedReceipt({
    send_state: "not_sent",
    send_turn_count: 0,
    provider_request_acknowledged: false,
    option_status: "not_sent",
    option_key: null,
    option_value: null,
    ...overrides,
  });

  // An attempt that never reached sendRequest is not_sent and carries no option.
  assert.deepStrictEqual(newRecorder().snapshot(), notSentReceipt());
  assert.ok(
    !Object.keys(newRecorder().snapshot()).some((key) => /budget|spend|price|quota/i.test(key)),
    "context capacity is never relabeled as a spend or token budget",
  );

  // The real send boundary: the option is captured when model.sendRequest is
  // invoked, a single-flight replay is not a second send, and a pending call
  // is not provider-acknowledged.
  internals.clearVscodeLmInFlightCalls();
  const boundaryMessages = [{ role: "user", content: "nf925 boundary" }];
  const boundaryOptions = internals.vscodeLmLanguageModelRequestOptions(boundaryModel, boundaryRequest);
  const boundarySent = [];
  let resolveBoundaryProvider;
  const pendingModel = {
    ...boundaryModel,
    sendRequest: (_messages, options) => {
      boundarySent.push(options);
      return new Promise((resolve) => { resolveBoundaryProvider = resolve; });
    },
  };
  const pendingRecorder = newRecorder(pendingModel);
  const pendingCall = internals.dedupeVscodeLmSendRequest(
    pendingModel, boundaryMessages, boundaryOptions, undefined, "nf925-boundary", 0, pendingRecorder,
  );
  const replayedCall = internals.dedupeVscodeLmSendRequest(
    pendingModel, boundaryMessages, boundaryOptions, undefined, "nf925-boundary", 0, pendingRecorder,
  );
  assert.strictEqual(replayedCall, pendingCall, "a single-flight replay is not a second send");
  assert.strictEqual(boundarySent.length, 1);
  assert.deepStrictEqual(boundarySent[0].modelOptions, { reasoningEffort: "high" });
  assert.deepStrictEqual(
    pendingRecorder.snapshot(),
    expectedReceipt({ provider_request_acknowledged: false }),
    "a send in flight records the exact sent option and does not claim acknowledgement",
  );
  resolveBoundaryProvider(streamOf());
  await pendingCall.promise;
  assert.deepStrictEqual(pendingRecorder.snapshot(), expectedReceipt());
  internals.clearVscodeLmInFlightCalls();

  const syncFailureRecorder = newRecorder();
  assert.throws(
    () => internals.dedupeVscodeLmSendRequest(
      { ...boundaryModel, sendRequest: () => { throw new Error("sync_send_failed"); } },
      boundaryMessages, boundaryOptions, undefined, "nf925-sync", 0, syncFailureRecorder,
    ),
    /sync_send_failed/,
  );
  assert.deepStrictEqual(
    syncFailureRecorder.snapshot(),
    expectedReceipt({ provider_request_acknowledged: false }),
    "a send that throws was attempted with this option but is never provider-acknowledged",
  );
  const rejectFailureRecorder = newRecorder();
  const rejectedCall = internals.dedupeVscodeLmSendRequest(
    { ...boundaryModel, sendRequest: async () => { throw new Error("async_send_failed"); } },
    boundaryMessages, boundaryOptions, undefined, "nf925-reject", 0, rejectFailureRecorder,
  );
  await assert.rejects(rejectedCall.promise, /async_send_failed/);
  await settle();
  assert.deepStrictEqual(
    rejectFailureRecorder.snapshot(),
    expectedReceipt({ provider_request_acknowledged: false }),
  );
  internals.clearVscodeLmInFlightCalls();

  // Options that were actually sent, not options that were merely computed.
  const optionCases = [
    ["option_shape_unrecognized", boundaryModel, { justification: "x", modelOptions: { reasoningEffort: "high", other: "x" } }],
    ["option_shape_unrecognized", boundaryModel, { justification: "x", modelOptions: { reasoningEffort: 5 } }],
    ["option_shape_unrecognized", boundaryModel, { justification: "x", modelOptions: { reasoningEffort: "h".repeat(65) } }],
    ["option_shape_unrecognized", boundaryModel, { justification: "x", modelOptions: [] }],
    ["sent_option_disagrees_with_effort_status", boundaryModel, { justification: "x", modelOptions: { reasoningEffort: "xhigh" } }],
    ["sent_option_disagrees_with_effort_status", boundaryModel, { justification: "x" }],
    [
      "sent_option_disagrees_with_effort_status",
      { ...boundaryModel, capabilities: { toolCalling: false } },
      { justification: "x", modelOptions: { reasoningEffort: "high" } },
    ],
  ];
  for (const [reason, model, options] of optionCases) {
    const recorder = newRecorder(model);
    recorder.recordSend(model, options);
    const receipt = recorder.snapshot();
    assert.strictEqual(receipt.send_state, "sent", reason);
    assert.strictEqual(receipt.option_status, "unknown", reason);
    assert.strictEqual(receipt.unknown_reason, reason);
    assert.strictEqual(receipt.option_key, null, reason);
    assert.strictEqual(receipt.option_value, null, reason);
  }
  const bounded = newRecorder();
  for (let index = 0; index <= internals.constants.VSCODE_LM_ATTEMPT_MAX_SEND_TURNS; index += 1) {
    bounded.recordSend(boundaryModel, boundaryOptions);
  }
  const boundedReceipt = bounded.snapshot();
  assert.strictEqual(boundedReceipt.send_turn_count, internals.constants.VSCODE_LM_ATTEMPT_MAX_SEND_TURNS);
  assert.strictEqual(boundedReceipt.option_status, "unknown");
  assert.strictEqual(boundedReceipt.unknown_reason, "send_turn_count_out_of_bounds");

  // A declared control that cannot honor the profile sends no option and invents none.
  for (const [status, effortKeys] of [["capability_ceiling", ["low"]], ["unverifiable", ["alpha", "beta"]]]) {
    const limitedModel = {
      ...boundaryModel,
      capabilities: { toolCalling: false, effortOptionKey: "reasoningEffort", effortKeys },
    };
    const limitedOptions = internals.vscodeLmLanguageModelRequestOptions(limitedModel, boundaryRequest);
    assert.ok(!Object.prototype.hasOwnProperty.call(limitedOptions, "modelOptions"), status);
    const limitedRecorder = newRecorder(limitedModel);
    limitedRecorder.recordSend(limitedModel, limitedOptions);
    limitedRecorder.recordAcknowledged();
    assert.deepStrictEqual(
      limitedRecorder.snapshot(),
      expectedReceipt({ option_status: status, option_key: null, option_value: null }),
      status,
    );
  }

  // Context capacity always names its source and never becomes a budget.
  const noCapacityModel = { ...boundaryModel, maxInputTokens: undefined };
  const fallbackRequest = { ...boundaryRequest, model_context: { capacity_tokens: 64000, prompt_byte_cap: 100 } };
  const fallbackReceipt = newRecorder(noCapacityModel, fallbackRequest).snapshot();
  assert.strictEqual(fallbackReceipt.context_capacity_tokens, 64000);
  assert.strictEqual(fallbackReceipt.context_capacity_source, "request.model_context");
  for (const hostile of [undefined, -5, 0, 1000.5, Number.POSITIVE_INFINITY, Number.NaN]) {
    const unknownCapacity = newRecorder({ ...boundaryModel, maxInputTokens: hostile }).snapshot();
    assert.strictEqual(unknownCapacity.context_capacity_tokens, null, String(hostile));
    assert.strictEqual(unknownCapacity.context_capacity_source, "unknown", String(hostile));
  }
  const hostileIdentity = newRecorder({
    ...boundaryModel, family: 42, name: "GLM\n5.2", vendor: "v".repeat(129),
  }).snapshot().host_model;
  assert.deepStrictEqual(hostileIdentity, {
    id: "glm-5.2", family: null, name: null, vendor: null, version: "1.0.0",
  }, "model identity is echoed only as a bounded printable scalar");

  // Text and native protocols share receipt semantics across multiple turns.
  const parityRequest = (requestId) => ({
    requestId,
    prompt: "bounded",
    allowedWrites: [],
    request_kind: "worker",
    reasoning_decision: highDecision,
    initial_source_graph_request: { mode: "focus", query: "nf925", workflow_stage: "orientation" },
    initial_source_graph_result: { ok: true, content: "graph" },
  });
  const textTurns = [toolEnvelope, finalResponse];
  const textSent = [];
  const textModel = {
    ...boundaryModel,
    sendRequest: async (_messages, options) => {
      textSent.push(options);
      return streamOf({ value: textTurns.shift() });
    },
  };
  const textRequest = parityRequest("b".repeat(32));
  const textRecorder = newRecorder(textModel, textRequest, { ...boundaryIdentity, requestId: textRequest.requestId });
  const textResult = await internals.runVscodeLmTextProtocol(
    textModel, textRequest, undefined, async () => ({ ok: true, content: "tool" }), null, null, null, textRecorder,
  );
  assert.strictEqual(JSON.parse(textResult).schema_id, internals.constants.VSCODE_LM_EDIT_RESPONSE_SCHEMA);
  assert.strictEqual(textSent.length, 2);
  assert.ok(textSent.every((options) => options.modelOptions.reasoningEffort === "high"));
  const textReceipt = textRecorder.snapshot();
  assert.deepStrictEqual(textReceipt, expectedReceipt({ request_id: textRequest.requestId, send_turn_count: 2 }));

  const nativeFinal = JSON.stringify({
    schema_id: internals.constants.VSCODE_LM_EDIT_RESPONSE_SCHEMA,
    summary: "nf925 native",
    edits: [],
    creates: [{ path: "out/result.json", content: "{}\n" }],
  });
  const nativeTurns = [
    [{ callId: "call-1", name: "aiworkhub_manager_source_graph_query", input: { mode: "focus", query: "model" } }],
    [],
    [{ value: `Completed:\n\`\`\`json\n${nativeFinal}\n\`\`\`` }],
  ];
  const nativeSent = [];
  const nativeParityModel = {
    ...boundaryModel,
    capabilities: { toolCalling: true, ...effort },
    sendRequest: async (_messages, options) => {
      nativeSent.push(options);
      return streamOf(...nativeTurns.shift());
    },
  };
  const nativeParityRequest = {
    requestId: "c".repeat(32), prompt: "bounded", allowedWrites: ["out/result.json"], reasoning_decision: highDecision,
    path_contracts: { "out/result.json": { action: "create", parent_existed: true } },
  };
  const nativeRecorder = newRecorder(
    nativeParityModel, nativeParityRequest, { ...boundaryIdentity, requestId: nativeParityRequest.requestId },
  );
  const nativeParityResult = await internals.runVscodeLmAgent(
    nativeParityModel, nativeParityRequest, undefined, async () => ({ ok: true, content: "graph" }),
    null, null, null, nativeRecorder,
  );
  assert.deepStrictEqual(JSON.parse(nativeParityResult), JSON.parse(nativeFinal));
  assert.strictEqual(nativeSent.length, 3);
  assert.ok(nativeSent.every((options) => options.modelOptions.reasoningEffort === "high"));
  const nativeParityReceipt = nativeRecorder.snapshot();
  assert.deepStrictEqual(
    nativeParityReceipt,
    expectedReceipt({ request_id: nativeParityRequest.requestId, send_turn_count: 3 }),
  );
  assert.deepStrictEqual(
    { ...textReceipt, request_id: "", send_turn_count: 0 },
    { ...nativeParityReceipt, request_id: "", send_turn_count: 0 },
    "text and native protocols publish the same receipt semantics",
  );

  // A control whose declared keys change between turns is typed unknown.
  const driftSent = [];
  const driftModel = {
    ...boundaryModel,
    capabilities: { toolCalling: false, ...effort, effortKeys: [...effort.effortKeys] },
    sendRequest: async (_messages, options) => {
      driftSent.push(options);
      if (driftSent.length === 1) driftModel.capabilities.effortKeys = ["low"];
      return streamOf({ value: driftSent.length === 1 ? toolEnvelope : finalResponse });
    },
  };
  const driftRequest = parityRequest("d".repeat(32));
  const driftRecorder = newRecorder(driftModel, driftRequest, { ...boundaryIdentity, requestId: driftRequest.requestId });
  await internals.runVscodeLmTextProtocol(
    driftModel, driftRequest, undefined, async () => ({ ok: true, content: "tool" }), null, null, null, driftRecorder,
  );
  assert.deepStrictEqual(driftSent[0].modelOptions, { reasoningEffort: "high" });
  assert.ok(!Object.prototype.hasOwnProperty.call(driftSent[1], "modelOptions"));
  assert.deepStrictEqual(driftRecorder.snapshot(), expectedReceipt({
    request_id: driftRequest.requestId,
    send_turn_count: 2,
    option_status: "unknown",
    option_key: null,
    option_value: null,
    unknown_reason: "option_changed_between_turns",
  }));

  // The host publishes the receipt in the owner-only atomic terminal response.
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "aiworkhub-attempt-receipt-"));
  const previousRoot = process.env.AIWORKHUB_VSCODE_LM_BRIDGE_ROOT;
  process.env.AIWORKHUB_VSCODE_LM_BRIDGE_ROOT = root;
  internals.bindVscodeLmProviderBridgeForTest({});
  let host = null;
  try {
    const repoInfo = { root: path.join(root, "repo"), repoId: `repo_${"d".repeat(32)}` };
    fs.mkdirSync(repoInfo.root);
    host = new internals.VscodeLmBridgeHost({ globalState: { get: () => true, update: async () => {} } });
    host.repoInfo = { ...repoInfo };
    host.ensurePermission = async () => true;
    const modelContext = {
      schema_id: "aiworkhub.vscode_lm.model_context.v1",
      capacity_tokens: 128000,
      capacity_source: "model.maxInputTokens",
      prompt_byte_cap: 100,
      pad_prompt: false,
      token_spend_cap_tokens: null,
    };
    let sequence = 0;
    const runHost = async (model, overrides = {}) => {
      sequence += 1;
      const requestId = String(sequence).padStart(2, "0").repeat(16);
      const fixture = bridgeRequestFixture(root, repoInfo, requestId, "e".repeat(64), {
        reasoning_decision: highDecision,
        model_context: modelContext,
        ...overrides,
      });
      host.models = async () => [model];
      await host.poll();
      assert.ok(fs.existsSync(fixture.responsePath), JSON.stringify(internals.systemLogSnapshot().slice(-6)));
      const response = JSON.parse(fs.readFileSync(fixture.responsePath, "utf8"));
      return { requestId, fixture, response, receipt: response.reasoning_context_attempt };
    };
    const hostReceipt = (requestId, overrides = {}) => expectedReceipt({
      request_id: requestId, repo_id: repoInfo.repoId, ...overrides,
    });
    const hostNotSent = (requestId, overrides = {}) => notSentReceipt({
      request_id: requestId, repo_id: repoInfo.repoId, ...overrides,
    });
    const okModel = (extra = {}) => ({
      ...glmIdentity,
      maxInputTokens: 128000,
      capabilities: { toolCalling: false, ...effort },
      sendRequest: async () => streamOf({ value: finalResponse }),
      ...extra,
    });

    for (const toolCalling of [true, false]) {
      const hostSent = [];
      const sentHost = await runHost(okModel({
        capabilities: { toolCalling, ...effort },
        sendRequest: async (_messages, options) => {
          hostSent.push(options);
          return streamOf({ value: finalResponse });
        },
      }));
      assert.strictEqual(sentHost.response.error, "", `toolCalling=${toolCalling}`);
      assert.deepStrictEqual(sentHost.receipt, hostReceipt(sentHost.requestId), `toolCalling=${toolCalling}`);
      assert.strictEqual(hostSent.length, sentHost.receipt.send_turn_count);
      assert.deepStrictEqual(
        hostSent[0].modelOptions,
        { [sentHost.receipt.option_key]: sentHost.receipt.option_value },
        "the receipt names exactly the option the provider call carried",
      );
    }

    const unsupportedSent = [];
    const unsupportedHost = await runHost(okModel({
      maxInputTokens: 8000,
      capabilities: { toolCalling: false },
      sendRequest: async (_messages, options) => {
        unsupportedSent.push(options);
        return streamOf({ value: finalResponse });
      },
    }));
    assert.deepStrictEqual(unsupportedHost.receipt, hostReceipt(unsupportedHost.requestId, {
      option_status: "unsupported", option_key: null, option_value: null, context_capacity_tokens: 8000,
    }));
    assert.ok(!Object.prototype.hasOwnProperty.call(unsupportedSent[0], "modelOptions"));

    const providerDefaultHost = await runHost(okModel({
      capabilities: { toolCalling: false, effortOptionKey: "reasoningEffort", effortKeys: [] },
    }));
    assert.deepStrictEqual(providerDefaultHost.receipt, hostReceipt(providerDefaultHost.requestId, {
      option_status: "provider_default", option_key: null, option_value: null,
    }));

    for (const failingSend of [
      async () => { throw new Error("provider_send_failed_by_test"); },
      () => { throw new Error("provider_send_threw_synchronously"); },
    ]) {
      const failedHost = await runHost(okModel({ sendRequest: failingSend }));
      assert.notStrictEqual(failedHost.response.error, "");
      assert.deepStrictEqual(
        failedHost.receipt,
        hostReceipt(failedHost.requestId, { provider_request_acknowledged: false }),
        "a failed send stays diagnostic: attempted, never provider-acknowledged",
      );
    }

    let unsentCalls = 0;
    const notSentHost = await runHost(okModel({
      sendRequest: async () => { unsentCalls += 1; return streamOf({ value: finalResponse }); },
    }), { initial_source_graph_result: null });
    assert.match(notSentHost.response.error, /vscode_lm_initial_source_graph_failed/);
    assert.strictEqual(unsentCalls, 0);
    assert.deepStrictEqual(notSentHost.receipt, hostNotSent(notSentHost.requestId));

    const aliasHost = await runHost(okModel(), { model: "glm52" });
    assert.strictEqual(aliasHost.receipt.requested_model, "glm52", "the bridge-requested model is echoed exactly");
    assert.strictEqual(aliasHost.receipt.host_model.id, "glm-5.2");
    const spacedHost = await runHost(okModel(), { model: "GLM 5.2" });
    assert.strictEqual(spacedHost.receipt.requested_model, null, "an unbounded requested-model spelling is never echoed");

    const raced = bridgeRequestFixture(root, repoInfo, "f".repeat(32), "f".repeat(64), {
      reasoning_decision: highDecision,
    });
    host.models = async () => [okModel({
      sendRequest: async () => ({
        stream: (async function* stream() {
          publishCancelDecision(raced, repoInfo);
          yield { value: finalResponse };
        }()),
      }),
    })];
    await host.poll();
    const racedResponse = JSON.parse(fs.readFileSync(raced.responsePath, "utf8"));
    assert.strictEqual(racedResponse.error, "vscode_lm_request_cancelled");
    assert.strictEqual(racedResponse.decision.action, "cancel");
    assert.ok(
      !Object.prototype.hasOwnProperty.call(racedResponse, "reasoning_context_attempt"),
      "cancellation arbitration is unchanged: the manager's cancel decision carries no receipt",
    );
  } finally {
    if (host) host.dispose();
    if (previousRoot === undefined) delete process.env.AIWORKHUB_VSCODE_LM_BRIDGE_ROOT;
    else process.env.AIWORKHUB_VSCODE_LM_BRIDGE_ROOT = previousRoot;
    fs.rmSync(root, { recursive: true, force: true });
  }
}

async function nf988DiscoveryDoesNotImplicitlyEnterSemanticStage() {
  const file = "src/target.js";
  const request = {
    requestId: "8".repeat(32),
    request_kind: "worker",
    prompt: "Inspect the graph thoroughly, then edit the required file.",
    allowedWrites: [file],
    required_outputs: [file],
    path_contracts: {
      [file]: { action: "edit", current_sha256: "a".repeat(64), line_count: 1, parent_existed: true },
    },
    initial_source_graph_result: { ok: true, content: "prefetched graph" },
  };
  const toolRequest = (name, input) => JSON.stringify({
    schema_id: internals.constants.VSCODE_LM_TOOL_REQUEST_SCHEMA, name, input,
  });
  let modelTurns = 0;
  let sourceGraphCalls = 0;
  const model = {
    capabilities: { toolCalling: false },
    sendRequest: async () => {
      modelTurns += 1;
      const value = modelTurns <= 15
        ? toolRequest("aiworkhub_worker_source_graph_query", {
          mode: "focus",
          query: `discovery-${modelTurns}`,
          workflow_stage: "implementation",
        })
        : toolRequest("aiworkhub_manager_semantic_edit_stage", {
          operation: "replace_range",
          file_path: file,
          start_line: 1,
          end_line: 1,
          expected_first_line: "const fixed = false;",
          expected_last_line: "const fixed = false;",
          new: "const fixed = true;\n",
        });
      return { stream: (async function* stream() { yield { value }; }()) };
    },
  };

  const final = JSON.parse(await internals.runVscodeLmTextProtocol(
    model,
    request,
    undefined,
    nf1291MockEditor(request, async (call) => {
      assert.strictEqual(call.name, "aiworkhub_worker_source_graph_query");
      sourceGraphCalls += 1;
      // NF-2026-01632: valid discovery returns source the worker has not seen yet,
      // which is progress, so it is never cut off by the stall window either.
      return { ok: true, tool: "source_graph", mode: call.input.mode, authority_source: "canonical",
        authority_repo: "D:/checkout/AIWorkHub", hit_count: 1, content: JSON.stringify({ matches: [{
          file_path: file, source_hash: "a".repeat(64), line_start: sourceGraphCalls,
          line_end: sourceGraphCalls, source: `discovery ${sourceGraphCalls}`, qualname: `target.d${sourceGraphCalls}`,
        }] }) };
    }),
  ));

  assert.strictEqual(sourceGraphCalls, 15,
    "valid discovery calls remain available until the first authenticated staged edit");
  assert.deepStrictEqual(final.edits, []);
  // The staging turn is progress; the replayed stage after it is the stalled turn
  // that finalizes offline (NF-2026-01378).
  assert.strictEqual(modelTurns, 17);
}

async function nf651StageContextReadForNextRequiredFile() {
  const first = "src/first.js";
  const second = "src/second.js";
  const request = {
    requestId: "1".repeat(32),
    request_kind: "worker",
    prompt: "Edit both required files.",
    allowedWrites: [first, second],
    required_outputs: [first, second],
    path_contracts: {
      [first]: { action: "edit", current_sha256: "a".repeat(64), line_count: 1, parent_existed: true },
      [second]: { action: "edit", current_sha256: "b".repeat(64), line_count: 1, parent_existed: true },
    },
    initial_source_graph_result: { ok: true, content: "prefetched graph" },
  };
  let stagedFirst = false;
  let exactReads = 0;
  let modelTurns = 0;
  // NF-2026-01632: forced staging starts after VSCODE_LM_STALL_TURNS turns without
  // progress, and the first stage is progress, so the stalled orientation follows it.
  const stall = internals.constants.VSCODE_LM_STALL_TURNS;
  const toolRequest = (name, input) => JSON.stringify({
    schema_id: internals.constants.VSCODE_LM_TOOL_REQUEST_SCHEMA, name, input,
  });
  const model = {
    capabilities: { toolCalling: false },
    sendRequest: async (messages) => {
      modelTurns += 1;
      const last = messages[messages.length - 1];
      const instruction = last && last.role === "user" ? String(last.content) : "";
      let value;
      if (!stagedFirst && modelTurns >= 2) {
        stagedFirst = true;
        value = toolRequest("aiworkhub_manager_semantic_edit_stage", {
          operation: "replace_range", file_path: first, start_line: 1, end_line: 1,
          expected_first_line: "const first = 0;", expected_last_line: "const first = 0;",
          new: "const first = 1;\n",
        });
      } else if (stagedFirst && modelTurns > stall + 2 && exactReads === 0) {
        value = toolRequest("aiworkhub_worker_source_graph_query", {
          mode: "file", query: second, target: second, workflow_stage: "implementation",
        });
      } else if (stagedFirst && modelTurns > stall + 2) {
        value = toolRequest("aiworkhub_manager_semantic_edit_stage", {
          operation: "replace_range", file_path: second, start_line: 1, end_line: 1,
          expected_first_line: "const second = 0;", expected_last_line: "const second = 0;",
          new: "const second = 2;\n",
        });
      } else {
        value = toolRequest("aiworkhub_worker_source_graph_query", {
          mode: "focus", query: `orientation-${modelTurns}`, workflow_stage: "implementation",
        });
      }
      return { stream: (async function* stream() { yield { value }; }()) };
    },
  };
  const final = JSON.parse(await internals.runVscodeLmTextProtocol(
    model, request, undefined, nf1291MockEditor(request, async (call) => {
      if (call.name === "aiworkhub_worker_source_graph_query" && call.input.target === second) exactReads += 1;
      return { ok: true, content: "bounded graph" };
    }),
  ));
  assert.deepStrictEqual(final.edits, []);
  assert.strictEqual(exactReads, 1, "one exact next-output read must execute after a staged edit");
  // Acknowledging read, first stage, the stalled window, the forced read, the last stage.
  assert.strictEqual(modelTurns, stall + 4, "forced staging ends right after the read it allowed");
  let repeatedTurns = 0;
  let repeatedStage = false;
  let repeatedExactReads = 0;
  const repeatedModel = {
    capabilities: { toolCalling: false },
    sendRequest: async (messages) => {
      repeatedTurns += 1;
      const last = messages[messages.length - 1];
      const instruction = last && last.role === "user" ? String(last.content) : "";
      let value;
      if (!repeatedStage && repeatedTurns >= 2) {
        repeatedStage = true;
        value = toolRequest("aiworkhub_manager_semantic_edit_stage", {
          operation: "replace_range", file_path: first, start_line: 1, end_line: 1,
          expected_first_line: "const first = 0;", expected_last_line: "const first = 0;",
          new: "const first = 1;\n",
        });
      } else if (repeatedStage && repeatedTurns > stall + 2) {
        value = toolRequest("aiworkhub_worker_source_graph_query", {
          mode: "file", query: second, target: second, workflow_stage: "implementation",
        });
      } else {
        value = toolRequest("aiworkhub_worker_source_graph_query", {
          mode: "focus", query: `orientation-${repeatedTurns}`, workflow_stage: "implementation",
        });
      }
      return { stream: (async function* stream() { yield { value }; }()) };
    },
  };
  await assert.rejects(
    internals.runVscodeLmTextProtocol(repeatedModel, { ...request, requestId: "2".repeat(32) }, undefined,
      nf1291MockEditor(request, async (call) => {
        if (call.name === "aiworkhub_worker_source_graph_query" && call.input.target === second) repeatedExactReads += 1;
        return { ok: true, content: "bounded graph" };
      })),
    /vscode_lm_source_graph_no_progress/,
  );
  assert.strictEqual(repeatedExactReads, 1, "duplicate exact reads stop before a second live lookup");
}

// NF-2026-00023: glm-5.3 reached forced staging needing the API of a file it had
// to call (declared writable, but not the next required output), was refused,
// and died as vscode_lm_semantic_edit_stage_required. A declared dependency must
// be readable while staging; an undeclared file must still be refused unexecuted;
// and the total read cap must still bound the request.
async function nf202600023DeclaredDependencyReadDuringForcedStaging() {
  const first = "src/first.js";
  const second = "src/second.js";
  const dep = "src/dep.js";
  const outside = "src/outside.js";
  const request = {
    requestId: "3".repeat(32),
    request_kind: "worker",
    prompt: "Edit both required files; src/first.js calls into src/dep.js.",
    allowedWrites: [first, second, dep],
    required_outputs: [first, second],
    path_contracts: {
      [first]: { action: "edit", current_sha256: "a".repeat(64), line_count: 1, parent_existed: true },
      [second]: { action: "edit", current_sha256: "b".repeat(64), line_count: 1, parent_existed: true },
      [dep]: { action: "edit", current_sha256: "c".repeat(64), line_count: 1, parent_existed: true },
    },
    initial_source_graph_result: { ok: true, content: "prefetched graph" },
  };
  const toolRequest = (name, input) => JSON.stringify({
    schema_id: internals.constants.VSCODE_LM_TOOL_REQUEST_SCHEMA, name, input,
  });
  const readFile = (path) => toolRequest("aiworkhub_worker_source_graph_query", {
    mode: "file", query: path, target: path, workflow_stage: "implementation",
  });
  const readBody = (path, symbol) => toolRequest("aiworkhub_worker_source_graph_query", {
    mode: "body", query: symbol, target: path, workflow_stage: "implementation",
  });
  const stage = (path, text) => toolRequest("aiworkhub_manager_semantic_edit_stage", {
    operation: "replace_range", file_path: path, start_line: 1, end_line: 1,
    expected_first_line: "const before = 0;", expected_last_line: "const before = 0;", new: text,
  });
  let discoveryNumber = 0;
  const discover = () => toolRequest("aiworkhub_worker_source_graph_query", {
    mode: "focus", query: `orientation-${++discoveryNumber}`, workflow_stage: "implementation",
  });
  // NF-2026-01632: forced staging starts after VSCODE_LM_STALL_TURNS turns without
  // progress, and the first edit is progress. Its stalled window idles on a tool
  // that is not Source Graph, so the without-edit budget stays whole for the
  // forced-stage reads under test.
  const stall = internals.constants.VSCODE_LM_STALL_TURNS;
  const idle = () => toolRequest("aiworkhub_worker_session_current_state", { limit: 1 });

  // Scenario 1: an explicit first edit, once the worker stalls, enters forced
  // staging; undeclared reads are refused while a declared dependency read still executes.
  const executed = [];
  const stageInstructions = [];
  let discoveryTurns = 0;
  let stagedFirst = false;
  let plan = null;
  const model = {
    capabilities: { toolCalling: false },
    sendRequest: async (messages) => {
      discoveryTurns += 1;
      const last = messages[messages.length - 1];
      const instruction = last && last.role === "user" ? String(last.content) : "";
      const forcedStage = instruction.startsWith("Required output ");
      const nextStageInstruction = stagedFirst &&
        instruction.includes("Required output " + second);
      if (forcedStage || nextStageInstruction) stageInstructions.push(instruction);
      let value;
      if (!stagedFirst && discoveryTurns >= 2) {
        stagedFirst = true;
        value = stage(first, "const first = dep();\n");
      } else {
        if (!plan && nextStageInstruction && discoveryTurns > stall + 2) {
          plan = [readFile(dep), readFile(outside), stage(second, "const second = 2;\n")];
        }
        value = plan && plan.length ? plan.shift() : stagedFirst ? idle() : discover();
      }
      return { stream: (async function* stream() { yield { value }; }()) };
    },
  };
  const final = JSON.parse(await internals.runVscodeLmTextProtocol(
    model, request, undefined, nf1291MockEditor(request, async (call) => {
      if (call.name === "aiworkhub_worker_source_graph_query" && call.input.mode === "file") {
        executed.push(call.input.target);
      }
      return { ok: true, content: "bounded graph" };
    }),
  ));
  assert.deepStrictEqual(final.edits, []);
  assert.deepStrictEqual(executed, [dep],
    "the declared dependency must be read; the undeclared file must never execute");
  assert.ok(stageInstructions.length > 0);
  assert.ok(stageInstructions.every((text) => text.includes("read-only Source Graph lookup")),
    "the text-protocol stage instruction must tell the worker declared reads remain available");

  // Scenario 2: the total cap holds even when every target is declared.
  const cappedExecuted = [];
  let cappedTurns = 0;
  let cappedFirst = false;
  let cappedPlan = null;
  const cappedModel = {
    capabilities: { toolCalling: false },
    sendRequest: async (messages) => {
      cappedTurns += 1;
      const last = messages[messages.length - 1];
      const instruction = last && last.role === "user" ? String(last.content) : "";
      let value;
      if (!cappedFirst && cappedTurns >= 2) {
        cappedFirst = true;
        value = stage(first, "const first = 1;\n");
      } else {
        if (!cappedPlan && cappedFirst && cappedTurns > stall + 2 &&
            instruction.includes("Required output " + second)) {
          cappedPlan = [readFile(dep), readFile(dep), readBody(dep, "depSymbol"),
            readFile(second), readBody(second, "secondSymbol"),
            readFile(first), stage(second, "const second = 2;\n")];
        }
        value = cappedPlan && cappedPlan.length ? cappedPlan.shift() : cappedFirst ? idle() : discover();
      }
      return { stream: (async function* stream() { yield { value }; }()) };
    },
  };
  const cappedFinal = JSON.parse(await internals.runVscodeLmTextProtocol(
    cappedModel, { ...request, requestId: "4".repeat(32) }, undefined, nf1291MockEditor(request, async (call) => {
      if (call.name === "aiworkhub_worker_source_graph_query" &&
          (call.input.mode === "file" || call.input.mode === "body")) {
        cappedExecuted.push(call.input.target);
      }
      return { ok: true, content: "bounded graph" };
    }),
  ));
  assert.deepStrictEqual(cappedFinal.edits, []);
  assert.deepStrictEqual(cappedExecuted, [dep, dep, second, second],
    "the duplicate consumes no slot, but the fifth distinct forced-stage read is refused");
}

// NF988 live failures: after forced staging rejects one non-stage request, GLM
// can spend the corrective turn on explanatory prose before it emits the exact
// required stage request. Permit that second bounded correction, then prove a
// third violation for the same missing output still terminalizes.
async function nf988TwoBoundedCorrectionsDuringForcedStaging() {
  const first = "src/first.js";
  const second = "src/second.js";
  const request = {
    requestId: "9".repeat(32),
    request_kind: "worker",
    prompt: "Edit both required files.",
    allowedWrites: [first, second],
    required_outputs: [first, second],
    path_contracts: {
      [first]: { action: "edit", current_sha256: "a".repeat(64), line_count: 1, parent_existed: true },
      [second]: { action: "edit", current_sha256: "b".repeat(64), line_count: 1, parent_existed: true },
    },
    initial_source_graph_result: { ok: true, content: "prefetched graph" },
  };
  const toolRequest = (name, input) => JSON.stringify({
    schema_id: internals.constants.VSCODE_LM_TOOL_REQUEST_SCHEMA, name, input,
  });
  const discover = (index) => toolRequest("aiworkhub_worker_source_graph_query", {
    mode: "focus", query: `orientation-${index}`, workflow_stage: "implementation",
  });
  const stage = (path, value) => toolRequest("aiworkhub_manager_semantic_edit_stage", {
    operation: "replace_range", file_path: path, start_line: 1, end_line: 1,
    expected_first_line: "const before = 0;", expected_last_line: "const before = 0;", new: value,
  });
  const rejected = toolRequest("aiworkhub_manager_source_graph_query", {
    mode: "file", query: second, target: second, workflow_stage: "implementation",
  });
  const scripted = (plan) => ({
    capabilities: { toolCalling: false },
    sendRequest: async () => {
      const value = plan.shift();
      return { stream: (async function* stream() { yield { value }; }()) };
    },
  });

  const invoked = [];
  // NF-2026-01632: forced staging starts after VSCODE_LM_STALL_TURNS turns without
  // progress, and the first stage is progress, so the stalled discovery follows it.
  const discoveryReads = internals.constants.VSCODE_LM_STALL_TURNS + 1;
  const discovery = [discover(0), stage(first, "const first = 1;\n"),
    ...Array.from({ length: discoveryReads - 1 }, (_, index) => discover(index + 1))];
  const recovered = JSON.parse(await internals.runVscodeLmTextProtocol(
    scripted([
      ...discovery,
      rejected,
      "I understand the correction and will stage the required output next.",
      stage(second, "const second = 2;\n"),
    ]),
    request,
    undefined,
    nf1291MockEditor(request, async (call) => {
      invoked.push(call.name);
      return { ok: true, content: "bounded graph" };
    }),
  ));
  assert.deepStrictEqual(recovered.edits, []);
  assert.deepStrictEqual(invoked, Array.from({ length: discoveryReads }, () => "aiworkhub_worker_source_graph_query"),
    "the rejected non-stage request must not execute while two corrective turns remain bounded");

  let failureInvocations = 0;
  const failure = await internals.runVscodeLmTextProtocol(
    scripted([
      ...discovery,
      rejected,
      "First explanatory response.",
      "Second explanatory response.",
    ]),
    { ...request, requestId: "a".repeat(32) },
    undefined,
    nf1291MockEditor(request, async (call) => {
      assert.strictEqual(call.name, "aiworkhub_worker_source_graph_query",
        "a rejected non-stage request must never execute");
      failureInvocations += 1;
      return { ok: true, content: "bounded graph" };
    }),
  ).then(() => assert.fail("a third forced-stage violation must fail"), (err) => err);
  assert.strictEqual(failureInvocations, discoveryReads);
  assert.match(String(failure.message), /vscode_lm_semantic_edit_stage_required/);
  // NF-2026-02233: the first forced-staging invalid-JSON reply records its corrective turn.
  assert.deepStrictEqual(
    failure.protocolTrace.slice(-4).map((entry) => entry.outcome),
    [
      "non_stage_tool_rejected",
      "vscode_lm_text_protocol_invalid_json",
      "invalid_json_corrected",
      "vscode_lm_text_protocol_invalid_json",
    ],
  );
}

// NF-2026-00032: outside forced staging glm-5.3 named a response-schema id as a
// tool, and that first slip killed the request with an empty trace. The first
// unknown name must get exactly one corrective, non-executing tool_result that
// names the allowlist, and the run must continue; any second violation (here a
// different, wrong-role name) fails structurally with the trace and preview kept.
async function nf202600032UnknownToolOutsideForcedStaging() {
  const schemaIdName = "aiworkhub.vscode_lm.semantic_edit_response_placeholder";
  const request = {
    requestId: "5".repeat(32),
    request_kind: "worker",
    prompt: "Fix src/app.py.",
    allowedWrites: ["src/app.py"],
    path_contracts: {
      "src/app.py": { action: "edit", current_sha256: "a".repeat(64), line_count: 2, parent_existed: true },
    },
    initial_source_graph_result: { ok: true, content: "prefetched graph" },
  };
  const toolRequest = (name, input) => JSON.stringify({
    schema_id: internals.constants.VSCODE_LM_TOOL_REQUEST_SCHEMA, name, input,
  });
  let discoveryNumber = 0;
  const discover = () => toolRequest("aiworkhub_worker_source_graph_query", {
    mode: "focus", query: `orientation-${++discoveryNumber}`, workflow_stage: "implementation",
  });
  const unknown = toolRequest(schemaIdName, { summary: "placeholder" });
  const finalEdit = JSON.stringify({
    schema_id: internals.constants.VSCODE_LM_EDIT_RESPONSE_SCHEMA,
    summary: "fixed",
    edits: [{ path: "src/app.py", ranges: [{ start_line: 2, end_line: 2, new: "fixed" }] }],
    creates: [],
  });
  const scripted = (plan, correctives) => ({
    capabilities: { toolCalling: false },
    sendRequest: async (messages) => {
      const last = messages[messages.length - 1];
      let parsed = null;
      try { parsed = JSON.parse(String(last && last.content)); } catch (_err) { /* not a tool result */ }
      if (parsed && parsed.result && parsed.result.corrective === true) correctives.push(parsed);
      const value = plan.shift();
      return { stream: (async function* stream() { yield { value }; }()) };
    },
  });

  // Scenario 1: one slip is corrected without executing it, and the run completes.
  const invoked = [];
  const correctives = [];
  const final = JSON.parse(await internals.runVscodeLmTextProtocol(
    scripted([discover(), discover(), unknown, discover(), finalEdit], correctives),
    request, undefined, nf1291MockEditor(request, async (call) => {
      invoked.push(call.name);
      return { ok: true, content: "bounded graph" };
    }),
  ));
  assert.deepStrictEqual(final.edits, []);
  assert.deepStrictEqual(invoked, [
    "aiworkhub_worker_source_graph_query",
    "aiworkhub_worker_source_graph_query",
    "aiworkhub_worker_source_graph_query",
  ], "the unknown name must never execute; the run must continue after the correction");
  assert.strictEqual(correctives.length, 1, "exactly one corrective result");
  assert.strictEqual(correctives[0].schema_id, internals.constants.VSCODE_LM_TOOL_RESULT_SCHEMA);
  assert.strictEqual(correctives[0].name, schemaIdName);
  assert.deepStrictEqual(correctives[0].result,
    { ok: false, error: "vscode_lm_tool_not_allowed", corrective: true });
  assert.ok(correctives[0].instruction.includes("aiworkhub_worker_source_graph_query"),
    "the corrective result must name the allowlisted tools");

  // Scenario 2: a second violation, whatever its name, fails structurally.
  const repeatInvoked = [];
  const repeatCorrectives = [];
  const error = await internals.runVscodeLmTextProtocol(
    scripted([discover(), unknown, discover(),
      toolRequest("aiworkhub_manager_source_graph_query", { mode: "focus", query: "wrong role" }),
      finalEdit], repeatCorrectives),
    { ...request, requestId: "6".repeat(32) }, undefined, async (call) => {
      repeatInvoked.push(call.name);
      return { ok: true, content: "bounded graph" };
    },
  ).then(() => assert.fail("a second tool-name violation must fail"), (err) => err);
  assert.match(String(error.message), /^vscode_lm_tool_not_allowed:aiworkhub_manager_source_graph_query$/);
  assert.strictEqual(repeatCorrectives.length, 1, "only the first violation is corrected");
  assert.deepStrictEqual(repeatInvoked, [
    "aiworkhub_worker_source_graph_query",
    "aiworkhub_worker_source_graph_query",
  ], "neither rejected name may execute");
  assert.ok(Array.isArray(error.protocolTrace) && error.protocolTrace.length > 0, "turn trace must be kept");
  assert.deepStrictEqual(
    error.protocolTrace.filter((entry) => entry.outcome === "tool_not_allowed").map((entry) => entry.rejectedTool),
    [schemaIdName, "aiworkhub_manager_source_graph_query"],
  );
  // The preview is the (redacted) offending response; long tool-name tokens are
  // redacted by the shared preview sanitizer, so assert on its query text.
  assert.ok(error.protocolPreview.includes("wrong role"),
    "the protocol preview must carry the offending response");
}

async function nf998TextSourceGraphDuplicateStopsLiveLoop() {
  const graph = "aiworkhub_worker_source_graph_query";
  const request = {
    requestId: "d".repeat(32), request_kind: "worker", prompt: "Inspect graph.", allowedWrites: [],
  };
  const toolRequest = (query) => JSON.stringify({
    schema_id: internals.constants.VSCODE_LM_TOOL_REQUEST_SCHEMA,
    name: graph,
    input: { mode: "focus", query, target: null, workflow_stage: "implementation" },
  });
  // NF-2026-02246: the run ends on the repeat after VSCODE_LM_MAX_IDENTICAL_SOURCE_GRAPH_REPEATS duplicates.
  const outputs = [toolRequest("src/app.py"), toolRequest("  src/app.py  "),
    ...Array.from({ length: internals.constants.VSCODE_LM_MAX_IDENTICAL_SOURCE_GRAPH_REPEATS },
      () => toolRequest("src/app.py"))];
  const receipts = [];
  const model = {
    capabilities: { toolCalling: false },
    sendRequest: async (messages) => {
      const last = messages[messages.length - 1];
      try {
        const receipt = JSON.parse(String(last && last.content));
        if (receipt.schema_id === internals.constants.VSCODE_LM_TOOL_RESULT_SCHEMA) receipts.push(receipt);
      } catch (_err) { /* initial prompt */ }
      const value = outputs.shift();
      return { stream: (async function* stream() { yield { value }; }()) };
    },
  };
  let liveCalls = 0;
  const failure = await internals.runVscodeLmTextProtocol(model, request, undefined, async () => {
    liveCalls += 1;
    return { ok: true, content: "indexed graph" };
  }).then(() => assert.fail("a repeated duplicate must stop"), (error) => error);
  assert.strictEqual(liveCalls, 1, "identical Source Graph requests must not execute twice");
  assert.strictEqual(receipts[1].result.schema_id, "aiworkhub.vscode_lm.source_graph_duplicate.v1");
  assert.strictEqual(receipts[1].result.duplicate, true);
  assert.strictEqual(failure.message, "vscode_lm_source_graph_no_progress");
  let nextTurn = 0;
  let nextLiveCalls = 0;
  const nextModel = {
    capabilities: { toolCalling: false },
    sendRequest: async () => {
      const value = nextTurn++ === 0 ? toolRequest("src/app.py") : JSON.stringify({
        schema_id: internals.constants.VSCODE_LM_EDIT_RESPONSE_SCHEMA,
        summary: "inspected", edits: [], creates: [],
      });
      return { stream: (async function* stream() { yield { value }; }()) };
    },
  };
  await internals.runVscodeLmTextProtocol(nextModel, request, undefined, async () => {
    nextLiveCalls += 1;
    return { ok: true, content: "indexed graph" };
  });
  assert.strictEqual(nextLiveCalls, 1, "a new run cannot inherit the previous request's guard");
}

async function nf998SourceGraphBoundaryAndStageReset() {
  const graph = "aiworkhub_worker_source_graph_query";
  const toolRequest = (name, input) => JSON.stringify({
    schema_id: internals.constants.VSCODE_LM_TOOL_REQUEST_SCHEMA, name, input,
  });
  const focus = (query) => toolRequest(graph, {
    mode: "focus", query, target: null, workflow_stage: "implementation",
  });
  const final = JSON.stringify({
    schema_id: internals.constants.VSCODE_LM_EDIT_RESPONSE_SCHEMA,
    summary: "inspected", edits: [], creates: [],
  });
  const scripted = (outputs, receipts) => ({
    capabilities: { toolCalling: false },
    sendRequest: async (messages) => {
      const last = messages[messages.length - 1];
      try {
        const receipt = JSON.parse(String(last && last.content));
        if (receipt.schema_id === internals.constants.VSCODE_LM_TOOL_RESULT_SCHEMA) receipts.push(receipt);
      } catch (_err) { /* prompt or stage instruction */ }
      const value = outputs.shift();
      return { stream: (async function* stream() { yield { value }; }()) };
    },
  });
  const receipts = [];
  const invoked = [];
  const result = await internals.runVscodeLmTextProtocol(scripted([
    focus("alpha"), focus("alpha"),
    toolRequest(graph, { mode: "body", query: "alpha", target: "src/app.py", workflow_stage: "implementation" }),
    focus("alpha"),
    focus("beta"),
    toolRequest(graph, { mode: "focus", query: "beta", target: null, workflow_stage: "validation" }),
    toolRequest("aiworkhub_worker_session_current_state", {}),
    final,
  ], receipts), {
    requestId: "e".repeat(32), request_kind: "worker", prompt: "Inspect graph.", allowedWrites: [],
  }, undefined, async (call) => {
    invoked.push(call.name);
    return { ok: true, content: "tool data" };
  });
  assert.strictEqual(result, final);
  assert.deepStrictEqual(invoked, [graph, graph, graph, graph, graph,
    "aiworkhub_worker_session_current_state"],
  "mode, query, and stage transitions execute; the duplicate and unrelated tool do not affect each other");
  assert.strictEqual(receipts[1].result.schema_id, "aiworkhub.vscode_lm.source_graph_duplicate.v1");

  const stageReceipts = [];
  const stageCalls = [];
  const stageResult = JSON.parse(await internals.runVscodeLmTextProtocol(scripted([
    focus("alpha"), focus("alpha"),
    toolRequest("aiworkhub_manager_semantic_edit_stage", {
      operation: "replace_range", file_path: "src/app.js", start_line: 1, end_line: 1,
      expected_first_line: "const fixed = false;", expected_last_line: "const fixed = false;",
      new: "const fixed = true;\n",
    }),
    focus("alpha"),
    toolRequest("aiworkhub_manager_semantic_edit_finalize", { summary: "fixed" }),
  ], stageReceipts), {
    requestId: "f".repeat(32), request_kind: "worker", prompt: "Fix src/app.js.",
    allowedWrites: ["src/app.js"],
    path_contracts: {
      "src/app.js": { action: "edit", current_sha256: "a".repeat(64), line_count: 1, parent_existed: true },
    },
    initial_source_graph_result: { ok: true, content: "prefetched graph" },
  }, undefined, nf1291MockEditor({ path_contracts: {
    "src/app.js": { current_sha256: "a".repeat(64) },
  } }, async (call) => {
    stageCalls.push(call.name);
    return { ok: true, content: "graph" };
  })));
  assert.deepStrictEqual(stageCalls, [graph, graph], "successful staging resets the duplicate guard");
  assert.deepStrictEqual(stageResult.edits, []);
  assert.strictEqual(stageReceipts[1].result.duplicate, true);
  assert.strictEqual(stageReceipts[2].result.idempotent_replay, false);
}

async function nf998NativeSourceGraphDuplicateStopsLiveLoop() {
  const graph = "aiworkhub_worker_source_graph_query";
  let turn = 0;
  const pairedResults = [];
  const model = {
    capabilities: { toolCalling: true },
    sendRequest: async (messages) => {
      turn += 1;
      for (const part of messages[messages.length - 1].content || []) {
        if (part && part.content && part.content[0] && part.content[0].value) {
          pairedResults.push({ callId: part.callId, result: JSON.parse(part.content[0].value) });
        }
      }
      return { stream: (async function* stream() {
        yield {
          callId: `duplicate-${turn}`, name: graph,
          input: { mode: "focus", query: turn === 2 ? "  alpha  " : "alpha", workflow_stage: "implementation" },
        };
      }()) };
    },
  };
  let liveCalls = 0;
  const failure = await internals.runVscodeLmAgent(model, {
    requestId: "1".repeat(32), request_kind: "worker", prompt: "Inspect graph.", allowedWrites: [],
  }, undefined, async () => {
    liveCalls += 1;
    return { ok: true, content: "graph" };
  }).then(() => assert.fail("native duplicate loop must stop"), (error) => error);
  assert.strictEqual(liveCalls, 1);
  // NF-2026-02246: every exact repeat up to the bound gets the duplicate receipt.
  const repeats = internals.constants.VSCODE_LM_MAX_IDENTICAL_SOURCE_GRAPH_REPEATS;
  assert.deepStrictEqual(pairedResults.map((part) => part.callId),
    Array.from({ length: repeats + 1 }, (_, index) => `duplicate-${index + 1}`),
    "native tool results must pair with their provider call IDs");
  assert.deepStrictEqual(pairedResults[0].result, { ok: true, content: "graph" });
  for (const part of pairedResults.slice(1)) {
    assert.strictEqual(part.result.schema_id, "aiworkhub.vscode_lm.source_graph_duplicate.v1");
  }
  assert.strictEqual(failure.message, "vscode_lm_source_graph_no_progress");
  assert.ok(turn < internals.constants.VSCODE_LM_STALL_TURNS, "the duplicate guard fails before the stall watchdog");
}

async function nf998ForcedStageDuplicateAfterReadCap() {
  const graph = "aiworkhub_worker_source_graph_query";
  const first = "src/first.js";
  const second = "src/second.js";
  const dependency = "src/dep.js";
  const toolRequest = (name, input) => JSON.stringify({
    schema_id: internals.constants.VSCODE_LM_TOOL_REQUEST_SCHEMA, name, input,
  });
  const bodyRead = toolRequest(graph, {
    mode: "body", query: "depSymbol", target: dependency, workflow_stage: "implementation",
  });
  // NF-2026-01632: forced staging starts after VSCODE_LM_STALL_TURNS turns without
  // progress, and the first stage is progress, so the stalled reads follow it.
  const outputs = [
    toolRequest(graph, { mode: "focus", query: "orientation-0", workflow_stage: "implementation" }),
    toolRequest("aiworkhub_manager_semantic_edit_stage", {
      operation: "replace_range", file_path: first, start_line: 1, end_line: 1,
      expected_first_line: "const first = 0;", expected_last_line: "const first = 0;",
      new: "const first = 1;\n",
    }),
    ...Array.from({ length: internals.constants.VSCODE_LM_STALL_TURNS }, (_, index) => toolRequest(graph, {
      mode: "focus", query: `orientation-${index + 1}`, workflow_stage: "implementation",
    })),
    toolRequest(graph, {
      mode: "file", query: dependency, target: dependency, workflow_stage: "implementation",
    }),
    bodyRead,
    toolRequest(graph, {
      mode: "body", query: "differentSymbol", target: dependency, workflow_stage: "implementation",
    }),
    ...Array.from({ length: internals.constants.VSCODE_LM_MAX_IDENTICAL_SOURCE_GRAPH_REPEATS + 1 }, () => bodyRead),
  ];
  const receipts = [];
  const model = {
    capabilities: { toolCalling: false },
    sendRequest: async (messages) => {
      const last = messages[messages.length - 1];
      try {
        const receipt = JSON.parse(String(last && last.content));
        if (receipt.schema_id === internals.constants.VSCODE_LM_TOOL_RESULT_SCHEMA) receipts.push(receipt);
      } catch (_err) { /* prompt or stage instruction */ }
      const value = outputs.shift();
      return { stream: (async function* stream() { yield { value }; }()) };
    },
  };
  const liveDependencyReads = [];
  const failure = await internals.runVscodeLmTextProtocol(model, {
    requestId: "2".repeat(32), request_kind: "worker", prompt: "Edit two files.",
    allowedWrites: [first, second, dependency], required_outputs: [first, second],
    path_contracts: {
      [first]: { action: "edit", current_sha256: "a".repeat(64), line_count: 1, parent_existed: true },
      [second]: { action: "edit", current_sha256: "b".repeat(64), line_count: 1, parent_existed: true },
      [dependency]: { action: "edit", current_sha256: "c".repeat(64), line_count: 1, parent_existed: true },
    },
    initial_source_graph_result: { ok: true, content: "prefetched graph" },
  }, undefined, nf1291MockEditor({ path_contracts: {
    [first]: { current_sha256: "a".repeat(64) }, [second]: { current_sha256: "b".repeat(64) },
  } }, async (call) => {
    if (call.name === graph && call.input.target === dependency) liveDependencyReads.push(call.input.mode);
    return { ok: true, content: "bounded graph" };
  })).then(() => assert.fail("a capped duplicate must stop the run"), (error) => error);
  assert.deepStrictEqual(liveDependencyReads, ["file", "body"]);
  // NF-2026-02246: the repeats after the read cap each get the typed duplicate
  // receipt, never a live read, until the bounded no-progress guard ends the run.
  const capIndex = receipts.findLastIndex((receipt) =>
    receipt.result.error === "vscode_lm_semantic_edit_stage_required");
  assert.ok(capIndex >= 0, "a new query remains subject to the two-read cap");
  const repeats = receipts.slice(capIndex + 1);
  assert.ok(repeats.length >= 1 && repeats.length <= internals.constants.VSCODE_LM_MAX_IDENTICAL_SOURCE_GRAPH_REPEATS);
  assert.ok(repeats.every((receipt) => receipt.result.schema_id === "aiworkhub.vscode_lm.source_graph_duplicate.v1"),
    "every duplicate after the read cap gets the typed receipt");
  assert.strictEqual(failure.message, "vscode_lm_source_graph_no_progress");
}

// NF-2026-01179: the measured production spin was a GLM worker that issued 23
// consecutive Source Graph turns and nothing else, then died as the untruthful
// vscode_lm_agent_turn_limit. Every query is distinct, so the repeated-identity
// half of the guard can never see it. NF-2026-01632: no turn limit exists any
// more; the spin fails closed as vscode_lm_source_graph_no_progress after
// executing every call inside the 16-call without-edit budget. Nothing is staged,
// so no endgame can be armed, and the no-endgame stall window equals that budget:
// the budget may never shrink below that window, which is what made it preempt the
// typed forced-stage receipts. The spin below owes a declared required output the
// whole time; the second half of this test pins the identical bound for a
// writable request that owes nothing, because the budget counts every request.
async function nf1179PureSourceGraphSpinFailsClosedBeforeTurnLimit() {
  const file = "src/spin.js";
  let modelTurns = 0;
  let liveCalls = 0;
  const model = {
    capabilities: { toolCalling: false },
    sendRequest: async () => {
      modelTurns += 1;
      const value = JSON.stringify({
        schema_id: internals.constants.VSCODE_LM_TOOL_REQUEST_SCHEMA,
        name: "aiworkhub_worker_source_graph_query",
        input: { mode: "focus", query: `spin-${modelTurns}`, workflow_stage: "implementation" },
      });
      return { stream: (async function* stream() { yield { value }; }()) };
    },
  };
  const failure = await internals.runVscodeLmTextProtocol(model, {
    requestId: "b".repeat(32),
    request_kind: "worker",
    prompt: "Edit the required file.",
    allowedWrites: [file],
    required_outputs: [file],
    path_contracts: {
      [file]: { action: "edit", current_sha256: "a".repeat(64), line_count: 1, parent_existed: true },
    },
  }, undefined, async () => {
    liveCalls += 1;
    return { ok: true, content: "bounded graph" };
  }).then(() => assert.fail("a pure Source Graph spin must never finalize"), (error) => error);
  assert.strictEqual(failure.message, "vscode_lm_source_graph_no_progress");
  // The acknowledging read opens a fresh stall window but counts against the budget,
  // so the budget refuses the 17th read one turn before the no-endgame watchdog would.
  const budget = internals.constants.VSCODE_LM_MAX_SOURCE_GRAPH_WITHOUT_EDIT;
  assert.strictEqual(liveCalls, budget,
    "every call inside the without-edit budget executes; the next one is refused");
  assert.strictEqual(modelTurns, budget + 1,
    `the spin must stop at the without-edit budget (stopped at turn ${modelTurns})`);
  assert.deepStrictEqual(failure.protocolTrace.at(-1),
    { turn: budget, phase: "source_graph", outcome: "duplicate_no_progress" });
  assert.ok(
    internals.constants.VSCODE_LM_MAX_SOURCE_GRAPH_WITHOUT_EDIT >=
      internals.constants.VSCODE_LM_NO_ENDGAME_STALL_TURNS,
    "the without-edit budget may never be smaller than the stall window the protocol grants",
  );

  // The other half of the accounting, pinned here so the two directions stay
  // together: the identical spin that owes no declared required output is the
  // shape the protocol protects least, not most, so the budget must count it as
  // well. While nothing is staged a writable request is never forced into a
  // phase change, so the no-progress bound itself ends it, as the truthful
  // vscode_lm_source_graph_no_progress rather than a turn limit. It fails
  // closed on exactly the same bound as the spin above.
  let openTurns = 0;
  let openCalls = 0;
  const openModel = {
    capabilities: { toolCalling: false },
    sendRequest: async () => {
      openTurns += 1;
      const value = JSON.stringify({
        schema_id: internals.constants.VSCODE_LM_TOOL_REQUEST_SCHEMA,
        name: "aiworkhub_worker_source_graph_query",
        input: { mode: "focus", query: `open-${openTurns}`, workflow_stage: "implementation" },
      });
      return { stream: (async function* stream() { yield { value }; }()) };
    },
  };
  const openFailure = await internals.runVscodeLmTextProtocol(openModel, {
    requestId: "c".repeat(32),
    request_kind: "worker",
    prompt: "Inspect the graph.",
    allowedWrites: [file],
    path_contracts: {
      [file]: { action: "edit", current_sha256: "a".repeat(64), line_count: 1, parent_existed: true },
    },
  }, undefined, async () => {
    openCalls += 1;
    return { ok: true, content: "bounded graph" };
  }).then(() => assert.fail("an unbounded discovery loop must still fail"), (error) => error);
  assert.match(String(openFailure.message), /vscode_lm_source_graph_no_progress/);
  assert.strictEqual(openCalls, budget,
    "a writable request with no required_outputs is counted on the same budget");
  assert.strictEqual(openTurns, budget + 1,
    `a spin with nothing owed must stop at the without-edit budget (stopped at turn ${openTurns})`);
}

// NF-2026-01179: the per-missing-output correction budget is only armed once
// forced staging begins, so the two-strike invalid-JSON budget has to stay armed
// until exactly that point. This run stages a required output on its second turn
// -- far inside VSCODE_LM_STALL_TURNS -- and then answers in plain
// prose. Keying the invalid-JSON budget off "nothing is staged yet" left it with
// no bound at all for the rest of the discovery phase; it must stop on the second
// prose reply instead.
async function nf1179EarlyStagedPlainTextStaysBounded() {
  const first = "src/first.js";
  const second = "src/second.js";
  const outputs = [
    JSON.stringify({
      schema_id: internals.constants.VSCODE_LM_TOOL_REQUEST_SCHEMA,
      name: "aiworkhub_worker_source_graph_query",
      input: { mode: "focus", query: "orientation", workflow_stage: "implementation" },
    }),
    JSON.stringify({
      schema_id: internals.constants.VSCODE_LM_TOOL_REQUEST_SCHEMA,
      name: "aiworkhub_manager_semantic_edit_stage",
      input: {
        operation: "replace_range", file_path: first, start_line: 1, end_line: 1,
        expected_first_line: "const first = 0;", expected_last_line: "const first = 0;",
        new: "const first = 1;\n",
      },
    }),
    "I staged the first file. Let me explain how I plan to handle the second one.",
    "Still explaining in prose, with no transport envelope anywhere in this reply.",
  ];
  let modelTurns = 0;
  let sourceGraphCalls = 0;
  const model = {
    capabilities: { toolCalling: false },
    sendRequest: async () => {
      modelTurns += 1;
      const value = outputs.shift();
      return { stream: (async function* stream() { yield { value }; }()) };
    },
  };
  const failure = await internals.runVscodeLmTextProtocol(model, {
    requestId: "d".repeat(32),
    request_kind: "worker",
    prompt: "Edit both required files.",
    allowedWrites: [first, second],
    required_outputs: [first, second],
    path_contracts: {
      [first]: { action: "edit", current_sha256: "a".repeat(64), line_count: 1, parent_existed: true },
      [second]: { action: "edit", current_sha256: "b".repeat(64), line_count: 1, parent_existed: true },
    },
    initial_source_graph_result: { ok: true, content: "prefetched graph" },
  }, undefined, nf1291MockEditor({ path_contracts: {
    [first]: { current_sha256: "a".repeat(64) }, [second]: { current_sha256: "b".repeat(64) },
  } }, async () => {
    sourceGraphCalls += 1;
    return { ok: true, content: "bounded graph" };
  })).then(() => assert.fail("an early-staged prose run must never finalize"), (error) => error);
  // The bound this test exists for is unchanged: the run still stops on the
  // second prose reply, at turn 4, instead of drifting through the discovery
  // phase. Only the identity it reports changed. src/second.js was declared
  // required and never staged, so the transport error named the symptom and hid
  // the cause; the forced-stage identity names the output that is still owed.
  // The nothing-owed counterpart below keeps the transport identity covered.
  assert.match(String(failure.message), /vscode_lm_semantic_edit_stage_required/);
  assert.doesNotMatch(String(failure.message), /vscode_lm_agent_turn_limit/);
  assert.strictEqual(failure.missingRequiredOutput, second,
    "the failure must name the required output that was never staged");
  assert.strictEqual(failure.missingRequiredAction, "replace_range");
  assert.strictEqual(modelTurns, 4,
    "the two-strike invalid-JSON budget stays armed until forced staging arms the other one");
  assert.ok(modelTurns < internals.constants.VSCODE_LM_STALL_TURNS,
    "an early-staged prose run must not drift through the whole stall window unbounded");
  assert.strictEqual(sourceGraphCalls, 1, "the staged edit is offline and only the read executes");
}

// NF-2026-01179: the counterpart of the run above, and the reason the transport
// identity is still reachable. The same two-strike invalid-JSON bound trips on
// the same relative turn, but this request declares no required output, so there
// is no staging instruction to give and the malformed reply really is the whole
// story. vscode_lm_text_protocol_invalid_json must stay the outcome here.
async function nf1179InvalidJsonStaysTransportErrorWhenNothingIsOwed() {
  const only = "src/only.js";
  const outputs = [
    JSON.stringify({
      schema_id: internals.constants.VSCODE_LM_TOOL_REQUEST_SCHEMA,
      name: "aiworkhub_worker_source_graph_query",
      input: { mode: "focus", query: "orientation", workflow_stage: "implementation" },
    }),
    "Here is my plan for the file, described entirely in prose.",
    "Still prose, and still no transport envelope anywhere in this reply.",
  ];
  let modelTurns = 0;
  const model = {
    capabilities: { toolCalling: false },
    sendRequest: async () => {
      modelTurns += 1;
      const value = outputs.shift();
      return { stream: (async function* stream() { yield { value }; }()) };
    },
  };
  const failure = await internals.runVscodeLmTextProtocol(model, {
    requestId: "e".repeat(32),
    request_kind: "worker",
    prompt: "Edit the file only if the discovery says it needs it.",
    allowedWrites: [only],
    required_outputs: [],
    path_contracts: {
      [only]: { action: "edit", current_sha256: "c".repeat(64), line_count: 1, parent_existed: true },
    },
    initial_source_graph_result: { ok: true, content: "prefetched graph" },
  }, undefined, async () => ({ ok: true, content: "bounded graph" }))
    .then(() => assert.fail("a prose-only run must never finalize"), (error) => error);
  assert.match(String(failure.message), /vscode_lm_text_protocol_invalid_json/);
  assert.doesNotMatch(String(failure.message), /vscode_lm_semantic_edit_stage_required/);
  assert.doesNotMatch(String(failure.message), /vscode_lm_agent_turn_limit/);
  assert.strictEqual(modelTurns, 3,
    "the two-strike bound is unchanged when the request owes no declared output");
}

// NF-2026-01179: the two-strike invalid-JSON bound reports the forced-stage
// identity only once the protocol has actually asked for a stage. This request
// does declare required outputs, but it answers in prose from its very first
// turn -- before Source Graph is acknowledged and before any stage instruction
// was ever issued -- so nothing about it is a staging failure. Blaming the
// unstaged output there names the wrong cause; the malformed transport reply is
// the whole story and vscode_lm_text_protocol_invalid_json is the honest
// identity. The early-staged run above is the case that earns the other one.
async function nf1179ProseBeforeAnyStageInstructionStaysTransportError() {
  const first = "src/first.js";
  const second = "src/second.js";
  let modelTurns = 0;
  let sourceGraphCalls = 0;
  const model = {
    capabilities: { toolCalling: false },
    sendRequest: async () => {
      modelTurns += 1;
      const value = modelTurns === 1
        ? "Let me start by describing, in prose, how I intend to approach both files."
        : "Still prose on the second turn, with no transport envelope anywhere in it.";
      return { stream: (async function* stream() { yield { value }; }()) };
    },
  };
  const failure = await internals.runVscodeLmTextProtocol(model, {
    requestId: "f".repeat(32),
    request_kind: "worker",
    prompt: "Edit both required files.",
    allowedWrites: [first, second],
    required_outputs: [first, second],
    path_contracts: {
      [first]: { action: "edit", current_sha256: "a".repeat(64), line_count: 1, parent_existed: true },
      [second]: { action: "edit", current_sha256: "b".repeat(64), line_count: 1, parent_existed: true },
    },
  }, undefined, async () => {
    sourceGraphCalls += 1;
    return { ok: true, content: "bounded graph" };
  }).then(() => assert.fail("a prose-only run must never finalize"), (error) => error);
  assert.match(String(failure.message), /vscode_lm_text_protocol_invalid_json/);
  assert.doesNotMatch(String(failure.message), /vscode_lm_semantic_edit_stage_required/);
  assert.doesNotMatch(String(failure.message), /vscode_lm_agent_turn_limit/);
  assert.ok(!failure.missingRequiredOutput,
    "a run that was never asked to stage must not be blamed for an unstaged output");
  assert.strictEqual(modelTurns, 2,
    "the two-strike bound itself is unchanged; only the identity it reports is");
  assert.strictEqual(sourceGraphCalls, 0, "a prose-only run never executes a tool");
}

async function nf998BundleTypeChangesSourceGraphBoundary() {
  const graph = "aiworkhub_worker_source_graph_query";
  const bundle = (bundleType) => JSON.stringify({
    schema_id: internals.constants.VSCODE_LM_TOOL_REQUEST_SCHEMA,
    name: graph,
    input: { mode: "bundle", query: "src/app.js", bundle_type: bundleType, workflow_stage: "implementation" },
  });
  const final = JSON.stringify({
    schema_id: internals.constants.VSCODE_LM_EDIT_RESPONSE_SCHEMA,
    summary: "inspected bundles", edits: [], creates: [],
  });
  const outputs = [bundle("bugfix"), bundle("audit"), bundle("audit"), final];
  const receipts = [];
  const model = {
    capabilities: { toolCalling: false },
    sendRequest: async (messages) => {
      const last = messages[messages.length - 1];
      try {
        const receipt = JSON.parse(String(last && last.content));
        if (receipt.schema_id === internals.constants.VSCODE_LM_TOOL_RESULT_SCHEMA) receipts.push(receipt);
      } catch (_err) { /* initial prompt */ }
      const value = outputs.shift();
      return { stream: (async function* stream() { yield { value }; }()) };
    },
  };
  const liveBundleTypes = [];
  const result = await internals.runVscodeLmTextProtocol(model, {
    requestId: "3".repeat(32), request_kind: "worker", prompt: "Compare bundles.", allowedWrites: [],
  }, undefined, async (call) => {
    liveBundleTypes.push(call.input.bundle_type);
    return { ok: true, content: "bundle" };
  });
  assert.strictEqual(result, final);
  assert.deepStrictEqual(liveBundleTypes, ["bugfix", "audit"],
    "a changed bundle type is live, but repeating that type is duplicate");
  assert.strictEqual(receipts[2].result.schema_id, "aiworkhub.vscode_lm.source_graph_duplicate.v1");
}

async function nf998LiteralWhitespaceDoesNotCollide() {
  const graph = "aiworkhub_worker_source_graph_query";
  const final = JSON.stringify({
    schema_id: internals.constants.VSCODE_LM_EDIT_RESPONSE_SCHEMA,
    summary: "inspected literals", edits: [], creates: [],
  });
  const run = async (inputs, requestId) => {
    const outputs = inputs.map((input) => JSON.stringify({
      schema_id: internals.constants.VSCODE_LM_TOOL_REQUEST_SCHEMA, name: graph, input,
    }));
    outputs.push(final);
    const receipts = [];
    const live = [];
    const model = {
      capabilities: { toolCalling: false },
      sendRequest: async (messages) => {
        const last = messages[messages.length - 1];
        try {
          const receipt = JSON.parse(String(last && last.content));
          if (receipt.schema_id === internals.constants.VSCODE_LM_TOOL_RESULT_SCHEMA) receipts.push(receipt);
        } catch (_err) { /* initial prompt */ }
        const value = outputs.shift();
        return { stream: (async function* stream() { yield { value }; }()) };
      },
    };
    const result = await internals.runVscodeLmTextProtocol(model, {
      requestId, request_kind: "worker", prompt: "Inspect exact literals.", allowedWrites: [],
    }, undefined, async (call) => {
      live.push(call.input);
      return { ok: true, content: "indexed literal" };
    });
    assert.strictEqual(result, final);
    assert.strictEqual(receipts[2].result.schema_id, "aiworkhub.vscode_lm.source_graph_duplicate.v1");
    return live;
  };
  const file = (target) => ({ mode: "file", query: target, target, workflow_stage: "implementation" });
  const pathCalls = await run([
    file("src/a  b.js"), file("src/a b.js"), file("src/a b.js"),
  ], "4".repeat(32));
  assert.deepStrictEqual(pathCalls.map((call) => call.target), ["src/a  b.js", "src/a b.js"],
    "internal path whitespace distinguishes indexed files");

  const bodygrep = (query) => ({
    mode: "bodygrep", query, target: "src/app.js", workflow_stage: "implementation",
  });
  const literalCalls = await run([
    bodygrep("hello  world"), bodygrep("hello world"), bodygrep("hello world"),
  ], "5".repeat(32));
  assert.deepStrictEqual(literalCalls.map((call) => call.query), ["hello  world", "hello world"],
    "internal bodygrep whitespace distinguishes literal searches");
}

async function nf1252FinalSchemaIsExplicitAndCorrectable() {
  const file = "src/version.js";
  const hash = "a".repeat(64);
  const final = {
    schema_id: internals.constants.VSCODE_LM_EDIT_RESPONSE_SCHEMA,
    summary: "Rebased version", creates: [],
    edits: [{ path: file, current_sha256: hash, ranges: [{ start_line: 14, end_line: 14, new: "version = 17;" }] }],
  };
  const flat = { ...final, edits: [{ action: "replace_range", file_path: file, start_line: 14, end_line: 14, new: "version = 17;" }] };
  assert.match(internals.validateVscodeLmFinalEnvelope(flat, [file]), /final_edit_invalid.*path.*ranges/);
  for (const native of [false, true]) {
    let turns = 0;
    const model = {
      capabilities: { toolCalling: native },
      sendRequest: async (messages) => {
        turns += 1;
        if (turns === 1) {
          const prompt = String(messages[0].content);
          const example = prompt.match(/Canonical final response: (\{[^\n]+\})/);
          assert.ok(example, "both transports must document the executable final shape");
          const shape = JSON.parse(example[1]);
          assert.deepStrictEqual(Object.keys(shape.edits[0].ranges[0]).sort(),
            ["end_line", "new", "preserve_trailing_newline", "start_line"]);
          assert.ok(shape.edits[0].path && shape.creates[0].path && shape.creates[0].content);
        } else {
          assert.match(JSON.stringify(messages[messages.length - 1]), /path.*ranges/,
            "a rejected flat final must name the corrective keys");
        }
        return { stream: (async function* stream() { yield { value: JSON.stringify(turns === 1 ? flat : final) }; }()) };
      },
    };
    const request = {
      requestId: (native ? "c" : "d").repeat(32), request_kind: "worker",
      prompt: "Rebase one version line.", allowedWrites: [file],
      path_contracts: { [file]: { action: "edit", current_sha256: hash, line_count: 14 } },
      initial_source_graph_request: { mode: "body", query: "version", target: file },
      initial_source_graph_result: { ok: true, content: "indexed version line" },
    };
    const run = native ? internals.runVscodeLmAgent : internals.runVscodeLmTextProtocol;
    const editor = nf1291MockEditor(request, async () => assert.fail("no additional discovery is required"));
    const result = JSON.parse(await run(model, request, undefined, editor));
    assert.deepStrictEqual(result.edits, []);
    assert.deepStrictEqual(editor.editorCalls.map(call => call.name), [
      "aiworkhub_worker_semantic_edit_prepare", "aiworkhub_worker_semantic_edit_apply",
    ]);
    assert.strictEqual(editor.editorCalls[0].input.start_line, 14);
    assert.strictEqual(turns, 2, "one diagnostic must make the final shape correctable");
  }
}

async function nf1255TypedReasoningCannotBecomeProtocolText() {
  class LanguageModelTextPart { constructor(value) { this.value = value; } }
  class LanguageModelThinkingPart { constructor(value) { this.value = value; } }
  class LanguageModelDataPart { constructor(value) { this.value = value; } }
  const previous = fakeVscode.LanguageModelTextPart;
  fakeVscode.LanguageModelTextPart = LanguageModelTextPart;
  try {
    const final = (summary) => ({
      schema_id: internals.constants.VSCODE_LM_EDIT_RESPONSE_SCHEMA,
      summary, edits: [], creates: [],
    });
    for (const native of [false, true]) {
      let turns = 0;
      let progress = 0;
      const model = {
        capabilities: { toolCalling: native },
        sendRequest: async () => {
          turns += 1;
          return { stream: (async function* stream() {
            yield new LanguageModelThinkingPart("Reasoning before the answer");
            yield new LanguageModelTextPart(JSON.stringify(final("actual answer")));
            yield new LanguageModelThinkingPart(JSON.stringify(final("reasoning example")));
            yield new LanguageModelDataPart(JSON.stringify(final("data example")));
          }()) };
        },
      };
      const request = {
        requestId: (native ? "a" : "b").repeat(32),
        request_kind: "worker", prompt: "readonly bounded task",
        allowedWrites: [], path_contracts: {},
        initial_source_graph_request: { mode: "focus", query: "bounded readonly task" },
        initial_source_graph_result: { ok: true, content: "indexed task contract" },
      };
      const run = native ? internals.runVscodeLmAgent : internals.runVscodeLmTextProtocol;
      const result = await run(model, request, undefined,
        async () => ({ ok: true, content: "graph" }), null, () => { progress += 1; });
      assert.deepStrictEqual(JSON.parse(result), final("actual answer"));
      assert.strictEqual(turns, 1);
      assert.ok(progress >= 4, "typed non-text parts still count as provider progress");
    }
  } finally {
    if (previous === undefined) delete fakeVscode.LanguageModelTextPart;
    else fakeVscode.LanguageModelTextPart = previous;
  }
}

async function nf1275VisibleActivityEndToEnd() {
  const root = path.resolve(__dirname,"../..");
  const base = fs.mkdtempSync(path.join(os.tmpdir(),"activity-e2e-"));
  const originalTextPart = fakeVscode.LanguageModelTextPart;
  class TextPart { constructor(value) { this.value=value; } }
  fakeVscode.LanguageModelTextPart = TextPart;
  try {
    const fixture = require("./live-output-formatting.test.js");
    for (const native of [false,true]) {
      for (const toolError of [false,true]) {
        const requestId = (native ? (toolError ? "c" : "b") : (toolError ? "e" : "d")).repeat(32);
        const home=path.join(base,requestId,"home"), workspace=path.join(base,requestId,"worktree");
        fs.mkdirSync(home,{recursive:true,mode:0o700}); fs.mkdirSync(workspace,{mode:0o700});
        const request={requestId,repo_id:"repo_test",workspaceHome:home,activity_capture:true,
          prompt:"Synthetic fixture only",request_kind:"worker",allowedWrites:[],path_contracts:{},
          initial_source_graph_request:{mode:"focus",query:"seed"},initial_source_graph_result:{ok:true,content:"seed"}};
        const final=JSON.stringify({schema_id:internals.constants.VSCODE_LM_EDIT_RESPONSE_SCHEMA,
          summary:"fixture final",edits:[],creates:[]});
        const source=require("./helpers/source-text").extensionSource();
        const begin=source.indexOf("const activityJournal = createVscodeLmActivityJournal(request);");
        const end=source.indexOf("const onProviderPart =",begin);
        const wired=require("vm").runInNewContext(source.slice(begin,end)+"\n({onToolTurn,activityJournal});",{
          request,createVscodeLmActivityJournal:internals.createVscodeLmActivityJournal,
          Buffer, vscodeLmActivityRedactText:internals.vscodeLmActivityRedactText,
          writeProgress(_phase,fields){ assert(!JSON.stringify(fields).includes("metadata-secret")); },
          vscodeLmProtocolToolTransport:()=> "private_mcp",
        });
        let turn=0;
        const input={mode:"focus",query:'{"password":"short-secret","visible":"input marker"}'};
        const model={capabilities:{toolCalling:native},sendRequest:async()=>{
          turn+=1;
          const parts=turn===1 ? native
            ? [{callId:"provider-call",name:"aiworkhub_worker_source_graph_query",input}]
            : [new TextPart(JSON.stringify({schema_id:internals.constants.VSCODE_LM_TOOL_REQUEST_SCHEMA,
              name:"aiworkhub_worker_source_graph_query",input}))]
            : [new TextPart(final)];
          return {stream:(async function*(){yield* parts;}())};
        }};
        await internals.runVscodeLmAgent(model,request,undefined,async()=>{
          if(toolError) throw new Error("fixture tool failure password=short-secret");
          return {ok:true,content:"ქართული 😀 visible <script>",nested:{api_key:"short-secret"}};
        },wired.onToolTurn);
        wired.activityJournal.finish();
        const artifact=path.join(home,".aiworkhub_vscode_lm_activity.jsonl");
        wired.onToolTurn("password=metadata-secret", {call_id:"Bearer metadata-secret",
          activity_transport:"native", tool_input:"short\ud800"});
        assert(!fs.readFileSync(artifact,"utf8").includes("short-secret"));
        const response=path.join(home,".aiworkhub_vscode_lm_response.json"), spec=path.join(home,".aiworkhub_vscode_lm_worker.json");
        fs.writeFileSync(response,JSON.stringify({schema_id:"aiworkhub.vscode_lm.response.v1",
          request_id:requestId,text:final,error:""}),{mode:0o600});
        fs.writeFileSync(spec,JSON.stringify({schema_id:"aiworkhub.vscode_lm.worker_spec.v1",
          request_id:requestId,repo_id:"repo_test",workspace_path:workspace,workspace_home:home,
          response_path:response,activity_path:artifact,activity_capture:true,allowed_writes:[]}),{mode:0o600});
        // CI checks out no .venv; the runner's own interpreter then runs the relay.
        const venv=path.join(root,".venv",process.platform==="win32"?"Scripts/python.exe":"bin/python");
        const python=fs.existsSync(venv)?venv:(process.platform==="win32"?"python":"python3");
        // NF-2026-01644: the relay writes to files, never stdio pipes. Inside the Windows
        // AppContainer validation sandbox libuv's named-pipe creation is denied and retried
        // forever, so a piped spawnSync never returns and its timeout never arms.
        const outPath=path.join(home,"relay.stdout"), errPath=path.join(home,"relay.stderr");
        const outFd=fs.openSync(outPath,"w");
        let errFd=null, child;
        try {
          errFd=fs.openSync(errPath,"w");
          child=require("child_process").spawnSync(python,["-m","aiworkhub.vscode_lm_worker","--spec",spec],{
            cwd:root,stdio:["ignore",outFd,errFd],timeout:20000,
            // Keep the inherited PYTHONPATH so the AppContainer sitecustomize shim still loads (NF-2026-01644).
            env:{...process.env,AIWORKHUB_ALLOW_WRITES:"1",PYTHONPATH:[path.join(root,"src"),root,process.env.PYTHONPATH].filter(Boolean).join(path.delimiter)},
          });
        } finally {
          fs.closeSync(outFd);
          if(errFd!==null) fs.closeSync(errFd);
        }
        const stdout=fs.readFileSync(outPath,"utf8"), stderr=fs.readFileSync(errPath,"utf8");
        assert.strictEqual(child.error,undefined,`relay did not run to exit: ${child.error&&(child.error.code||child.error.message)}`);
        assert.strictEqual(child.status,0,stderr || stdout);
        assert(!stdout.includes("short-secret"),"relay must re-redact");
        const events=stdout.trim().split("\n").map(JSON.parse);
        const activity=events.filter(item=>item.type==="aiworkhub_tool_activity"&&item.kind==="tool");
        assert.strictEqual(activity.length,2);
        assert.strictEqual(activity[0].tool_state,"started");
        assert.strictEqual(activity[1].tool_state,toolError?"failed":"completed");
        assert.strictEqual(activity[0].call_id,activity[1].call_id);
        assert.strictEqual(activity[1].tool_transport,native?"native":"emulated");
        assert(activity.every(item=>item.request_id===requestId&&item.repo_id==="repo_test"));
        const timeline=fixture.api.timelineEventsFromText(stdout).filter(item=>item.title==="Tool activity");
        assert(timeline.some(item=>item.activityInput.includes("input marker")));
        fixture.api.renderFormattedLiveOutput(stdout);
        const rendered=fixture.document.querySelector("#detail-live-output-container");
        assert(rendered.textContent.includes(toolError?"fixture tool failure":"ქართული 😀 visible"));
        assert(!rendered.innerHTML.includes("<script>"));
        assert(!rendered.textContent.includes("short-secret"));
      }
    }
  } finally {
    if(originalTextPart===undefined) delete fakeVscode.LanguageModelTextPart;
    else fakeVscode.LanguageModelTextPart=originalTextPart;
    assert(path.resolve(base).startsWith(path.resolve(os.tmpdir())+path.sep));
    fs.rmSync(base,{recursive:true,force:true});
  }
}

async function nf1290ProgressingProviderLoopsContinue() {
  const file = "src/app.py";
  for (const [native, paged] of [[false, false], [true, false], [false, true], [true, true]]) {
    // More provider turns than the deleted 24-turn ceiling ever allowed.
    const reads = 2 * internals.constants.VSCODE_LM_STALL_TURNS + 2;
    const hashBytes = (bytes) => require("node:crypto").createHash("sha256").update(bytes).digest("hex");
    const bodyBytes = Buffer.from(JSON.stringify({ matches: Array.from({ length: reads }, (_, n) => ({
      file_path: file, line_start: n + 1, line_end: n + 1, source: `return before_${n}`,
      freshness: { state: "fresh", disk_source_hash: "a".repeat(64) },
      kind: "function", qualname: `app.f${n}`,
    })) }));
    const chunkSize = Math.ceil(bodyBytes.length / reads);
    let turns = 0;
    const invoked = [];
    const model = {
      capabilities: { toolCalling: native },
      sendRequest: async (_messages, options) => {
        if (native) assert.ok(Array.isArray(options.tools), "exercise native tools, not text fallback");
        const n = turns++;
        let call;
        if (n < reads) {
          call = { name: "aiworkhub_worker_source_graph_query",
            input: { mode: "body", query: paged ? "app.whole" : `app.f${n}`, target: file,
              ...(paged && n ? { continuation_cursor: `next-${n}` } : {}) } };
        } else if (n === reads) {
          call = { name: "aiworkhub_worker_semantic_edit_prepare",
            input: { file_path: file, start_line: 2, end_line: 2 } };
        } else if (n === reads + 1) {
          call = { name: "aiworkhub_worker_semantic_edit_apply",
            input: { target_id: "verified-target", new: "return fixed", idempotency_key: "nf1290" } };
        } else {
          assert.strictEqual(n, reads + 2, "validated staging must complete the required output");
          call = { name: "aiworkhub_manager_semantic_edit_stage",
            input: { operation: "replace_range", file_path: file,
              start_line: 2, end_line: 2, expected_first_line: "return before_1",
              expected_last_line: "return before_1", new: "return fixed" } };
        }
        const part = native ? { ...call, callId: `nf1290-${n}` } :
          { value: JSON.stringify({ schema_id: internals.constants.VSCODE_LM_TOOL_REQUEST_SCHEMA, ...call }) };
        return { stream: (async function* () { yield part; }()) };
      },
    };
    const run = native ? internals.runVscodeLmAgent : internals.runVscodeLmTextProtocol;
    const result = JSON.parse(await run(model, {
      requestId: (native ? "7" : "6").repeat(32), request_kind: "worker",
      prompt: "Read distinct verified source, then prepare/apply and stage the required edit.",
      allowedWrites: [file], required_outputs: [file],
      path_contracts: { [file]: { action: "edit", current_sha256: "a".repeat(64),
        line_count: reads + 2, parent_existed: true } },
    }, undefined, async (call) => {
      invoked.push(call.name);
      if (call.name === "aiworkhub_worker_source_graph_query") {
        const n = paged ? (call.input.continuation_cursor ?
          Number(call.input.continuation_cursor.slice(5)) : 0) : Number(call.input.query.slice(5));
        if (paged) {
          const chunk = bodyBytes.subarray(n * chunkSize, (n + 1) * chunkSize);
          return { ok: true, tool: "source_graph", mode: "body",
            authority_source: "canonical", authority_repo: "D:/checkout/AIWorkHub", hit_count: 1,
            content: chunk.toString("base64"), content_encoding: "base64",
            content_sha256: hashBytes(bodyBytes), page_sha256: hashBytes(chunk),
            page_index: n, page_count: reads, bytes: chunk.length, full_bytes: bodyBytes.length,
            continuation_cursor: n + 1 < reads ? `next-${n + 1}` : null };
        }
        return { ok: true, tool: "source_graph", mode: "body",
          authority_source: "canonical", authority_repo: "D:/checkout/AIWorkHub", hit_count: 1,
          content: JSON.stringify({ matches: [{ file_path: file, line_start: n + 1,
            line_end: n + 1, source: `return before_${n}`,
            freshness: { state: "fresh", disk_source_hash: "a".repeat(64) },
            kind: "function", qualname: `app.f${n}` }] }) };
      }
      if (call.name === "aiworkhub_worker_semantic_edit_prepare") {
        return { ok: true, tool: "semantic_edit_prepare", target_id: "verified-target" };
      }
      assert.strictEqual(call.name, "aiworkhub_worker_semantic_edit_apply");
      assert.strictEqual(call.input.target_id, "verified-target");
      return { ok: true, tool: "semantic_edit_apply",
        schema_id: "aiworkhub.semantic_edit_apply_receipt.v1", target_id: "verified-target",
        path: file, before_sha256: "a".repeat(64), after_sha256: "b".repeat(64),
        idempotency_key: "nf1290", idempotent_replay: false, preimage_verified: true };
    }));
    assert(turns >= reads + 2 && turns <= reads + 3, "complete after authenticated apply, without re-emission");
    assert.deepStrictEqual(invoked.slice(-2), [
      "aiworkhub_worker_semantic_edit_prepare", "aiworkhub_worker_semantic_edit_apply",
    ]);
    assert.deepStrictEqual(result.edits, [], "the authenticated edit is already applied");
    assert.strictEqual(invoked.filter(name => name === "aiworkhub_worker_semantic_edit_apply").length, 1);
    assert.deepStrictEqual(result.creates, []);
  }

  for (const native of [false, true]) {
    for (const kind of ["zero-hit", "untrusted", "duplicate"]) {
      let turns = 0;
      let calls = 0;
      const model = { capabilities: { toolCalling: native }, sendRequest: async () => {
        const n = turns++;
        const call = { name: "aiworkhub_worker_source_graph_query",
          input: { mode: "body", query: kind === "duplicate" ? "app.same" : `app.f${n}`, target: file } };
        const part = native ? { ...call, callId: `counter-${n}` } :
          { value: JSON.stringify({ schema_id: internals.constants.VSCODE_LM_TOOL_REQUEST_SCHEMA, ...call }) };
        return { stream: (async function* () { yield part; }()) };
      } };
      const run = native ? internals.runVscodeLmAgent : internals.runVscodeLmTextProtocol;
      await assert.rejects(run(model, {
        requestId: (native ? "9" : "8").repeat(32), request_kind: "worker", prompt: "bounded countercase",
        allowedWrites: [file], required_outputs: [],
        path_contracts: { [file]: { action: "edit", current_sha256: "a".repeat(64), line_count: 100 } },
      }, undefined, async () => {
        calls++;
        return { ok: true, tool: "source_graph", mode: "body", hit_count: 0,
          authority_source: kind === "untrusted" ? "legacy" : "canonical",
          authority_repo: "D:/checkout/AIWorkHub", content: JSON.stringify({ matches: [] }) };
      }), /vscode_lm_source_graph_no_progress/);
      // NF-2026-01632: a spin that never progresses still fails closed as no progress.
      // The acknowledging read opens a fresh stall window but counts against the
      // 16-call Source Graph budget, so the budget refuses the 17th read one turn
      // before the no-endgame watchdog would end the run. NF-2026-02246: an exact
      // repeat is never executed; it gets the duplicate corrective and trips only
      // after VSCODE_LM_MAX_IDENTICAL_SOURCE_GRAPH_REPEATS consecutive repeats.
      const budget = internals.constants.VSCODE_LM_MAX_SOURCE_GRAPH_WITHOUT_EDIT;
      const repeats = internals.constants.VSCODE_LM_MAX_IDENTICAL_SOURCE_GRAPH_REPEATS;
      assert.strictEqual(turns, kind === "duplicate" ? repeats + 2 : budget + 1);
      assert.strictEqual(calls, kind === "duplicate" ? 1 : budget);
    }
  }
}

// Synthetic editor authority for protocol regression tests, never a native actor.
function nf1291MockEditor(request, fallback = async () => ({ ok: true, content: "graph" })) {
  const targets = new Map(), hashes = new Map();
  const calls = [];
  const invoke = async (call, requestId, providerCallId) => {
    if (!call.name.startsWith("aiworkhub_worker_semantic_edit_")) return fallback(call, requestId, providerCallId);
    calls.push(call);
    if (call.name.endsWith("_prepare")) {
      const input = call.input, file = input.file_path;
      const current = hashes.get(file) || request.path_contracts[file].current_sha256;
      const target = "mock-target-" + targets.size;
      targets.set(target, { file, current });
      return { ok: true, tool: "semantic_edit_prepare", target_id: target, path: file,
        current_sha256: current, fragment_sha256: "c".repeat(64),
        start_line: input.start_line, end_line: input.end_line };
    }
    assert.strictEqual(call.name, "aiworkhub_worker_semantic_edit_apply");
    const input = call.input, target = targets.get(input.target_id);
    assert(target, "apply must refer to a real mock prepare");
    const after = require("crypto").createHash("sha256").update(input.new).digest("hex");
    hashes.set(target.file, after);
    return { ok: true, tool: "semantic_edit_apply", schema_id: "aiworkhub.semantic_edit_apply_receipt.v1",
      target_id: input.target_id, path: target.file, before_sha256: target.current,
      after_sha256: after, idempotency_key: input.idempotency_key, idempotent_replay: false,
      preimage_verified: true };
  };
  invoke.editorCalls = calls;
  return invoke;
}
async function nf1291AuthenticatedStageHandoff() {
  const request = { requestId: "a".repeat(32), request_kind: "worker",
    allowedWrites: ["src/app.py"], required_outputs: ["src/app.py"],
    path_contracts: { "src/app.py": { action: "edit", current_sha256: "a".repeat(64),
      line_count: 3, parent_existed: true } } };
  const collector = internals.createVscodeLmStagedEditCollector(request);
  const calls = [];
  const applyReceipt = { ok: true, tool: "semantic_edit_apply",
    schema_id: "aiworkhub.semantic_edit_apply_receipt.v1", target_id: "target",
    path: "src/app.py", before_sha256: "a".repeat(64), after_sha256: "b".repeat(64),
    idempotency_key: "stage-key", idempotent_replay: false, preimage_verified: true };
  const invoke = async (call, requestId, providerCallId) => {
    calls.push({ ...call, requestId, providerCallId });
    if (call.name === "aiworkhub_worker_semantic_edit_prepare") return {
      ok: true, tool: "semantic_edit_prepare", target_id: "target", path: "src/app.py",
      current_sha256: "a".repeat(64), fragment_sha256: "c".repeat(64),
      start_line: 2, end_line: 2 };
    assert.strictEqual(call.name, "aiworkhub_worker_semantic_edit_apply");
    assert.strictEqual(call.input.target_id, "target");
    return { ...applyReceipt, idempotency_key: call.input.idempotency_key };
  };
  const staged = await internals.invokeVscodeLmProtocolTool({
    name: "aiworkhub_manager_semantic_edit_stage",
    input: { operation: "replace_range", file_path: "src/app.py",
      start_line: 2, end_line: 2, expected_first_line: "return broken",
      expected_last_line: "return broken", new: "return fixed" },
  }, request.requestId, invoke, collector, "nf1291.stage");
  assert.strictEqual(staged.ok, true);
  assert.deepStrictEqual(calls.map(call => call.name), [
    "aiworkhub_worker_semantic_edit_prepare", "aiworkhub_worker_semantic_edit_apply",
  ], "existing stage must execute the actual authenticated worker pair");
  assert.deepStrictEqual(calls[0].input, { file_path: "src/app.py", start_line: 2, end_line: 2,
    expected_first_line: "return broken", expected_last_line: "return broken" },
  "the staged content anchors must reach the authenticated prepare");
  assert(calls.every(call => call.requestId === request.requestId && call.providerCallId));
  assert.strictEqual(staged.mcp_receipt.after_sha256, "b".repeat(64));
  const final = collector.finalize("already applied");
  assert.strictEqual(final.ok, true);
  assert.deepStrictEqual(final.__finalEnvelope.edits, [], "never reapply through offline Python V3");
  assert.deepStrictEqual(final.completed_outputs, ["src/app.py"]);
  const failedCollector = internals.createVscodeLmStagedEditCollector(request);
  const failed = await internals.invokeVscodeLmProtocolTool({
    name: "aiworkhub_manager_semantic_edit_stage",
    input: { operation: "replace_range", file_path: "src/app.py",
      start_line: 2, end_line: 2, expected_first_line: "return broken",
      expected_last_line: "return broken", new: "return fixed" },
  }, request.requestId, async call => call.name.endsWith("_prepare")
    ? { ok: true, target_id: "target", path: "src/app.py", current_sha256: "a".repeat(64),
        start_line: 2, end_line: 2, fragment_sha256: "c".repeat(64) }
    : { ok: false, reason: "semantic_edit_apply_not_durable" }, failedCollector, "nf1291.failure");
  assert.strictEqual(failed.ok, false);
  assert.deepStrictEqual(failed.completed_outputs, []);
}
async function nf1291ShiftedStageRecovery() {
  const file = "src/app.py";
  const created = "tests/new.py";
  const digest = value => require("node:crypto").createHash("sha256").update(value).digest("hex");
  const fixture = () => {
    let lines = ["one", "two", "three", "four"];
    let targetNumber = 0;
    const targets = new Map();
    const calls = [];
    const req = { requestId: "d".repeat(32), request_kind: "worker", prompt: "Edit current source ranges.",
      allowedWrites: [file, created], required_outputs: [],
      path_contracts: {
        [file]: { action: "edit", line_count: 4, current_sha256: digest(lines.join("\n") + "\n") },
        [created]: { action: "create", parent_existed: false },
      }, initial_source_graph_result: { ok: true, content: "injected" } };
    const invoke = async call => {
      calls.push(call);
      const input = call.input;
      if (call.name === "aiworkhub_worker_source_graph_query") {
        return { ok: true, tool: "source_graph", mode: input.mode, authority_source: "canonical",
          authority_repo: "D:/checkout/AIWorkHub", hit_count: 1,
          content: JSON.stringify({ matches: [{ file_path: file,
            freshness: { state: "fresh", disk_source_hash: digest(lines.join("\n") + "\n"),
              indexed_source_hash: digest(lines.join("\n") + "\n") },
            line_start: 5, line_end: 5, source: lines[4] || "four", qualname: "app.four" }] }) };
      }
      if (call.name === "aiworkhub_worker_semantic_edit_prepare") {
        const targetId = "shift-target-" + (++targetNumber);
        const before = digest(lines.join("\n") + "\n");
        targets.set(targetId, { ...input, before });
        return { ok: true, target_id: targetId, path: input.file_path, start_line: input.start_line,
          end_line: input.end_line, current_sha256: before,
          fragment_sha256: digest(lines.slice(input.start_line - 1, input.end_line).join("\n") + "\n") };
      }
      assert.equal(call.name, "aiworkhub_worker_semantic_edit_apply");
      const target = targets.get(input.target_id);
      assert.ok(target);
      assert.equal(target.before, digest(lines.join("\n") + "\n"), "fresh preimage");
      const replacement = input.new === "" ? [] : input.new.replace(/\n$/, "").split("\n");
      lines.splice(target.start_line - 1, target.end_line - target.start_line + 1, ...replacement);
      return { ok: true, schema_id: "aiworkhub.semantic_edit_apply_receipt.v1",
        target_id: input.target_id, path: target.file_path, before_sha256: target.before,
        after_sha256: digest(lines.join("\n") + "\n"), idempotency_key: input.idempotency_key,
        preimage_verified: true };
    };
    return { req, invoke, calls, lines: () => lines };
  };
  // NF1322: a worker must be able to repair its already-applied same-line mistake.
  const repaired = fixture();
  const repairCollector = internals.createVscodeLmStagedEditCollector(repaired.req);
  const repairInvoke = async call => {
    const result = await repaired.invoke(call);
    if (call.name === "aiworkhub_worker_source_graph_query") {
      const payload = JSON.parse(result.content);
      Object.assign(payload.matches[0], { line_start: 4, line_end: 4, source: repaired.lines()[3] });
      return { ...result, content: JSON.stringify(payload) };
    }
    return result;
  };
  const bad = { operation: "replace_range", file_path: file, start_line: 4, end_line: 4,
    expected_first_line: "four", expected_last_line: "four", new: "WRONG" };
  assert.equal((await repairCollector.stage(bad, repairInvoke)).ok, true);
  const beforeRepair = repaired.calls.length;
  const unsupported = await repairCollector.stage({ ...bad, new: "FOUR",
    preserve_trailing_newline: false }, repairInvoke);
  assert.match(unsupported.reason, /range_conflict/);
  assert.deepEqual(repairCollector.recoveryToolNames(), []);
  const overlap = await repairCollector.stage({ ...bad, start_line: 3, expected_first_line: "three",
    new: "three\nFOUR" }, repairInvoke);
  assert.match(overlap.reason, /range_overlap/);
  assert.deepEqual(repairCollector.recoveryToolNames(), []);
  const conflictingBatch = await repairCollector.ingestFinalEnvelope({
    schema_id: internals.constants.VSCODE_LM_EDIT_RESPONSE_SCHEMA, summary: "conflicting batch",
    edits: [{ path: file, ranges: [{ start_line: 4, end_line: 4, new: "FOUR" }] }], creates: [],
  }, repairInvoke);
  assert.match(conflictingBatch.reason, /range_conflict/);
  assert.deepEqual(repairCollector.recoveryToolNames(), []);
  assert.equal(repaired.calls.length, beforeRepair, "unsafe amendments never invoke authenticated tools");
  const corrective = await repairCollector.stage({ ...bad, new: "FOUR" }, repairInvoke);
  assert.equal(corrective.ok, false, "recovery is not a direct overwrite");
  assert.equal(corrective.corrective, true, "same-range correction must open fresh-pair recovery");
  assert.equal(repaired.calls.length, beforeRepair, "no prepare/apply until fresh source is delivered");
  assert.deepEqual(repaired.lines(), ["one", "two", "three", "WRONG"]);
  const repairPrepare = { name: "aiworkhub_worker_semantic_edit_prepare",
    input: { file_path: file, start_line: 4, end_line: 4 } };
  assert.equal(repairCollector.allowsRecoveryCall(repairPrepare), false);
  const repairDispatch = call => internals.invokeVscodeLmProtocolTool(
    call, repaired.req.requestId, repairInvoke, repairCollector);
  await repairDispatch({ name: "aiworkhub_worker_source_graph_query",
    input: { mode: "body", query: "app.four", target: file } });
  assert.equal(repairCollector.allowsRecoveryCall(repairPrepare), true);
  await repairDispatch(repairPrepare);
  const repairApply = { name: "aiworkhub_worker_semantic_edit_apply",
    input: { target_id: "shift-target-2", new: "FOUR", idempotency_key: "same-line-repair" } };
  assert.equal(repairCollector.allowsRecoveryCall({ ...repairApply,
    input: { ...repairApply.input, target_id: "unrelated-target" } }), false);
  await repairDispatch(repairApply);
  assert.deepEqual(repaired.lines(), ["one", "two", "three", "FOUR"]);
  assert.deepEqual(repairCollector.recoveryToolNames(), []);
  assert.equal(repairCollector.allowsRecoveryCall(repairApply), false);
  assert.equal((await repairCollector.stage({ operation: "create", file_path: created,
    content: "assert True\n" })).ok, true);
  assert.equal(repairCollector.finalize("same-line repaired").ok, true);
  const grow = { operation: "replace_range", file_path: file, start_line: 1, end_line: 1,
    expected_first_line: "one", expected_last_line: "one", new: "inserted\none" };
  // Match the actual fresh body schema, never a source_hash-only mock.
  for (const [label, corrupt] of [
    ["missing freshness", row => { delete row.freshness; }],
    ["stale freshness", row => { row.freshness.state = "stale"; }],
    ["missing freshness state", row => { delete row.freshness.state; }],
    ["missing file", row => { row.freshness.state = "missing"; }],
    ["mismatched disk hash", row => { row.freshness.disk_source_hash = "0".repeat(64); }],
    ["indexed hash only", row => { delete row.freshness.disk_source_hash; }],
    ["source_hash only", row => { row.source_hash = row.freshness.disk_source_hash; delete row.freshness; }],
    ["trimmed delivered span", row => { row.line_start = 4; }],
  ]) {
    const f = fixture();
    const collector = internals.createVscodeLmStagedEditCollector(f.req);
    assert.equal((await collector.stage(grow, f.invoke)).ok, true);
    assert.equal((await collector.stage({ ...grow, start_line: 4, end_line: 4,
      expected_first_line: "four", expected_last_line: "four", new: "WRONG" }, f.invoke)).ok, false);
    const source = { name: "aiworkhub_worker_source_graph_query",
      input: { mode: "body", query: "app.four", target: file } };
    const delivered = await f.invoke(source);
    const payload = JSON.parse(delivered.content);
    assert.equal(Object.hasOwn(payload.matches[0], "source_hash"), false);
    corrupt(payload.matches[0]);
    collector.noteRecoverySourceGraph(source, { ...delivered, content: JSON.stringify(payload) });
    const beforeCalls = f.calls.length;
    assert.equal(collector.allowsRecoveryCall({ name: "aiworkhub_worker_semantic_edit_prepare",
      input: { file_path: file, start_line: 5, end_line: 5 } }), false, label);
    assert.equal(f.calls.length, beforeCalls, "invalid delivery cannot invoke prepare/apply");
    assert.deepEqual(f.lines(), ["inserted", "one", "two", "three", "four"]);
  }
  for (const staleCoordinate of [4, 5]) {
    const f = fixture();
    const collector = internals.createVscodeLmStagedEditCollector(f.req);
    assert.equal((await collector.stage(grow, f.invoke)).ok, true);
    const beforeCalls = f.calls.length;
    const rejected = await collector.stage({ operation: "replace_range", file_path: file,
      start_line: staleCoordinate, end_line: staleCoordinate, expected_first_line: "four",
      expected_last_line: "four", new: "FOUR" }, f.invoke);
    assert.equal(rejected.ok, false, "later stage must never mix launch and current coordinates");
    assert.match(rejected.reason, /coordinates_shifted_requires_fresh_worker_pair/);
    assert.equal(f.calls.length, beforeCalls, "shifted stage is refused before prepare/mutation");
    assert.deepEqual(f.lines(), ["inserted", "one", "two", "three", "four"]);
  }
  // NF-2026-01404: a bottom-up range ending above the first line-count change keeps its
  // coordinates; finalize never succeeds while a rejected stage awaits fresh-pair recovery.
  {
    const f = fixture();
    const collector = internals.createVscodeLmStagedEditCollector(f.req);
    assert.equal((await collector.stage({ operation: "replace_range", file_path: file,
      start_line: 4, end_line: 4, expected_first_line: "four", expected_last_line: "four",
      new: "four\nfive" }, f.invoke)).ok, true);
    assert.equal((await collector.stage({ operation: "replace_range", file_path: file,
      start_line: 2, end_line: 2, expected_first_line: "two", expected_last_line: "two",
      new: "TWO" }, f.invoke)).ok, true, "range above the growth is current");
    assert.deepEqual(f.lines(), ["one", "TWO", "three", "four", "five"]);
    const shifted = await collector.stage({ operation: "replace_range", file_path: file,
      start_line: 4, end_line: 4, expected_first_line: "four", expected_last_line: "four",
      new: "FOUR" }, f.invoke);
    assert.match(shifted.reason, /coordinates_shifted_requires_fresh_worker_pair/);
    // The recovery counts toward the bounded escape: it never blocks finalize forever.
    const finals = [1, 2, 3].map(() => collector.finalize("recovery outstanding"));
    assert.ok(finals.every(final => final.ok === false), "a rejected stage is never dropped silently");
    assert.match(finals[0].reason, /semantic_edit_recovery_outstanding/);
    assert.match(finals[1].reason, /exhausted/);
    assert.match(finals[2].reason, /exhausted/);
    assert.match((await collector.stage({ operation: "create", file_path: created,
      content: "assert True\n" })).reason, /required_outputs_correction_exhausted/);
  }
  // NF-2026-01404: a completed fresh-pair recovery clears the gate and finalize succeeds.
  {
    const f = fixture();
    const collector = internals.createVscodeLmStagedEditCollector(f.req);
    assert.equal((await collector.stage({ operation: "replace_range", file_path: file,
      start_line: 4, end_line: 4, expected_first_line: "four", expected_last_line: "four",
      new: "four\nfive" }, f.invoke)).ok, true);
    const shifted = await collector.stage({ operation: "replace_range", file_path: file,
      start_line: 5, end_line: 5, expected_first_line: "five", expected_last_line: "five",
      new: "FIVE" }, f.invoke);
    assert.match(shifted.reason, /coordinates_shifted_requires_fresh_worker_pair/);
    assert.match(collector.finalize("recovery outstanding").reason, /semantic_edit_recovery_outstanding/);
    const dispatch = call => internals.invokeVscodeLmProtocolTool(call, f.req.requestId, f.invoke, collector);
    await dispatch({ name: "aiworkhub_worker_source_graph_query",
      input: { mode: "body", query: "app.four", target: file } });
    await dispatch({ name: "aiworkhub_worker_semantic_edit_prepare",
      input: { file_path: file, start_line: 5, end_line: 5 } });
    await dispatch({ name: "aiworkhub_worker_semantic_edit_apply",
      input: { target_id: "shift-target-2", new: "FIVE", idempotency_key: "nf1404-recovery" } });
    assert.deepEqual(f.lines(), ["one", "two", "three", "four", "FIVE"]);
    assert.equal((await collector.stage({ operation: "create", file_path: created,
      content: "assert True\n" })).ok, true);
    assert.equal(collector.finalize("recovered").ok, true);
  }
  for (const directGrowth of [false, true]) {
    const f = fixture();
    const collector = internals.createVscodeLmStagedEditCollector(f.req);
    const dispatch = call => internals.invokeVscodeLmProtocolTool(call, f.req.requestId, f.invoke, collector);
    if (directGrowth) {
      await dispatch({ name: "aiworkhub_worker_semantic_edit_prepare",
        input: { file_path: file, start_line: 1, end_line: 1 } });
      await dispatch({ name: "aiworkhub_worker_semantic_edit_apply",
        input: { target_id: "shift-target-1", new: grow.new, idempotency_key: "direct-growth" } });
    } else await collector.stage(grow, f.invoke);
    assert.equal((await collector.stage({ ...grow, start_line: 4, end_line: 4,
      expected_first_line: "four", expected_last_line: "four", new: "WRONG" }, f.invoke)).ok, false);
    const prepare = { name: "aiworkhub_worker_semantic_edit_prepare",
      input: { file_path: file, start_line: 5, end_line: 5 } };
    assert.equal(collector.allowsRecoveryCall(prepare), false, "no prepare before fresh current SG body");
    assert.equal(collector.allowsRecoveryCall({ name: "aiworkhub_worker_source_graph_query",
      input: { mode: "body", query: "outside", target: created } }), false);
    const source = { name: "aiworkhub_worker_source_graph_query",
      input: { mode: "body", query: "app.four", target: file } };
    assert.equal(collector.allowsRecoveryCall(source), true);
    await dispatch(source);
    assert.equal(collector.allowsRecoveryCall({ ...prepare,
      input: { ...prepare.input, file_path: created } }), false, "unrelated path is never recovery authority");
    assert.equal(collector.allowsRecoveryCall({ ...prepare,
      input: { ...prepare.input, start_line: 4, end_line: 4 } }), false, "old coordinate lacks fresh range evidence");
    assert.equal(collector.allowsRecoveryCall(prepare), true);
    await dispatch(prepare);
    const apply = { name: "aiworkhub_worker_semantic_edit_apply",
      input: { target_id: "shift-target-2", new: "FOUR", idempotency_key: "current-five" } };
    assert.equal(collector.allowsRecoveryCall({ ...apply,
      input: { ...apply.input, target_id: "unrelated-target" } }), false);
    assert.equal(collector.allowsRecoveryCall(apply), true);
    await dispatch(apply);
    assert.deepEqual(f.lines(), ["inserted", "one", "two", "three", "FOUR"]);
    assert.deepEqual(collector.recoveryToolNames(), [], "authentic apply revokes recovery mode");
    assert.equal(collector.allowsRecoveryCall(apply), false);
  }
  for (const directGrowth of [false, true]) {
    for (const withEarlierPath of [false, true]) {
      const f = fixture();
      const earlier = "src/aaa.py";
      if (withEarlierPath) {
        f.req.allowedWrites.push(earlier);
        f.req.path_contracts[earlier] = { action: "edit", line_count: 4, current_sha256: f.req.path_contracts[file].current_sha256 };
      }
      const collector = internals.createVscodeLmStagedEditCollector(f.req);
      const dispatch = call => internals.invokeVscodeLmProtocolTool(call, f.req.requestId, f.invoke, collector);
      if (directGrowth) {
        await dispatch({ name: "aiworkhub_worker_semantic_edit_prepare",
          input: { file_path: file, start_line: 1, end_line: 1 } });
        await dispatch({ name: "aiworkhub_worker_semantic_edit_apply",
          input: { target_id: "shift-target-1", new: grow.new, idempotency_key: "before-final-growth" } });
      } else assert.equal((await collector.stage(grow, f.invoke)).ok, true);
      const beforeCalls = f.calls.length;
      const ingested = await collector.ingestFinalEnvelope({
        schema_id: internals.constants.VSCODE_LM_EDIT_RESPONSE_SCHEMA, summary: "stale later batch",
        edits: [
          ...(withEarlierPath ? [{ path: earlier, ranges: [{ start_line: 2, end_line: 2, new: "EARLIER" }] }] : []),
          { path: file, current_sha256: f.req.path_contracts[file].current_sha256,
            ranges: [{ start_line: 4, end_line: 4, new: "FOUR" }] },
        ], creates: [],
      }, f.invoke);
      assert.equal(ingested.ok, false, "preexisting growth must not receive the internal batch bypass");
      assert.equal(ingested.corrective, true);
      assert.match(ingested.reason, /coordinates_shifted_requires_fresh_worker_pair/);
      assert.equal(f.calls.length, beforeCalls, "all paths are checked before ANY batch prepare/apply");
      assert.deepEqual(f.lines(), ["inserted", "one", "two", "three", "four"]);
    }
  }
  // Direct final ranges retain their launch-coordinate descending batch contract.
  const batch = fixture();
  const batchCollector = internals.createVscodeLmStagedEditCollector(batch.req);
  assert.equal((await batchCollector.ingestFinalEnvelope({
    schema_id: internals.constants.VSCODE_LM_EDIT_RESPONSE_SCHEMA, summary: "batch",
    edits: [{ path: file, ranges: [
      { start_line: 1, end_line: 1, new: grow.new }, { start_line: 4, end_line: 4, new: "FOUR" },
    ] }], creates: [],
  }, batch.invoke)).ok, true);
  assert.deepEqual(batch.lines(), ["inserted", "one", "two", "three", "FOUR"]);
  const unchanged = fixture();
  const sameCollector = internals.createVscodeLmStagedEditCollector(unchanged.req);
  for (const [line, anchor, value] of [[1, "one", "ONE"], [4, "four", "FOUR"]]) {
    assert.equal((await sameCollector.stage({ operation: "replace_range", file_path: file,
      start_line: line, end_line: line, expected_first_line: anchor, expected_last_line: anchor,
      new: value }, unchanged.invoke)).ok, true);
  }
  assert.deepEqual(unchanged.lines(), ["ONE", "two", "three", "FOUR"]);
  for (const native of [false, true]) {
    const f = fixture();
    f.req.required_outputs = [file, created];
    const staleFinal = { schema_id: internals.constants.VSCODE_LM_EDIT_RESPONSE_SCHEMA,
      summary: "later stale batch", edits: [{ path: file, current_sha256: f.req.path_contracts[file].current_sha256,
        ranges: [{ start_line: 4, end_line: 4, new: "WRONG" }] }],
      creates: [{ path: created, content: "assert True\n" }] };
    const plan = [
      { name: "aiworkhub_worker_source_graph_query", input: { mode: "focus", query: "composition-orientation" } },
      { name: "aiworkhub_manager_semantic_edit_stage", input: grow },
      staleFinal,
      { name: "aiworkhub_worker_source_graph_query", input: { mode: "body", query: "app.four", target: file } },
      { name: "aiworkhub_worker_semantic_edit_prepare", input: { file_path: file, start_line: 5, end_line: 5 } },
      { name: "aiworkhub_worker_semantic_edit_apply", input: {
        target_id: "shift-target-2", new: "FOUR", idempotency_key: "after-rejected-final" } },
      { name: "aiworkhub_manager_semantic_edit_stage", input: {
        operation: "create", file_path: created, content: "assert True\n" } },
      { name: "aiworkhub_manager_semantic_edit_finalize", input: { summary: "recovered" } },
    ];
    let turn = 0;
    const model = { capabilities: { toolCalling: native },
      sendRequest: async (messages, options) => {
        const item = plan[turn++];
        assert.ok(item, "direct-final correction must reach pair without a fatal or stage-only dead end");
        if (turn === 4) {
          assert.deepEqual(f.lines(), ["inserted", "one", "two", "three", "four"]);
          assert.equal(f.calls.filter(call => call.name.endsWith("_apply")).length, 1,
            "rejected final must not mutate any range");
          assert.match(JSON.stringify(messages), /Read a fresh bounded Source Graph body/);
        }
        if (native && turn === 5) {
          assert.ok(options.tools.some(tool => tool.name === "aiworkhub_worker_semantic_edit_prepare"));
          assert.ok(options.tools.some(tool => tool.name === "aiworkhub_worker_semantic_edit_apply"));
        }
        const part = !item.name ? { value: JSON.stringify(item) }
          : native ? { callId: "composition-call-" + turn, ...item }
          : { value: JSON.stringify({ schema_id: internals.constants.VSCODE_LM_TOOL_REQUEST_SCHEMA, ...item }) };
        return { stream: (async function* () { yield part; })() };
      } };
    const run = native ? internals.runVscodeLmAgent : internals.runVscodeLmTextProtocol;
    const final = JSON.parse(await run(model, f.req, undefined, f.invoke));
    assert.deepEqual(f.lines(), ["inserted", "one", "two", "three", "FOUR"]);
    assert.equal(f.calls.filter(call => call.name.endsWith("_apply")).length, 2);
    assert.equal(turn, plan.length);
    assert.deepEqual(final.edits, []);
    assert.equal(final.creates[0].path, created);
  }
  for (const native of [false, true]) {
    const f = fixture();
    f.req.required_outputs = [file, created]; // Keep forced staging genuinely active through recovery.
    // NF-2026-01632: forced staging starts only after VSCODE_LM_STALL_TURNS turns
    // without progress, so the growth is staged before the orientation reads; the
    // first read after it still sees new source, the stalled window follows.
    const plan = [
      { name: "aiworkhub_worker_source_graph_query", input: { mode: "focus", query: "orientation-0" } },
      { name: "aiworkhub_manager_semantic_edit_stage", input: grow },
      ...Array.from({ length: internals.constants.VSCODE_LM_STALL_TURNS + 1 }, (_, i) => ({
        name: "aiworkhub_worker_source_graph_query", input: { mode: "focus", query: "orientation-" + (i + 1) } })),
      { name: "aiworkhub_manager_semantic_edit_stage", input: { operation: "replace_range",
        file_path: file, start_line: 4, end_line: 4, expected_first_line: "four",
        expected_last_line: "four", new: "WRONG" } },
      { name: "aiworkhub_worker_source_graph_query", input: { mode: "body", query: "app.four", target: file } },
      { name: "aiworkhub_worker_semantic_edit_prepare", input: { file_path: file, start_line: 5, end_line: 5 } },
      { name: "aiworkhub_worker_semantic_edit_apply", input: {
        target_id: "shift-target-2", new: "FOUR", idempotency_key: "fresh-pair" } },
      { name: "aiworkhub_manager_semantic_edit_stage", input: {
        operation: "create", file_path: created, content: "assert True\n" } },
    ];
    const prepareTurn = plan.findIndex((call) => call.name === "aiworkhub_worker_semantic_edit_prepare") + 1;
    let turn = 0;
    const model = { capabilities: { toolCalling: native },
      sendRequest: async (_messages, options) => {
        const call = plan[turn++];
        assert.ok(call, "bounded corrective reaches actual pair instead of another stage-only dead end");
        if (native && turn === prepareTurn) {
          assert.ok(options.tools.some(tool => tool.name === "aiworkhub_worker_semantic_edit_prepare"));
          assert.ok(options.tools.some(tool => tool.name === "aiworkhub_worker_semantic_edit_apply"));
        }
        const part = native ? { callId: "shift-call-" + turn, ...call }
          : { value: JSON.stringify({ schema_id: internals.constants.VSCODE_LM_TOOL_REQUEST_SCHEMA, ...call }) };
        return { stream: (async function* () { yield part; })() };
      } };
    const run = native ? internals.runVscodeLmAgent : internals.runVscodeLmTextProtocol;
    const final = JSON.parse(await run(model, f.req, undefined, f.invoke));
    assert.deepEqual(f.lines(), ["inserted", "one", "two", "three", "FOUR"]);
    assert.equal(f.calls.filter(call => call.name.endsWith("_apply")).length, 2);
    assert.equal(turn, plan.length);
    assert.deepEqual(final.edits, []);
    assert.equal(final.creates[0].path, created);
  }
  // NF-2026-01378: a second edit to an already-staged required output still lands.
  for (const native of [false, true]) {
    const f = fixture();
    f.req.required_outputs = [file, created];
    const plan = [
      { name: "aiworkhub_worker_source_graph_query", input: { mode: "focus", query: "multi-edit-orientation" } },
      { name: "aiworkhub_manager_semantic_edit_stage", input: { operation: "replace_range",
        file_path: file, start_line: 1, end_line: 1, expected_first_line: "one",
        expected_last_line: "one", new: "ONE" } },
      { name: "aiworkhub_manager_semantic_edit_stage", input: {
        operation: "create", file_path: created, content: "assert True\n" } },
      { name: "aiworkhub_manager_semantic_edit_stage", input: { operation: "replace_range",
        file_path: file, start_line: 4, end_line: 4, expected_first_line: "four",
        expected_last_line: "four", new: "FOUR" } },
      { name: "aiworkhub_manager_semantic_edit_finalize", input: { summary: "two edits, one output" } },
    ];
    let turn = 0;
    const model = { capabilities: { toolCalling: native },
      sendRequest: async () => {
        const call = plan[turn++];
        assert.ok(call, "readiness must not end the run before the model finishes");
        const part = native ? { callId: "multi-edit-" + turn, ...call }
          : { value: JSON.stringify({ schema_id: internals.constants.VSCODE_LM_TOOL_REQUEST_SCHEMA, ...call }) };
        return { stream: (async function* () { yield part; })() };
      } };
    const run = native ? internals.runVscodeLmAgent : internals.runVscodeLmTextProtocol;
    const final = JSON.parse(await run(model, f.req, undefined, f.invoke));
    assert.equal(turn, plan.length, "the model's own finalize ends the run");
    assert.deepEqual(f.lines(), ["ONE", "two", "three", "FOUR"], "both edits to one output land");
    assert.equal(final.creates[0].path, created);
  }
}

// NF1300: exercise the production connection factory without starting Python.
// Server rejection propagation is checked here; canonical claim authorization
// is covered by Python worker bridge tests, not duplicated in this mock.
async function nf1300PrivateWorkerTransport() {
  const identity = { root: "/tmp/nf1300", repoId: "repo_" + "1".repeat(32) };
  const dashboard = new internals.McpStdioClient(identity.root, null, identity, "episode_nf1300");
  const originalCall = internals.McpStdioClient.prototype.callTool;
  const calls = [];
  const requestId = "a".repeat(32);
  let preparedOn;
  internals.McpStdioClient.prototype.callTool = async function(name, args, timeout) {
    calls.push({ client: this, name, args, timeout });
    if (!this.grantWorkerBridgeWrites) throw new Error("worker_bridge_write_gate_closed");
    assert.strictEqual(name, "aiworkhub_vscode_lm_worker_tool");
    if (args.tool_name === "aiworkhub_worker_semantic_edit_prepare") {
      preparedOn = this;
      return { ok: true, target_id: "session_local_target" };
    }
    if (args.tool_name === "aiworkhub_worker_semantic_edit_apply") {
      assert.strictEqual(this, preparedOn, "prepare/apply target cache must share one server session");
    }
    if (args.request_id !== requestId) return { ok: false, reason: "worker_bridge_request_not_active" };
    return { ok: true };
  };
  try {
    internals.bindVscodeLmProviderBridgeForTest({ mcpClient: dashboard, activeRepoIdentity: identity });
    const invoke = (name, input = {}, id = requestId) =>
      internals.invokeVscodeLmPrivateTool({ name, input }, id, "pci_nf1300");
    await invoke("aiworkhub_worker_source_graph_query", { mode: "focus", query: "nf1300" });
    const prepared = await invoke("aiworkhub_worker_semantic_edit_prepare",
      { file_path: "src/app.py", start_line: 1, end_line: 1 });
    const privateClient = calls[0].client;
    // Closing any dashboard/Manager surface used to discard the shared target.
    await internals.disposeManagerLoopMcpClient();
    new internals.ViewState({ postMessage() {} }).dispose();
    await invoke("aiworkhub_worker_semantic_edit_apply",
      { target_id: prepared.target_id, new: "fixed", idempotency_key: "nf1300" });
    assert.strictEqual(calls.length, 3);
    assert.notStrictEqual(privateClient, dashboard);
    assert.strictEqual(privateClient.grantWorkerBridgeWrites, true);
    assert.strictEqual(privateClient.grantManagerLoopGates, false, "worker cannot launch");
    assert.strictEqual(dashboard.grantWorkerBridgeWrites, false, "dashboard stays read-only");
    assert.strictEqual(dashboard.grantManagerLoopGates, false);
    assert(calls.every(call => call.client === privateClient));
    assert.strictEqual(calls[0].args.tool_name, "aiworkhub_manager_source_graph_query");
    assert(calls.every(call => call.args.tool_input.provider_call_id === "pci_nf1300"));
    assert(calls.every(call => call.timeout === internals.constants.VSCODE_LM_WORKER_TOOL_TIMEOUT_MS));
    assert.strictEqual(privateClient.repositoryIdentity.repoId, identity.repoId);
    const count = calls.length;
    await assert.rejects(invoke("aiworkhub_worker_semantic_edit_apply", {}, "invalid"),
      /vscode_lm_worker_request_id_invalid/);
    await assert.rejects(invoke("unregistered_write"), /vscode_lm_tool_not_allowed/);
    assert.strictEqual(calls.length, count, "invalid requests never reach the transport");
    assert.deepStrictEqual(await invoke("aiworkhub_worker_semantic_edit_apply", {}, "b".repeat(32)),
      { ok: false, reason: "worker_bridge_request_not_active" }, "server denial propagates without retry");
    privateClient.repositoryRoot = "/tmp/foreign";
    await assert.rejects(invoke("aiworkhub_worker_source_graph_query"), /vscode_lm_mcp_repo_mismatch/);
    privateClient.repositoryRoot = identity.root;
    privateClient.repositoryIdentity = { ...identity, repoId: "repo_" + "2".repeat(32) };
    await assert.rejects(invoke("aiworkhub_worker_semantic_edit_apply"), /vscode_lm_mcp_repo_mismatch/);
    privateClient.repositoryIdentity = identity;
    internals.bindVscodeLmProviderBridgeForTest({
      mcpClient: dashboard, workerMcpClient: privateClient,
      activeRepoIdentity: { ...identity, root: "/tmp/switched" },
    });
    await assert.rejects(invoke("aiworkhub_worker_semantic_edit_apply"), /vscode_lm_mcp_repo_mismatch/);
    assert.strictEqual(calls.length, count + 1, "foreign/switch checks fail before forwarding");
    const previousFolders = fakeVscode.workspace.workspaceFolders;
    const scratchRoot = fs.mkdtempSync(path.join(os.tmpdir(), "nf1300-switch-"));
    try {
      fakeVscode.workspace.workspaceFolders = [{
        name: "nf1300-uninitialized", uri: { fsPath: scratchRoot, toString: () => "nf1300://switched" },
      }];
      internals.getMcpClient({ workspaceState: { update() {} } });
      assert.strictEqual(privateClient.intentionalStop, true, "repository switch disposes worker client");
      internals.bindVscodeLmProviderBridgeForTest({ mcpClient: dashboard, activeRepoIdentity: identity });
      await invoke("aiworkhub_worker_source_graph_query");
      const replacement = calls.at(-1).client;
      assert.notStrictEqual(replacement, privateClient, "switched cache is never reused");
      // NF-2026-01657: rebind the exact clients with no await before shutdown and
      // stop the module instance `internals` came from, so neither an async step
      // nor a module reload can swap the client deactivate() stops.
      internals.bindVscodeLmProviderBridgeForTest({
        mcpClient: dashboard, workerMcpClient: replacement, activeRepoIdentity: identity,
      });
      // NF-2026-01644: stub the bound dashboard client's dispatcher stop so this
      // assertion measures only worker-client disposal; a rejected dispatcher
      // stop is covered by extension-teardown-nf1644.test.js.
      let dispatcherStops = 0;
      dashboard.stopDispatcherThenTerminate = async () => { dispatcherStops += 1; };
      await extensionModule.deactivate();
      assert.strictEqual(dispatcherStops, 1, "extension shutdown stops the bound dashboard client");
      assert.strictEqual(replacement.intentionalStop, true, "extension shutdown disposes worker client");
    } finally {
      fakeVscode.workspace.workspaceFolders = previousFolders;
      assert(path.resolve(scratchRoot).startsWith(path.resolve(os.tmpdir()) + path.sep));
      fs.rmSync(scratchRoot, { recursive: true, force: true });
    }
  } finally {
    internals.McpStdioClient.prototype.callTool = originalCall;
    internals.resetVscodeLmWorkerSourceGraphReadinessForTest();
  }
}

async function nf1300ChildEnvironments() {
  // Evaluate the actual production method with host dependencies isolated.
  // Capture the spawn boundary before starting any subprocess or touching HOME.
  const vm = require("vm");
  for (const [options, expectedWrites, expectedLaunch] of [
    [{}, undefined, undefined],
    [{ grantWorkerBridgeWrites: true }, "1", undefined],
    [{ grantManagerLoopGates: true }, "1", "1"],
  ]) {
    let spawnedEnv;
    const ambientEnv = { AIWORKHUB_ALLOW_WRITES: "1", AIWORKHUB_ALLOW_LAUNCH: "1" };
    // Both the production _start and the env helper it calls are evaluated in
    // the SAME isolated context, so the helper sees only `ambientEnv`.
    const ctx = vm.createContext({
      extensionContext: null, extensionRuntimeDir: "", mcpDebugTraceFile: "",
      path, process: { env: ambientEnv }, WINDOW_SCOPE_ID: "window_nf1300",
      findPythonCommandForLaunch: async () => ({ command: "python", argsPrefix: [] }),
      resolveWorkerWorktreeRootEnv: () => "",
      ensureRepositoryCoordinatorCapability: () => { throw new Error("test_no_capability"); },
      debugTrace() {},
      childProcess: { spawn(_command, _args, spawnOptions) {
        spawnedEnv = spawnOptions.env;
        throw new Error("nf1300_spawn_captured");
      } },
    });
    assert.strictEqual(typeof internals.repoBoundPythonChildEnv, "function");
    vm.runInContext(internals.repoBoundPythonChildEnv.toString(), ctx);
    const start = vm.runInContext(
      "({ " + internals.McpStdioClient.prototype._start.toString() + " })._start",
      ctx,
    );
    const client = new internals.McpStdioClient("/tmp/nf1300", null,
      { repoId: "repo_" + "1".repeat(32) }, "episode_nf1300", options);
    await assert.rejects(start.call(client), /nf1300_spawn_captured/);
    assert.strictEqual(spawnedEnv.AIWORKHUB_ALLOW_WRITES, expectedWrites);
    assert.strictEqual(spawnedEnv.AIWORKHUB_ALLOW_LAUNCH, expectedLaunch);
    assert.deepStrictEqual(ambientEnv, { AIWORKHUB_ALLOW_WRITES: "1", AIWORKHUB_ALLOW_LAUNCH: "1" });
  }
}

async function main() {
  await nf1300ChildEnvironments();
  await nf1300PrivateWorkerTransport();
  await nf1291ShiftedStageRecovery();
  await nf1291AuthenticatedStageHandoff();
  await nf1290ProgressingProviderLoopsContinue();
  await nf1275VisibleActivityEndToEnd();
  await nf1380TextActivityRows();
  await nf1255TypedReasoningCannotBecomeProtocolText();
  await nf1252FinalSchemaIsExplicitAndCorrectable();
  await nf998LiteralWhitespaceDoesNotCollide();
  await nf998BundleTypeChangesSourceGraphBoundary();
  await nf998TextSourceGraphDuplicateStopsLiveLoop();
  await nf998SourceGraphBoundaryAndStageReset();
  await nf998NativeSourceGraphDuplicateStopsLiveLoop();
  await nf998ForcedStageDuplicateAfterReadCap();
  await nf1179PureSourceGraphSpinFailsClosedBeforeTurnLimit();
  await nf1179EarlyStagedPlainTextStaysBounded();
  await nf1179InvalidJsonStaysTransportErrorWhenNothingIsOwed();
  await nf1179ProseBeforeAnyStageInstructionStaysTransportError();
  await nf988DiscoveryDoesNotImplicitlyEnterSemanticStage();
  await nf651StageContextReadForNextRequiredFile();
  await nf202600023DeclaredDependencyReadDuringForcedStaging();
  await nf988TwoBoundedCorrectionsDuringForcedStaging();
  await nf202600032UnknownToolOutsideForcedStaging();
  await nf897EffortContextChecks();
  await nf831DirectFinalSubsetChecks();
  const schema = internals.constants.VSCODE_LM_EDIT_RESPONSE_SCHEMA;
  const allowed = ["src/*.py", "tests/*.py"];
  const contracts = {
    "src/app.py": { action: "edit", current_sha256: "a".repeat(64), line_count: 2, parent_existed: true },
  };
  const contractsWithCreate = {
    ...contracts,
    "tests/new.py": { action: "create", current_sha256: "", line_count: 0, parent_existed: false },
  };
  const repaired = {
    schema_id: schema,
    summary: "repair hash",
    edits: [{ path: "src/app.py", ranges: [{ start_line: 2, end_line: 2, new: "fixed" }] }],
    creates: [],
  };
  assert.strictEqual(internals.validateVscodeLmFinalEnvelope(repaired, allowed, contracts), "");
  assert.strictEqual(repaired.edits[0].current_sha256, "a".repeat(64));
  const hashRetry = {
    ...repaired,
    edits: [{ path: "src/app.py", current_sha256: "b".repeat(64), ranges: [{ start_line: 2, end_line: 2, new: "fixed" }] }],
  };
  assert.strictEqual(
    internals.validateVscodeLmFinalEnvelope(hashRetry, allowed, contracts),
    "final_hash_stale:src/app.py",
  );
  hashRetry.edits[0].current_sha256 = "a".repeat(64);
  assert.strictEqual(internals.validateVscodeLmFinalEnvelope(hashRetry, allowed, contracts), "");
  assert.match(internals.validateVscodeLmFinalEnvelope({
    ...repaired,
    edits: [{ path: "src/app.py", current_sha256: "bad", ranges: [{ start_line: 3, end_line: 3, new: "bad" }] }],
  }, allowed, contracts), /final_range_out_of_bounds/);
  assert.match(internals.validateVscodeLmFinalEnvelope({
    schema_id: schema, summary: "wrong action",
    edits: [{ path: "tests/new.py", current_sha256: "b".repeat(64), ranges: [{ start_line: 1, end_line: 1, new: "bad" }] }],
    creates: [],
  }, allowed, contractsWithCreate), /final_action_mismatch/);
  assert.match(internals.validateVscodeLmFinalEnvelope({
    schema_id: schema, summary: "wrong create", edits: [],
    creates: [{ path: "src/app.py", content: "bad\n" }],
  }, allowed, contracts), /final_action_mismatch/);
  assert.match(internals.validateVscodeLmFinalEnvelope({
    schema_id: schema, summary: "no contract",
    edits: [{ path: "src/missing.py", current_sha256: "bad", ranges: [{ start_line: 1, end_line: 1, new: "bad" }] }],
    creates: [],
  }, allowed, contracts), /final_hash_invalid/);
  await textProtocolChecks();
  await nativeProtocolChecks();
  await malformedCatalogChecks();
  await permissionPersistenceChecks();
  await boundedParallelBridgeChecks();
  windowTargetClaimChecks();
  await progressReceiptChecks();
  await claimedCancellationChecks();
  await cancellationToolBoundaryChecks();
  await nf168ProviderHistoryValidation();
  await nf169WorkerSourceGraphAck();
  await nf383McpFirstCallReadinessChecks();
  await nf168ForceFinalCallIdPairing();
  await nf169AuthorityRejection();
  await nf168ValidateProviderHistoryUnit();
  await nf168ForceFinalTextProtocol();
  await nf169ContextlessWorkerNative();
  await nf202600229QualityReviewSubmitBoundaryChecks();
  await nf179ForcedStageRecoveryChecks();
  await nf723StagedFinalizationCompletenessChecks();
  await nf968InvalidJsonOneCorrectionChecks();
}
async function cancellationToolBoundaryChecks() {
  const toolEnvelope = JSON.stringify({
    schema_id: internals.constants.VSCODE_LM_TOOL_REQUEST_SCHEMA,
    name: "aiworkhub_worker_session_current_state",
    input: { limit: 1 },
  });
  const request = {
    requestId: "9".repeat(32),
    request_kind: "worker",
    prompt: "Cancellation boundary test.",
    allowedWrites: [],
    path_contracts: {},
    initial_source_graph_request: { mode: "focus", query: "cancel boundary", workflow_stage: "orientation" },
    initial_source_graph_result: { ok: true, content: "prefetched graph" },
  };

  const textToken = { isCancellationRequested: false };
  let textToolCalls = 0;
  const textModel = {
    capabilities: { toolCalling: false },
    sendRequest: async () => ({
      stream: (async function* stream() {
        yield { value: toolEnvelope };
        textToken.isCancellationRequested = true;
      }()),
    }),
  };
  await assert.rejects(
    internals.runVscodeLmTextProtocol(
      textModel,
      request,
      textToken,
      async () => { textToolCalls += 1; return { ok: true }; },
    ),
    /vscode_lm_request_cancelled/,
  );
  assert.strictEqual(textToolCalls, 0);

  const afterToolToken = { isCancellationRequested: false };
  let afterToolCalls = 0;
  const afterToolModel = {
    capabilities: { toolCalling: false },
    sendRequest: async () => ({
      stream: (async function* stream() { yield { value: toolEnvelope }; }()),
    }),
  };
  await assert.rejects(
    internals.runVscodeLmTextProtocol(
      afterToolModel,
      request,
      afterToolToken,
      async () => {
        afterToolCalls += 1;
        afterToolToken.isCancellationRequested = true;
        return { ok: true };
      },
    ),
    /vscode_lm_request_cancelled/,
  );
  assert.strictEqual(afterToolCalls, 1);

  const nativeToken = { isCancellationRequested: false };
  let nativeToolCalls = 0;
  const nativeModel = {
    capabilities: { toolCalling: true },
    sendRequest: async () => ({
      stream: (async function* stream() {
        nativeToken.isCancellationRequested = true;
        yield { callId: "cancel-native", name: "aiworkhub_manager_session_current_state", input: { limit: 1 } };
      }()),
    }),
  };
  await assert.rejects(
    internals.runVscodeLmAgent(
      nativeModel,
      request,
      nativeToken,
      async () => { nativeToolCalls += 1; return { ok: true }; },
    ),
    /vscode_lm_request_cancelled/,
  );
  assert.strictEqual(nativeToolCalls, 0);

  const ignoredToolSource = new FakeCancellationTokenSource();
  let ignoredToolStartedResolve;
  const ignoredToolStarted = new Promise((resolve) => { ignoredToolStartedResolve = resolve; });
  let ignoredToolResolve;
  const ignoredTool = new Promise((resolve) => { ignoredToolResolve = resolve; });
  const ignoredToolTurns = [];
  const ignoredToolModel = {
    capabilities: { toolCalling: false },
    sendRequest: async () => ({
      stream: (async function* stream() { yield { value: toolEnvelope }; }()),
    }),
  };
  const ignoredRun = internals.runVscodeLmTextProtocol(
    ignoredToolModel,
    request,
    ignoredToolSource.token,
    async () => {
      ignoredToolStartedResolve();
      return ignoredTool;
    },
    (_toolName, detail) => { ignoredToolTurns.push(detail && detail.tool_state); },
  );
  await ignoredToolStarted;
  ignoredToolSource.cancel();
  await assert.rejects(ignoredRun, /vscode_lm_request_cancelled/);
  ignoredToolResolve({ ok: true });
  await new Promise((resolve) => setImmediate(resolve));
  assert.deepStrictEqual(
    ignoredToolTurns,
    ["started"],
    "cancellation may retain the pre-call liveness receipt but must not emit a late completion",
  );
}

function bridgeRequestFixture(root, repoInfo, requestId, cancelToken, overrides = {}) {
  const requestDir = path.join(root, "requests", repoInfo.repoId);
  const requestPath = path.join(requestDir, `${requestId}.json`);
  const workspacePath = path.join(root, "workspaces", requestId, "worktree");
  const workspaceHome = path.join(root, "workspaces", requestId, "home");
  fs.mkdirSync(workspacePath, { recursive: true });
  fs.mkdirSync(workspaceHome);
  const responsePath = path.join(workspaceHome, ".aiworkhub_vscode_lm_response.json");
  const progressPath = path.join(workspaceHome, ".aiworkhub_vscode_lm_progress.json");
  const cancelPath = responsePath;
  internals.atomicWriteOwnerJson(requestPath, {
    schema_id: internals.constants.VSCODE_LM_REQUEST_SCHEMA,
    request_id: requestId,
    repo_id: repoInfo.repoId,
    repo_root: repoInfo.root,
    workspace_path: workspacePath,
    workspace_home: workspaceHome,
    response_path: responsePath,
    progress_path: progressPath,
    cancel_path: cancelPath,
    cancel_token: cancelToken,
    model: "glm-5.2",
    prompt: "Bounded cancellation bridge test.",
    request_kind: "worker",
    allowed_writes: [],
    path_contracts: {},
    initial_source_graph_request: { mode: "focus", query: "cancellation bridge", workflow_stage: "orientation" },
    initial_source_graph_result: { ok: true, content: "prefetched graph" },
    deadline: new Date(Date.now() + 60000).toISOString(),
    ...overrides,
  });
  return { requestPath, responsePath, progressPath, cancelPath, cancelToken, requestId };
}

function publishCancelDecision(request, repoInfo) {
  internals.atomicWriteOwnerJson(request.cancelPath, {
    schema_id: internals.constants.VSCODE_LM_RESPONSE_SCHEMA,
    request_id: request.requestId,
    repo_id: repoInfo.repoId,
    model: {},
    text: "",
    error: "vscode_lm_request_cancelled",
    diagnostics: { phase: "cancelled", action: "cancel", cancel_token: request.cancelToken },
    decision: { action: "cancel", cancel_token: request.cancelToken },
    completed_at: new Date().toISOString(),
  });
}

async function claimedCancellationChecks() {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "aiworkhub-claimed-cancel-"));
  const previousRoot = process.env.AIWORKHUB_VSCODE_LM_BRIDGE_ROOT;
  process.env.AIWORKHUB_VSCODE_LM_BRIDGE_ROOT = root;
  try {
    const repoInfo = { root: path.join(root, "repo"), repoId: `repo_${"c".repeat(32)}` };
    fs.mkdirSync(repoInfo.root);
    const host = new internals.VscodeLmBridgeHost({
      globalState: { get: () => true, update: async () => {} },
    });
    host.repoInfo = { ...repoInfo };
    host.ensurePermission = async () => true;

    const partial = bridgeRequestFixture(root, repoInfo, "1".repeat(32), "1".repeat(64));
    fs.writeFileSync(partial.responsePath, "{", { mode: 0o600 });
    const partialState = { invalidReads: 0 };
    assert.deepStrictEqual(
      internals.readVscodeLmCancelDecision({ ...partial, repo_id: repoInfo.repoId }, partialState),
      { action: "pending" },
    );
    assert.deepStrictEqual(
      internals.readVscodeLmCancelDecision({ ...partial, repo_id: repoInfo.repoId }, partialState),
      { action: "pending" },
    );
    assert.throws(
      () => internals.readVscodeLmCancelDecision({ ...partial, repo_id: repoInfo.repoId }, partialState),
      /vscode_lm_cancel_decision_persistent_invalid_json/,
    );
    assert.strictEqual(fs.readFileSync(partial.responsePath, "utf8"), "{");
    fs.unlinkSync(partial.responsePath);
    fs.unlinkSync(partial.requestPath);

    const cancelled = bridgeRequestFixture(root, repoInfo, "5".repeat(32), "a".repeat(64));
    let providerStartedResolve;
    const providerStarted = new Promise((resolve) => { providerStartedResolve = resolve; });
    const blockingModel = {
      ...exact,
      sendRequest: async (_messages, _options, token) => {
        providerStartedResolve();
        return {
          stream: (async function* stream() {
            await token.cancelled;
            throw new Error("provider_cancelled_by_test");
          }()),
        };
      },
    };
    host.models = async () => [blockingModel];
    const cancelStartIndex = fakeCancellationSources.length;
    const cancelledPoll = host.poll();
    await Promise.race([
      providerStarted,
      new Promise((_resolve, reject) => setTimeout(() => reject(new Error("provider_start_timeout")), 2000)),
    ]);
    publishCancelDecision(cancelled, repoInfo);
    await cancelledPoll;
    assert.strictEqual(JSON.parse(fs.readFileSync(cancelled.responsePath, "utf8")).error, "vscode_lm_request_cancelled");
    assert.ok(fakeCancellationSources.slice(cancelStartIndex).some((source) => source.cancelCount > 0));
    assert.deepStrictEqual(fs.readdirSync(path.dirname(cancelled.requestPath)), []);

    const forgedReceipt = path.join(path.dirname(cancelled.responsePath), "forged-response.json");
    const forgedBytes = fs.readFileSync(cancelled.responsePath);
    fs.writeFileSync(forgedReceipt, forgedBytes, { mode: 0o600 });
    const originalOpenSync = fs.openSync;
    fs.openSync = (filePath, flags, ...args) => (
      path.resolve(String(filePath)) === path.resolve(cancelled.responsePath)
        ? originalOpenSync(forgedReceipt, flags, ...args)
        : originalOpenSync(filePath, flags, ...args)
    );
    try {
      assert.throws(
        () => internals.readVscodeLmCancelDecision({ ...cancelled, repo_id: repoInfo.repoId }),
        /vscode_lm_cancel_decision_identity_changed/,
      );
    } finally {
      fs.openSync = originalOpenSync;
      fs.unlinkSync(forgedReceipt);
    }

    // A cancellation that lands after provider completion but before response
    // publication still wins the exclusive decision race.
    const raced = bridgeRequestFixture(root, repoInfo, "6".repeat(32), "b".repeat(64));
    const finalResponse = JSON.stringify({
      schema_id: internals.constants.VSCODE_LM_EDIT_RESPONSE_SCHEMA,
      summary: "no changes",
      edits: [],
      creates: [],
    });
    const raceModel = {
      ...exact,
      sendRequest: async () => ({
        stream: (async function* stream() {
          publishCancelDecision(raced, repoInfo);
          yield { value: finalResponse };
        }()),
      }),
    };
    host.models = async () => [raceModel];
    await host.poll();
    assert.strictEqual(JSON.parse(fs.readFileSync(raced.responsePath, "utf8")).error, "vscode_lm_request_cancelled");

    // A marker for another request cannot cancel or reserve this request.
    const isolatedMarker = {
      ...raced,
      requestId: "7".repeat(32),
      cancelToken: "c".repeat(64),
      cancelPath: path.join(root, "workspaces", "7".repeat(32), "home", ".aiworkhub_vscode_lm_response.json"),
    };
    fs.mkdirSync(path.dirname(isolatedMarker.cancelPath), { recursive: true });
    publishCancelDecision(isolatedMarker, repoInfo);
    const successful = bridgeRequestFixture(root, repoInfo, "8".repeat(32), "d".repeat(64));
    const successModel = {
      ...exact,
      sendRequest: async () => ({
        stream: (async function* stream() { yield { value: finalResponse }; }()),
      }),
    };
    host.models = async () => [successModel];
    await host.poll();
    assert.ok(
      fs.existsSync(successful.responsePath),
      JSON.stringify(internals.systemLogSnapshot().slice(-8)),
    );
    assert.strictEqual(JSON.parse(fs.readFileSync(successful.responsePath, "utf8")).error, "");
    assert.deepStrictEqual(
      JSON.parse(fs.readFileSync(successful.responsePath, "utf8")).decision,
      { action: "response", cancel_token: successful.cancelToken },
    );
    assert.strictEqual(
      internals.atomicWriteOwnerJsonExclusive(successful.responsePath, {
        schema_id: internals.constants.VSCODE_LM_RESPONSE_SCHEMA,
        request_id: successful.requestId,
        repo_id: repoInfo.repoId,
        error: "vscode_lm_request_cancelled",
        decision: { action: "cancel", cancel_token: successful.cancelToken },
      }),
      false,
      "a durable response decision must win every later cancellation attempt",
    );
    assert.strictEqual(
      internals.readVscodeLmCancelDecision({ ...successful, repo_id: repoInfo.repoId }).action,
      "response",
    );
    assert.strictEqual(fs.existsSync(successful.cancelPath), true);
    assert.strictEqual(fs.existsSync(isolatedMarker.cancelPath), true);
    fs.unlinkSync(isolatedMarker.cancelPath);

    const modelStageHost = new internals.VscodeLmBridgeHost({
      globalState: { get: () => true, update: async () => {} },
    });
    modelStageHost.repoInfo = { ...repoInfo };
    modelStageHost.ensurePermission = async () => true;
    const modelStage = bridgeRequestFixture(root, repoInfo, "a".repeat(32), "e".repeat(64));
    let modelStageStartedResolve;
    const modelStageStarted = new Promise((resolve) => { modelStageStartedResolve = resolve; });
    let resolveModels;
    modelStageHost.models = () => {
      modelStageStartedResolve();
      return new Promise((resolve) => { resolveModels = resolve; });
    };
    const modelStagePoll = modelStageHost.poll();
    await modelStageStarted;
    modelStageHost.stop();
    await Promise.race([
      modelStagePoll,
      new Promise((_resolve, reject) => setTimeout(() => reject(new Error("model_cancel_timeout")), 2000)),
    ]);
    assert.strictEqual(modelStageHost.activeClaims.size, 0);
    assert.strictEqual(JSON.parse(fs.readFileSync(modelStage.responsePath, "utf8")).decision.action, "cancel");
    resolveModels([exact]);
    await new Promise((resolve) => setImmediate(resolve));

    const ignoredProviderHost = new internals.VscodeLmBridgeHost({
      globalState: { get: () => true, update: async () => {} },
    });
    ignoredProviderHost.repoInfo = { ...repoInfo };
    ignoredProviderHost.ensurePermission = async () => true;
    const ignoredProvider = bridgeRequestFixture(root, repoInfo, "b".repeat(32), "f".repeat(64));
    let providerStageStartedResolve;
    const providerStageStarted = new Promise((resolve) => { providerStageStartedResolve = resolve; });
    let resolveProvider;
    const providerPromise = new Promise((resolve) => { resolveProvider = resolve; });
    ignoredProviderHost.models = async () => [{
      ...exact,
      sendRequest: () => {
        providerStageStartedResolve();
        return providerPromise;
      },
    }];
    const ignoredProviderPoll = ignoredProviderHost.poll();
    await providerStageStarted;
    ignoredProviderHost.stop();
    await Promise.race([
      ignoredProviderPoll,
      new Promise((_resolve, reject) => setTimeout(() => reject(new Error("ignored_provider_cancel_timeout")), 2000)),
    ]);
    const cancelBytes = fs.readFileSync(ignoredProvider.responsePath);
    const progressBytes = fs.existsSync(ignoredProvider.progressPath)
      ? fs.readFileSync(ignoredProvider.progressPath)
      : null;
    assert.strictEqual(ignoredProviderHost.activeClaims.size, 0, "cancelled claim must release its slot");
    assert.strictEqual(JSON.parse(cancelBytes.toString("utf8")).decision.action, "cancel");
    resolveProvider({ stream: (async function* stream() { yield { value: finalResponse }; }()) });
    await new Promise((resolve) => setTimeout(resolve, 25));
    assert.deepStrictEqual(fs.readFileSync(ignoredProvider.responsePath), cancelBytes, "late provider must not replace cancellation");
    assert.deepStrictEqual(
      fs.existsSync(ignoredProvider.progressPath) ? fs.readFileSync(ignoredProvider.progressPath) : null,
      progressBytes,
      "late provider must not emit progress",
    );
    host.dispose();
  } finally {
    if (previousRoot === undefined) delete process.env.AIWORKHUB_VSCODE_LM_BRIDGE_ROOT;
    else process.env.AIWORKHUB_VSCODE_LM_BRIDGE_ROOT = previousRoot;
    fs.rmSync(root, { recursive: true, force: true });
  }
}

async function progressReceiptChecks() {
  assert.strictEqual(
    internals.constants.VSCODE_LM_PROGRESS_SCHEMA,
    "aiworkhub.vscode_lm.progress_receipt.v1",
  );
  assert.deepStrictEqual(internals.constants.VSCODE_LM_PROGRESS_PHASES, [
    "request_accepted", "provider_response", "tool_turn", "final_edit", "terminal_error",
  ]);
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "aiworkhub-progress-"));
  try {
    const target = path.join(root, ".aiworkhub_vscode_lm_progress.json");
    const originalRenameSync = fs.renameSync;
    let publishedTempMode = null;
    fs.renameSync = (source, destination) => {
      if (destination === target && process.platform !== "win32") {
        publishedTempMode = fs.statSync(source).mode & 0o777;
      }
      return originalRenameSync(source, destination);
    };
    try {
      internals.atomicWriteOwnerJson(target, {
        schema_id: internals.constants.VSCODE_LM_PROGRESS_SCHEMA,
        request_id: "a".repeat(32),
        repo_id: "repo_test",
        sequence: 1,
        phase: "request_accepted",
        updated_at: new Date().toISOString(),
      });
    } finally {
      fs.renameSync = originalRenameSync;
    }
    assert.strictEqual(JSON.parse(fs.readFileSync(target, "utf8")).sequence, 1);
    assert.strictEqual(internals.ownerOnlyRegularFile(target), true);
    if (process.platform !== "win32") {
      assert.strictEqual(publishedTempMode, 0o600);
    }
  } finally {
    fs.rmSync(root, { recursive: true, force: true });
  }

  // NF389: deterministic bounded provider-call id synthesis for the text and
  // native bridge paths. Same (request, turn, canonical messages) → same id;
  // different turn or input → different id; always bounded and printable.
  const canonicalA = internals.canonicalizeVscodeLmMessages([
    { role: "user", content: "hello" },
  ]);
  const canonicalB = internals.canonicalizeVscodeLmMessages([
    { role: "user", content: "world" },
  ]);
  assert.strictEqual(canonicalA, canonicalA);
  assert.notStrictEqual(canonicalA, canonicalB);
  const pci1 = internals.synthesizeVscodeLmProviderCallId("req-1", 0, canonicalA);
  const pci1Repeat = internals.synthesizeVscodeLmProviderCallId("req-1", 0, canonicalA);
  const pci2 = internals.synthesizeVscodeLmProviderCallId("req-1", 1, canonicalA);
  const pci3 = internals.synthesizeVscodeLmProviderCallId("req-2", 0, canonicalA);
  assert.strictEqual(pci1, pci1Repeat);
  assert.notStrictEqual(pci1, pci2);
  assert.notStrictEqual(pci1, pci3);
  for (const pci of [pci1, pci2, pci3]) {
    assert.match(pci, /^pci_[a-z0-9]+$/);
    assert.ok(pci.length <= 32, `provider_call_id must be bounded, got ${pci}`);
    // NF389 rework: the 28 base36 characters after the `pci_` prefix carry
    // ~144 bits of SHA-256-derived identity — at least the 128-bit floor.
    assert.strictEqual(pci.length, 32, `provider_call_id must carry ≥128 bits, got ${pci}`);
  }
  // NF389 sealed correction: model identity and canonical options/tool context
  // participate in the synthesized identity (aligned with the single-flight key).
  const canonicalOptsA = internals.canonicalizeVscodeLmOptions({ justification: "a" });
  const canonicalOptsB = internals.canonicalizeVscodeLmOptions({ justification: "b" });
  const pciModelA = internals.synthesizeVscodeLmProviderCallId("req-1", 0, canonicalA, "model-a", canonicalOptsA);
  const pciModelB = internals.synthesizeVscodeLmProviderCallId("req-1", 0, canonicalA, "model-b", canonicalOptsA);
  const pciOptsB = internals.synthesizeVscodeLmProviderCallId("req-1", 0, canonicalA, "model-a", canonicalOptsB);
  assert.notStrictEqual(pciModelA, pciModelB, "distinct model must yield a distinct id");
  assert.notStrictEqual(pciModelA, pciOptsB, "distinct canonical options must yield a distinct id");
  assert.strictEqual(
    pciModelA,
    internals.synthesizeVscodeLmProviderCallId("req-1", 0, canonicalA, "model-a", canonicalOptsA),
    "same model/options must remain deterministic",
  );

  // NF389: atomic single-flight dedup — concurrent identical calls execute
  // once, waiters replay, and state is removed on success and on failure.
  internals.clearVscodeLmInFlightCalls();
  let sendCount = 0;
  let pendingResolve = null;
  let pendingReject = null;
  const fakeModel = {
    id: "deepseek-v4-pro",
    sendRequest: () => {
      sendCount += 1;
      return new Promise((resolve, reject) => {
        pendingResolve = resolve;
        pendingReject = reject;
      });
    },
  };
  const messages = [{ role: "user", content: "dedupe me" }];
  const options = { justification: "test" };
  const first = internals.dedupeVscodeLmSendRequest(fakeModel, messages, options, undefined, "req-dedupe", 0);
  const second = internals.dedupeVscodeLmSendRequest(fakeModel, messages, options, undefined, "req-dedupe", 0);
  assert.strictEqual(first.promise, second.promise, "concurrent identical calls must share one in-flight promise");
  assert.strictEqual(sendCount, 1, "identical concurrent call must execute exactly once");
  assert.strictEqual(internals.vscodeLmInFlightCallsSize(), 1);
  // The single-flight entry preserves the deterministic bounded provider-call
  // id it was synthesized from (request, turn, canonical messages).
  const expectedPci = internals.synthesizeVscodeLmProviderCallId(
    "req-dedupe", 0, internals.canonicalizeVscodeLmMessages(messages),
    fakeModel.id, internals.canonicalizeVscodeLmOptions(options),
  );
  assert.strictEqual(first.providerCallId, expectedPci);
  assert.strictEqual(second.providerCallId, expectedPci);
  assert.match(first.providerCallId, /^pci_[a-z0-9]+$/);
  assert.ok(first.providerCallId.length <= 32);
  pendingResolve({ stream: [] });
  await first.promise;
  await second.promise;
  assert.strictEqual(sendCount, 1);
  assert.strictEqual(internals.vscodeLmInFlightCallsSize(), 0, "success must remove in-flight state");
  // A fresh identical call after settle re-executes (failure retry path) and
  // removes its own in-flight state on rejection.
  const retry = internals.dedupeVscodeLmSendRequest(fakeModel, messages, options, undefined, "req-dedupe", 0);
  assert.strictEqual(sendCount, 2, "failure must retry (re-execute after settle)");
  assert.strictEqual(internals.vscodeLmInFlightCallsSize(), 1);
  let retryRejected = false;
  pendingReject(new Error("boom")); // reject the retry promise so it settles
  await retry.promise.catch(() => { retryRejected = true; });
  assert.strictEqual(retryRejected, true);
  assert.strictEqual(internals.vscodeLmInFlightCallsSize(), 0, "failure must remove in-flight state");
  internals.clearVscodeLmInFlightCalls();

  // NF389 rework: cancellation releases the exact single-flight entry even when
  // the provider ignores cancellation and the promise stays pending; an
  // immediate identical retry must therefore execute a fresh request instead of
  // replaying the stale pending entry.
  internals.clearVscodeLmInFlightCalls();
  let cancelSendCount = 0;
  let cancelListeners = [];
  const cancelToken = {
    onCancellationRequested: (listener) => {
      cancelListeners.push(listener);
      return { dispose: () => { cancelListeners = cancelListeners.filter((l) => l !== listener); } };
    },
  };
  const ignoringModel = {
    id: "deepseek-v4-pro",
    sendRequest: () => {
      cancelSendCount += 1;
      return new Promise(() => {}); // never settles: provider ignores cancellation
    },
  };
  const pendingCall = internals.dedupeVscodeLmSendRequest(
    ignoringModel, messages, options, cancelToken, "req-cancel", 0,
  );
  assert.strictEqual(cancelSendCount, 1);
  assert.strictEqual(internals.vscodeLmInFlightCallsSize(), 1);
  assert.strictEqual(cancelListeners.length, 1);
  // Fire cancellation; the provider never settles, but the entry must release.
  cancelListeners[0]();
  assert.strictEqual(internals.vscodeLmInFlightCallsSize(), 0, "cancellation must release the pending entry");
  // Immediate identical retry must execute a fresh provider call.
  const retryAfterCancel = internals.dedupeVscodeLmSendRequest(
    ignoringModel, messages, options, cancelToken, "req-cancel", 0,
  );
  assert.strictEqual(cancelSendCount, 2, "identical retry after cancellation must re-execute");
  assert.notStrictEqual(retryAfterCancel.promise, pendingCall.promise);
  assert.strictEqual(internals.vscodeLmInFlightCallsSize(), 1);
  // Firing the stale first cancellation listener again must NOT delete the
  // newer replacement entry (exact-entry release).
  cancelListeners[0]();
  assert.strictEqual(internals.vscodeLmInFlightCallsSize(), 1, "stale cancellation must not drop the replacement");
  internals.clearVscodeLmInFlightCalls();

  // NF389 sealed correction #3: single-flight equivalence includes canonical
  // options/tool context and turn, so distinct calls never collapse.
  let distinctSendCount = 0;
  const distinctModel = {
    id: "deepseek-v4-pro",
    sendRequest: () => {
      distinctSendCount += 1;
      return Promise.resolve({ stream: [] });
    },
  };
  const optionsA = { justification: "test", tools: [{ name: "t1", inputSchema: {} }], toolMode: 1 };
  const optionsB = { justification: "test", tools: [{ name: "t2", inputSchema: {} }], toolMode: 1 };
  const d1 = internals.dedupeVscodeLmSendRequest(distinctModel, messages, optionsA, undefined, "req-distinct", 0);
  const d2 = internals.dedupeVscodeLmSendRequest(distinctModel, messages, optionsB, undefined, "req-distinct", 0);
  assert.notStrictEqual(d1.promise, d2.promise, "different tool context must not collapse");
  assert.strictEqual(distinctSendCount, 2);
  const d3 = internals.dedupeVscodeLmSendRequest(distinctModel, messages, optionsA, undefined, "req-distinct", 1);
  assert.notStrictEqual(d1.promise, d3.promise, "different turn must not collapse");
  assert.strictEqual(distinctSendCount, 3);
  await Promise.all([d1.promise, d2.promise, d3.promise]);
  assert.strictEqual(internals.vscodeLmInFlightCallsSize(), 0);
  internals.clearVscodeLmInFlightCalls();

  // NF389 sealed correction #2: the synthesized provider-call id is consumed
  // and forwarded through the native/text worker invocation into the
  // authenticated audit identity (tool_input.provider_call_id), not left as an
  // unused Promise property.
  let forwardedToolInput = null;
  let forwardedToolName = null;
  const forwardingIdentity = { root: "/tmp/nf389-forward", repoId: "repo_" + "3".repeat(32) };
  // Forwarding authority belongs to the private child; dashboard stays read-only.
  internals.bindVscodeLmProviderBridgeForTest({
    mcpClient: { repositoryRoot: forwardingIdentity.root, repositoryIdentity: forwardingIdentity },
    workerMcpClient: {
      repositoryRoot: forwardingIdentity.root, repositoryIdentity: forwardingIdentity,
      callTool: async (name, args) => {
        forwardedToolName = name;
        forwardedToolInput = args.tool_input;
        return { ok: true };
      },
    },
    activeRepoIdentity: forwardingIdentity,
  });
  const privateResult = await internals.invokeVscodeLmPrivateTool(
    { name: "aiworkhub_worker_source_graph_query", input: { mode: "focus", query: "nf389" } },
    "f".repeat(32),
    expectedPci,
  );
  assert.deepStrictEqual(privateResult, { ok: true });
  assert.strictEqual(forwardedToolName, "aiworkhub_vscode_lm_worker_tool");
  assert.strictEqual(forwardedToolInput.provider_call_id, expectedPci);
  assert.strictEqual(forwardedToolInput.mode, "focus");
  // A call without a synthesized id (older transport) must not fabricate one.
  forwardedToolInput = null;
  await internals.invokeVscodeLmPrivateTool(
    { name: "aiworkhub_worker_source_graph_query", input: { mode: "focus", query: "nf389-legacy" } },
    "f".repeat(32),
  );
  assert.strictEqual(forwardedToolInput.provider_call_id, undefined);
  internals.resetVscodeLmWorkerSourceGraphReadinessForTest();
}

// NF1275: use production append/redaction, never global trace or owner HOME.
{
  assert.strictEqual(typeof internals.createVscodeLmActivityJournal, "function");
  const base = fs.mkdtempSync(path.join(os.tmpdir(), "activity-"));
  const requestId = "a".repeat(32);
  const home = path.join(base, requestId, "home");
  fs.mkdirSync(home, {recursive:true, mode:0o700});
  const request = {requestId, repo_id:"repo_test", workspaceHome:home, activity_capture:true};
  assert.strictEqual(internals.vscodeLmActivityPreview("short\ud800").text, "short\ufffd",
    "short previews must normalize unpaired surrogates before JSON persistence");
  const privateId = "8".repeat(32), privateHome = path.join(base, privateId, "home");
  fs.mkdirSync(privateHome, {recursive:true, mode:0o700});
  const privateJournal = internals.createVscodeLmActivityJournal({...request,requestId:privateId,workspaceHome:privateHome});
  privateJournal.record("password=metadata-secret", {call_id:"Bearer metadata-secret",
    activity_transport:{token:"metadata-secret"}, tool_input:"short\ud800"});
  privateJournal.finish();
  const privateRaw = fs.readFileSync(path.join(privateHome,".aiworkhub_vscode_lm_activity.jsonl"),"utf8");
  assert(!privateRaw.includes("metadata-secret"), "string metadata redacted BEFORE append");
  const privateRow = privateRaw.trim().split("\n").map(JSON.parse)[1];
  assert.strictEqual(privateRow.tool_transport,"unknown");
  assert.strictEqual(privateRow.input_preview,"short\ufffd");
  // A request home reached through a symlinked/junctioned ancestor must still fail closed.
  {
    const linkedId = "7".repeat(32), realParent = path.join(base, "linked-real");
    const realLinkedHome = path.join(realParent, linkedId, "home");
    fs.mkdirSync(realLinkedHome, {recursive:true, mode:0o700});
    const linkParent = path.join(base, "linked-ancestor");
    let linkCreated = true;
    try {
      fs.symlinkSync(realParent, linkParent, process.platform === "win32" ? "junction" : "dir");
    } catch (_err) { linkCreated = false; } // skip only when the OS refuses to create the link
    // The AppContainer lane neither reports the junction via lstat nor lets realpath follow it (EPERM),
    // so the link is unobservable there; the canonical host lane asserts it.
    if (linkCreated) {
      let observable = fs.lstatSync(linkParent).isSymbolicLink();
      if (!observable) {
        try { observable = fs.realpathSync.native(linkParent).toLowerCase() !== path.resolve(linkParent).toLowerCase(); }
        catch (_err) { observable = false; }
      }
      linkCreated = observable;
    }
    if (linkCreated) {
      const linkedJournal = internals.createVscodeLmActivityJournal({...request, requestId:linkedId,
        workspaceHome:path.join(linkParent, linkedId, "home")});
      linkedJournal.record("read", {tool_state:"started", call_id:"call-linked", tool_input:"x"});
      linkedJournal.finish();
      assert.strictEqual(linkedJournal.status(), "unavailable",
        "a home behind a symlinked ancestor must report journal failure");
      assert.strictEqual(fs.existsSync(path.join(realLinkedHome, ".aiworkhub_vscode_lm_activity.jsonl")), false,
        "a home behind a symlinked ancestor must not record anything");
    }
  }
  const journal = internals.createVscodeLmActivityJournal(request);
  for (let index=0; index<100; index++) {
    journal.record("read", {tool_state:"started", call_id:`call-${index}`, tool_input:{
      path:"src/a.txt", password:"short-secret", nested:{authorization:"Bearer short-secret"},
      text:'{"api_key":"short-secret"}', url:"https://user:short-secret@example.com/?token=short-secret",
    }});
    journal.record("read", {tool_state:"completed", call_id:`call-${index}`, tool_result:"ქართული 😀 <script>"});
  }
  journal.finish();
  const artifact = path.join(home, ".aiworkhub_vscode_lm_activity.jsonl");
  const raw = fs.readFileSync(artifact,"utf8");
  const rows = raw.trim().split("\n").map(JSON.parse);
  assert.strictEqual(rows.length,202);
  assert.deepStrictEqual(rows.map(item=>item.sequence),Array.from({length:202},(_,i)=>i+1));
  assert(!raw.includes("short-secret"),"recognized credentials redacted BEFORE append");
  for(const value of ["postgresql://name:short-secret@example.com/db","--password short-secret",
      "Authorization: Basic short-secret", '{"nested":{"text":"{\\"token\\":\\"short-secret\\"}"}}']) {
    assert(!internals.vscodeLmActivityPreview(value).text.includes("short-secret"));
  }
  assert(internals.vscodeLmActivityPreview(Array.from({length:40},()=>Array.from({length:40},()=>({visible:"x"})))).truncated);
  assert(raw.includes("ქართული 😀"));
  assert.strictEqual(rows[1].call_id,rows[2].call_id);
  assert.strictEqual(rows.at(-1).capture_end,true);
  assert.strictEqual(rows.at(-1).capture_status,"available");
  const wrong = {...request, activity_path:path.join(base,"outside")};
  assert.throws(()=>internals.createVscodeLmActivityJournal(wrong),/activity_path/);
  const legacy = internals.createVscodeLmActivityJournal({...request,activity_capture:undefined});
  assert.strictEqual(legacy.status(),"unknown");
  const collision=internals.createVscodeLmActivityJournal(request);
  assert.strictEqual(collision.status(),"unavailable");
  collision.finish();
  assert.strictEqual(fs.readFileSync(artifact,"utf8"),raw,"existing journal never overwritten/replayed");
  const cappedId="f".repeat(32), cappedHome=path.join(base,cappedId,"home");
  fs.mkdirSync(cappedHome,{recursive:true,mode:0o700});
  const capped=internals.createVscodeLmActivityJournal({...request,requestId:cappedId,workspaceHome:cappedHome});
  for(let index=0;index<800;index++) capped.record("read",{
    tool_state:"completed",call_id:"cap-"+index,tool_result:"ქართული 😀 ".repeat(1000),
  });
  capped.finish();
  const cappedRaw=fs.readFileSync(path.join(cappedHome,".aiworkhub_vscode_lm_activity.jsonl"),"utf8");
  assert(Buffer.byteLength(cappedRaw,"utf8")<=1024*1024);
  const cappedRows=cappedRaw.trim().split("\n").map(JSON.parse);
  assert.strictEqual(cappedRows.at(-1).capture_status,"limited");
  assert(cappedRows.at(-1).dropped_events>0);
  assert(cappedRows.some(item=>item.preview_truncated===true));
  assert(!cappedRaw.includes("\ufffd"),"byte caps cannot split Unicode");
  assert(cappedRows.every(item=>!item.output_preview||Buffer.byteLength(item.output_preview,"utf8")<=4096));
  const linkId="1".repeat(32), linkHome=path.join(base,linkId,"home");
  fs.mkdirSync(linkHome,{recursive:true,mode:0o700});
  const linkPath=path.join(linkHome,".aiworkhub_vscode_lm_activity.jsonl");
  try {
    fs.symlinkSync(artifact,linkPath,"file");
    const linked=internals.createVscodeLmActivityJournal({...request,requestId:linkId,workspaceHome:linkHome});
    assert.strictEqual(linked.status(),"unavailable");
    linked.record("read",{tool_state:"completed",call_id:"unsafe",tool_result:"must not persist"});
    assert.strictEqual(fs.readFileSync(artifact,"utf8"),raw);
  } catch(error) {
    if(!["EPERM","EACCES","ENOTSUP"].includes(error.code)) throw error;
  }
  // Exact owned scratch removal only, after verifying it remains inside the test temp root.
  assert(path.resolve(base).startsWith(path.resolve(os.tmpdir())+path.sep));
  fs.rmSync(base,{recursive:true,force:true});
}
// Model-name lookup: selection results must stay identical while the per-call
// lookup stops re-normalizing the whole supported/alias table.
function selectionLookupCheck() {
  const select = internals.selectVscodeLanguageModel;
  const model = (id, extra = {}) => ({ id, vendor: "glm", ...extra });
  const glm = model("glm-5.2");
  const deepseek = model("deepseek-v4-pro");
  const sonnet = model("claude-sonnet-4.6", { vendor: "anthropic" });
  const pool = [deepseek, glm, sonnet];
  assert.strictEqual(select(pool, "glm-5.2"), glm);
  assert.strictEqual(select(pool, "glm52"), glm);
  assert.strictEqual(select(pool, "glm-52"), glm);
  assert.strictEqual(select(pool, "GLM 5.2"), glm);
  assert.strictEqual(select(pool, "deepseek-v4pro"), deepseek);
  assert.strictEqual(select(pool, "DeepSeek_V4_Pro"), deepseek);
  assert.strictEqual(select(pool, "sonnet-4-6"), sonnet);
  assert.strictEqual(select(pool, "claude-sonnet-46"), sonnet);
  const exactWins = select([model("zz-alt", { family: "glm-5.2" }), glm], "glm-5.2");
  assert.strictEqual(exactWins, glm, "stable provider id outranks a display family");
  const acme = model("acme-x1.beta");
  assert.strictEqual(select([acme], "acme-x1.beta"), acme, "unknown name passing the regex");
  assert.strictEqual(select([acme], "acme-x1"), null, "unknown name without a model is not selected");
  assert.strictEqual(select([model("bad name!")], "bad name!"), null, "name failing the regex is refused");
  assert.strictEqual(select(pool, ""), null);
  assert.strictEqual(select(pool, "unknown-model"), null);
  assert.strictEqual(select([model("glm-5.2", { vendor: "copilotcli" })], "glm-5.2"), null);
  const originalReplace = RegExp.prototype[Symbol.replace];
  let replaceCalls = 0;
  RegExp.prototype[Symbol.replace] = function countReplace(...args) {
    replaceCalls += 1;
    return originalReplace.apply(this, args);
  };
  try {
    assert.strictEqual(select([], "no-such-model"), null);
  } finally {
    RegExp.prototype[Symbol.replace] = originalReplace;
  }
  assert.ok(replaceCalls <= 2, `lookup ran ${replaceCalls} regex replacements; only the request may be normalized`);
}
selectionLookupCheck();
main().then(() => {
  console.log("GLM VS Code LM bridge: ok");
}).catch((err) => {
  console.error(err);
  process.exitCode = 1;
});
