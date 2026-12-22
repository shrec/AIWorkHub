from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from aiworkhub import terminal_failure_classification as tfc
from aiworkhub.terminal_failure_classification import (
    MAX_DIAGNOSTIC_CHARS,
    MAX_TAIL_READ_BYTES,
    FAILURE_CLASS_UNKNOWN,
    FAILURE_CLASS_TRANSIENT,
    disposition_for_reason,
    _CONTROL_PLANE_REASONS,
    _PROVIDER_REFUSAL_REASONS,
    _REASON_CONSTANTS,
    TerminalReason,
    _control_plane_code,
    classify_terminal_failure,
    classify_terminal_failure_from_paths,
    constant,
    failure_disposition,
    normalize_exit_code,
    provider_terminal_signal,
    recognised_reason,
    safe_error_text,
    supervisor_failure_reason,
    supervisor_incomplete_reason,
    terminal_event_authority,
    workspace_error_reason,
)


def test_sandbox_spawn_failed_is_placed_not_unknown() -> None:
    """NF-2026-01136: the launcher's own ``spawn_failed`` verdict must be
    placed in ``REASON_DISPOSITION``, not fall through to ``unknown``."""
    assert disposition_for_reason("sandbox_spawn_failed") == FAILURE_CLASS_TRANSIENT
    assert disposition_for_reason("sandbox_spawn_failed") != FAILURE_CLASS_UNKNOWN

# Any diagnostic must be exactly `<failure_kind>:<code>` optionally followed
# by `:http_status=NNN` and/or `:exit_code=N` -- never anything else. This
# shape excludes braces, quotes, and whitespace by construction, so no secret
# representation (labelled, quoted JSON, Python repr, or an unknown shape
# entirely) can pass it regardless of what the caller-supplied text contained.
#
# The code class admits digits (NF-2026-01018): the closed vocabulary is
# versioned, e.g. ``vscode_lm_edit_response_v2_shape_invalid``. The punctuation a
# path or a JSON blob would need is still excluded, which is the whole point.
_ALLOWLISTED_DIAGNOSTIC = re.compile(
    r"^[a-z0-9_]+:[a-z0-9_]+(?::http_status=\d{3})?(?::exit_code=-?\d+)?$"
)

_SECRET_PAYLOADS = [
    "api_key=sk-ABCDEFGHIJKLMNOP123456",
    "Authorization: Bearer abcd1234efgh5678ijkl",
    "Authorization: Basic dXNlcjpwYXNzd29yZA==",
    "private_key=abcdEFGH12345678",
    '{"password": "hunter2plain"}',
    "{'authorization': 'Bearer abcXYZ789secret'}",
    "aws_secret_access_key=wJalrXUtnFEMIK7MDENGbPxRfiCYEXAMPLEKEY",
    "X-Totally-Unknown-Secret-Shape ~~~hunter2plain~~~",
    "-----BEGIN RSA PRIVATE KEY-----\nSECRETKEYMATERIAL\n-----END RSA PRIVATE KEY-----",
]


def test_worker_failed_persists_stable_failure_kind_and_bounded_diagnostic() -> None:
    result = classify_terminal_failure(
        state="worker_failed",
        exit_code=1,
        error="vscode_lm_edit_response_stale_hash:src/app.py",
    )
    assert result["failure_kind"] == "worker_failed"
    assert _ALLOWLISTED_DIAGNOSTIC.match(result["diagnostic"])
    assert len(result["diagnostic"]) <= MAX_DIAGNOSTIC_CHARS
    # STRENGTHENED, not relaxed (NF-2026-01018). This error is a launcher-owned
    # VS Code LM code, so the code it now reduces to is the code itself rather
    # than the ``runtime_error`` the catch-all used to claim off ``_response_``.
    # The shape contract this test exists for is unchanged and still asserted
    # above; ``tests/test_terminal_failure_measured_classes.py`` pins the code.
    assert result["diagnostic"] == (
        "worker_failed:vscode_lm_edit_response_stale_hash:exit_code=1"
    )
    assert "src/app.py" not in result["diagnostic"]


def test_timed_out_persists_timeout_stall() -> None:
    result = classify_terminal_failure(state="timed_out", exit_code=None, error=None)
    assert result["failure_kind"] == "timeout_stall"


def test_liveness_stall_persists_timeout_stall() -> None:
    result = classify_terminal_failure(state="liveness_lost", exit_code=None, error="stall")
    assert result["failure_kind"] == "timeout_stall"


def test_liveness_stall_diagnostic_names_liveness_lost_from_launcher_owned_code() -> None:
    result = classify_terminal_failure(
        state="liveness_lost",
        exit_code=None,
        error="liveness_lost:heartbeat_lease_and_recovery_grace_exceeded:rc=None",
    )
    assert result["diagnostic"] == "timeout_stall:liveness_lost"


def test_cancellation_has_no_failure_verdict() -> None:
    result = classify_terminal_failure(state="cancelled", exit_code=137, error="sigterm")
    assert result["failure_kind"] is None
    assert result["diagnostic"] == ""


def test_cancelled_flag_overrides_state() -> None:
    result = classify_terminal_failure(
        state="worker_failed", exit_code=1, error="x", cancelled=True
    )
    assert result["failure_kind"] is None


def test_nonzero_exit_without_named_state_is_classified() -> None:
    result = classify_terminal_failure(state="exited", exit_code=2, error=None)
    assert result["failure_kind"] == "nonzero_exit"
    assert result["diagnostic"] == "nonzero_exit:unclassified:exit_code=2"


def test_diagnostic_is_bounded() -> None:
    long_error = "x" * 5000
    result = classify_terminal_failure(state="worker_failed", exit_code=1, error=long_error)
    assert len(result["diagnostic"]) <= MAX_DIAGNOSTIC_CHARS


def test_success_state_yields_no_failure_kind() -> None:
    result = classify_terminal_failure(state="done", exit_code=0, error=None)
    assert result["failure_kind"] is None
    assert result["diagnostic"] == ""


def test_launch_failed_with_none_exit_code_is_classified_not_success() -> None:
    """NF-2026-00622 V7 rework: a missing/malformed/stale supervisor status
    resolves exit_code to None even when the finalizer already found a stable
    provider auth-refusal reason -- that must never fall through to the
    no-failure default, which would be indistinguishable from success."""
    result = classify_terminal_failure(
        state="launch_failed",
        exit_code=None,
        error="provider_refused:http_status=401:cause_not_distinguished_by_response",
    )
    assert result["failure_kind"] == "launch_failed"
    assert result["diagnostic"] == "launch_failed:auth_cause_not_distinguished:http_status=401"


def test_launch_failed_diagnostic_falls_back_to_unclassified_when_error_missing() -> None:
    result = classify_terminal_failure(state="launch_failed", exit_code=None, error=None)
    assert result["failure_kind"] == "launch_failed"
    assert result["diagnostic"] == "launch_failed:unclassified"


def test_launch_failed_prefers_provider_tail_signal_over_generic_error() -> None:
    result = classify_terminal_failure(
        state="launch_failed",
        exit_code=None,
        error="provider_refused:http_status=401:cause_not_distinguished_by_response",
        stderr_tail="fatal: invalid credential, please re-authenticate\n",
    )
    assert result["failure_kind"] == "launch_failed"
    assert result["diagnostic"] == (
        "launch_failed:auth_invalid_credential:http_status=401"
    )


def test_classify_from_paths_reads_tail_for_launch_failed_state(tmp_path: Path) -> None:
    stdout_path = tmp_path / "out.log"
    stderr_path = tmp_path / "err.log"
    stdout_path.write_text("", encoding="utf-8")
    stderr_path.write_text("fatal: invalid credential\n", encoding="utf-8")

    result = classify_terminal_failure_from_paths(
        state="launch_failed",
        exit_code=None,
        error="provider_refused:http_status=401:cause_not_distinguished_by_response",
        stdout_path=stdout_path,
        stderr_path=stderr_path,
    )
    assert result["failure_kind"] == "launch_failed"
    assert result["diagnostic"] == "launch_failed:auth_invalid_credential:http_status=401"


def test_worker_failed_prefers_stderr_signal_over_generic_wrapper_error() -> None:
    result = classify_terminal_failure(
        state="worker_failed",
        exit_code=1,
        error="worker_failed:supervisor_state=exited:exit_code=1",
        stderr_tail="RuntimeError: missing required output artifact\n",
    )
    assert result["failure_kind"] == "worker_failed"
    assert result["diagnostic"] == "worker_failed:missing_output_artifact:exit_code=1"


def test_worker_failed_falls_back_to_stdout_tail_when_stderr_empty() -> None:
    result = classify_terminal_failure(
        state="worker_failed",
        exit_code=1,
        error="worker_failed:supervisor_state=exited:exit_code=1",
        stdout_tail="fatal: provider refused the request\n",
        stderr_tail="   ",
    )
    assert result["diagnostic"] == "worker_failed:provider_refused:exit_code=1"


def test_snap_confine_capability_failure_is_typed_and_secret_safe() -> None:
    result = classify_terminal_failure(
        state="worker_failed",
        exit_code=1,
        error="worker_failed:supervisor_state=exited:exit_code=1",
        stderr_tail=(
            "snap-confine is packaged without necessary permissions: "
            "cap_dac_override not found; api_key=DO_NOT_PERSIST"
        ),
    )

    assert result["failure_kind"] == "snap_confine_sandbox_failure"
    assert result["diagnostic"] == (
        "snap_confine_sandbox_failure:snap_confine_sandbox_failure:exit_code=1"
    )
    assert _ALLOWLISTED_DIAGNOSTIC.match(result["diagnostic"])
    assert "DO_NOT_PERSIST" not in result["diagnostic"]


def test_worker_failed_diagnostic_falls_back_to_unclassified_when_no_signal_anywhere() -> None:
    result = classify_terminal_failure(
        state="worker_failed",
        exit_code=1,
        error="worker_failed:supervisor_state=exited:exit_code=1",
        stdout_tail="",
        stderr_tail=None,
    )
    assert result["diagnostic"] == "worker_failed:unclassified:exit_code=1"


def test_classify_from_paths_reads_stderr_tail_once(tmp_path: Path) -> None:
    stdout_path = tmp_path / "out.log"
    stderr_path = tmp_path / "err.log"
    stdout_path.write_text("Starting worker...\n", encoding="utf-8")
    stderr_path.write_text("ValueError: actionable cause\n", encoding="utf-8")

    result = classify_terminal_failure_from_paths(
        state="worker_failed",
        exit_code=1,
        error="worker_failed:supervisor_state=exited:exit_code=1",
        stdout_path=stdout_path,
        stderr_path=stderr_path,
    )
    assert result["failure_kind"] == "worker_failed"
    assert result["diagnostic"] == "worker_failed:runtime_error:exit_code=1"


def test_classify_from_paths_skips_reads_for_a_clean_exit(tmp_path: Path) -> None:
    stdout_path = tmp_path / "out.log"
    stderr_path = tmp_path / "err.log"
    stdout_path.write_text("all good\n", encoding="utf-8")
    stderr_path.write_text("", encoding="utf-8")

    result = classify_terminal_failure_from_paths(
        state="exited", exit_code=0, error=None,
        stdout_path=stdout_path, stderr_path=stderr_path,
    )
    assert result["failure_kind"] is None
    assert result["diagnostic"] == ""


@pytest.mark.requires_symlink
def test_classify_from_paths_never_follows_a_symlinked_log_path(tmp_path: Path) -> None:
    """Sentinel symlink-swap regression: if a declared log path is replaced by
    a symlink to an arbitrary host file, that file's content must never be
    read into or persisted as terminal diagnostic evidence."""
    host_secret = tmp_path / "outside_host_secret.txt"
    host_secret.write_text("ARBITRARY_HOST_FILE_CONTENT\n", encoding="utf-8")
    stderr_path = tmp_path / "err.log"
    try:
        stderr_path.symlink_to(host_secret)
    except OSError as exc:
        pytest.skip(f"symlink creation not permitted here: {exc}")
    stdout_path = tmp_path / "out.log"
    try:
        stdout_path.symlink_to(host_secret)
    except OSError as exc:
        pytest.skip(f"symlink creation not permitted here: {exc}")

    result = classify_terminal_failure_from_paths(
        state="worker_failed",
        exit_code=1,
        error="worker_failed:supervisor_state=exited:exit_code=1",
        stdout_path=stdout_path,
        stderr_path=stderr_path,
    )
    assert "ARBITRARY_HOST_FILE_CONTENT" not in result["diagnostic"]
    assert result["diagnostic"] == "worker_failed:unclassified:exit_code=1"


def test_classify_from_paths_never_leaks_pem_body_straddling_the_tail_read_boundary(
    tmp_path: Path,
) -> None:
    """NF-2026-00622 V7 rework BLOCKING fix: a private key whose BEGIN marker
    falls before the classifier's bounded tail-read window (so only the body
    + END marker are inside it) must never leak raw body bytes into durable
    diagnostic evidence -- because the tail is only ever scanned for a closed
    set of signature codes and never copied, there is no window position at
    which any of its bytes can reach the result."""
    stderr_path = tmp_path / "err.log"
    body_line = "SECRETKEYMATERIAL_LINE_0123456789ABCDEF\n"
    pem_block = (
        "-----BEGIN RSA PRIVATE KEY-----\n"
        + body_line * 200
        + "-----END RSA PRIVATE KEY-----\n"
    )
    content = pem_block + "SAFE_TRAILING_TEXT\n"
    assert len(content) - MAX_TAIL_READ_BYTES > len("-----BEGIN RSA PRIVATE KEY-----\n")
    stderr_path.write_bytes(content.encode("utf-8"))

    result = classify_terminal_failure_from_paths(
        state="worker_failed",
        exit_code=1,
        error="worker_failed:supervisor_state=exited:exit_code=1",
        stdout_path=None,
        stderr_path=stderr_path,
    )
    assert "SECRETKEYMATERIAL" not in result["diagnostic"]
    assert "-----BEGIN" not in result["diagnostic"]
    assert _ALLOWLISTED_DIAGNOSTIC.match(result["diagnostic"])


def test_classify_from_paths_tolerates_missing_log_files(tmp_path: Path) -> None:
    result = classify_terminal_failure_from_paths(
        state="worker_failed",
        exit_code=1,
        error="worker_failed:supervisor_state=exited:exit_code=1",
        stdout_path=tmp_path / "missing.stdout.log",
        stderr_path=tmp_path / "missing.stderr.log",
    )
    assert result["failure_kind"] == "worker_failed"
    assert result["diagnostic"] == "worker_failed:unclassified:exit_code=1"


def test_classification_does_not_match_arbitrary_numeric_substrings() -> None:
    """Arbitrary PID/build numbers embedded in caller text must never surface
    in the diagnostic, and must never be mistaken for an unrelated numeric
    signal (like an HTTP status): classification is driven only by fixed
    signature words and the typed ``exit_code``/``http_status`` fields, so two
    inputs differing only by an arbitrary embedded number classify identically."""
    result_a = classify_terminal_failure(state="worker_failed", exit_code=1, error="pid=12345")
    result_b = classify_terminal_failure(state="worker_failed", exit_code=1, error="pid=99999")
    assert result_a["failure_kind"] == result_b["failure_kind"] == "worker_failed"
    assert result_a["diagnostic"] == result_b["diagnostic"]
    assert "12345" not in result_a["diagnostic"]
    assert "99999" not in result_b["diagnostic"]


def test_diagnostic_never_contains_any_shape_of_secret_payload() -> None:
    """Closed-allowlist regression for the blocking finding: quoted JSON,
    Python repr, bearer/basic, aws-style, PEM, and a wholly unknown secret
    shape must never appear in the diagnostic -- proven for every shape at
    once because diagnostic content can only ever be a code from the closed
    vocabulary plus numeric metadata, never a copied substring."""
    for payload in _SECRET_PAYLOADS:
        for state in ("worker_failed", "launch_failed", "nonzero_exit"):
            exit_code = 1 if state != "launch_failed" else None
            result = classify_terminal_failure(
                state=state if state != "nonzero_exit" else "exited",
                exit_code=exit_code if state != "nonzero_exit" else 2,
                error=payload,
                stdout_tail=payload,
                stderr_tail=payload,
            )
            assert payload not in result["diagnostic"]
            assert "hunter2plain" not in result["diagnostic"]
            assert "SECRETKEYMATERIAL" not in result["diagnostic"]
            assert "{" not in result["diagnostic"]
            assert "'" not in result["diagnostic"]
            assert '"' not in result["diagnostic"]
            assert _ALLOWLISTED_DIAGNOSTIC.match(result["diagnostic"]), result["diagnostic"]


def test_diagnostic_from_paths_never_contains_any_shape_of_secret_payload(
    tmp_path: Path,
) -> None:
    for index, payload in enumerate(_SECRET_PAYLOADS):
        stdout_path = tmp_path / f"out_{index}.log"
        stderr_path = tmp_path / f"err_{index}.log"
        stdout_path.write_text(payload, encoding="utf-8")
        stderr_path.write_text(payload, encoding="utf-8")

        result = classify_terminal_failure_from_paths(
            state="worker_failed",
            exit_code=1,
            error="worker_failed:supervisor_state=exited:exit_code=1",
            stdout_path=stdout_path,
            stderr_path=stderr_path,
        )
        assert payload not in result["diagnostic"]
        assert "hunter2plain" not in result["diagnostic"]
        assert _ALLOWLISTED_DIAGNOSTIC.match(result["diagnostic"]), result["diagnostic"]


def test_output_budget_exceeded_with_none_exit_code_is_classified_not_success() -> None:
    """NF-2026-00622 V7 rework BLOCKING fix: the supervisor never resolves an
    ``exit_code`` for an output-budget cutoff, so ``exit_code=None`` must
    never fall through to the no-failure default -- that default is
    indistinguishable from success and is exactly the retained-candidate
    correctness hole this closes."""
    result = classify_terminal_failure(
        state="output_budget_exceeded",
        exit_code=None,
        error="output_budget_exceeded:cap_bytes=1000000:observed_bytes=1200000",
    )
    assert result["failure_kind"] == "output_budget_exceeded"
    assert result["diagnostic"] == "output_budget_exceeded:unclassified"
    assert _ALLOWLISTED_DIAGNOSTIC.match(result["diagnostic"])


