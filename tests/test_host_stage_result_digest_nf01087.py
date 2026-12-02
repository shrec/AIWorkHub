"""NF-2026-01087: a persisted host-stage result is keyed on the stage implementation digest."""

from __future__ import annotations

import pytest

from aiworkhub import host_validation_stage as hvs


# NF-2026-01129: a final result also carries the canonical base digest it ran on.
BASE = "b" * 64


def _stamped(state: str) -> dict:
    return {"state": state, hvs.DIGEST_FIELD: hvs.implementation_digest(), hvs.BASE_DIGEST_FIELD: BASE}


@pytest.mark.parametrize("stamp", ["0" * 64, "", None, 7])
def test_a_failed_result_stamped_by_another_implementation_is_not_final(stamp):
    result = {**_stamped("failed"), hvs.DIGEST_FIELD: stamp}
    assert hvs._result_is_final(result, BASE) is False


def test_a_failed_result_without_a_stamp_is_not_final():
    assert hvs._result_is_final({"state": "failed"}, BASE) is False


def test_a_failed_result_stamped_by_this_implementation_is_final():
    assert hvs._result_is_final(_stamped("failed"), BASE) is True


def test_a_passed_result_stamped_by_this_implementation_is_final():
    assert hvs._result_is_final(_stamped("passed"), BASE) is True


def test_a_transient_error_is_never_final():
    assert hvs._result_is_final(_stamped("error"), BASE) is False


def test_an_absent_result_is_not_final():
    assert hvs._result_is_final(None, BASE) is False


def test_the_implementation_digest_is_a_stable_sha256_hex():
    digest = hvs.implementation_digest()
    assert digest == hvs.implementation_digest()
    assert len(digest) == 64
    assert set(digest) <= set("0123456789abcdef")


def test_archive_keeps_the_stale_bytes(tmp_path):
    payload = b'{"state": "failed"}'
    (tmp_path / hvs.RESULT_FILE).write_bytes(payload)

    archived = hvs._archive_superseded_result(tmp_path)

    assert archived is not None
    assert archived.name.startswith("result.superseded.")
    assert archived.name.endswith(".json")
    assert archived.read_bytes() == payload
    assert not (tmp_path / hvs.RESULT_FILE).exists()


def test_archive_without_a_result_is_a_noop(tmp_path):
    assert hvs._archive_superseded_result(tmp_path) is None
    assert list(tmp_path.iterdir()) == []


def test_archive_names_do_not_collide(tmp_path):
    archived = []
    for index in range(3):
        (tmp_path / hvs.RESULT_FILE).write_text(str(index), encoding="utf-8")
        archived.append(hvs._archive_superseded_result(tmp_path))

    assert len({path.name for path in archived}) == 3
    assert sorted(path.read_text(encoding="utf-8") for path in archived) == ["0", "1", "2"]
