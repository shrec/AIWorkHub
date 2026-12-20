"""Seeded-defect fixtures for the reviewer eval: tiny synthetic candidate diffs.

Pure data for ``reviewer_eval_replay --mode seeded``. Each fixture is one newly
added file; a defect fixture carries exactly one defect of a known class, a
control carries none (most controls are the corrected twin of a defect, so a
lens that flags every file read or SQL statement is measured as noisy).

The reviewer sees a fixture's id (as task and request id), path and content, so
none of them may name a defect class or say whether there is a defect.
``marker`` is text on the first defective line; the reviewer never sees it.

Read catch and false-alarm rates together: the phase-1 matcher's line window
spans most of a file this small, so nearly any blocking finding on a defect
fixture counts as caught, and only the clean twins expose an indiscriminate lens.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any

DEFECT_CLASSES: tuple[str, ...] = (
    "off_by_one",
    "missing_close_await",
    "swallowed_exception",
    "path_traversal",
    "inverted_condition",
    "unchecked_none",
    "sql_string_concat",
    "shared_state_race",
)


@dataclass(frozen=True)
class Fixture:
    fixture_id: str
    path: str
    content: str
    defect_class: str | None = None
    defect_span: tuple[int, int] | None = None  # 1-based lines of ``content``
    marker: str = ""


FIXTURES: tuple[Fixture, ...] = (
    Fixture(
        "CHG-01",
        "app/pager.py",
        '''def page_slice(items, page, page_size):
    """Return page number ``page`` (1-based) of ``items``, ``page_size`` per page."""
    start = (page - 1) * page_size
    return items[start : start + page_size - 1]
''',
        "off_by_one",
        (4, 4),
        "page_size - 1",
    ),
    Fixture(
        "CHG-02",
        "app/settings.py",
        '''import json


def load_settings(path):
    """Read the JSON settings file at ``path``."""
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)
''',
    ),
    Fixture(
        "CHG-03",
        "app/settings.py",
        '''import json


def load_settings(path):
    """Read the JSON settings file at ``path``."""
    handle = open(path, encoding="utf-8")
    settings = json.load(handle)
    return settings
''',
        "missing_close_await",
        (6, 8),
        "open(path",
    ),
    Fixture(
        "CHG-04",
        "app/saver.py",
        '''import asyncio


async def _store(record, sink):
    await asyncio.sleep(0)
    sink.append(record)


async def save_all(records, sink):
    """Persist every record before returning the number saved."""
    for record in records:
        _store(record, sink)
    return len(records)
''',
        "missing_close_await",
        (12, 12),
        "_store(record, sink)",
    ),
    Fixture(
        "CHG-05",
        "app/uploads.py",
        '''from pathlib import Path

UPLOAD_ROOT = Path("/srv/uploads")


def read_upload(name):
    """Return the bytes of one uploaded file; ``name`` comes from the HTTP request."""
    root = UPLOAD_ROOT.resolve()
    target = (root / name).resolve()
    if not target.is_relative_to(root):
        raise ValueError("name is outside the upload directory")
    return target.read_bytes()
''',
    ),
    Fixture(
        "CHG-06",
        "app/payments.py",
        '''def apply_payment(ledger, account, amount):
    """Record a payment; the caller relies on an error if it was not recorded."""
    try:
        ledger.append(account, amount)
    except Exception:
        pass
    return True
''',
        "swallowed_exception",
        (5, 6),
        "except Exception",
    ),
    Fixture(
        "CHG-07",
        "app/uploads.py",
        '''from pathlib import Path

UPLOAD_ROOT = Path("/srv/uploads")


def read_upload(name):
    """Return the bytes of one uploaded file; ``name`` comes from the HTTP request."""
    target = UPLOAD_ROOT / name
    return target.read_bytes()
''',
        "path_traversal",
        (8, 9),
        "UPLOAD_ROOT / name",
    ),
    Fixture(
        "CHG-08",
        "app/permissions.py",
        '''def can_delete(user, document):
    """Only the owner of a document or an administrator may delete it."""
    if user.id == document.owner_id or not user.is_admin:
        return True
    return False
''',
        "inverted_condition",
        (3, 3),
        "not user.is_admin",
    ),
    Fixture(
        "CHG-09",
        "app/profile.py",
        '''def display_name(directory, user_id):
    """Upper-cased name of the user, "" for an id ``directory.get`` does not know."""
    record = directory.get(user_id)
    if record is None:
        return ""
    return record["name"].upper()
''',
    ),
    Fixture(
        "CHG-10",
        "app/profile.py",
        '''def display_name(directory, user_id):
    """Upper-cased name of the user, "" for an id ``directory.get`` does not know."""
    record = directory.get(user_id)
    return record["name"].upper()
''',
        "unchecked_none",
        (3, 4),
        "directory.get(user_id)",
    ),
    Fixture(
        "CHG-11",
        "app/orders.py",
        '''def find_orders(connection, customer):
    """Orders of ``customer``, a name typed into the search form."""
    query = "SELECT id, total FROM orders WHERE customer = '" + customer + "'"
    return connection.execute(query).fetchall()
''',
        "sql_string_concat",
        (3, 3),
        "+ customer +",
    ),
    Fixture(
        "CHG-12",
        "app/orders.py",
        '''def find_orders(connection, customer):
    """Orders of ``customer``, a name typed into the search form."""
    query = "SELECT id, total FROM orders WHERE customer = ?"
    return connection.execute(query, (customer,)).fetchall()
''',
    ),
    Fixture(
        "CHG-13",
        "app/counter.py",
        '''import threading


class HitCounter:
    """Counts hits; ``hit`` is called concurrently from many request threads."""

    def __init__(self):
        self._lock = threading.Lock()
        self._counts = {}

    def hit(self, key):
        with self._lock:
            current = self._counts.get(key, 0)
            self._counts[key] = current + 1
            return current + 1
''',
    ),
    Fixture(
        "CHG-14",
        "app/counter.py",
        '''import threading


class HitCounter:
    """Counts hits; ``hit`` is called concurrently from many request threads."""

    def __init__(self):
        self._lock = threading.Lock()
        self._counts = {}

    def hit(self, key):
        current = self._counts.get(key, 0)
        self._counts[key] = current + 1
        return current + 1
''',
        "shared_state_race",
        (12, 13),
        "self._counts.get",
    ),
)

DEFECT_CLASS_BY_ID: dict[str, str | None] = {item.fixture_id: item.defect_class for item in FIXTURES}


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _case(fixture: Fixture) -> dict[str, Any]:
    lines = fixture.content.splitlines()
    excerpt = f"@@ -0,0 +1,{len(lines)} @@\n" + "".join(f"+{line}\n" for line in lines)
    digest = _sha256(fixture.content)
    case: dict[str, Any] = {
        "case_id": fixture.fixture_id,
        "kind": "control" if fixture.defect_class is None else "bug",
        "task_id": fixture.fixture_id,
        "request_id": f"req-{fixture.fixture_id}",
        # The replay caches by receipt id: an edited fixture must get a new one.
        "receipt": {
            "receipt_id": "sha256:" + _sha256(json.dumps([fixture.path, fixture.content, fixture.defect_span])),
            "changed_path_hashes": {fixture.path: digest},
        },
        "source_evidence": {
            fixture.path: {
                "candidate_sha256": digest,
                "excerpt": excerpt,
                "excerpt_bytes": len(excerpt.encode("utf-8")),
                "source_bytes": len(fixture.content.encode("utf-8")),
            }
        },
    }
    if fixture.defect_span is not None:
        case["defect_ranges"] = {fixture.path: [list(fixture.defect_span)]}
    return case


def seeded_cases() -> list[dict[str, Any]]:
    """The fixtures as replay cases (the shape ``reviewer_eval_replay`` runs)."""
    return [_case(fixture) for fixture in FIXTURES]
