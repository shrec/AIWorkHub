#!/usr/bin/env python3
"""Manager-side semantic edit: replace one verified line range, nothing else.

The manager MCP surface has no semantic-edit tool -- ``semantic_edit_prepare``
and ``semantic_edit_apply`` exist only for workers -- so manager corrections
were being made by whole-string rewrites with no hash binding at all. The one
instrument that makes a small edit verifiable was locked to one caller, and the
role whose charter is "small precise corrections" was the role without it.

This is that instrument, over the same shared applier the worker session uses.
It cannot regenerate a file: it replaces exactly the line range named, refuses
if the file or the fragment moved since it was read, and prints a receipt of
what it exposed and what it emitted.

    python3 scripts/manager_semantic_edit.py --path src/x.py --start 10 --end 14 <<'NEW'
    replacement lines
    NEW

A NEW file is made the same way, never by overwriting (NF-2026-01928):

    python3 scripts/manager_semantic_edit.py --create --path tests/test_new.py < content.py

Read the range first (``sed -n '10,14p'``, or a Source Graph body slice) so the
replacement is written against bytes that were actually seen.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

_SRC = Path(__file__).resolve().parents[1] / "src"
if _SRC.is_dir() and str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import manager_config_edit, semantic_edit, semantic_edit_applier  # noqa: E402


def _refuse_invalid_config(
    root: Path, relative: str, error: str, *, preimage: bytes | None
) -> int:
    """NF-2026-02534: undo an edit its config loader rejects, then refuse it.

    ``preimage`` is the file's bytes before the edit; ``None`` means the edit
    created the file, so rolling back removes it.
    """

    refusal: dict[str, object] = {
        "ok": False,
        "reason": manager_config_edit.refusal_reason(relative, error),
        "path": relative,
        "rolled_back": True,
    }
    try:
        if preimage is None:
            manager_config_edit.remove_created(root, relative)
        else:
            manager_config_edit.restore_preimage(root, relative, preimage)
    except (OSError, semantic_edit.SemanticEditError) as exc:
        refusal["rolled_back"] = False
        refusal["restore_error"] = str(exc)[:160]
    print(json.dumps(refusal), file=sys.stderr)
    return 1


def _create(root: Path, path: str, new_file: str | None) -> int:
    """NF-2026-01928: create one NEW file with exactly the given bytes.

    Content is decoded as strict UTF-8 and written with no newline
    translation, so the file is byte-exact with stdin (or ``--new-file``).
    The shared :func:`semantic_edit_applier.create_new_file` refuses an
    existing path, an absolute or ``..`` path and a symlink/junction parent.
    """

    try:
        raw = Path(new_file).read_bytes() if new_file else sys.stdin.buffer.read()
        content = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        print(json.dumps({
            "ok": False,
            "error": "replacement_not_utf8",
            "reason": f"replacement_not_utf8:{exc}",
        }), file=sys.stderr)
        return 1
    except OSError as exc:
        print(json.dumps({"ok": False, "reason": f"semantic_edit_content_unreadable:{exc}"}),
              file=sys.stderr)
        return 1
    try:
        relative = semantic_edit.normalize_relative_path(path)
        _text, metrics = semantic_edit_applier.create_new_file(
            root, relative, content, allowed_writes=[relative]
        )
    except (OSError, semantic_edit.SemanticEditError) as exc:
        print(json.dumps({"ok": False, "reason": str(exc), **getattr(exc, "detail", {})}),
              file=sys.stderr)
        return 1
    if manager_config_edit.is_editable_config(relative):
        error = manager_config_edit.validate_config(root, relative)
        if error:
            return _refuse_invalid_config(root, relative, error, preimage=None)
    receipt = {
        "ok": True,
        "schema_id": "aiworkhub.manager_semantic_edit_receipt.v1",
        "path": relative,
        "start_line": 0,
        "end_line": 0,
        "before_sha256": "",
        "after_sha256": hashlib.sha256(raw).hexdigest(),
        **{k: v for k, v in metrics.items() if isinstance(v, (int, float, bool, str))},
    }
    print(json.dumps(receipt, sort_keys=True))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="manager-semantic-edit",
        description="Replace one hash-verified line range; never rewrite a file.",
    )
    parser.add_argument("--repo", default=None, help="repository root (default: cwd)")
    parser.add_argument("--path", required=True, help="repo-relative file path")
    parser.add_argument("--start", type=int, default=None, help="first line, 1-based")
    parser.add_argument("--end", type=int, default=None, help="last line, inclusive")
    parser.add_argument(
        "--create",
        action="store_true",
        default=False,
        help="create --path as a NEW file holding exactly the given content; "
        "refused if anything exists there (no --start/--end/anchors)",
    )
    parser.add_argument(
        "--new-file",
        default=None,
        help="file holding the replacement text (default: read stdin)",
    )
    parser.add_argument(
        "--allow-escape-level-change",
        action="store_true",
        default=False,
        help="allow an intended backslash escape-level change in the replacement",
    )
    parser.add_argument(
        "--expected-first-line",
        default=None,
        help="anchor: expected content of the first line of the range",
    )
    parser.add_argument(
        "--expected-last-line",
        default=None,
        help="anchor: expected content of the last line of the range",
    )
    args = parser.parse_args(argv)
    range_args = (args.start, args.end, args.expected_first_line, args.expected_last_line)
    if args.create and any(value is not None for value in range_args):
        parser.error("--create takes no --start/--end/--expected-* arguments")
    if not args.create and (args.start is None or args.end is None):
        parser.error("--start and --end are required unless --create is given")

    root = Path(args.repo).resolve() if args.repo else Path.cwd().resolve()
    if args.create:
        return _create(root, args.path, args.new_file)
    if args.new_file:
        new = Path(args.new_file).read_text(encoding="utf-8")
    else:
        # NF-2026-01121: text-mode stdin decodes with the locale code page
        # (cp1251 here), turning UTF-8 such as "—" into mojibake that was
        # then written as UTF-8 under an ok receipt. Decode the bytes strictly.
        try:
            raw = sys.stdin.buffer.read().decode("utf-8")
        except UnicodeDecodeError as exc:
            print(json.dumps({
                "ok": False,
                "error": "replacement_not_utf8",
                "reason": f"replacement_not_utf8:{exc}",
            }), file=sys.stderr)
            return 1
        # The universal-newline translation text-mode stdin used to apply.
        new = raw.replace("\r\n", "\n").replace("\r", "\n")

    try:
        with semantic_edit.escape_level_change_allowed(args.allow_escape_level_change):
            target = semantic_edit.prepare_line_target(
                root,
                path=args.path,
                start_line=args.start,
                end_line=args.end,
                allowed_writes=[args.path],
                expected_first_line=args.expected_first_line,
                expected_last_line=args.expected_last_line,
            )
            preimage = semantic_edit.resolve_existing_file(root, target.path).read_bytes()
            preimage_sha256 = hashlib.sha256(preimage).hexdigest()
            next_text, metrics = semantic_edit_applier.replace_prepared_range(
                root, target, new, allowed_writes=[args.path]
            )
    except (OSError, semantic_edit.SemanticEditError) as exc:
        print(json.dumps({"ok": False, "reason": str(exc), **getattr(exc, "detail", {})}), file=sys.stderr)
        return 1
    if manager_config_edit.is_editable_config(target.path):
        error = manager_config_edit.validate_config(root, target.path)
        if error:
            return _refuse_invalid_config(root, target.path, error, preimage=preimage)

    receipt = {
        "ok": True,
        "schema_id": "aiworkhub.manager_semantic_edit_receipt.v1",
        "path": target.path,
        "start_line": target.start_line,
        "end_line": target.end_line,
        # NF-2026-02092: the bytes the apply read and replaced, not the ones
        # prepare saw; the prepared hash is reported only when it differs.
        "before_sha256": preimage_sha256,
        "old_region_bytes": len(target.fragment.encode("utf-8", "surrogateescape")),
        "replacement_bytes": len(new.encode("utf-8", "surrogateescape")),
        "file_bytes": len(next_text.encode("utf-8", "surrogateescape")),
        **{k: v for k, v in metrics.items() if isinstance(v, (int, float, bool, str))},
    }
    if preimage_sha256 != target.current_sha256:
        receipt["prepared_sha256"] = target.current_sha256
        receipt["rebased"] = True
    if target.anchor_relocated_from is not None:
        receipt["anchor_relocated_from"] = {
            "start_line": target.anchor_relocated_from[0],
            "end_line": target.anchor_relocated_from[1],
        }
    print(json.dumps(receipt, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