def test_classify_from_paths_reads_tail_for_output_budget_exceeded_state(
    tmp_path: Path,
) -> None:
    stdout_path = tmp_path / "out.log"
    stderr_path = tmp_path / "err.log"
    stdout_path.write_text("", encoding="utf-8")
    stderr_path.write_text("RuntimeError: missing required output artifact\n", encoding="utf-8")

    result = classify_terminal_failure_from_paths(
        state="output_budget_exceeded",
        exit_code=None,
        error="output_budget_exceeded:cap_bytes=1000000:observed_bytes=1200000",
        stdout_path=stdout_path,
        stderr_path=stderr_path,
    )
    assert result["failure_kind"] == "output_budget_exceeded"
    assert result["diagnostic"] == "output_budget_exceeded:missing_output_artifact"


def test_exited_without_review_with_zero_exit_code_is_classified_not_success() -> None:
    """Companion gap of the identical shape: the direct/non-isolated monitor
    only ever reaches this state with ``exit_code=0`` (a clean process exit
    that never reached review), so it too must never rely on the exit_code
    fallback to be recognized as a failure."""
    result = classify_terminal_failure(
        state="exited_without_review", exit_code=0, error=None,
    )
    assert result["failure_kind"] == "exited_without_review"
    assert result["diagnostic"] == "exited_without_review:unclassified:exit_code=0"


# NF-2026-00622 V7 rework: bounded exhaustive completeness audit. Every
# terminal ``state`` value process_launcher.py actually passes into
# ``classify_terminal_failure``/``classify_terminal_failure_from_paths`` --
# from its direct/non-isolated monitor call site and its isolated-finalizer
# call site -- is enumerated here exactly once, with a representative
# worst-case ``exit_code`` (``None`` wherever the launcher can produce that
# state without ever resolving one). This proves completeness across the
# whole vocabulary at once instead of one state at a time, which is how the
# ``output_budget_exceeded`` gap this rework fixes went unnoticed.
#
# ``validation_failed``/``finalize_failed``/``scope_rejected``/
# ``promotion_conflict`` are the isolated finalizer's own post-``exited``
# outcomes (a settled ``exit_code == 0`` clean exit followed by a failed
# review-pipeline step) -- the same exit_code=0 fallback gap, closed by the
# rework-of-rework-of-rework that also fixed the stale pre-pipeline authority.
_LAUNCHER_NON_CANCEL_NON_SUCCESS_FAILURE_STATES = (
    ("timed_out", None),
    ("liveness_lost", None),
    ("worker_failed", 1),
    ("launch_failed", None),
    ("output_budget_exceeded", None),
    ("exited_without_review", 0),
    ("exited", 2),
    ("validation_failed", 0),
    ("finalize_failed", 0),
    ("scope_rejected", 0),
    ("promotion_conflict", 0),
    # The isolated finalizer's own retry-exhaustion wrapper
    # (``_finalize_after_process_exit``) names this when the target card can
    # no longer be moved at all -- a dead end distinct from the retryable
    # ``reconcile_pending`` below (NF-2026-00622 V7 rework).
    ("finalize_abandoned", None),
)


@pytest.mark.parametrize(
    "state,exit_code", _LAUNCHER_NON_CANCEL_NON_SUCCESS_FAILURE_STATES,
)
def test_every_launcher_failure_state_yields_nonempty_safe_failure_kind_and_diagnostic(
    state: str, exit_code: int | None,
) -> None:
    result = classify_terminal_failure(state=state, exit_code=exit_code, error=None)
    assert result["failure_kind"], f"{state}: expected a nonempty failure_kind"
    assert result["diagnostic"], f"{state}: expected a nonempty diagnostic"
    assert _ALLOWLISTED_DIAGNOSTIC.match(result["diagnostic"]), result["diagnostic"]


@pytest.mark.parametrize(
    "state,exit_code",
    [("review_ready", 0), ("cancelled", 0), ("cancelled", 137)],
)
def test_review_success_and_cancellation_stay_verdict_free(
    state: str, exit_code: int,
) -> None:
    result = classify_terminal_failure(state=state, exit_code=exit_code, error=None)
    assert result["failure_kind"] is None
    assert result["diagnostic"] == ""


@pytest.mark.parametrize("exit_code", [None, 1, 137])
def test_reconcile_pending_stays_verdict_free_regardless_of_exit_code(
    exit_code: int | None,
) -> None:
    """NF-2026-00622 V7 rework: ``reconcile_pending`` is the isolated
    finalizer's own not-yet-settled retry state -- a genuinely nonzero
    ``supervisor_returncode`` carried over from the dead supervisor it is
    still trying to reconcile must never be mistaken for a settled
    ``nonzero_exit`` failure verdict while the retry itself may still
    succeed."""
    result = classify_terminal_failure(
        state="reconcile_pending", exit_code=exit_code, error="finalizer_retries_exhausted:x",
    )
    assert result["failure_kind"] is None
    assert result["diagnostic"] == ""


# NF-2026-00622 V7 rework-of-rework: security-review finding. Content
# sanitation for any durable/public error/reason/evidence surface must be
# unconditional on the failure verdict -- a cancelled or successful/review
# outcome carrying a pre-existing secret-shaped error must be exactly as
# safe as a genuine failure. This matrix exercises `safe_error_text`, the
# function process_launcher.py's real finalizer now calls for every
# terminal outcome that carries no failure_kind, across representative
# failure/cancellation/success/review state labels x every secret shape.
_TERMINAL_OUTCOME_LABEL_MATRIX = (
    ("worker_failed", 1),
    ("launch_failed", None),
    ("cancelled", 137),
    ("cancelled", 0),
    ("cancel_requested", None),
    ("exited", 0),
    ("review_ready", 0),
    ("review_pending", 0),
)


@pytest.mark.parametrize("payload", _SECRET_PAYLOADS)
@pytest.mark.parametrize("state,exit_code", _TERMINAL_OUTCOME_LABEL_MATRIX)
def test_safe_error_text_never_leaks_any_shape_of_secret_across_every_terminal_outcome(
    state: str, exit_code: int | None, payload: str,
) -> None:
    result = safe_error_text(state=state, exit_code=exit_code, error=payload)
    assert payload not in result
    assert "hunter2plain" not in result
    assert "SECRETKEYMATERIAL" not in result
    assert "{" not in result
    assert "'" not in result
    assert '"' not in result
    if result:
        assert _ALLOWLISTED_DIAGNOSTIC.match(result), result


@pytest.mark.parametrize("state,exit_code", _TERMINAL_OUTCOME_LABEL_MATRIX)
def test_safe_error_text_is_empty_when_there_is_nothing_to_sanitize(
    state: str, exit_code: int | None,
) -> None:
    assert safe_error_text(state=state, exit_code=exit_code, error=None) == ""
    assert safe_error_text(state=state, exit_code=exit_code, error="") == ""


# NF-2026-00622 V7 rework-of-rework: boundary-hardening finding. A retained
# candidate trusted supervisor_status["exit_code"] as if it were always a
# real int -- a secret-bearing string (or a bool/float/container/huge int
# adjacent to a secret shape) reached diagnostic/error formatting unchanged.
# ``exit_code`` is untrusted JSON read back from an external supervisor
# process, so every non-int, bool, and out-of-range shape must normalize to
# ``None`` rather than ever being formatted as-is.
_INVALID_EXIT_CODE_SHAPES = (
    "Authorization: Bearer abcd1234efgh5678ijkl",
    '{"password": "hunter2plain"}',
    True,
    False,
    1.5,
    -1.0,
    {"authorization": "Bearer abcXYZ789secret"},
    ["Authorization: Bearer abcd1234efgh5678ijkl"],
    10**20,
    -(10**20),
)

_VALID_EXIT_CODES = (0, 1, -1, 137, 255, -255, 2**31 - 1, -(2**31 - 1))


@pytest.mark.parametrize("value", _INVALID_EXIT_CODE_SHAPES)
def test_normalize_exit_code_rejects_every_non_bounded_int_shape(value: object) -> None:
    assert normalize_exit_code(value) is None


@pytest.mark.parametrize("value", _VALID_EXIT_CODES)
def test_normalize_exit_code_accepts_every_valid_bounded_int(value: int) -> None:
    assert normalize_exit_code(value) == value


def test_normalize_exit_code_treats_none_as_none() -> None:
    assert normalize_exit_code(None) is None


@pytest.mark.parametrize("bad_exit_code", _INVALID_EXIT_CODE_SHAPES)
def test_classify_terminal_failure_never_formats_an_invalid_exit_code_shape(
    bad_exit_code: object,
) -> None:
    """Every invalid ``exit_code`` shape -- string, bool, float, dict/list, or
    a huge int -- must normalize identically to ``None`` and therefore never
    appear (in any form) in the diagnostic, regardless of what the shape
    itself carries."""
    result = classify_terminal_failure(state="worker_failed", exit_code=bad_exit_code, error=None)
    assert result["failure_kind"] == "worker_failed"
    assert result["diagnostic"] == "worker_failed:unclassified"
    assert _ALLOWLISTED_DIAGNOSTIC.match(result["diagnostic"])
    assert "exit_code=" not in result["diagnostic"]


@pytest.mark.parametrize("valid_exit_code", _VALID_EXIT_CODES)
def test_classify_terminal_failure_keeps_correct_semantics_for_valid_exit_codes(
    valid_exit_code: int,
) -> None:
    result = classify_terminal_failure(state="worker_failed", exit_code=valid_exit_code, error=None)
    assert result["failure_kind"] == "worker_failed"
    assert result["diagnostic"] == f"worker_failed:unclassified:exit_code={valid_exit_code}"


@pytest.mark.parametrize("bad_exit_code", _INVALID_EXIT_CODE_SHAPES)
def test_classify_from_paths_never_formats_an_invalid_exit_code_shape(
    bad_exit_code: object, tmp_path: Path,
) -> None:
    result = classify_terminal_failure_from_paths(
        state="worker_failed",
        exit_code=bad_exit_code,
        error=None,
        stdout_path=tmp_path / "missing.stdout.log",
        stderr_path=tmp_path / "missing.stderr.log",
    )
    assert result["failure_kind"] == "worker_failed"
    assert result["diagnostic"] == "worker_failed:unclassified"


@pytest.mark.parametrize("bad_exit_code", _INVALID_EXIT_CODE_SHAPES)
def test_safe_error_text_never_formats_an_invalid_exit_code_shape(bad_exit_code: object) -> None:
    result = safe_error_text(state="review_ready", exit_code=bad_exit_code, error="benign")
    assert "exit_code=" not in result
    assert _ALLOWLISTED_DIAGNOSTIC.match(result)


def test_safe_error_text_does_not_change_the_classify_terminal_failure_verdict() -> None:
    """Sanitation is an orthogonal, additional surface -- it must never be
    mistaken for, or substitute, the failure_kind/diagnostic verdict."""
    secret = "Authorization: Bearer abcd1234efgh5678ijkl"
    for state, exit_code in (("cancelled", 137), ("exited", 0), ("review_ready", 0)):
        verdict = classify_terminal_failure(state=state, exit_code=exit_code, error=secret)
        assert verdict["failure_kind"] is None
        assert verdict["diagnostic"] == ""
        assert secret not in safe_error_text(state=state, exit_code=exit_code, error=secret)
    for state, exit_code in (("worker_failed", 1), ("launch_failed", None)):
        verdict = classify_terminal_failure(state=state, exit_code=exit_code, error=secret)
        assert verdict["failure_kind"] is not None


# NF-2026-00622 V7 rework: ``terminal_event_authority`` is the one function
# every terminal-state append site in process_launcher.py must route through
# instead of hand-building failure_kind/diagnostic/error -- these tests pin
# its exact contract independent of any particular call site.
def test_terminal_event_authority_combines_verdict_and_safe_error_for_a_failure() -> None:
    result = terminal_event_authority(
        state="finalize_failed", exit_code=None, error="metadata_invalid:something_broke",
    )
    assert result["failure_kind"] == "finalize_failed"
    # STRENGTHENED, not relaxed. ``metadata_invalid`` is a constant this
    # repository mints -- process_launcher's metadata-parse early return -- and
    # it is now a named control-plane reason, so this no longer records
    # ``unclassified``/``runtime_error`` ("no idea") for a refusal that states
    # exactly what happened. The contract this test exists for is unchanged and
    # is the line below: ``error`` is the diagnostic on the untyped channel.
    assert result["diagnostic"] == "finalize_failed:metadata_invalid"
    assert result["error"] == result["diagnostic"]


def test_terminal_event_authority_sanitizes_error_when_no_failure_verdict() -> None:
    secret = "Authorization: Bearer abcd1234efgh5678ijkl"
    result = terminal_event_authority(state="cancelled", exit_code=137, error=secret)
    assert result["failure_kind"] is None
    assert result["diagnostic"] == ""
    assert secret not in result["error"]


def test_terminal_event_authority_never_persists_a_secret_shaped_metadata_error() -> None:
    """The exact bypass shape the flagged finding closed: a metadata-parse
    early return's raw ``metadata_invalid:{exc}`` string must never itself
    become durable -- only a code from the closed vocabulary can."""
    secret_exc = "Authorization: Bearer abcd1234efgh5678ijkl {'password': 'hunter2plain'}"
    result = terminal_event_authority(
        state="finalize_failed", exit_code=None, error=f"metadata_invalid:{secret_exc}",
    )
    assert result["failure_kind"] == "finalize_failed"
    assert "hunter2plain" not in result["error"]
    assert "Bearer" not in result["error"]
    assert _ALLOWLISTED_DIAGNOSTIC.match(result["error"])


def test_terminal_event_authority_reads_log_tails_from_paths(tmp_path: Path) -> None:
    stderr_path = tmp_path / "err.log"
    stderr_path.write_text("RuntimeError: missing required output artifact\n", encoding="utf-8")
    result = terminal_event_authority(
        state="worker_failed",
        exit_code=1,
        error="worker_failed:supervisor_state=exited:exit_code=1",
        stdout_path=None,
        stderr_path=stderr_path,
    )
    assert result["diagnostic"] == "worker_failed:missing_output_artifact:exit_code=1"
    assert result["error"] == result["diagnostic"]


def test_terminal_event_authority_names_finalize_abandoned() -> None:
    result = terminal_event_authority(
        state="finalize_abandoned",
        exit_code=None,
        error="finalizer_retries_exhausted:x:finalize_abandoned:task_archived:y",
    )
    assert result["failure_kind"] == "finalize_abandoned"
    # ``task_archived`` is NOT a real control-plane reason token, so it is
    # correctly not recognised and the verdict falls back to the outermost
    # token that IS one -- the ``finalizer_retries_exhausted`` wrapper
    # process_launcher.py:10345 mints. Naming the wrapper is the weakest true
    # statement available here, which is exactly what should be recorded when
    # the cause it wraps is unknown to the vocabulary.
    assert result["diagnostic"] == "finalize_abandoned:finalizer_retries_exhausted"
    assert "task_archived" not in result["diagnostic"]
    assert "task_archived" not in result["error"]


# --------------------------------------------------------------------------- #
# The control-plane reason split.
#
# Sanitation defends one thing: no byte of caller-supplied text -- provider
# stdout/stderr, ``str(exc)``, a supervisor-status field -- may become durable
# diagnostic content, because a secret can hide in any shape a redaction regex
# did not anticipate. That defence is total and is unchanged by these tests.
#
# It was, however, being applied to two different classes of string at once.
# A DETERMINISTIC CONTROL-PLANE REASON (``not_processing``,
# ``request_identity_missing``, ...) is not caller text: it is a constant this
# repository mints to say why its own state transition was refused, and it IS
# the diagnosis. Because the finalizer wraps it around exception text before
# calling here, the generic ``traceback|exception|error|fatal`` heuristic fired
# on the wrapper and every one of these events was durably recorded as
# ``runtime_error`` -- the classifier destroying the only precise reason it
# had, which is the "terminal transition with no recorded reason" class three
# audits of this repository named as the top observability defect.
#
# The split is a CLOSED ALLOWLIST, never a "looks safe" heuristic: a reason can
# only be recognised, never synthesised, and anything unrecognised is sanitised
# exactly as before.
# --------------------------------------------------------------------------- #

# The production shape from process_launcher._finalize_after_process_exit:
# ``error + ":finalize_abandoned:" + abandon_cause + ":" + transition_reason``,
# where ``error`` is ``"finalizer_retries_exhausted:" + "|".join(errors)`` and
# each entry is ``f"attempt={n}:{type(exc).__name__}:{exc}"`` -- i.e. a real
# control-plane reason carried inside untrusted exception text.
def _finalizer_wrapper(cause: str, *, exception_text: str = "no_terminal_event") -> str:
    attempts = "|".join(f"attempt={n}:RuntimeError:{exception_text}" for n in (1, 2, 3))
    return (
        f"finalizer_retries_exhausted:{attempts}"
        f":finalize_abandoned:{cause}:{cause}:current=archived"
    )


def test_control_plane_reason_survives_the_real_finalizer_wrapper() -> None:
    """The measured regression: ``not_processing`` came back as
    ``runtime_error`` because the wrapper's ``RuntimeError`` text tripped the
    generic provider heuristic first."""
    result = terminal_event_authority(
        state="finalize_abandoned",
        exit_code=None,
        error=_finalizer_wrapper("not_processing"),
    )
    assert result["failure_kind"] == "finalize_abandoned"
    assert result["diagnostic"] == "finalize_abandoned:not_processing"
    assert result["error"] == "finalize_abandoned:not_processing"
    assert "runtime_error" not in result["error"]


@pytest.mark.parametrize("reason", _CONTROL_PLANE_REASONS)
def test_every_control_plane_reason_survives_the_wrapper(reason: str) -> None:
    """Parametrized off the vocabulary itself, so a reason added later cannot
    silently regress to ``runtime_error``."""
    result = terminal_event_authority(
        state="finalize_abandoned", exit_code=None, error=_finalizer_wrapper(reason),
    )
    assert result["diagnostic"] == f"finalize_abandoned:{reason}"
    assert _ALLOWLISTED_DIAGNOSTIC.match(result["diagnostic"]), result["diagnostic"]


