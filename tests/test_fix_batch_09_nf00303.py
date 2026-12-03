"""Fix batch 09 regression tests (NF-2026-00303, -00678, -00706, -00907).

Each behavioural test loads ``vscode-extension/extension.js`` in Node with a
stub ``vscode`` module and drives the exported ``__testInternals``; a static
source assertion pins each fix at its call site as well.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]
_EXT_PATH = _ROOT / "vscode-extension" / "extension.js"
_EXT_SOURCE = _EXT_PATH.read_text(encoding="utf-8")

# The stub answers every unknown vscode API with an inert callable proxy;
# ``__overrides`` lets a test pin the exact APIs it observes.
_HARNESS = r"""
const Module = require("module");
const make = () => new Proxy(function () {}, {
  get: (t, k) => (k === Symbol.toPrimitive ? () => "" : (k === "then" ? undefined : make())),
  apply: () => make(),
  construct: () => make(),
});
const overrides = globalThis.__overrides || {};
const vscodeStub = new Proxy({}, {
  get: (t, k) => (Object.prototype.hasOwnProperty.call(overrides, k) ? overrides[k] : make()),
});
const orig = Module._load;
Module._load = function (req, ...rest) {
  if (req === "vscode") return vscodeStub;
  return orig.call(this, req, ...rest);
};
const t = require(process.argv[1]).__testInternals;
const emit = (value) => { process.stdout.write("RESULT " + JSON.stringify(value) + "\n"); };
"""


def _run_node(body: str, *, prelude: str = "") -> dict:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node executable not available")
    script = prelude + _HARNESS + "\n(async () => {\n" + body + "\n})().catch((err) => { emit({ fatal: String(err && err.stack || err) }); });\n"
    proc = subprocess.run(
        # --preserve-symlinks: CJS resolution then never calls fs.realpathSync, whose
        # Windows drive-root lstat (D:\) the sandbox lane denies with EPERM.
        [node, "--preserve-symlinks", "-e", script, str(_EXT_PATH)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
        check=False,
    )
    lines = [line for line in proc.stdout.splitlines() if line.startswith("RESULT ")]
    assert lines, f"no RESULT line; rc={proc.returncode} stderr={proc.stderr[-2000:]}"
    result = json.loads(lines[-1][len("RESULT "):])
    assert "fatal" not in result, result["fatal"]
    return result


def _function_body(signature: str, max_len: int = 4000) -> str:
    start = _EXT_SOURCE.index(signature)
    return _EXT_SOURCE[start : start + max_len]


# (1) NF-2026-00303 item 3: deactivate must clear every dashboard refresh interval.
def test_nf00303_deactivate_disposes_dashboard_refresh_pollers() -> None:
    deactivate = _function_body("async function deactivate() {", 1200)
    assert "disposeDashboardViewStates()" in deactivate
    helper = _function_body("function disposeDashboardViewStates() {", 600)
    assert re.search(r"\[panel,\s*sidebarView\]", helper)
    assert "view.dispose()" in helper

    result = _run_node(
        """
        const view = new t.ViewState(() => {});
        view.autoRefresh = true;
        view.refreshIntervalMs = 60000;
        view.setVisible(true);
        const armed = Boolean(view.timer);
        view.dispose();
        t.disposeDashboardViewStates();  // no live surfaces: must be a no-op
        emit({ armed, cleared: view.timer === null });
        """
    )
    assert result == {"armed": True, "cleared": True}


# (2) NF-2026-00678: consent is session-stable and a decline is a retryable state.
_CONSENT_PRELUDE = r"""
globalThis.__prompts = 0;
globalThis.__answer = "Allow VS Code models";
globalThis.__overrides = {
  window: {
    showInformationMessage: () => { globalThis.__prompts += 1; return Promise.resolve(globalThis.__answer); },
  },
  lm: {},
};
"""


def test_nf00678_granted_consent_is_not_requested_again_in_session() -> None:
    result = _run_node(
        """
        // globalState persistence silently fails: get never sees the write.
        const context = { globalState: { get: () => false, update: async () => {} } };
        const host = new t.VscodeLmBridgeHost(context);
        const model = { vendor: "custom", id: "glm-5.2", family: "glm" };
        const first = await host.ensurePermission(model);
        const second = await host.ensurePermission(model);
        emit({ first, second, prompts: globalThis.__prompts, state: host.modelAccessState(model) });
        """,
        prelude=_CONSENT_PRELUDE,
    )
    assert result == {"first": True, "second": True, "prompts": 1, "state": "granted_session"}


def test_nf00678_declined_consent_surfaces_retryable_state_without_reprompt() -> None:
    result = _run_node(
        """
        globalThis.__answer = undefined;
        const context = { globalState: { get: () => false, update: async () => {} } };
        const host = new t.VscodeLmBridgeHost(context);
        const model = { vendor: "custom", id: "glm-5.2", family: "glm" };
        const first = await host.ensurePermission(model);
        let second = null;
        try { await host.ensurePermission(model); } catch (err) {
          second = { message: err.message, accessState: err.accessState, retryable: err.retryable };
        }
        emit({ first, second, prompts: globalThis.__prompts, state: host.modelAccessState(model) });
        """,
        prelude=_CONSENT_PRELUDE,
    )
    assert result["first"] is False
    assert result["second"] == {
        "message": "vscode_lm_permission_denied",
        "accessState": "authorization_required",
        "retryable": True,
    }
    assert result["prompts"] == 1
    assert result["state"] == "authorization_required"


# (3) NF-2026-00706: oversized replies stop at the cap and keep bounded diagnostics.
def test_nf00706_oversized_response_stops_streaming_with_bounded_trace() -> None:
    result = _run_node(
        """
        let pulled = 0;
        const chunk = "x".repeat(1024 * 1024);
        async function* stream() {
          for (let i = 0; i < 4096; i += 1) { pulled += 1; yield chunk; }
        }
        try {
          await t.collectVscodeLmResponseText({ stream: stream() });
          emit({ threw: false });
        } catch (err) {
          const d = err.responseDiagnostics || {};
          emit({
            threw: true, message: err.message, pulled,
            maxBytes: d.max_bytes, bytes: d.bytes_received, parts: d.text_parts,
            recent: Array.isArray(d.recent_part_bytes) ? d.recent_part_bytes.length : -1,
            early: d.stream_stopped_early, channel: d.channel,
          });
        }
        """
    )
    assert result["threw"] is True
    assert result["message"] == "vscode_lm_text_response_too_large"
    assert isinstance(result["maxBytes"], int) and result["maxBytes"] > 0
    assert result["bytes"] > result["maxBytes"]
    assert result["pulled"] < 4096, "stream was drained past the cap"
    assert result["parts"] == result["pulled"]
    assert 0 < result["recent"] <= 8
    assert result["early"] is True
    assert result["channel"] == "stream"


# (4) NF-2026-00907: the first Source Graph readiness wait is renewable and shared.
def test_nf00907_readiness_wait_renews_and_is_shared_by_concurrent_calls() -> None:
    body = _function_body("async function awaitVscodeLmWorkerSourceGraphReadinessOnce() {", 900)
    assert "vscodeLmWorkerSourceGraphReadinessConsumed = true" not in body
    result = _run_node(
        """
        t.resetVscodeLmWorkerSourceGraphReadinessForTest();
        t.setVscodeLmWorkerSourceGraphReadyTimeoutMsForTest(40);
        t.armVscodeLmProviderBridgeReadiness({ forceWaitForTest: true });
        const started = Date.now();
        const first = t.awaitVscodeLmWorkerSourceGraphReadinessOnce();
        const second = t.awaitVscodeLmWorkerSourceGraphReadinessOnce();
        // Bind after the first 40 ms round expired: a one-shot budget fails here.
        setTimeout(() => t.bindVscodeLmProviderBridgeForTest({
          mcpClient: {}, activeRepoIdentity: { root: "r", repoId: "repo_x" },
        }), 70);
        const outcome = await Promise.allSettled([first, second]);
        const bound = { statuses: outcome.map((o) => o.status), waitedMs: Date.now() - started };

        t.resetVscodeLmWorkerSourceGraphReadinessForTest();
        t.setVscodeLmWorkerSourceGraphReadyTimeoutMsForTest(10);
        t.armVscodeLmProviderBridgeReadiness({ forceWaitForTest: true });
        let unbound = null;
        try { await t.awaitVscodeLmWorkerSourceGraphReadinessOnce(); } catch (err) {
          unbound = { message: err.message, attempts: err.readinessAttempts };
        }
        t.resetVscodeLmWorkerSourceGraphReadinessForTest();
        emit({ bound, unbound });
        """
    )
    assert result["bound"]["statuses"] == ["fulfilled", "fulfilled"]
    assert result["bound"]["waitedMs"] >= 60
    assert result["unbound"]["message"] == "vscode_lm_mcp_unavailable"
    assert result["unbound"]["attempts"] >= 2