def test_control_plane_reason_survives_on_the_verdict_free_branch_too() -> None:
    """``reconcile_pending`` carries no failure verdict, so its error goes
    through ``safe_error_text`` instead -- the reason must survive there as
    well, or the retryable half of the finalizer stays undiagnosable."""
    result = terminal_event_authority(
        state="reconcile_pending",
        exit_code=None,
        error=(
            "finalizer_retries_exhausted:attempt=1:RuntimeError:no_terminal_event"
            ":terminal_transition_failed:request_identity_missing"
        ),
    )
    assert result["failure_kind"] is None
    assert result["diagnostic"] == ""
    assert result["error"] == "reconcile_pending:request_identity_missing"


def test_control_plane_code_is_the_module_constant_never_a_slice_of_the_input() -> None:
    """The no-copy invariant, asserted by object identity: recognising a reason
    returns the vocabulary's own constant, so not one caller-supplied byte can
    reach a durable diagnostic through this path."""
    code = _control_plane_code("noise:not_processing:current=archived")
    assert code == "not_processing"
    assert any(code is reason for reason in _CONTROL_PLANE_REASONS)


@pytest.mark.parametrize(
    "reason",
    [
        "validation_toolchain_authority_receipt_card_identity_mismatch",
        "validation_toolchain_authority_receipt_path_mismatch",
    ],
)
def test_toolchain_receipt_refusal_is_the_finalize_failed_diagnostic(reason: str) -> None:
    """NF-2026-01346: the two refusals measured on replays 1cf403ba, 42536dd8
    and a162c3fd, exactly as the finalizer's ``WorkspaceError`` branch hands
    them over, name the terminal event instead of ``unclassified``."""
    result = terminal_event_authority(state="finalize_failed", exit_code=0, error=reason)
    assert result["diagnostic"] == f"finalize_failed:{reason}:exit_code=0"
    assert result["error"] == result["diagnostic"]


def test_validation_route_backend_mismatch_is_the_finalize_failed_diagnostic() -> None:
    """NF-2026-01346: ``process_launcher_validation.validation_route_kwargs``
    refuses on backend drift with this cause; the terminal event names the
    refusal instead of ``unclassified`` and never copies the caller's tail.
    """
    result = terminal_event_authority(
        state="finalize_failed",
        exit_code=0,
        error="validation_route_backend_mismatch:expected=landlock:recorded=bwrap",
    )
    assert result["diagnostic"] == (
        "finalize_failed:validation_route_backend_mismatch:exit_code=0"
    )
    assert result["error"] == result["diagnostic"]
    assert "landlock" not in result["diagnostic"]
    assert "bwrap" not in result["diagnostic"]


# --------------------------------------------------------------------------- #
# Fail-closed: everything that is NOT a recognised control-plane reason is
# sanitised exactly as it was before.
# --------------------------------------------------------------------------- #

def test_provider_log_tails_are_never_trusted_for_control_plane_vocabulary() -> None:
    """Only the AIWorkHub-minted ``error`` is control-plane-bearing. A worker
    that prints a reason token to its own stderr must not be able to mint a
    control-plane diagnosis for its terminal event."""
    result = classify_terminal_failure(
        state="worker_failed",
        exit_code=1,
        error="worker_failed:supervisor_state=exited:exit_code=1",
        stderr_tail="not_processing\n",
        stdout_tail="request_identity_missing\n",
    )
    assert result["diagnostic"] == "worker_failed:unclassified:exit_code=1"
    assert "not_processing" not in result["diagnostic"]
    assert "request_identity_missing" not in result["diagnostic"]


@pytest.mark.parametrize(
    "unknown",
    [
        "card_vanished_mysteriously",
        "not_processing_soon",           # near-miss: longer word, must not match
        "xnot_processing",               # near-miss: no left token boundary
        "NOT_PROCESSING",                # the vocabulary is case-exact
        "some_reason_nobody_declared",
    ],
)
def test_an_unrecognised_reason_shaped_string_is_still_sanitised(unknown: str) -> None:
    """An allowlist admits only what it names. Anything else -- including a
    string that merely looks like a control-plane reason -- is discarded, never
    echoed.

    The wrapper this is fed is the real production one, so once
    ``finalizer_retries_exhausted`` joined the vocabulary the outer wrapper --
    a genuine AIWorkHub constant -- is legitimately recognised and the verdict
    falls back to it rather than to ``runtime_error``. That is a strictly
    better diagnosis and it changes nothing this test defends: the unknown
    cause is still refused by the allowlist, still absent from the output, and
    the output is still nothing but vocabulary constants in the strict shape.
    ``test_a_wrapperless_unrecognised_string_still_falls_through_to_the_heuristics``
    below keeps the fall-through-to-``runtime_error`` path itself covered.
    """
    assert _control_plane_code(unknown) is None
    result = terminal_event_authority(
        state="finalize_abandoned", exit_code=None, error=_finalizer_wrapper(unknown),
    )
    assert unknown not in result["error"]
    assert unknown.lower() not in result["error"]
    assert result["diagnostic"] == "finalize_abandoned:finalizer_retries_exhausted"
    assert _ALLOWLISTED_DIAGNOSTIC.match(result["diagnostic"]), result["diagnostic"]


def test_a_wrapperless_unrecognised_string_still_falls_through_to_the_heuristics() -> None:
    """The fall-through the parametrized test above no longer exercises: with
    no recognised control-plane token anywhere in it, an AIWorkHub-shaped but
    unknown error is still reduced by the provider heuristics alone."""
    result = terminal_event_authority(
        state="finalize_abandoned",
        exit_code=None,
        error="attempt=1:RuntimeError:card_vanished_mysteriously",
    )
    assert result["diagnostic"] == "finalize_abandoned:runtime_error"
    assert "card_vanished_mysteriously" not in result["error"]


def test_provider_and_exception_text_is_still_reduced_to_a_signature_code() -> None:
    """Untrusted text keeps its old treatment exactly: inspected transiently,
    reduced to one code word, never copied."""
    result = terminal_event_authority(
        state="worker_failed",
        exit_code=1,
        error="worker_failed:supervisor_state=exited:exit_code=1",
        stdout_path=None,
        stderr_path=None,
    )
    assert result["diagnostic"] == "worker_failed:unclassified:exit_code=1"
    exploded = classify_terminal_failure(
        state="worker_failed",
        exit_code=1,
        error="attempt=1:ValueError:the provider refused the request outright",
    )
    assert exploded["diagnostic"] == "worker_failed:provider_refused:exit_code=1"
    assert "outright" not in exploded["diagnostic"]


@pytest.mark.parametrize("payload", _SECRET_PAYLOADS)
@pytest.mark.parametrize("reason", _CONTROL_PLANE_REASONS)
def test_a_control_plane_reason_never_carries_a_secret_out_with_it(
    reason: str, payload: str,
) -> None:
    """The split must not become a smuggling route: a recognised reason wrapped
    around every secret shape still emits only vocabulary constants."""
    error = _finalizer_wrapper(reason, exception_text=payload)
    for result in (
        terminal_event_authority(state="finalize_abandoned", exit_code=None, error=error),
        terminal_event_authority(state="cancelled", exit_code=137, error=error),
        {"error": safe_error_text(state="review_ready", exit_code=0, error=error)},
    ):
        text = result["error"]
        assert payload not in text
        assert "hunter2plain" not in text
        assert "SECRETKEYMATERIAL" not in text
        assert "Bearer" not in text
        assert "{" not in text and "'" not in text and '"' not in text
        assert _ALLOWLISTED_DIAGNOSTIC.match(text), text


# --------------------------------------------------------------------------- #
# Mandatory-output validation evidence.
#
# ``validate_required_outputs`` (worker_workspace.py:5541-5552, and the
# identical fallback at process_launcher.py:298-309) raises
# ``"required_output_mismatch:" + json.dumps(diagnostics)``. That JSON is the
# most reworkable diagnosis the system produces -- it names which declared
# outputs a worker failed to change -- and it was being recorded as
# ``runtime_error``, because its own key ``legacy_error_codes`` contains the
# substring ``error`` and tripped ``_SIGNATURES``' catch-all.
#
# THE SPLIT, AND WHY IT IS WHERE IT IS. The diagnosis has two halves:
#
#   * the REASON (``required_output_unchanged``, ``..._zero_bytes``, ...) is a
#     constant this repository mints. It is admitted to the closed vocabulary
#     and now survives, in ``error``, in the strict constant shape.
#
#   * the PATHS are data, not vocabulary. They are not admitted, and ``error``
#     keeps its constant shape. A repo-relative path is machine-generated, but
#     it is generated by enumerating a worktree with a card-declared glob, so
#     when the card declares a pattern rather than a literal the filename is
#     WORKER-CHOSEN -- ``out/AKIAIOSFODNN7EXAMPLE.json`` is a legal filename.
#     A character grammar cannot separate the two: every secret in
#     ``_SECRET_PAYLOADS`` that matters here fits inside ``[A-Za-z0-9._/-]``,
#     so "validate the shape and copy it" is the same rejected "does this look
#     safe" heuristic wearing a schema.
#
#     What WOULD be provable is a re-mint by exact match against the card's
#     own declared ``required_outputs`` -- card content, manager-authored,
#     already durable -- emitting the declared pattern plus a count for
#     anything a glob discovered. That needs the declared set, which
#     ``terminal_event_authority`` is not given; supplying it is a
#     process_launcher.py change, not a change here. Until then the honest
#     answer is: the reason travels, the paths do not.
# --------------------------------------------------------------------------- #

def _required_output_mismatch(**buckets: object) -> str:
    """The exact production string shape, minted the same way the validator does."""
    diagnostics: dict[str, object] = {
        "missing_required_artifacts": [],
        "unchanged_mandatory_outputs": [],
        "scope_violations": [],
        "primary_validation_result": [],
        "legacy_error_codes": [],
    }
    diagnostics.update(buckets)
    return "required_output_mismatch:" + json.dumps(
        diagnostics, sort_keys=True, separators=(",", ":")
    )


def test_the_real_required_output_mismatch_names_the_validation_reason() -> None:
    """The measured regression, at the exact string process_launcher passes:
    ``validation_failed:runtime_error`` -- "something threw" -- for the one
    failure class that is fully reworkable."""
    error = _required_output_mismatch(
        unchanged_mandatory_outputs=["out/result.json"],
        legacy_error_codes=["required_output_unchanged:out/result.json"],
    )
    result = terminal_event_authority(state="validation_failed", exit_code=0, error=error)
    assert result["failure_kind"] == "validation_failed"
    assert result["diagnostic"] == "validation_failed:required_output_unchanged:exit_code=0"
    assert result["error"] == result["diagnostic"]
    assert "runtime_error" not in result["error"]


@pytest.mark.parametrize(
    ("legacy_code", "expected"),
    [
        ("required_output_unchanged:out/result.json", "required_output_unchanged"),
        (
            "required_output_unchanged_parent_mismatch:out/result.json",
            "required_output_unchanged_parent_mismatch",
        ),
        ("required_output_zero_bytes:out/result.json", "required_output_zero_bytes"),
        ("required_output_symlink:out/result.json", "required_output_symlink"),
        ("required_output_no_matches:out/*.json", "required_output_no_matches"),
        ("required_output_missing:out/result.json", "required_output_missing"),
    ],
)
def test_every_validation_reason_the_validator_mints_survives(
    legacy_code: str, expected: str,
) -> None:
    """Each bucket the validator can fill, not just the one the first failing
    card happened to hit."""
    result = terminal_event_authority(
        state="validation_failed",
        exit_code=0,
        error=_required_output_mismatch(legacy_error_codes=[legacy_code]),
    )
    assert result["diagnostic"] == f"validation_failed:{expected}:exit_code=0"
    assert _ALLOWLISTED_DIAGNOSTIC.match(result["diagnostic"]), result["diagnostic"]


def test_the_specific_reason_outranks_the_mismatch_envelope_that_carries_it() -> None:
    """``required_output_mismatch`` is the envelope; the per-path code is the
    diagnosis. The envelope is the answer only when no per-path code is
    present."""
    specific = terminal_event_authority(
        state="validation_failed",
        exit_code=0,
        error=_required_output_mismatch(
            legacy_error_codes=["required_output_zero_bytes:out/result.json"],
        ),
    )
    assert specific["diagnostic"] == "validation_failed:required_output_zero_bytes:exit_code=0"
    envelope = terminal_event_authority(
        state="validation_failed",
        exit_code=0,
        error=_required_output_mismatch(scope_violations=[{"path": "out/a", "reason": "x"}]),
    )
    assert envelope["diagnostic"] == "validation_failed:required_output_mismatch:exit_code=0"


def test_no_validation_path_or_json_byte_reaches_the_error_field() -> None:
    """The design decision, pinned. ``error`` carries the reason and nothing
    else -- not the paths, not the JSON punctuation -- so its constant shape
    stays provable by construction rather than by trusting a path filter."""
    error = _required_output_mismatch(
        unchanged_mandatory_outputs=["out/result.json", "docs/report.md"],
        missing_required_artifacts=["out/missing.json"],
        scope_violations=[{"path": "out/link.json", "reason": "symlink"}],
        legacy_error_codes=["required_output_unchanged:out/result.json"],
    )
    for text in (
        terminal_event_authority(state="validation_failed", exit_code=0, error=error)["error"],
        safe_error_text(state="review_ready", exit_code=0, error=error),
    ):
        for path in ("out/result.json", "docs/report.md", "out/missing.json", "out/link.json"):
            assert path not in text
        assert "/" not in text and "{" not in text and "[" not in text and '"' not in text
        assert _ALLOWLISTED_DIAGNOSTIC.match(text), text


def test_a_worker_chosen_output_filename_can_never_reach_a_durable_diagnostic() -> None:
    """Why the paths are not admitted, concretely: a card that declares a glob
    lets the WORKER choose the filename the validator then reports. The reason
    survives; the worker's bytes do not."""
    error = _required_output_mismatch(
        unchanged_mandatory_outputs=["out/AKIAIOSFODNN7EXAMPLE.json"],
        legacy_error_codes=[
            "required_output_unchanged:out/sk-ABCDEFGHIJKLMNOP123456.json",
        ],
    )
    result = terminal_event_authority(state="validation_failed", exit_code=0, error=error)
    assert result["diagnostic"] == "validation_failed:required_output_unchanged:exit_code=0"
    assert "AKIAIOSFODNN7EXAMPLE" not in result["error"]
    assert "sk-ABCDEFGHIJKLMNOP123456" not in result["error"]


# --------------------------------------------------------------------------- #
# Wrapper ordering.
# --------------------------------------------------------------------------- #

def test_wrapper_reasons_are_ordered_strictly_last() -> None:
    """Priority is tuple order, so an insertion in the wrong place silently
    demotes every cause the wrapper encloses. ``finalizer_retries_exhausted``
    wraps all of them and must therefore stay final -- this is the structural
    half of the guarantee ``test_every_control_plane_reason_survives_the_wrapper``
    proves behaviourally."""
    assert _CONTROL_PLANE_REASONS[-1] == "finalizer_retries_exhausted"
    assert _CONTROL_PLANE_REASONS.count("finalizer_retries_exhausted") == 1
    assert len(set(_CONTROL_PLANE_REASONS)) == len(_CONTROL_PLANE_REASONS)


def test_the_finalizer_wrapper_never_outranks_a_validation_reason() -> None:
    """The two vocabularies nest in production: the isolated finalizer wraps a
    validation refusal when its own retry then fails."""
    result = terminal_event_authority(
        state="finalize_abandoned",
        exit_code=None,
        error=(
            "finalizer_retries_exhausted:attempt=1:RuntimeError:"
            + _required_output_mismatch(
                legacy_error_codes=["required_output_unchanged:out/result.json"],
            )
        ),
    )
    assert result["diagnostic"] == "finalize_abandoned:required_output_unchanged"
    assert "finalizer_retries_exhausted" not in result["diagnostic"]


# --------------------------------------------------------------------------- #
# TYPED REASONS.
#
# The allowlist above defends the UNTRUSTED string channel and stays exactly as
# it is. These tests pin the second channel: a reason a call site already holds
# as a constant, stated as a value instead of recovered from prose downstream.
# --------------------------------------------------------------------------- #


def test_terminal_reason_is_not_a_str_subclass() -> None:
    """The whole point of the type. If ``TerminalReason`` subclassed ``str``,
    every existing ``f"{reason}:{tail}"`` would keep compiling and silently
    reproduce an untyped string, and the marking would erode one interpolation
    at a time. ``render()`` must be the single, explicit exit back to text."""
    reason = TerminalReason("not_processing")
    assert not isinstance(reason, str)
    assert reason.render() == "not_processing"


@pytest.mark.parametrize("payload", _SECRET_PAYLOADS)
def test_a_typed_reason_cannot_be_minted_from_caller_text(payload: str) -> None:
    """No byte of a caller-supplied string can enter a typed reason, in either
    slot. An unrecognised value collapses to ``unrecognized`` -- the same
    fail-closed answer an unrecognised allowlist token gets."""
    reason = TerminalReason(payload, (("state", payload), ("", payload)))
    rendered = reason.render()
    assert payload not in rendered
    for fragment in payload.split():
        assert fragment not in rendered


def test_a_typed_reason_returns_the_modules_own_constant_never_the_argument() -> None:
    """No-copy, demonstrated by identity: the object handed back is the
    registry's element, not the caller's equal-but-distinct string."""
    supplied = "".join(["not", "_", "processing"])
    assert supplied == "not_processing" and supplied is not "not_processing"  # noqa: F632
    assert constant(supplied) is _REASON_CONSTANTS["not_processing"]


def test_recognised_reason_re_mints_a_fully_owned_string_exactly() -> None:
    for text in (
        "output_budget_exceeded:captured_output_bytes",
        "provider_refused:http_status=401:cause_not_distinguished_by_response",
        "worker_failed:supervisor_state=timed_out:exit_code=124",
        "claude_subscription_session_refresh_required",
    ):
        reason = recognised_reason(text)
        assert reason is not None, text
        assert reason.render() == text


@pytest.mark.parametrize("text", [
    "claim_ownership_lost:claimed_by=a_different_runner",
    "finalizer_retries_exhausted:attempt=1:RuntimeError:boom",
    "worker_failed:supervisor_state=timed_out:exit_code=124:Bearer abcd1234",
    "not_a_reason_at_all",
    "",
])
def test_recognised_reason_fails_closed_on_one_unowned_token(text: str) -> None:
    """One token this module does not already own fails the WHOLE parse: the
    caller falls back to sanitation rather than getting a partial re-mint that
    could carry the tail."""
    assert recognised_reason(text) is None


def test_recognised_reason_refuses_an_unbounded_digit_run() -> None:
    assert recognised_reason("worker_failed:exit_code=" + "9" * 40) is None


def test_workspace_error_reason_types_only_the_minted_prefix() -> None:
    reason = workspace_error_reason("claim_ownership_lost:claimed_by=worker_x")
    assert reason is not None
    assert reason.render() == "claim_ownership_lost"
    assert "worker_x" not in reason.render()


@pytest.mark.parametrize("text", [
    "required_output_missing:required.txt",
    "quality_review_workspace_mutated:src/secret.py",
    "ValidationRunError: mypy failed",
])
def test_workspace_error_reason_is_deliberately_narrow(text: str) -> None:
    """Everything the diagnostic already names correctly keeps the settled
    ``error == diagnostic`` authority triple. Widening this is Step 2."""
    assert workspace_error_reason(text) is None


def test_required_output_reason_re_mints_from_the_cards_declared_outputs() -> None:
    """The actionable half of a mandatory-output refusal travels -- but as a
    re-mint of the CARD's declared paths, never a copy of what the validator
    observed (a glob lets a worker choose the filename it reports back)."""
    payload = json.dumps(
        {
            "legacy_error_codes": ["required_output_unchanged:out/result.json"],
            "missing_required_artifacts": [],
            "scope_violations": [],
            "unchanged_mandatory_outputs": ["out/result.json"],
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    reason = workspace_error_reason(
        "required_output_mismatch:" + payload, ["out/result.json"],
    )
    assert reason is not None
    assert reason.render() == (
        'required_output_mismatch:{"unchanged_mandatory_outputs":["out/result.json"]}'
    )


def test_required_output_reason_drops_a_path_the_card_never_declared() -> None:
    payload = json.dumps(
        {"unchanged_mandatory_outputs": ["out/AKIAIOSFODNN7EXAMPLE.json"]},
        separators=(",", ":"),
    )
    reason = workspace_error_reason(
        "required_output_mismatch:" + payload, ["out/result.json"],
    )
    assert reason is not None
    assert reason.render() == "required_output_mismatch"
    assert "AKIA" not in reason.render()


def test_a_typed_reason_wins_error_but_never_widens_the_diagnostic() -> None:
    """``diagnostic`` stays the classifier's shape-guarded verdict on BOTH
    channels, so every downstream shape check keeps holding; only the
    operator-facing ``error`` takes the typed value."""
    result = terminal_event_authority(
        state="worker_failed",
        exit_code=124,
        error="worker_failed:supervisor_state=timed_out:exit_code=124",
        reason=supervisor_failure_reason("timed_out", 124),
    )
    assert result["error"] == "worker_failed:supervisor_state=timed_out:exit_code=124"
    assert result["diagnostic"] == "worker_failed:unclassified:exit_code=124"
    assert _ALLOWLISTED_DIAGNOSTIC.match(result["diagnostic"])


def test_terminal_event_authority_without_a_reason_is_unchanged() -> None:
    typed = terminal_event_authority(
        state="finalize_failed", exit_code=None, error="metadata_invalid:boom",
        reason=TerminalReason("metadata_invalid"),
    )
    untyped = terminal_event_authority(
        state="finalize_failed", exit_code=None, error="metadata_invalid:boom",
    )
    assert untyped["error"] == untyped["diagnostic"] == "finalize_failed:metadata_invalid"
    assert typed["error"] == "metadata_invalid"
    assert typed["diagnostic"] == untyped["diagnostic"]


def test_supervisor_incomplete_reason_keeps_the_stale_packet_shape() -> None:
    """The exact information the fixed ``<failure_kind>:<code>`` diagnostic
    shape has no slot for: WHICH stale supervisor state was seen."""
    reason = supervisor_incomplete_reason("token_budget_exceeded", 0)
    assert reason.render() == "supervisor_incomplete:state=token_budget_exceeded:rc=0"
    assert supervisor_incomplete_reason("", None).render() == (
        "supervisor_incomplete:state=missing"
    )


def test_supervisor_incomplete_reason_refuses_an_unknown_state() -> None:
    """A supervisor status ``state`` is external JSON. It can SELECT a known
    constant; it can never synthesise one."""
    assert supervisor_incomplete_reason("../../etc/passwd", 0).render() == (
        "supervisor_incomplete:state=unrecognized:rc=0"
    )


def test_provider_refusal_vocabulary_matches_runtime_adapters() -> None:
    """``_PROVIDER_REFUSAL_REASONS`` is named here rather than imported so this
    module keeps its standard-library-only dependency. This is the standing
    proof that the copy cannot drift from the owner."""
    from aiworkhub import claude_auth, runtime_adapters

    kinds = {
        value
        for name, value in vars(runtime_adapters).items()
        if name.startswith("REFUSAL_") and isinstance(value, str)
    }
    assert kinds, "runtime_adapters must expose its refusal-kind vocabulary"
    for kind in kinds:
        assert f"provider_refused_{kind}" in _PROVIDER_REFUSAL_REASONS
    assert runtime_adapters.OUTCOME_PROVIDER_REFUSED in _PROVIDER_REFUSAL_REASONS
    assert claude_auth.RUNTIME_AUTH_FAILURE_REASON in _PROVIDER_REFUSAL_REASONS
    for status in runtime_adapters.PROVIDER_REFUSAL_STATUSES:
        outcome = runtime_adapters.classify_provider_outcome(
            exit_code=1, message=f"http_status={status}",
        )
        if outcome["outcome"] != runtime_adapters.OUTCOME_PROVIDER_REFUSED:
            continue
        assert recognised_reason(outcome["reason"]) is not None, outcome["reason"]


def test_semlock_unsupported_outranks_permission_denied() -> None:
    for backend in ("posix_shm", "named_semaphore"):
        result = classify_terminal_failure(
            state="finalize_failed",
            exit_code=0,
            error=(
                "validation_unsupported_in_sandbox:multiprocessing.SemLock:"
                f"{backend}:Permission denied: /dev/shm/mp-x"
            ),
        )
        assert result["failure_kind"] == "finalize_failed"
        assert result["diagnostic"].startswith(
            "finalize_failed:validation_unsupported_in_sandbox"
        )
        assert _ALLOWLISTED_DIAGNOSTIC.match(result["diagnostic"])
        assert "auth_forbidden" not in result["diagnostic"]
        assert "candidate" not in result["diagnostic"]


def test_ordinary_permission_denied_stays_auth_forbidden() -> None:
    result = classify_terminal_failure(
        state="validation_failed",
        exit_code=1,
        error="worker failed",
        stderr_tail="Permission denied: /etc/shadow",
    )
    assert result["failure_kind"] == "validation_failed"
    assert result["diagnostic"].startswith("validation_failed:auth_forbidden")
    assert _ALLOWLISTED_DIAGNOSTIC.match(result["diagnostic"])


def test_validation_lane_forbidden_beats_auth_forbidden() -> None:
    result = classify_terminal_failure(
        state="validation_failed",
        exit_code=1,
        error="worker failed",
        stderr_tail="finalize_failed: vscode_lm_in_process_validation_adapter_forbidden:opencode_cli",
    )
    assert result["failure_kind"] == "validation_failed"
    assert result["diagnostic"].startswith("validation_failed:validation_lane_forbidden")
    assert _ALLOWLISTED_DIAGNOSTIC.match(result["diagnostic"])


# provider_timeout needs timeout evidence, never a field name that merely contains "timeout".
_BRIDGE_TIMEOUT_ENVELOPE = json.dumps(
    {
        "type": "result",
        "is_error": True,
        "subtype": "error",
        "error": "vscode_lm_response_timeout",
    },
    separators=(",", ":"),
)
_WORKER_FAILED_WRAPPER = "worker_failed:supervisor_state=exited:exit_code=1"
# The CLI's own typed error line, as opposed to model text or tool output that quotes one.
_CLI_ERROR_TIMEOUT_ENVELOPE = '{"type":"system","subtype":"error","message":"request timed out"}'
_POST_EXIT_OUTCOME_STATES = (
    "validation_failed", "finalize_failed", "scope_rejected", "promotion_conflict",
)
_ASSISTANT_PROSE = {
    "type": "assistant",
    "message": {"content": [{"type": "text", "text": "the request timed out, so I retried"}]},
}
_BENIGN_TIMEOUT_TAILS = [
    '{"timeout_ms":0,"timeout_phase":""}',
    '{"timeout_ms":120000,"timeout_phase":"response","elapsed_ms":15}',
    '{"timeout":0,"timed_out":false,"timedOut":false}',
    '{"type":"system","subtype":"init","idle_timeout_seconds":600}',
    json.dumps(_ASSISTANT_PROSE),
    "timeout_ms=0 timeout_phase=",
    "--timeout=30 --idle-timeout 600",
    'ms":0,"timeout_phase":""}',
    # A key echoing a number or boolean stays progress metadata, also as an unparseable fragment.
    'Out":false,"timedOut":false}',
    "timedOut: false",
    "{ exitCode: 0, timedOut: false, isCanceled: false }",
    "timedout=false next=1",
    "--request-timeout=30",
    "Request timeout=30",
    "Request timeout: 30000ms",
    "readTimeout=30 connectTimeout=5",
    '"connectTimeout":5000}',
    "ReadTimeout:30s WriteTimeout:30s",
]
_TAIL_STREAMS = ["stdout_tail", "stderr_tail"]


def test_validation_failed_with_progress_timeout_fields_is_not_a_provider_timeout() -> None:
    """Request d2a2efe93f494eafab700a2d24358596: only pytest NameError and Ruff F821 were red."""
    result = classify_terminal_failure(
        state="validation_failed",
        exit_code=0,
        error="validation_failed",
        stdout_tail='{"timeout_ms":0,"timeout_phase":""}',
    )
    assert result["failure_kind"] == "validation_failed"
    assert result["diagnostic"] == "validation_failed:unclassified:exit_code=0"


def test_terminal_event_authority_reads_progress_timeout_fields_from_the_log_tail(
    tmp_path: Path,
) -> None:
    stdout_path = tmp_path / "out.log"
    stdout_path.write_text('{"timeout_ms":0,"timeout_phase":""}\n', encoding="utf-8")

    result = terminal_event_authority(
        state="validation_failed",
        exit_code=0,
        error="validation_failed",
        stdout_path=stdout_path,
    )
    assert result["failure_kind"] == "validation_failed"
    assert result["diagnostic"] == "validation_failed:unclassified:exit_code=0"
    assert result["error"] == result["diagnostic"]


@pytest.mark.parametrize("tail", _BENIGN_TIMEOUT_TAILS)
@pytest.mark.parametrize("stream", _TAIL_STREAMS)
@pytest.mark.parametrize(
    ("state", "exit_code", "error"),
    [
        ("validation_failed", 0, "validation_failed"),
        ("worker_failed", 1, _WORKER_FAILED_WRAPPER),
    ],
)
def test_progress_timeout_fields_cannot_impersonate_a_provider_timeout(
    state: str, exit_code: int, error: str, stream: str, tail: str,
) -> None:
    result = classify_terminal_failure(
        state=state, exit_code=exit_code, error=error, **{stream: tail},
    )
    assert result["diagnostic"] == f"{state}:unclassified:exit_code={exit_code}"


@pytest.mark.parametrize("stream", _TAIL_STREAMS)
@pytest.mark.parametrize(
    ("state", "exit_code", "error"),
    [
        ("worker_failed", 1, _WORKER_FAILED_WRAPPER),
        ("validation_failed", 0, "validation_failed"),
    ],
)
def test_the_bridge_timeout_envelope_still_classifies_as_a_provider_timeout(
    state: str, exit_code: int, error: str, stream: str,
) -> None:
    tail = '{"type":"system","subtype":"init"}\n' + _BRIDGE_TIMEOUT_ENVELOPE + "\n"
    result = classify_terminal_failure(
        state=state, exit_code=exit_code, error=error, **{stream: tail},
    )
    assert result["diagnostic"] == f"{state}:provider_timeout:exit_code={exit_code}"


def test_terminal_event_authority_reads_the_bridge_envelope_from_the_log_tail(
    tmp_path: Path,
) -> None:
    stdout_path = tmp_path / "out.log"
    stdout_path.write_text(_BRIDGE_TIMEOUT_ENVELOPE + "\n", encoding="utf-8")

    result = terminal_event_authority(
        state="worker_failed",
        exit_code=1,
        error=_WORKER_FAILED_WRAPPER,
        stdout_path=stdout_path,
    )
    assert result["diagnostic"] == "worker_failed:provider_timeout:exit_code=1"
    assert result["error"] == result["diagnostic"]


@pytest.mark.parametrize("stream", _TAIL_STREAMS)
@pytest.mark.parametrize(
    "tail",
    [
        "openai.APITimeoutError: Request timed out.",
        "Error: connect ETIMEDOUT 10.0.0.1:443",
        "Error: read ESOCKETTIMEDOUT",
        "asyncio.exceptions.TimeoutError",
        "Error: timeout of 30000ms exceeded",
        "RuntimeError: vscode_lm_response_timeout",
        '{"type":"error","message":"stream disconnected: request timed out"}',
        '{"type":"turn.failed","error":{"message":"request timed out"}}',
        '{"type":"result","is_error":true,"result":"API Error: Request timed out"}',
        "504 Gateway Timeout",
        "Request timeout",
        "httpx.ReadTimeout",
        "timedout",
        _CLI_ERROR_TIMEOUT_ENVELOPE,
        "504 Gateway Time-out",
        "unexpected status 504 Gateway Timeout: upstream connect error",
        "httpx.ConnectTimeout",
    ],
)
def test_real_provider_timeout_signatures_still_classify_as_a_provider_timeout(
    stream: str, tail: str,
) -> None:
    result = classify_terminal_failure(
        state="worker_failed", exit_code=1, error=_WORKER_FAILED_WRAPPER, **{stream: tail},
    )
    assert result["diagnostic"] == "worker_failed:provider_timeout:exit_code=1"


@pytest.mark.parametrize(
    ("state", "exit_code", "error", "code"),
    [
        ("worker_failed", 1, _WORKER_FAILED_WRAPPER, "provider_timeout"),
        ("validation_failed", 0, "validation_failed", "unclassified"),
    ],
)
def test_terminal_event_authority_reads_a_cli_error_envelope_from_the_log_tail(
    tmp_path: Path, state: str, exit_code: int, error: str, code: str,
) -> None:
    stdout_path = tmp_path / "out.log"
    stdout_path.write_text(_CLI_ERROR_TIMEOUT_ENVELOPE + "\n", encoding="utf-8")

    result = terminal_event_authority(
        state=state, exit_code=exit_code, error=error, stdout_path=stdout_path,
    )
    assert result["diagnostic"] == f"{state}:{code}:exit_code={exit_code}"
    assert result["error"] == result["diagnostic"]


@pytest.mark.parametrize("stream", _TAIL_STREAMS)
@pytest.mark.parametrize("state", _POST_EXIT_OUTCOME_STATES)
def test_provider_log_prose_cannot_make_a_post_exit_outcome_a_provider_timeout(
    state: str, stream: str,
) -> None:
    result = classify_terminal_failure(
        state=state,
        exit_code=0,
        error=state,
        **{stream: "Error: connect ETIMEDOUT 10.0.0.1:443"},
    )
    assert result["failure_kind"] == state
    assert "provider_timeout" not in result["diagnostic"]
    assert _ALLOWLISTED_DIAGNOSTIC.match(result["diagnostic"])


# Stream prose the heuristics read as a provider cause; a post-exit outcome ignores all of it.
_STALE_PROVIDER_PROSE = [
    "Error: connect ETIMEDOUT 10.0.0.1:443",
    "Traceback (most recent call last):\nValueError: boom",
    "fatal: invalid credential, please re-authenticate",
    "Permission denied: /etc/shadow",
    "429 Too Many Requests: rate limit exceeded",
    "Error: connect ECONNREFUSED 127.0.0.1:8080",
    "FATAL ERROR: JavaScript heap out of memory",
    "the provider refused the request",
    "RuntimeError: missing required output artifact",
    "504 Gateway Timeout",
    "Request timeout",
    "httpx.ReadTimeout",
    "timedout",
    _CLI_ERROR_TIMEOUT_ENVELOPE,
]


def test_stale_provider_error_line_cannot_relabel_validation_failed_as_runtime_error() -> None:
    result = classify_terminal_failure(
        state="validation_failed",
        exit_code=0,
        error="validation_failed",
        stderr_tail="Error: connect ETIMEDOUT 10.0.0.1:443",
    )
    assert result["failure_kind"] == "validation_failed"
    assert result["diagnostic"] == "validation_failed:unclassified:exit_code=0"


@pytest.mark.parametrize("stream", _TAIL_STREAMS)
@pytest.mark.parametrize("state", _POST_EXIT_OUTCOME_STATES)
@pytest.mark.parametrize("prose", _STALE_PROVIDER_PROSE)
def test_stale_provider_prose_cannot_name_the_cause_of_a_post_exit_outcome(
    prose: str, state: str, stream: str,
) -> None:
    result = classify_terminal_failure(
        state=state, exit_code=0, error=state, **{stream: prose},
    )
    assert result["failure_kind"] == state
    assert result["diagnostic"] == f"{state}:unclassified:exit_code=0"


def test_the_same_stream_prose_still_names_a_worker_failed_cause() -> None:
    tail = "Error: connect ETIMEDOUT 10.0.0.1:443"
    failed = classify_terminal_failure(
        state="worker_failed", exit_code=1, error=_WORKER_FAILED_WRAPPER, stderr_tail=tail,
    )
    assert failed["diagnostic"] == "worker_failed:provider_timeout:exit_code=1"
    outcome = classify_terminal_failure(
        state="validation_failed", exit_code=0, error="validation_failed", stderr_tail=tail,
    )
    assert outcome["diagnostic"] == "validation_failed:unclassified:exit_code=0"


@pytest.mark.parametrize("stream", _TAIL_STREAMS)
@pytest.mark.parametrize("tail", ["Error: connect ETIMEDOUT 10.0.0.1:443", _BRIDGE_TIMEOUT_ENVELOPE])
@pytest.mark.parametrize(
    ("state", "error", "reason"),
    [
        (
            "validation_failed",
            _required_output_mismatch(
                legacy_error_codes=["required_output_unchanged:out/result.json"],
            ),
            "required_output_unchanged",
        ),
        ("finalize_failed", "metadata_invalid:boom", "metadata_invalid"),
    ],
)
def test_a_typed_finalizer_reason_outranks_every_provider_stream(
    state: str, error: str, reason: str, tail: str, stream: str,
) -> None:
    result = classify_terminal_failure(state=state, exit_code=0, error=error, **{stream: tail})
    assert result["diagnostic"] == f"{state}:{reason}:exit_code=0"


@pytest.mark.parametrize("log", ["stdout_path", "stderr_path"])
def test_terminal_event_authority_ignores_stale_prose_in_a_post_exit_log_tail(
    tmp_path: Path, log: str,
) -> None:
    path = tmp_path / "provider.log"
    path.write_text("Error: connect ETIMEDOUT 10.0.0.1:443\n", encoding="utf-8")

    result = terminal_event_authority(
        state="validation_failed", exit_code=0, error="validation_failed", **{log: path},
    )
    assert result["failure_kind"] == "validation_failed"
    assert result["diagnostic"] == "validation_failed:unclassified:exit_code=0"
    assert result["error"] == result["diagnostic"]


def test_terminal_event_authority_keeps_the_typed_bridge_envelope_for_a_post_exit_outcome(
    tmp_path: Path,
) -> None:
    stdout_path = tmp_path / "out.log"
    stdout_path.write_text(_BRIDGE_TIMEOUT_ENVELOPE + "\n", encoding="utf-8")

    result = terminal_event_authority(
        state="validation_failed", exit_code=0, error="validation_failed", stdout_path=stdout_path,
    )
    assert result["diagnostic"] == "validation_failed:provider_timeout:exit_code=0"
    assert result["error"] == result["diagnostic"]


@pytest.mark.parametrize("state", _POST_EXIT_OUTCOME_STATES)
def test_stale_snap_confine_stderr_cannot_relabel_a_post_exit_outcome(state: str) -> None:
    result = classify_terminal_failure(
        state=state,
        exit_code=0,
        error=state,
        stderr_tail=(
            "snap-confine is packaged without necessary permissions: cap_dac_override not found"
        ),
    )
    assert result["failure_kind"] == state
    assert result["diagnostic"] == f"{state}:unclassified:exit_code=0"


def test_an_unknown_exit_code_does_not_reopen_provider_prose_for_a_post_exit_outcome() -> None:
    result = classify_terminal_failure(
        state="finalize_failed",
        exit_code=None,
        error="finalize_failed",
        stderr_tail="Error: connect ETIMEDOUT 10.0.0.1:443",
    )
    assert result["diagnostic"] == "finalize_failed:unclassified"


@pytest.mark.parametrize("payload", _SECRET_PAYLOADS)
@pytest.mark.parametrize("state", _POST_EXIT_OUTCOME_STATES)
def test_a_post_exit_outcome_never_persists_secret_bearing_stream_text(
    state: str, payload: str,
) -> None:
    tail = f"Error: connect ETIMEDOUT 10.0.0.1:443\n{payload}\n"
    result = classify_terminal_failure(
        state=state, exit_code=0, error=state, stdout_tail=tail, stderr_tail=tail,
    )
    assert result["diagnostic"] == f"{state}:unclassified:exit_code=0"
    assert payload not in result["diagnostic"]
    assert _ALLOWLISTED_DIAGNOSTIC.match(result["diagnostic"])


def test_a_validation_run_timeout_is_not_a_provider_timeout() -> None:
    error = "subprocess.TimeoutExpired: Command 'pytest' timed out after 120 seconds"
    classified = classify_terminal_failure(state="validation_failed", exit_code=0, error=error)
    assert classified["diagnostic"] == "validation_failed:unclassified:exit_code=0"
    assert safe_error_text(state="validation_failed", exit_code=0, error=error) == (
        "validation_failed:unclassified:exit_code=0"
    )


@pytest.mark.parametrize(
    "tail",
    [
        json.dumps(
            {
                "type": "assistant",
                "message": {"content": [{"type": "text", "text": _BRIDGE_TIMEOUT_ENVELOPE}]},
            }
        ),
        json.dumps({**json.loads(_BRIDGE_TIMEOUT_ENVELOPE), "is_error": False}),
        '{"type":"tool_result","content":"vscode_lm_response_timeout"}',
        '{"type":"result","is_error":false,"result":"the request timed out"}',
        '{"type":"system","subtype":"init","message":"request timed out"}',
        '{"type":"system","subtype":"info","message":"request timed out"}',
        json.dumps(
            {
                "type": "assistant",
                "message": {"content": [{"type": "text", "text": _CLI_ERROR_TIMEOUT_ENVELOPE}]},
            }
        ),
        json.dumps(
            {
                "type": "user",
                "message": {
                    "content": [{"type": "tool_result", "content": _CLI_ERROR_TIMEOUT_ENVELOPE}],
                },
            }
        ),
    ],
)
def test_worker_output_cannot_forge_a_provider_timeout(tail: str) -> None:
    for state, exit_code, error in (
        ("worker_failed", 1, _WORKER_FAILED_WRAPPER),
        ("validation_failed", 0, "validation_failed"),
    ):
        result = classify_terminal_failure(
            state=state, exit_code=exit_code, error=error, stdout_tail=tail,
        )
        assert "provider_timeout" not in result["diagnostic"]


@pytest.mark.parametrize("payload", _SECRET_PAYLOADS)
def test_provider_timeout_diagnostic_never_persists_secret_bearing_text(payload: str) -> None:
    envelope = json.dumps({**json.loads(_BRIDGE_TIMEOUT_ENVELOPE), "detail": payload})
    cli_error = json.dumps({**json.loads(_CLI_ERROR_TIMEOUT_ENVELOPE), "detail": payload})
    tails = (
        f"Request timed out\n{payload}\n",
        f"504 Gateway Timeout\n{payload}\n",
        envelope,
        cli_error,
    )
    for tail in tails:
        result = classify_terminal_failure(
            state="worker_failed",
            exit_code=1,
            error=_WORKER_FAILED_WRAPPER,
            stdout_tail=tail,
            stderr_tail=tail,
        )
        assert result["diagnostic"] == "worker_failed:provider_timeout:exit_code=1"
        assert payload not in result["diagnostic"]
        assert _ALLOWLISTED_DIAGNOSTIC.match(result["diagnostic"])


def test_a_nonzero_exit_makes_provider_stream_prose_causal_for_a_finalizer_outcome() -> None:
    result = classify_terminal_failure(
        state="finalize_failed",
        exit_code=1,
        error="RuntimeError: boom",
        stderr_tail="Error: connect ETIMEDOUT 10.0.0.1:443",
    )
    assert result["failure_kind"] == "finalize_failed"
    assert result["diagnostic"] == "finalize_failed:provider_timeout:exit_code=1"


@pytest.mark.parametrize("stream", _TAIL_STREAMS)
@pytest.mark.parametrize("exit_code", [1, 2, 137, -9])
@pytest.mark.parametrize("state", _POST_EXIT_OUTCOME_STATES)
def test_every_post_exit_outcome_reads_provider_stream_prose_after_a_failed_exit(
    state: str, exit_code: int, stream: str,
) -> None:
    result = classify_terminal_failure(
        state=state,
        exit_code=exit_code,
        error="RuntimeError: boom",
        **{stream: "Error: connect ETIMEDOUT 10.0.0.1:443"},
    )
    assert result["failure_kind"] == state
    assert result["diagnostic"] == f"{state}:provider_timeout:exit_code={exit_code}"
    assert _ALLOWLISTED_DIAGNOSTIC.match(result["diagnostic"])


@pytest.mark.parametrize("stream", _TAIL_STREAMS)
def test_a_typed_finalizer_reason_still_outranks_provider_prose_after_a_failed_exit(
    stream: str,
) -> None:
    result = classify_terminal_failure(
        state="finalize_failed",
        exit_code=1,
        error="metadata_invalid:boom",
        **{stream: "Error: connect ETIMEDOUT 10.0.0.1:443"},
    )
    assert result["diagnostic"] == "finalize_failed:metadata_invalid:exit_code=1"


@pytest.mark.parametrize("state", _POST_EXIT_OUTCOME_STATES)
def test_a_post_exit_outcomes_own_error_text_is_never_provider_timeout_evidence(
    state: str,
) -> None:
    error = "subprocess.TimeoutExpired: Command 'pytest' timed out after 120 seconds"
    for exit_code in (0, 1):
        result = classify_terminal_failure(state=state, exit_code=exit_code, error=error)
        assert result["diagnostic"] == f"{state}:unclassified:exit_code={exit_code}"
        assert safe_error_text(state=state, exit_code=exit_code, error=error) == (
            result["diagnostic"]
        )


@pytest.mark.parametrize("log", ["stdout_path", "stderr_path"])
def test_terminal_event_authority_reads_stream_prose_for_an_outcome_after_a_failed_exit(
    tmp_path: Path, log: str,
) -> None:
    path = tmp_path / "provider.log"
    path.write_text("Error: connect ETIMEDOUT 10.0.0.1:443\n", encoding="utf-8")

    result = terminal_event_authority(
        state="finalize_failed", exit_code=1, error="RuntimeError: boom", **{log: path},
    )
    assert result["failure_kind"] == "finalize_failed"
    assert result["diagnostic"] == "finalize_failed:provider_timeout:exit_code=1"
    assert result["error"] == result["diagnostic"]


# Model and tool text travels inside JSON strings; a record cut open no longer parses.
_MODEL_JSON_RECORDS = {
    "assistant": json.dumps(_ASSISTANT_PROSE),
    "assistant_compact": json.dumps(_ASSISTANT_PROSE, separators=(",", ":")),
    "assistant_escapes_and_scalars": json.dumps(
        {
            "type": "assistant",
            "message": {
                "content": [{"type": "text", "text": 'he said "the request timed out" \\ twice'}],
                "stop_reason": None,
                "usage": {"input_tokens": 12, "ratio": 1e-7, "cached": False, "fresh": True},
            },
        }
    ),
    "user_tool_result": json.dumps(
        {
            "type": "user",
            "message": {
                "content": [{"type": "tool_result", "content": _CLI_ERROR_TIMEOUT_ENVELOPE}],
            },
        }
    ),
}
_MODEL_RECORD_IDS = list(_MODEL_JSON_RECORDS)
_MODEL_RECORDS = list(_MODEL_JSON_RECORDS.values())


def test_a_model_json_line_sliced_mid_record_is_not_a_provider_timeout() -> None:
    line = json.dumps(_ASSISTANT_PROSE)
    for tail in (line, line[40:]):
        result = classify_terminal_failure(
            state="worker_failed", exit_code=1, error=_WORKER_FAILED_WRAPPER, stdout_tail=tail,
        )
        assert result["diagnostic"] == "worker_failed:unclassified:exit_code=1"


@pytest.mark.parametrize("state", ["worker_failed", "finalize_failed"])
@pytest.mark.parametrize("stream", _TAIL_STREAMS)
@pytest.mark.parametrize("record", _MODEL_RECORDS, ids=_MODEL_RECORD_IDS)
def test_a_model_json_record_cut_anywhere_is_never_a_provider_timeout(
    record: str, stream: str, state: str,
) -> None:
    for cut in range(len(record)):
        for fragment in (record[cut:], record[: cut + 1]):
            result = classify_terminal_failure(
                state=state, exit_code=1, error=_WORKER_FAILED_WRAPPER, **{stream: fragment},
            )
            assert "provider_timeout" not in result["diagnostic"], fragment


def test_a_killed_writers_partial_sse_framed_record_is_not_a_provider_timeout() -> None:
    framed = "data: " + json.dumps(_ASSISTANT_PROSE)
    for cut in range(len(framed)):
        result = classify_terminal_failure(
            state="worker_failed",
            exit_code=1,
            error=_WORKER_FAILED_WRAPPER,
            stdout_tail=framed[: cut + 1],
        )
        assert "provider_timeout" not in result["diagnostic"], framed[: cut + 1]


def test_plain_provider_prose_beside_a_cut_model_record_is_still_a_provider_timeout() -> None:
    tail = json.dumps(_ASSISTANT_PROSE)[40:] + "\nopenai.APITimeoutError: Request timed out.\n"
    result = classify_terminal_failure(
        state="worker_failed", exit_code=1, error=_WORKER_FAILED_WRAPPER, stdout_tail=tail,
    )
    assert result["diagnostic"] == "worker_failed:provider_timeout:exit_code=1"


@pytest.mark.parametrize(
    "line",
    [
        'Post "https://api.example.com/v1": net/http: request canceled (Client.Timeout exceeded)',
        'Error: 504 "Gateway Timeout"',
        'connect "10.0.0.1:443": timed out',
    ],
)
def test_plain_provider_prose_holding_quotes_is_not_mistaken_for_a_cut_json_record(
    line: str,
) -> None:
    result = classify_terminal_failure(
        state="worker_failed", exit_code=1, error=_WORKER_FAILED_WRAPPER, stderr_tail=line,
    )
    assert result["diagnostic"] == "worker_failed:provider_timeout:exit_code=1"


def test_read_log_tail_never_returns_a_line_the_window_cut(tmp_path: Path) -> None:
    log = tmp_path / "out.log"
    log.write_bytes(b"aaaaaaaa\nbbbbbbbb\ncccccccc\n")
    assert tfc._read_log_tail(log, max_bytes=16) == "cccccccc\n"
    assert tfc._read_log_tail(log, max_bytes=18) == "bbbbbbbb\ncccccccc\n"
    assert tfc._read_log_tail(log, max_bytes=100) == "aaaaaaaa\nbbbbbbbb\ncccccccc\n"
    log.write_bytes(b"x" * 50 + b"\n")
    assert tfc._read_log_tail(log, max_bytes=16) == ""


def test_a_log_window_cut_through_a_model_json_line_cannot_mint_a_provider_timeout(
    tmp_path: Path,
) -> None:
    text = "x" * (MAX_TAIL_READ_BYTES + 200) + " the request timed out, so I retried"
    record = {"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}}
    stdout_path = tmp_path / "out.log"
    stdout_path.write_text(
        '{"type":"system","subtype":"init"}\n' + json.dumps(record) + "\n", encoding="utf-8",
    )

    result = terminal_event_authority(
        state="worker_failed", exit_code=1, error=_WORKER_FAILED_WRAPPER, stdout_path=stdout_path,
    )
    assert result["diagnostic"] == "worker_failed:unclassified:exit_code=1"
    assert result["error"] == result["diagnostic"]


def test_a_log_window_keeps_the_complete_lines_after_a_cut_line(tmp_path: Path) -> None:
    stdout_path = tmp_path / "out.log"
    stdout_path.write_text(
        "x" * (MAX_TAIL_READ_BYTES + 200) + "\n" + _BRIDGE_TIMEOUT_ENVELOPE + "\n",
        encoding="utf-8",
    )

    result = terminal_event_authority(
        state="worker_failed", exit_code=1, error=_WORKER_FAILED_WRAPPER, stdout_path=stdout_path,
    )
    assert result["diagnostic"] == "worker_failed:provider_timeout:exit_code=1"


def test_a_deeply_nested_json_tail_cannot_crash_classification() -> None:
    hostile = '{"a":' * 20000 + "1" + "}" * 20000
    result = classify_terminal_failure(
        state="worker_failed", exit_code=1, error=_WORKER_FAILED_WRAPPER, stderr_tail=hostile,
    )
    assert result["diagnostic"] == "worker_failed:unclassified:exit_code=1"


def test_semlock_unsupported_maps_to_finalize_failed_terminal() -> None:
    from aiworkhub.process_launcher import _terminal_state_for_workspace_error
    from aiworkhub.worker_workspace import (
        ValidationEnvironmentBlocked,
        ValidationRunError,
        WorkspaceError,
    )

    blocked = ValidationEnvironmentBlocked(
        "validation_unsupported_in_sandbox:multiprocessing.SemLock:posix_shm",
        [],
        restriction="validation_unsupported_in_sandbox",
    )
    assert _terminal_state_for_workspace_error(blocked) == "finalize_failed"
    named = WorkspaceError(
        "validation_unsupported_in_sandbox:multiprocessing.SemLock:"
        "named_semaphore"
    )
    assert _terminal_state_for_workspace_error(named) == "finalize_failed"
    assert (
        _terminal_state_for_workspace_error(
            ValidationRunError("semlock_capability_probe_harness_failed", [])
        )
        == "validation_failed"
    )
    for error in (str(blocked), str(named)):
        classified = classify_terminal_failure(
            state="finalize_failed",
            exit_code=0,
            error=error,
        )
        assert classified["failure_kind"] == "finalize_failed"
        assert classified["diagnostic"].startswith(
            "finalize_failed:validation_unsupported_in_sandbox"
        )
        assert "auth_forbidden" not in classified["diagnostic"]


def _opencode_jsonl(events: list[object]) -> str:
    return "".join(json.dumps(event) + "\n" for event in events)


def _opencode_step_finish(session_id: str = "ses_canary") -> dict[str, object]:
    return {
        "type": "step_finish",
        "sessionID": session_id,
        "reason": "stop",
        "cost": 0,
        "tokens": {
            "total": 4368,
            "input": 3072,
            "output": 800,
            "reasoning": 224,
            "cache": {"read": 1024, "write": 64},
        },
    }


def test_opencode_session_idle_with_step_finish_is_authoritative() -> None:
    stdout = _opencode_jsonl(
        [
            {"type": "text", "sessionID": "ses_canary", "part": {"type": "text", "text": "ok"}},
            _opencode_step_finish(),
            {"type": "session.idle", "properties": {"sessionID": "ses_canary"}},
        ]
    )
    signal = provider_terminal_signal(stdout)
    assert signal["envelope"] == "session_idle"
    placed = failure_disposition(stdout_tail=stdout)
    assert placed["envelope"] == "session_idle"
    assert placed["failure_class"] == FAILURE_CLASS_UNKNOWN
    assert "sk-" not in json.dumps(placed)


def test_opencode_missing_step_finish_and_stdout_exit_stay_unknown() -> None:
    idle_only = _opencode_jsonl(
        [{"type": "session.idle", "properties": {"sessionID": "ses_canary"}}]
    )
    idle_signal = provider_terminal_signal(idle_only)
    assert idle_signal["envelope"] == ""
    idle_placed = failure_disposition(stdout_tail=idle_only)
    assert idle_placed["evidence"] == "no_provider_terminal_envelope"
    assert idle_placed["envelope"] == ""
    assert idle_placed["failure_class"] == FAILURE_CLASS_UNKNOWN

    step_only = _opencode_jsonl([_opencode_step_finish()])
    step_placed = failure_disposition(stdout_tail=step_only)
    assert step_placed["evidence"] == "no_provider_terminal_envelope"

    exit_only = failure_disposition(stdout_tail="exited with code 0\n")
    assert exit_only["evidence"] == "no_provider_terminal_envelope"
    assert exit_only["envelope"] == ""


def test_opencode_duplicated_terminal_and_session_fallback() -> None:
    duplicated = _opencode_jsonl(
        [
            _opencode_step_finish(),
            {"type": "session.idle", "properties": {"sessionID": "ses_canary"}},
            {"type": "session.idle", "properties": {"sessionID": "ses_canary"}},
        ]
    )
    signal = provider_terminal_signal(duplicated)
    assert signal["envelope"] == "session_idle"
    assert failure_disposition(stdout_tail=duplicated)["envelope"] == "session_idle"

    fallback = _opencode_jsonl(
        [
            _opencode_step_finish(),
            {
                "info": {
                    "id": "ses_canary",
                    "time": {"completed": 1757400000500},
                }
            },
        ]
    )
    fallback_signal = provider_terminal_signal(fallback)
    assert fallback_signal["envelope"] == "session_terminal"


def test_opencode_hyphen_part_and_export_session_terminal() -> None:
    nested = {
        "type": "step_finish",
        "sessionID": "ses_canary",
        "part": {
            "id": "prt_finish",
            "type": "step-finish",
            "sessionID": "ses_canary",
            "messageID": "msg_canary",
            "reason": "stop",
            "cost": 0,
            "tokens": {"total": 10, "input": 8, "output": 2, "reasoning": 0},
        },
    }
    nested_idle = _opencode_jsonl(
        [nested, {"type": "session.idle", "properties": {"sessionID": "ses_canary"}}]
    )
    assert provider_terminal_signal(nested_idle)["envelope"] == "session_idle"

    stored_part = {
        "id": "prt_finish",
        "type": "step-finish",
        "sessionID": "ses_canary",
        "messageID": "msg_canary",
        "reason": "stop",
        "cost": 0,
        "tokens": {"total": 10, "input": 8, "output": 2, "reasoning": 0},
    }
    export_only = _opencode_jsonl(
        [
            {
                "info": {
                    "id": "ses_canary",
                    "time": {"completed": 1757400000500},
                },
                "messages": [
                    {
                        "id": "msg_canary",
                        "sessionID": "ses_canary",
                        "parts": [stored_part],
                    }
                ],
            }
        ]
    )
    export_placed = failure_disposition(stdout_tail=export_only)
    assert provider_terminal_signal(export_only)["envelope"] == "session_terminal"
    assert export_placed["envelope"] == "session_terminal"

    completed_only = _opencode_jsonl(
        [{"info": {"id": "ses_canary", "time": {"completed": 1757400000500}}}]
    )
    completed_placed = failure_disposition(stdout_tail=completed_only)
    assert completed_placed["evidence"] == "no_provider_terminal_envelope"
    assert completed_placed["envelope"] == ""

    child_export = _opencode_jsonl(
        [
            {
                "info": {
                    "id": "ses_child",
                    "parentID": "ses_canary",
                    "time": {"completed": 1757400000500},
                },
                "messages": [
                    {
                        "sessionID": "ses_child",
                        "parts": [
                            {
                                "type": "step-finish",
                                "sessionID": "ses_child",
                                "parentID": "ses_canary",
                            }
                        ],
                    }
                ],
            }
        ]
    )
    child_export_placed = failure_disposition(stdout_tail=child_export)
    assert child_export_placed["evidence"] == "no_provider_terminal_envelope"

    mismatched = _opencode_jsonl(
        [
            {
                "info": {
                    "id": "ses_other",
                    "time": {"completed": 1757400000500},
                },
                "messages": [
                    {
                        "sessionID": "ses_canary",
                        "parts": [{"type": "step-finish", "sessionID": "ses_canary"}],
                    }
                ],
            }
        ]
    )
    mismatched_placed = failure_disposition(stdout_tail=mismatched)
    assert mismatched_placed["evidence"] == "no_provider_terminal_envelope"


def test_opencode_child_malformed_and_secrets_fail_closed() -> None:
    child = _opencode_jsonl(
        [
            {
                "type": "step_finish",
                "sessionID": "ses_child",
                "parentID": "ses_canary",
                "reason": "stop",
                "cost": 0,
                "tokens": {"total": 10, "input": 8, "output": 2, "reasoning": 0},
            },
            {
                "type": "session.idle",
                "properties": {"sessionID": "ses_child", "parentID": "ses_canary"},
            },
        ]
    )
    child_placed = failure_disposition(stdout_tail=child)
    assert child_placed["evidence"] == "no_provider_terminal_envelope"
    assert child_placed["envelope"] == ""

    malformed = '{"type":"session.idle","properties":{"sessionID":"ses_canary"\n'
    malformed_placed = failure_disposition(stdout_tail=malformed)
    assert malformed_placed["evidence"] == "no_provider_terminal_envelope"

    secret = _opencode_jsonl(
        [
            {
                "type": "reasoning",
                "text": "api_key=sk-SANITIZED_NOT_A_REAL_SECRET",
                "sessionID": "ses_canary",
            },
            _opencode_step_finish(),
            {"type": "session.idle", "properties": {"sessionID": "ses_canary"}},
        ]
    )
    secret_placed = failure_disposition(stdout_tail=secret)
    dumped = json.dumps(secret_placed)
    assert "sk-SANITIZED_NOT_A_REAL_SECRET" not in dumped
    assert secret_placed["envelope"] == "session_idle"


# --------------------------------------------------------------------------- #
# NF-2026-00847: ONE typed disposition, and the actions it is allowed to pick.
#
# Before this, three taxonomies answered "what do we do now" from three tables
# and could disagree about the same terminal event. These tests pin the single
# matrix, the evidence each action is allowed to rest on, and -- the whole point
# -- every place where the answer must be "start nothing".
# --------------------------------------------------------------------------- #

DISPOSITION_FIELDS = (
    "failure_class", "cause_owner", "cause", "action", "retry_scope",
    "provider_launched", "candidate_bytes_preserved", "evidence_authority",
)


def _sealed(code: str = "", **extra: object) -> dict[str, object]:
    return {"owner": "provider", "sealed": True, "code": code, **extra}


def test_every_disposition_carries_the_whole_stable_field_set():
    for substatus in ("", "worker_failed", "validation_failed", "cancelled"):
        verdict = tfc.failure_disposition_from_substatus(terminal_substatus=substatus)
        assert set(DISPOSITION_FIELDS) <= set(verdict)
        assert verdict["schema_id"] == tfc.DISPOSITION_SCHEMA_ID
        assert verdict["failure_class"] in tfc.FAILURE_CLASSES
        assert verdict["cause"] in tfc.DISPOSITION_CAUSES
        assert verdict["cause_owner"] in tfc.CAUSE_OWNERS
        assert verdict["action"] in tfc.DISPOSITION_ACTIONS
        assert verdict["retry_scope"] in tfc.RETRY_SCOPES
        assert verdict["evidence_authority"] in tfc.EVIDENCE_AUTHORITIES
        assert isinstance(verdict["provider_launched"], bool)
        assert isinstance(verdict["candidate_bytes_preserved"], bool)


def test_the_action_matrix_is_total_and_has_exactly_one_entry_per_cause():
    """A cause added without an action cannot arrive silently."""
    assert set(tfc._ACTION_MATRIX) == set(tfc._CAUSE_FAILURE_CLASS)
    assert set(tfc._ACTION_MATRIX) == set(tfc._CAUSE_FAILURE_CATEGORY)
    assert set(tfc.DISPOSITION_ACTIONS) == {
        action for _owner, action, _scope, _launch in tfc._ACTION_MATRIX.values()
    }
    # Every cause every lookup table can name must be in the matrix.
    named = (
        set(tfc._SUBSTATUS_CAUSE.values())
        | set(tfc._SEALED_CODE_OWNER.values())
        | set(tfc._SEALED_STATUS_CAUSE.values())
        | set(tfc._REFUSAL_KIND_CAUSE.values())
        | set(tfc._PROVIDER_CODE_CAUSE.values())
        | set(tfc._PROVIDER_STATUS_CAUSE.values())
        | set(tfc._REASON_CAUSE.values())
        | set(tfc.MANAGER_REJECTION_INTENT_CAUSES.values())
    )
    assert named <= set(tfc._ACTION_MATRIX)


def test_only_two_actions_may_ever_start_a_provider():
    launching = {
        action
        for _owner, action, _scope, launched in tfc._ACTION_MATRIX.values()
        if launched
    }
    assert launching == tfc.PROVIDER_LAUNCHING_ACTIONS
    assert launching == {tfc.ACTION_CANDIDATE_REWORK, tfc.ACTION_ROUTE_RETRY}


@pytest.mark.parametrize(
    "action",
    sorted(
        tfc.DISPOSITION_ACTIONS
        - {tfc.ACTION_CANDIDATE_REWORK, tfc.ACTION_ROUTE_RETRY}
    ),
)
def test_no_hold_or_replay_action_ever_reports_a_provider_launch(action):
    """The no-provider-start invariant, one deterministic case per action."""
    launched = {
        launch
        for _owner, matrix_action, _scope, launch in tfc._ACTION_MATRIX.values()
        if matrix_action == action
    }
    assert launched == {False}


@pytest.mark.parametrize(
    ("substatus", "sealed", "refusal", "reason", "cause", "action", "authority"),
    [
        # Candidate-owned: the only family that earns a fresh provider, and it
        # never retires or penalises the route that ran it.
        (
            "validation_failed", None, "", "",
            "candidate_code", "candidate_rework", "aiworkhub_minted_reason",
        ),
        (
            "review_ready", None, "", "required_output_missing:out/x.json",
            "candidate_required_output", "candidate_rework",
            "aiworkhub_minted_reason",
        ),
        (
            "worker_failed", None, "", "scope_rejected:src/other.py",
            "candidate_scope", "candidate_rework", "aiworkhub_minted_reason",
        ),
        # Callback / finalization / terminal-writer conflicts reconcile; they
        # never launch, because the work already happened.
        (
            "finalize_failed", None, "", "",
            "callback_conflict", "callback_reconcile", "aiworkhub_minted_reason",
        ),
        (
            "worker_failed", None, "", "terminal_failure_transition_conflict",
            "callback_conflict", "callback_reconcile", "aiworkhub_minted_reason",
        ),
        (
            "worker_failed", None, "", "claim_ownership_lost:claimed_by=someone",
            "callback_conflict", "callback_reconcile", "aiworkhub_minted_reason",
        ),
        # Dependency / sandbox / toolchain hold until a remediation identity
        # changes.
        (
            "worker_failed", "dependency_unavailable", "", "",
            "dependency_unavailable", "dependency_hold", "sealed_receipt",
        ),
        (
            "validation_failed", None, "", "validation_unsupported_in_sandbox:x",
            "sandbox_unsupported", "dependency_hold", "aiworkhub_minted_reason",
        ),
        # Capacity is NOT credential, and never relaunches the same route.
        (
            "worker_failed", None, "quota_exhausted", "",
            "provider_capacity", "capacity_hold", "provider_refusal",
        ),
        (
            "worker_failed", None, "session_limit", "",
            "provider_capacity", "capacity_hold", "provider_refusal",
        ),
        (
            "worker_failed", None, "rate_limited", "",
            "provider_capacity", "capacity_hold", "provider_refusal",
        ),
        # Credential/balance holds until the credential identity changes.
        (
            "worker_failed", None, "credential_rejected", "",
            "provider_credential", "credential_hold", "provider_refusal",
        ),
        (
            "worker_failed", None, "balance_exhausted", "",
            "provider_credential", "credential_hold", "provider_refusal",
        ),
        (
            "worker_failed", None, "",
            "claude_subscription_session_refresh_required",
            "provider_credential", "credential_hold", "aiworkhub_minted_reason",
        ),
        # Proven transient route failure: the one bounded distinct-route retry.
        (
            "worker_failed", None, "provider_unavailable", "",
            "provider_transient", "route_retry", "provider_refusal",
        ),
        # Cancellation is final. A timeout, and a generic worker_failed, are
        # honestly unplaced -- neither may default to a mechanical retry.
        (
            "cancelled", None, "", "",
            "cancelled", "cancellation_final", "aiworkhub_minted_reason",
        ),
        (
            "timed_out", None, "", "",
            "timeout", "manager_judgment_unknown", "aiworkhub_minted_reason",
        ),
        (
            "worker_failed", None, "", "",
            "provider_runtime_unclassified", "manager_judgment_unknown",
            "aiworkhub_minted_reason",
        ),
        (
            "worker_failed", None, "cause_not_distinguished", "",
            "provider_runtime_unclassified", "manager_judgment_unknown",
            "aiworkhub_minted_reason",
        ),
        (
            "something_no_vocabulary_names", None, "", "",
            "cause_not_established", "manager_judgment_unknown", "none",
        ),
    ],
)
def test_the_typed_action_matrix_end_to_end(
    substatus, sealed, refusal, reason, cause, action, authority,
):
    verdict = tfc.failure_disposition_from_substatus(
        terminal_substatus=substatus,
        sealed_diagnostics=_sealed(sealed) if sealed else None,
        refusal_kind=refusal,
        reason=reason,
    )
    assert verdict["cause"] == cause
    assert verdict["action"] == action
    assert verdict["evidence_authority"] == authority
    assert verdict["provider_launched"] is (
        action in tfc.PROVIDER_LAUNCHING_ACTIONS
    )


def test_free_text_can_never_select_an_automatic_action():
    """The admission rule, stated as a property rather than as a case."""
    for authority in sorted(tfc.EVIDENCE_AUTHORITIES - tfc.AUTOMATIC_EVIDENCE_AUTHORITIES):
        for cause in sorted(tfc.DISPOSITION_CAUSES):
            verdict = tfc._typed_disposition(
                cause=cause, evidence_authority=authority,
            )
            assert verdict["action"] == tfc.ACTION_MANAGER_JUDGMENT_UNKNOWN
            assert verdict["provider_launched"] is False


# --- the review finding this rework exists for ----------------------------- #
#
# ``failure_disposition_from_substatus`` computes ``substatus`` and then had two
# sealed early returns -- the ``http_status`` branch and the ``_SEALED_CODE_OWNER``
# branch -- that called ``_typed_disposition`` WITHOUT it. Since
# ``candidate_bytes_preserved`` is decided by ``terminal_workspace_cleanup_allowed``,
# which reads the terminal state, a ``launch_failed`` capacity or dependency
# diagnostic reported preserved bytes for a workspace the sweep was allowed to
# delete. Both branches now thread it, and these are the regressions.


@pytest.mark.parametrize(
    ("code", "cause"),
    [
        ("dependency_unavailable", "dependency_unavailable"),
        ("route_unavailable", "dependency_unavailable"),
        ("quota_exhausted", "provider_capacity"),
        ("insufficient_quota", "provider_capacity"),
    ],
)
def test_sealed_code_branch_threads_terminal_state_into_byte_preservation(code, cause):
    swept = tfc.failure_disposition_from_substatus(
        terminal_substatus="launch_failed", sealed_diagnostics=_sealed(code),
    )
    assert swept["cause"] == cause
    # ``launch_failed`` + a non-credential class: the sweep IS allowed, so the
    # bytes are gone and the disposition must say so.
    assert tfc.terminal_workspace_cleanup_allowed(
        terminal_state="launch_failed", failure_class=swept["failure_class"],
    ) is True
    assert swept["candidate_bytes_preserved"] is False
    # Every other terminal state keeps the bytes, unchanged.
    kept = tfc.failure_disposition_from_substatus(
        terminal_substatus="worker_failed", sealed_diagnostics=_sealed(code),
    )
    assert kept["candidate_bytes_preserved"] is True


@pytest.mark.parametrize("status", [401, 402, 403])
def test_sealed_status_branch_threads_terminal_state_into_byte_preservation(status):
    swept = tfc.failure_disposition_from_substatus(
        terminal_substatus="launch_failed",
        sealed_diagnostics=_sealed(http_status=status),
    )
    credential = swept["failure_class"] == tfc.FAILURE_CLASS_CREDENTIAL
    # 402 is the $46.07 case: a credential outcome never sweeps, whatever state
    # it landed on. 401/403 name no cause, so the sweep is allowed and the
    # bytes really are gone.
    assert swept["candidate_bytes_preserved"] is credential
    assert swept["candidate_bytes_preserved"] is not tfc.terminal_workspace_cleanup_allowed(
        terminal_state="launch_failed", failure_class=swept["failure_class"],
    )


def test_validation_only_replay_requires_the_bytes_it_would_replay():
    kept = tfc.failure_disposition_from_substatus(
        terminal_substatus="validation_failed",
        manager_intent={
            "owner": "manager", "authenticated": True,
            "intent": "validation_environment",
        },
    )
    assert kept["action"] == tfc.ACTION_VALIDATION_ONLY_REPLAY
    assert kept["retry_scope"] == tfc.RETRY_SCOPE_VALIDATION_ONLY
    assert kept["provider_launched"] is False
    assert kept["candidate_bytes_preserved"] is True

    swept = tfc.failure_disposition_from_substatus(
        terminal_substatus="launch_failed",
        manager_intent={
            "owner": "manager", "authenticated": True,
            "intent": "validation_environment",
        },
    )
    assert swept["candidate_bytes_preserved"] is False
    assert swept["action"] == tfc.ACTION_MANAGER_JUDGMENT_UNKNOWN
    assert swept["provider_launched"] is False


def test_only_an_authenticated_manager_intent_is_a_manager_intent():
    for forged in (
        None, "validation_environment", {"intent": "validation_environment"},
        {"owner": "model", "authenticated": True, "intent": "validation_environment"},
        {"owner": "manager", "authenticated": "yes", "intent": "validation_environment"},
        {"owner": "manager", "authenticated": True, "intent": "candidate_code"},
    ):
        assert tfc.authenticated_manager_intent(forged) is None
        verdict = tfc.failure_disposition_from_substatus(
            terminal_substatus="worker_failed", manager_intent=forged,
        )
        assert verdict["evidence_authority"] != tfc.EVIDENCE_AUTHORITY_MANAGER_INTENT


def test_same_route_retry_needs_a_sealed_reset_window_and_a_circuit_allowance():
    capacity = tfc.failure_disposition_from_substatus(
        terminal_substatus="worker_failed", refusal_kind="quota_exhausted",
    )
    assert capacity["action"] == tfc.ACTION_CAPACITY_HOLD
    # Neither half alone.
    assert tfc.same_route_retry_allowed(disposition=capacity) is False
    assert tfc.same_route_retry_allowed(
        disposition=capacity, circuit_allows=True,
    ) is False
    assert tfc.same_route_retry_allowed(
        disposition=capacity, reset_evidence=_sealed(retry_after_seconds=60),
    ) is False
    # An UNSEALED reset window is not evidence at all.
    assert tfc.same_route_retry_allowed(
        disposition=capacity, circuit_allows=True,
        reset_evidence={"owner": "model", "retry_after_seconds": 60},
    ) is False
    # Both halves, sealed.
    assert tfc.same_route_retry_allowed(
        disposition=capacity, circuit_allows=True,
        reset_evidence=_sealed(retry_after_seconds=60),
    ) is True
    # And a credential hold can never satisfy it, however sealed the window.
    credential = tfc.failure_disposition_from_substatus(
        terminal_substatus="worker_failed", refusal_kind="credential_rejected",
    )
    assert tfc.same_route_retry_allowed(
        disposition=credential, circuit_allows=True,
        reset_evidence=_sealed(retry_after_seconds=60),
    ) is False


def test_distinct_route_retry_is_bounded_to_one_and_only_for_route_retry():
    transient = tfc.failure_disposition_from_substatus(
        terminal_substatus="worker_failed", refusal_kind="provider_unavailable",
    )
    assert tfc.distinct_route_retry_allowed(
        disposition=transient, attempts_made=1,
    ) is True
    assert tfc.distinct_route_retry_allowed(
        disposition=transient, attempts_made=tfc.MAX_DISTINCT_ROUTE_RETRIES + 1,
    ) is False
    assert tfc.distinct_route_retry_allowed(
        disposition=transient, attempts_made=True,
    ) is False
    for substatus, refusal in (
        ("worker_failed", "quota_exhausted"),
        ("worker_failed", "credential_rejected"),
        ("validation_failed", ""),
        ("cancelled", ""),
        ("worker_failed", ""),
    ):
        held = tfc.failure_disposition_from_substatus(
            terminal_substatus=substatus, refusal_kind=refusal,
        )
        assert tfc.distinct_route_retry_allowed(
            disposition=held, attempts_made=1,
        ) is False


def test_a_hold_is_released_only_by_an_exact_identity_change():
    for refusal in ("credential_rejected", "quota_exhausted"):
        held = tfc.failure_disposition_from_substatus(
            terminal_substatus="worker_failed", refusal_kind=refusal,
        )
        assert tfc.hold_released(
            disposition=held, held_identity="id-1", current_identity="id-1",
        ) is False
        assert tfc.hold_released(
            disposition=held, held_identity="id-1", current_identity="",
        ) is False
        assert tfc.hold_released(
            disposition=held, held_identity="id-1", current_identity="id-2",
        ) is True
    rework = tfc.failure_disposition_from_substatus(
        terminal_substatus="validation_failed",
    )
    assert tfc.hold_released(
        disposition=rework, held_identity="id-1", current_identity="id-2",
    ) is False


def test_cancellation_is_final_unless_a_new_authenticated_resume_exists():
    cancelled = tfc.failure_disposition_from_substatus(terminal_substatus="cancelled")
    assert cancelled["action"] == tfc.ACTION_CANCELLATION_FINAL
    assert cancelled["provider_launched"] is False
    assert tfc.cancellation_resume_allowed(
        disposition=cancelled, resume_intent=None,
    ) is False
    assert tfc.cancellation_resume_allowed(
        disposition=cancelled,
        resume_intent={"owner": "manager", "authenticated": False, "intent": "resume"},
    ) is False
    assert tfc.cancellation_resume_allowed(
        disposition=cancelled,
        resume_intent={"owner": "manager", "authenticated": True, "intent": "resume"},
    ) is True
    # A resume intent cannot revive anything that was not cancelled.
    worker_failed = tfc.failure_disposition_from_substatus(
        terminal_substatus="worker_failed",
    )
    assert tfc.cancellation_resume_allowed(
        disposition=worker_failed,
        resume_intent={"owner": "manager", "authenticated": True, "intent": "resume"},
    ) is False


def test_telemetry_records_the_whole_decision_and_the_launches_it_avoided():
    held = tfc.failure_disposition_from_substatus(
        terminal_substatus="launch_failed", refusal_kind="credential_rejected",
    )
    record = tfc.disposition_telemetry(
        held, hold_count=3, attempt_count=2, avoided_provider_launches=5,
    )
    assert record["cause"] == "provider_credential"
    assert record["cause_owner"] == tfc.CAUSE_OWNER_PROVIDER_ACCOUNT
    assert record["action"] == tfc.ACTION_CREDENTIAL_HOLD
    assert record["retry_scope"] == tfc.RETRY_SCOPE_HOLD_UNTIL_CREDENTIAL_CHANGE
    assert record["evidence_authority"] == tfc.EVIDENCE_AUTHORITY_PROVIDER_REFUSAL
    assert record["provider_launched"] is False
    assert record["candidate_bytes_preserved"] is True
    assert record["hold_count"] == 3
    assert record["attempt_count"] == 2
    assert record["avoided_provider_launches"] == 5
    # Counts are bounded and a bool is never a count.
    junk = tfc.disposition_telemetry(
        {}, hold_count=True, attempt_count=-4, avoided_provider_launches="9",
    )
    assert junk["hold_count"] == junk["attempt_count"] == 0
    assert junk["avoided_provider_launches"] == 0
    assert junk["action"] == tfc.ACTION_MANAGER_JUDGMENT_UNKNOWN
    assert junk["cause"] == tfc.CAUSE_NOT_ESTABLISHED


def test_no_sealed_or_intent_byte_reaches_the_typed_disposition():
    secret = "sk-live-AKIAIOSFODNN7EXAMPLE"
    verdict = tfc.failure_disposition_from_substatus(
        terminal_substatus="worker_failed",
        sealed_diagnostics=_sealed("quota_exhausted", message=secret, note=secret),
        refusal_kind=secret,
        reason=secret,
        manager_intent={"owner": "manager", "authenticated": True, "intent": secret},
    )
    assert secret not in json.dumps(verdict)
    assert verdict["cause"] == "provider_capacity"
    assert verdict["provider_code"] in {"", *tfc._SEALED_CODE_OWNER}


def test_the_legacy_failure_disposition_shape_is_unchanged_and_typed_on_top():
    legacy_keys = {
        "failure_class", "evidence", "provider_status", "provider_code", "envelope",
    }
    verdict = failure_disposition(refusal_kind="rate_limited")
    assert legacy_keys <= set(verdict)
    assert verdict["failure_class"] == "transient"
    assert verdict["evidence"] == "refusal_kind=rate_limited"
    # ... and the typed half agrees with it about the same event.
    assert verdict["cause"] == "provider_capacity"
    assert verdict["action"] == tfc.ACTION_CAPACITY_HOLD
    assert verdict["provider_launched"] is False


# NF-2026-00927: a rate_limit_event line is quota telemetry; only a refused status proves quota.
def _rate_limit_event(status: str, index: int = 0, **info: object) -> str:
    return json.dumps(
        {
            "type": "rate_limit_event",
            "rate_limit_info": {
                "status": status,
                "resetsAt": 1758625200 + index,
                "rateLimitType": "five_hour",
                **info,
            },
            "uuid": f"00000000-0000-4000-8000-{index:012d}",
            "session_id": "11111111-1111-4111-8111-111111111111",
        },
        separators=(",", ":"),
    )


def _rate_limit_stream(status: str = "allowed", count: int = 17, **info: object) -> str:
    return "".join(_rate_limit_event(status, index, **info) + "\n" for index in range(count))


_HEADROOM_LINES = {
    "allowed": _rate_limit_event("allowed"),
    "allowed_warning": _rate_limit_event("allowed_warning", utilization=0.91),
    "padded_mixed_case": _rate_limit_event(" Allowed "),
    "overage_disabled": _rate_limit_event(
        "allowed", overageStatus="rejected", overageDisabledReason="org_level_disabled",
        isUsingOverage=False,
    ),
    "flat_status": '{"type":"rate_limit_event","status":"allowed"}',
    "sse_framed": "data: " + _rate_limit_event("allowed"),
}
_UNPROVEN_HEADROOM_LINES = {
    "no_status": '{"type":"rate_limit_event","rate_limit_info":{"rateLimitType":"five_hour"}}',
    "unrecognised_status": _rate_limit_event("throttled"),
}
_GENUINE_RATE_LIMIT_TAILS = [
    "429 Too Many Requests: rate limit exceeded",
    "HTTP 429 Too Many Requests",
    "Error: quota exceeded for this billing period",
    '{"type":"error","status":429,"error":{"type":"rate_limit_error","message":"Slow down"}}',
    '{"type":"result","is_error":true,"api_error_status":429,"error":"rate_limit_error"}',
]
_LIVENESS_ERROR = "liveness_lost:heartbeat_lease_and_recovery_grace_exceeded:rc=None"


@pytest.mark.parametrize(
    ("stream", "log"), [("stdout_tail", "stdout_path"), ("stderr_tail", "stderr_path")],
)
def test_allowed_rate_limit_event_does_not_prove_quota(
    stream: str, log: str, tmp_path: Path,
) -> None:
    """17 allowed quota polls and no refusal: the timeout stays a timeout, never quota."""
    tail = _rate_limit_stream("allowed", 17)
    events = [json.loads(line) for line in tail.splitlines()]
    assert [event["type"] for event in events] == ["rate_limit_event"] * 17
    assert [event["rate_limit_info"]["status"] for event in events] == ["allowed"] * 17
    assert "rejected" not in tail and "denied" not in tail
    assert len(tail.encode("utf-8")) < MAX_TAIL_READ_BYTES

    classified = classify_terminal_failure(
        state="timed_out", exit_code=137, error=None, **{stream: tail},
    )
    path = tmp_path / "provider.log"
    path.write_text(tail, encoding="utf-8")
    authority = terminal_event_authority(
        state="timed_out", exit_code=137, error=None, **{log: path},
    )
    assert classified["failure_kind"] == authority["failure_kind"] == "timeout_stall"
    assert classified["diagnostic"] == "timeout_stall:unclassified:exit_code=137"
    assert authority["diagnostic"] == authority["error"] == classified["diagnostic"]


@pytest.mark.parametrize(
    ("state", "exit_code", "error", "extra", "kind", "code"),
    [
        ("timed_out", 137, None, "", "timeout_stall", "unclassified"),
        ("stalled", -9, None, "", "timeout_stall", "unclassified"),
        ("liveness_lost", -9, _LIVENESS_ERROR, "", "timeout_stall", "liveness_lost"),
        (
            "timed_out", 137, None, _BRIDGE_TIMEOUT_ENVELOPE + "\n",
            "timeout_stall", "provider_timeout",
        ),
        (
            "worker_failed", 1, _WORKER_FAILED_WRAPPER, _BRIDGE_TIMEOUT_ENVELOPE + "\n",
            "worker_failed", "provider_timeout",
        ),
        ("worker_failed", 1, _WORKER_FAILED_WRAPPER, "", "worker_failed", "unclassified"),
    ],
)
def test_allowed_rate_limit_event_does_not_prove_quota_or_mask_the_real_cause(
    state: str, exit_code: int, error: str | None, extra: str, kind: str, code: str,
) -> None:
    tail = _rate_limit_stream("allowed", 17) + extra
    result = classify_terminal_failure(
        state=state, exit_code=exit_code, error=error, stdout_tail=tail,
    )
    assert result["failure_kind"] == kind
    assert result["diagnostic"] == f"{kind}:{code}:exit_code={exit_code}"


def _route_circuit(tmp_path: Path, state: str, terminal: dict[str, object], count: int = 2):
    from datetime import datetime, timedelta, timezone

    from aiworkhub import workforce_catalog

    now = datetime.now(timezone.utc)
    observations = [
        {
            "adapter_id": "deepseek_vscode_lm",
            "model": "deepseek-v4-pro",
            "state": state,
            "error": terminal["error"],
            "finished_at": (now - timedelta(seconds=10 * (index + 1))).isoformat(),
        }
        for index in range(count)
    ]
    return workforce_catalog.route_circuit_for(
        tmp_path, "deepseek_vscode_lm", "deepseek-v4-pro", observations=observations,
    )


def test_allowed_rate_limit_event_does_not_prove_quota_to_route_health(tmp_path: Path) -> None:
    telemetry = _rate_limit_stream("allowed", 17)
    stalled_log = tmp_path / "stalled.log"
    stalled_log.write_text(telemetry, encoding="utf-8")
    timeout_log = tmp_path / "timeout.log"
    timeout_log.write_text(telemetry + _BRIDGE_TIMEOUT_ENVELOPE + "\n", encoding="utf-8")
    assert timeout_log.stat().st_size < MAX_TAIL_READ_BYTES

    stalled = terminal_event_authority(
        state="timed_out", exit_code=137, error=None, stdout_path=stalled_log,
    )
    timed_out = terminal_event_authority(
        state="worker_failed", exit_code=1, error=_WORKER_FAILED_WRAPPER, stdout_path=timeout_log,
    )
    crashed = terminal_event_authority(
        state="worker_failed", exit_code=1, error=_WORKER_FAILED_WRAPPER, stdout_path=stalled_log,
    )
    assert stalled["error"] == "timeout_stall:unclassified:exit_code=137"
    assert timed_out["error"] == "worker_failed:provider_timeout:exit_code=1"
    assert crashed["error"] == "worker_failed:unclassified:exit_code=1"

    stalled_circuit = _route_circuit(tmp_path, "timed_out", stalled)
    timeout_circuit = _route_circuit(tmp_path, "worker_failed", timed_out)
    crashed_circuit = _route_circuit(tmp_path, "worker_failed", crashed)
    assert (stalled_circuit["state"], stalled_circuit["failure_kind"]) == ("open", "transient")
    assert (timeout_circuit["state"], timeout_circuit["failure_kind"]) == ("open", "transient")
    assert (crashed_circuit["state"], crashed_circuit["failure_kind"]) == ("closed", "")

    for state, error in (("timed_out", None), ("worker_failed", _WORKER_FAILED_WRAPPER)):
        disposition = tfc.failure_disposition_from_paths(
            state=state, error=error, stdout_path=stalled_log,
        )
        assert disposition["cause"] != tfc.CAUSE_PROVIDER_CAPACITY
        assert disposition["action"] == tfc.ACTION_MANAGER_JUDGMENT_UNKNOWN
        assert disposition["provider_launched"] is False
        assert not tfc.same_route_retry_allowed(disposition=disposition, circuit_allows=True)
        assert not tfc.distinct_route_retry_allowed(disposition=disposition, attempts_made=1)


@pytest.mark.parametrize("status", ["rejected", "denied"])
@pytest.mark.parametrize("position", ["first", "last", "only"])
@pytest.mark.parametrize(
    ("state", "exit_code", "kind"),
    [("worker_failed", 1, "worker_failed"), ("timed_out", 137, "timeout_stall")],
)
def test_a_rejected_rate_limit_event_still_classifies_as_rate_limited(
    status: str, position: str, state: str, exit_code: int, kind: str,
) -> None:
    allowed = _rate_limit_stream("allowed", 16)
    refused = _rate_limit_event(status, 16) + "\n"
    tail = {"first": refused + allowed, "last": allowed + refused, "only": refused}[position]
    result = classify_terminal_failure(
        state=state, exit_code=exit_code, error=None, stdout_tail=tail,
    )
    assert result["diagnostic"] == f"{kind}:rate_limited:exit_code={exit_code}"


@pytest.mark.parametrize("line", list(_HEADROOM_LINES.values()), ids=list(_HEADROOM_LINES))
def test_a_rate_limit_event_that_reports_headroom_is_not_quota_evidence(line: str) -> None:
    result = classify_terminal_failure(
        state="worker_failed", exit_code=1, error=_WORKER_FAILED_WRAPPER, stdout_tail=line + "\n",
    )
    assert result["diagnostic"] == "worker_failed:unclassified:exit_code=1"


@pytest.mark.parametrize(
    "line", list(_UNPROVEN_HEADROOM_LINES.values()), ids=list(_UNPROVEN_HEADROOM_LINES),
)
def test_a_rate_limit_event_that_does_not_report_headroom_still_reads_as_rate_limited(
    line: str,
) -> None:
    result = classify_terminal_failure(
        state="worker_failed", exit_code=1, error=_WORKER_FAILED_WRAPPER, stdout_tail=line + "\n",
    )
    assert result["diagnostic"] == "worker_failed:rate_limited:exit_code=1"


@pytest.mark.parametrize("stream", _TAIL_STREAMS)
@pytest.mark.parametrize("tail", _GENUINE_RATE_LIMIT_TAILS)
def test_genuine_429_and_too_many_requests_still_classify_as_rate_limited(
    tail: str, stream: str,
) -> None:
    for telemetry in ("", _rate_limit_stream("allowed", 17)):
        result = classify_terminal_failure(
            state="worker_failed", exit_code=1, error=_WORKER_FAILED_WRAPPER,
            **{stream: telemetry + tail + "\n"},
        )
        assert result["diagnostic"] == "worker_failed:rate_limited:exit_code=1"


def test_a_named_http_429_refusal_keeps_its_status_beside_allowed_telemetry() -> None:
    result = classify_terminal_failure(
        state="worker_failed",
        exit_code=1,
        error="provider_refused_rate_limited_recoverable_after_reported_window:http_status=429",
        stdout_tail=_rate_limit_stream("allowed", 17),
    )
    assert result["diagnostic"] == "worker_failed:rate_limited:http_status=429:exit_code=1"


@pytest.mark.parametrize("payload", _SECRET_PAYLOADS)
@pytest.mark.parametrize("status", ["allowed", "rejected"])
def test_rate_limit_event_fields_never_reach_a_durable_diagnostic(
    status: str, payload: str, tmp_path: Path,
) -> None:
    tail = _rate_limit_stream(status, 3, overageDisabledReason=payload)
    path = tmp_path / "provider.log"
    path.write_text(tail, encoding="utf-8")
    classified = classify_terminal_failure(
        state="worker_failed", exit_code=1, error=None, stdout_tail=tail,
    )
    authority = terminal_event_authority(
        state="worker_failed", exit_code=1, error=None, stdout_path=path,
    )
    for text in (classified["diagnostic"], authority["diagnostic"], authority["error"]):
        assert payload not in text
        assert "hunter2plain" not in text and "SECRETKEYMATERIAL" not in text
        assert len(text) <= MAX_DIAGNOSTIC_CHARS
        assert _ALLOWLISTED_DIAGNOSTIC.match(text), text
        assert ("rate_limited" in text) is (status == "rejected")


# --------------------------------------------------------------------------- #
# NF-2026-01036 part A: the measured VS Code LM credit-limit refusal.
#
# The worker exited in 3 s with ``vscode_lm_request_failed:You've reached your
# monthly credit limit...`` and the terminal was filed worker_failed/unknown.
# The worker now emits a structured provider error read from the extension
# host's own response field; the launcher seals it, and the disposition is the
# provider's balance class, not ``unknown``.

_CREDIT_LIMIT_SENTENCE = (
    "You've reached your monthly credit limit. Please enable additional paid "
    "credits or wait until your credits reset on October 1, 2026 at 4:00 AM."
)


def _worker_terminal_stdout(tmp_path: Path, monkeypatch, capsys) -> Path:
    from aiworkhub import vscode_lm_worker

    sealed = vscode_lm_worker.provider_balance_error(_CREDIT_LIMIT_SENTENCE)
    assert sealed is not None

    def fail(_path):
        raise vscode_lm_worker.VscodeLmProviderRefusal(sealed)

    monkeypatch.setattr(vscode_lm_worker, "run", fail)
    capsys.readouterr()
    assert vscode_lm_worker.main(["--spec", str(tmp_path / "unused.json")]) == 1
    stdout = tmp_path / "stdout.jsonl"
    stdout.write_text(capsys.readouterr().out, encoding="utf-8")
    return stdout


def test_vscode_lm_credit_limit_is_sealed_and_classified_as_provider_balance(
    tmp_path, monkeypatch, capsys,
):
    from aiworkhub import process_launcher

    stdout = _worker_terminal_stdout(tmp_path, monkeypatch, capsys)
    failure = process_launcher._vscode_lm_balance_failure_from_output(stdout)

    assert failure is not None
    sealed = failure["provider_error"]
    assert sealed["owner"] == "provider"
    assert sealed["sealed"] is True
    assert sealed["code"] == "insufficient_balance"
    assert sealed["http_status"] == 402
    assert sealed["reset_at"] == "2026-10-01T16:00:00+00:00"
    assert failure["refusal_kind"] == "balance_exhausted"

    reason = failure["reason"]
    assert reason in _PROVIDER_REFUSAL_REASONS
    assert recognised_reason(reason) is not None

    disposition = tfc.failure_disposition_from_paths(
        state="worker_failed",
        error=reason,
        refusal_kind=failure["refusal_kind"],
        stdout_path=stdout,
    )
    assert disposition["failure_class"] == tfc.FAILURE_CLASS_CREDENTIAL
    assert disposition["failure_class"] != FAILURE_CLASS_UNKNOWN
    assert disposition["evidence"] == "refusal_kind=balance_exhausted"

    authority = terminal_event_authority(
        state="worker_failed",
        exit_code=1,
        error=reason,
        reason=recognised_reason(reason),
        stdout_path=stdout,
    )
    assert "provider_refused_balance_exhausted" in authority["error"]


@pytest.mark.parametrize(
    "lines",
    [
        # The pre-fix wrapper: prose inside ``error``, no structured object.
        [{"type": "result", "subtype": "error", "is_error": True,
          "error": f"vscode_lm_request_failed:{_CREDIT_LIMIT_SENTENCE}"}],
        # Model/assistant prose carrying the sentence and even a sealed-looking
        # object is not the worker's terminal envelope.
        [{"type": "assistant", "message": _CREDIT_LIMIT_SENTENCE,
          "provider_error": {"owner": "provider", "sealed": True,
                             "source": "vscode_lm_extension_response",
                             "code": "insufficient_balance"}}],
        # The right constant but a provider object the host did not source.
        [{"type": "result", "subtype": "error", "is_error": True,
          "error": "vscode_lm_provider_balance_exhausted",
          "provider_error": {"owner": "provider", "sealed": True,
                             "source": "model_text",
                             "code": "insufficient_balance"}}],
        # The right constant but an unsealed object.
        [{"type": "result", "subtype": "error", "is_error": True,
          "error": "vscode_lm_provider_balance_exhausted",
          "provider_error": {"owner": "provider", "sealed": "true",
                             "source": "vscode_lm_extension_response",
                             "code": "insufficient_balance"}}],
    ],
)
def test_worker_prose_cannot_forge_a_vscode_lm_balance_failure(tmp_path, lines):
    from aiworkhub import process_launcher

    stdout = tmp_path / "stdout.jsonl"
    stdout.write_text(
        _CREDIT_LIMIT_SENTENCE + "\n"
        + "\n".join(json.dumps(line) for line in lines) + "\n",
        encoding="utf-8",
    )
    assert process_launcher._vscode_lm_balance_failure_from_output(stdout) is None
    # Nor does the sentence as a tail place the card in the balance class.
    disposition = tfc.failure_disposition_from_paths(
        state="worker_failed", error=None, stdout_path=stdout,
    )
    assert disposition["evidence"] != "refusal_kind=balance_exhausted"


# --------------------------------------------------------------------------- #
# NF-2026-01360: a refused Claude auth relaunch writes a supervisor-shaped
# ``spawn_failed`` status whose ``error`` is the launcher-minted
# ``worker_prompt_not_delivered:<detail>``. The finalizer records
# ``supervisor_spawn_failure_cause(...) or "supervisor_spawn_failed"``, so a
# withheld cause erased the reason the relaunch was refused.


@pytest.mark.parametrize("refusal", [
    "worker_prompt_not_delivered:claude_auth_retry:prompt_sha256_mismatch",
    "worker_prompt_not_delivered:claude_auth_retry:relaunch_spec_mismatch",
    "worker_prompt_not_delivered:claude_auth_retry:relaunch_input_unreadable:FileNotFoundError",
])
def test_relaunch_prompt_refusal_keeps_its_launcher_minted_reason(refusal: str) -> None:
    status = {
        "state": "spawn_failed",
        "exit_code": 126,
        "spawn_phase": "worker_prompt_delivery",
        "error": refusal,
    }
    cause = tfc.supervisor_spawn_failure_cause("spawn_failed", status)
    assert cause == refusal
    assert (cause or "supervisor_spawn_failed") != "supervisor_spawn_failed"
    assert refusal.partition(":")[0] in tfc._LAUNCHER_MINTED_REASONS
    assert tfc.unclassified_reason_constants() == ()


@pytest.mark.parametrize("error", [
    "worker_prompt_not_delivered",
    "worker_prompt_not_delivered:Bearer abcd1234",
    "worker_prompt_not_delivered:api_key=sk-ABCDEFGHIJKLMNOP123456",
    "worker_prompt_not_delivered:a:b:c:d:e",
    "xworker_prompt_not_delivered:claude_auth_retry",
])
def test_relaunch_prompt_refusal_shape_stays_an_allowlist(error: str) -> None:
    assert tfc.supervisor_spawn_failure_cause("spawn_failed", {"error": error}) is None


_CLAUDE_CLI_ENOTFOUND_TAIL = (
    '{"type":"system","subtype":"api_retry","attempt":10,"max_retries":10,"error_status":null,"error":"unknown"}\n'
    '{"type":"result","subtype":"success","is_error":true,"terminal_reason":"api_error","result":"API Error: Can\'t reach the API server — check your internet or DNS (ENOTFOUND)"}\n'
)


def test_claude_cli_enotfound_api_error_tail_disposes_transient_provider_unreachable() -> None:
    verdict = failure_disposition(
        reason="worker_failed",
        terminal_state="worker_failed",
        stdout_tail=_CLAUDE_CLI_ENOTFOUND_TAIL,
    )
    assert verdict["failure_class"] == FAILURE_CLASS_TRANSIENT
    assert verdict["provider_code"] == "provider_unreachable"
    assert verdict["evidence"] == "provider_code=provider_unreachable"
    assert verdict["cause"] == tfc.CAUSE_PROVIDER_TRANSIENT
    assert verdict["action"] == tfc.ACTION_ROUTE_RETRY
    assert verdict["retry_scope"] == tfc.RETRY_SCOPE_DISTINCT_ROUTE
    assert verdict["retry_scope"] != "none"
    assert verdict["provider_launched"] is True
    classified = classify_terminal_failure(
        state="worker_failed",
        exit_code=1,
        error=_WORKER_FAILED_WRAPPER,
        stdout_tail=_CLAUDE_CLI_ENOTFOUND_TAIL,
    )
    assert classified["diagnostic"] == "worker_failed:runtime_error:exit_code=1"


@pytest.mark.parametrize("result_text", [
    "API Error: Can't reach the API server — check your internet or DNS (ENOTFOUND)",
    "API Error: request failed with EAI_AGAIN while resolving api.anthropic.com",
    "API Error: socket hang up (ECONNRESET)",
    "API Error: connect ECONNREFUSED 127.0.0.1:443",
    "API Error: connect ETIMEDOUT 10.0.0.1:443",
    "API Error: Can't reach the API server",
    "API Error: Unable to connect to API (ConnectionRefused)",
])
def test_result_api_error_network_reachability_tokens_classify_transient(
    result_text: str,
) -> None:
    tail = json.dumps({
        "type": "result",
        "subtype": "success",
        "is_error": True,
        "terminal_reason": "api_error",
        "result": result_text,
    }) + "\n"
    verdict = failure_disposition(
        reason="worker_failed",
        terminal_state="worker_failed",
        stdout_tail=tail,
    )
    assert verdict["failure_class"] == FAILURE_CLASS_TRANSIENT
    assert verdict["provider_code"] == "provider_unreachable"
    assert verdict["evidence"] == "provider_code=provider_unreachable"
    assert verdict["action"] == tfc.ACTION_ROUTE_RETRY
    assert verdict["retry_scope"] != "none"


@pytest.mark.parametrize("tail", [
    json.dumps({
        "type": "assistant",
        "message": {
            "content": [{
                "type": "text",
                "text": "API Error: Can't reach the API server — check your internet or DNS (ENOTFOUND)",
            }],
        },
        "result": "API Error: Can't reach the API server — check your internet or DNS (ENOTFOUND)",
    }) + "\n",
    (
        json.dumps({
            "type": "assistant",
            "message": "API Error: Can't reach the API server — check your internet or DNS (ENOTFOUND)",
        })
        + "\n"
        + json.dumps({
            "type": "result",
            "subtype": "success",
            "is_error": True,
            "terminal_reason": "api_error",
            "result": "Execution failed",
        })
        + "\n"
    ),
])
def test_assistant_prose_enotfound_sentence_does_not_classify_transient(
    tail: str,
) -> None:
    verdict = failure_disposition(
        reason="worker_failed",
        terminal_state="worker_failed",
        stdout_tail=tail,
    )
    assert verdict["failure_class"] == FAILURE_CLASS_UNKNOWN
    assert verdict["provider_code"] == ""
    assert verdict["provider_launched"] is False


@pytest.mark.parametrize("result_text", [
    "API Error: 400 invalid_request_error: messages.0.content: Field required",
    "API Error: 400 {\"type\":\"error\",\"error\":{\"type\":\"invalid_request_error\",\"message\":\"bad request\"}}",
    "API Error: variable ENOTFOUND_COUNT was not defined",
    "Can't reach the API server — check your internet or DNS (ENOTFOUND)",
])
def test_result_api_error_content_error_stays_unknown(
    result_text: str,
) -> None:
    tail = json.dumps({
        "type": "result",
        "subtype": "success",
        "is_error": True,
        "terminal_reason": "api_error",
        "result": result_text,
    }) + "\n"
    verdict = failure_disposition(
        reason="worker_failed",
        terminal_state="worker_failed",
        stdout_tail=tail,
    )
    assert verdict["failure_class"] == FAILURE_CLASS_UNKNOWN
    assert verdict["provider_code"] == ""
    assert verdict["retry_scope"] == "none"


# NF-2026-00427: a structured network transport code, with no model or tool turn
# and no edit before it, is provider infrastructure, not candidate failure.
_TRANSPORT_CODES = ("ETIMEDOUT", "ENETUNREACH", "ECONNRESET", "ECONNREFUSED", "EAI_AGAIN")
_SYSTEM_INIT_LINE = '{"type":"system","subtype":"init","mcp_servers":[]}\n'


def _transport_error_tail(shape: str, code: str) -> str:
    if shape == "error_event":
        event = {"type": "error", "error": {"code": code, "message": f"connect {code}"}}
    elif shape == "error_string":
        event = {"type": "error", "error": code}
    elif shape == "turn_failed":
        event = {"type": "turn.failed", "error": {"code": code}}
    else:
        event = {
            "type": "result", "subtype": "error", "is_error": True,
            "terminal_reason": "api_error", "error": {"code": code},
        }
    return _SYSTEM_INIT_LINE + json.dumps(event) + "\n"


def _assistant_turn_line(tool_name: str | None) -> str:
    block = (
        {"type": "tool_use", "id": "t1", "name": tool_name, "input": {}}
        if tool_name else {"type": "text", "text": "working"}
    )
    return json.dumps({"type": "assistant", "message": {"content": [block]}}) + "\n"


def _worker_failed_disposition(tail: str) -> dict:
    return failure_disposition(
        reason="worker_failed", terminal_state="worker_failed", stdout_tail=tail,
    )


def test_transport_code_vocabulary_has_a_single_owner() -> None:
    assert set(_TRANSPORT_CODES) <= set(tfc._NETWORK_TRANSPORT_CODES)
    for code in tfc._NETWORK_TRANSPORT_CODES:
        assert tfc._PROVIDER_UNREACHABLE_RESULT_RE.search(f"API Error: connect {code}")


@pytest.mark.parametrize("shape", ["error_event", "error_string", "turn_failed", "result_error"])
@pytest.mark.parametrize("code", _TRANSPORT_CODES)
def test_structured_transport_code_without_turn_is_retryable_provider_unreachable(
    code: str, shape: str,
) -> None:
    tail = _transport_error_tail(shape, code)
    verdict = _worker_failed_disposition(tail)
    assert verdict["failure_class"] == FAILURE_CLASS_TRANSIENT
    assert verdict["provider_code"] == "provider_unreachable"
    assert verdict["evidence"] == "provider_code=provider_unreachable"
    assert verdict["cause"] == tfc.CAUSE_PROVIDER_TRANSIENT
    assert verdict["action"] == tfc.ACTION_ROUTE_RETRY
    assert verdict["retry_scope"] != "none"
    classified = classify_terminal_failure(
        state="worker_failed", exit_code=1, error=_WORKER_FAILED_WRAPPER, stdout_tail=tail,
    )
    assert classified["failure_kind"] == "worker_failed"


@pytest.mark.parametrize("code", _TRANSPORT_CODES)
def test_transport_code_only_in_assistant_prose_keeps_its_classification(code: str) -> None:
    tails = (
        # In a text block, and in the assistant event's own ``error`` field.
        json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": f"connect {code}"}]}})
        + "\n",
        json.dumps({"type": "assistant", "error": {"code": code}, "message": f"connect {code}"}) + "\n",
        # In the free-text message of a provider error: prose, not the structured field.
        _SYSTEM_INIT_LINE + json.dumps({"type": "error", "message": f"connect {code}"}) + "\n",
    )
    for tail in tails:
        verdict = _worker_failed_disposition(tail)
        assert verdict["failure_class"] == FAILURE_CLASS_UNKNOWN
        assert verdict["provider_code"] == ""


@pytest.mark.parametrize("tool_name", [None, "Read", "Edit", "mcp__aiworkhub_worker_ai_tools__aiworkhub_worker_semantic_edit_apply"])
@pytest.mark.parametrize("code", _TRANSPORT_CODES)
def test_transport_code_after_a_provider_turn_or_edit_keeps_its_classification(
    code: str, tool_name: str | None,
) -> None:
    tail = _SYSTEM_INIT_LINE + _assistant_turn_line(tool_name) + json.dumps(
        {"type": "error", "error": {"code": code}},
    ) + "\n"
    verdict = _worker_failed_disposition(tail)
    assert verdict["failure_class"] == FAILURE_CLASS_UNKNOWN
    assert verdict["provider_code"] == ""
    assert verdict["retry_scope"] == "none"
