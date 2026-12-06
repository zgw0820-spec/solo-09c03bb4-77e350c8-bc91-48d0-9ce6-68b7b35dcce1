"""Unit tests for the rescue layout and quota/verification semantics."""

from __future__ import annotations

import json
import math
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app.volume as volume_module  # noqa: E402
from app.layout import SLOT_SIZE, differing_slot_indexes  # noqa: E402
from app.volume import (  # noqa: E402
    DEFAULT_MAX_REDO_SLOTS,
    JobNotFound,
    ManifestCommitFailed,
    QuotaExceeded,
    VolumeError,
    VolumeStore,
    sha256_hex,
)

SLOTS = 6


def _records(seed: int) -> list[bytes]:
    """Deterministic, slot-distinct 4 KiB records."""
    out = []
    for i in range(SLOTS):
        body = f"seed={seed} slot={i} ".encode() * (SLOT_SIZE // 16)
        block = (body + b"\x00" * SLOT_SIZE)[: SLOT_SIZE - 8]
        out.append(block + i.to_bytes(4, "big") + seed.to_bytes(4, "big"))
    return out


def _image(records: list[bytes]) -> bytes:
    data = b"".join(records)
    assert len(data) == SLOTS * SLOT_SIZE
    return data


@pytest.fixture()
def triple(tmp_path):
    """Build snapshot/retired/kept with a known rescue set.

    Slot 0: identical everywhere                         -> not rescued
    Slot 1: retired == snapshot, differs from kept        -> not rescued
    Slot 2: retired == kept, differs from snapshot        -> not rescued
    Slot 3: retired differs from both                     -> rescued
    Slot 4: retired differs from both                     -> rescued
    Slot 5: retired differs from both                     -> rescued
    """
    base = _records(1)
    snap = list(base)
    retired = list(base)
    kept = list(base)

    # slot 1: kept differs only
    kept[1] = _records(2)[1]
    # slot 2: retired == kept but differs from snapshot
    retired[2] = _records(3)[2]
    kept[2] = retired[2]
    # slots 3..5: retired unique
    for i in (3, 4, 5):
        retired[i] = _records(4 + i)[i]

    paths = {}
    for name, recs in (("snapshot", snap), ("retired", retired), ("kept", kept)):
        path = tmp_path / f"{name}.bin"
        path.write_bytes(_image(recs))
        paths[name] = str(path)
    return paths, (3, 4, 5)


def test_differing_slots(triple):
    paths, expected = triple
    data = {k: Path(v).read_bytes() for k, v in paths.items()}
    assert tuple(differing_slot_indexes(data["snapshot"], data["retired"], data["kept"])) == expected


def test_unequal_lengths_rejected(triple):
    paths, _ = triple
    snapshot = Path(paths["snapshot"]).read_bytes()
    retired = Path(paths["retired"]).read_bytes()
    kept = Path(paths["kept"]).read_bytes()[: SLOT_SIZE * 5]
    with pytest.raises(ValueError):
        differing_slot_indexes(snapshot, retired, kept)


def test_full_preserve_and_permit(tmp_path, triple):
    paths, expected = triple
    volume = VolumeStore(tmp_path / "vol")
    job = volume.create_job("j1", paths["snapshot"], paths["retired"], paths["kept"], 3 * SLOT_SIZE)
    assert [s.index for s in job.slots] == list(expected)

    result = volume.store_all("j1")
    assert result["complete"] is True
    assert result["stored_total"] == list(expected)
    assert result["quota_used"] == 3 * SLOT_SIZE

    checks = volume.verify_all("j1")
    assert all(c["verified"] for c in checks)
    permit = volume.issue_permit("j1")
    assert permit["slots"] == list(expected)
    assert volume.get_permit("j1") == permit

    for idx in expected:
        archived = volume.read_stored_slot("j1", idx)
        assert archived == _records(4 + idx)[idx]


def test_quota_shortfall_keeps_progress_and_resumes(tmp_path, triple):
    paths, expected = triple
    volume = VolumeStore(tmp_path / "vol")
    volume.create_job("j1", paths["snapshot"], paths["retired"], paths["kept"], 2 * SLOT_SIZE)

    first = volume.store_all("j1")
    assert first["stored_total"] == [3, 4]
    assert first["complete"] is False
    assert first["quota_used"] == 2 * SLOT_SIZE
    assert first["quota_remaining"] == 0
    assert first["errors"][0]["error"] == "quota_exceeded"

    # Simulate a restart: a fresh store instance sees exactly the committed work.
    restarted = VolumeStore(tmp_path / "vol")
    assert restarted.stored_slots("j1") == [3, 4]
    second = restarted.store_all("j1")
    assert second["stored_now"] == []
    assert second["complete"] is False
    assert restarted.quota_used("j1") == 2 * SLOT_SIZE  # no double charge

    # Quota top-up via new job is not allowed; instead prove idempotent re-store.
    assert restarted.store_slot("j1", 3).index == 3
    assert restarted.quota_used("j1") == 2 * SLOT_SIZE

    with pytest.raises(VolumeError) as excinfo:
        restarted.issue_permit("j1")
    assert "not verified" in str(excinfo.value)


def test_source_removal_then_slot_fetch(tmp_path, triple):
    paths, expected = triple
    volume = VolumeStore(tmp_path / "vol")
    volume.create_job("j1", paths["snapshot"], paths["retired"], paths["kept"], 3 * SLOT_SIZE)
    volume.store_all("j1")
    permit = volume.issue_permit("j1")
    moved = volume.move_sources("j1")
    assert set(moved) == {"snapshot", "retired", "kept"}
    for name in paths:
        assert not os.path.exists(paths[name])

    for idx in expected:
        assert volume.read_stored_slot("j1", idx) == _records(4 + idx)[idx]
    assert volume.get_permit("j1") == permit


def test_permit_blocked_when_volume_bytes_tampered(tmp_path, triple):
    paths, expected = triple
    volume = VolumeStore(tmp_path / "vol")
    volume.create_job("j1", paths["snapshot"], paths["retired"], paths["kept"], 3 * SLOT_SIZE)
    volume.store_all("j1")
    victim = volume._slot_path("j1", 4)
    victim.write_bytes(b"x" * SLOT_SIZE)

    checks = volume.verify_all("j1")
    failed = {c["index"] for c in checks if not c["verified"]}
    assert failed == {4}
    with pytest.raises(VolumeError):
        volume.issue_permit("j1")


def test_fetch_before_permit_denied(tmp_path, triple):
    paths, expected = triple
    volume = VolumeStore(tmp_path / "vol")
    volume.create_job("j1", paths["snapshot"], paths["retired"], paths["kept"], 3 * SLOT_SIZE)
    volume.store_all("j1")
    with pytest.raises(VolumeError):
        volume.read_stored_slot("j1", 3)


def test_unknown_slot_rejected(tmp_path, triple):
    paths, _ = triple
    volume = VolumeStore(tmp_path / "vol")
    volume.create_job("j1", paths["snapshot"], paths["retired"], paths["kept"], 3 * SLOT_SIZE)
    with pytest.raises(VolumeError):
        volume.store_slot("j1", 1)


def test_missing_job(tmp_path):
    volume = VolumeStore(tmp_path / "vol")
    with pytest.raises(JobNotFound):
        volume.get_job("absent")


def test_empty_rescue_set_still_gets_vacuous_permit(tmp_path):
    """All three disks identical: nothing to preserve, permit covers nothing."""
    recs = _records(1)
    image = _image(recs)
    paths = {}
    for name in ("snapshot", "retired", "kept"):
        path = tmp_path / f"{name}.bin"
        path.write_bytes(image)
        paths[name] = str(path)
    volume = VolumeStore(tmp_path / "vol")
    job = volume.create_job("j0", paths["snapshot"], paths["retired"], paths["kept"], 0)
    assert job.slots == []
    assert volume.store_all("j0")["complete"] is True
    permit = volume.issue_permit("j0")
    assert permit["slots"] == []


# -- batched progress commits (max_redo_slots) ---------------------------------

def _many_unique_records(count: int, seed: int = 9) -> bytearray:
    recs = bytearray()
    for i in range(count):
        text = f"seed={seed} slot={i};".encode()
        block = (text * (SLOT_SIZE // len(text) + 1))[: SLOT_SIZE - 8]
        recs += block + i.to_bytes(4, "big") + seed.to_bytes(4, "big")
    return recs


@pytest.mark.parametrize("n", [1, 2, 3, 4, 10])
def test_batched_store_m_slots(tmp_path, n):
    retired = _many_unique_records(10)
    snapshot = _many_unique_records(10, seed=1)
    kept = _many_unique_records(10, seed=2)
    paths = {}
    for name, data in (("snapshot", snapshot), ("retired", retired), ("kept", kept)):
        path = tmp_path / f"{name}.bin"
        path.write_bytes(bytes(data))
        paths[name] = str(path)
    volume = VolumeStore(tmp_path / "vol")
    volume.create_job("j", paths["snapshot"], paths["retired"], paths["kept"], 10 * SLOT_SIZE)

    result = volume.store_all("j", max_redo_slots=n)
    assert result["complete"] is True
    assert result["stored_now"] == list(range(10))
    assert result["manifest_writes"] == math.ceil(10 / n)
    assert result["quota_used"] == 10 * SLOT_SIZE


def test_manifest_write_count_is_bounded_by_ceil_m_over_n(tmp_path, monkeypatch):
    """Physically count manifest replacements for M=10, N=3."""
    retired = _many_unique_records(10)
    snapshot = _many_unique_records(10, seed=1)
    kept = _many_unique_records(10, seed=2)
    paths = {}
    for name, data in (("snapshot", snapshot), ("retired", retired), ("kept", kept)):
        path = tmp_path / f"{name}.bin"
        path.write_bytes(bytes(data))
        paths[name] = str(path)
    volume = VolumeStore(tmp_path / "vol")
    volume.create_job("j", paths["snapshot"], paths["retired"], paths["kept"], 10 * SLOT_SIZE)

    original = volume_module._atomic_write_json
    counter = {"n": 0}

    def counting(path, payload):
        if Path(path).name == "manifest.json":
            counter["n"] += 1
        return original(path, payload)

    monkeypatch.setattr(volume_module, "_atomic_write_json", counting)
    counter["n"] = 0  # ignore the empty manifest written at job creation
    result = volume.store_all("j", max_redo_slots=3)
    assert counter["n"] == math.ceil(10 / 3) == 4
    assert result["manifest_writes"] == 4


def test_default_max_redo_slots_is_32():
    assert DEFAULT_MAX_REDO_SLOTS == 32


def test_invalid_max_redo_slots_rejected(tmp_path, triple):
    paths, _ = triple
    volume = VolumeStore(tmp_path / "vol")
    volume.create_job("j1", paths["snapshot"], paths["retired"], paths["kept"], 3 * SLOT_SIZE)
    for bad in (0, -1, True, 1.5):
        with pytest.raises(VolumeError):
            volume.store_all("j1", max_redo_slots=bad)  # type: ignore[arg-type]


def test_failure_commits_earlier_verified_slots_in_same_batch(tmp_path):
    retired = _many_unique_records(6)
    snapshot = _many_unique_records(6, seed=1)
    kept = _many_unique_records(6, seed=2)
    paths = {}
    for name, data in (("snapshot", snapshot), ("retired", retired), ("kept", kept)):
        path = tmp_path / f"{name}.bin"
        path.write_bytes(bytes(data))
        paths[name] = str(path)
    volume = VolumeStore(tmp_path / "vol")
    volume.create_job("j", paths["snapshot"], paths["retired"], paths["kept"], 6 * SLOT_SIZE)

    # Trip a write failure on slot 3 with N=4: slots 0..2 (verified, buffered
    # but not yet checkpointed) must still be committed before stopping.
    original = volume_module._atomic_write_bytes

    def failing(path, data):
        if Path(path).name == "3.bin":
            raise OSError("simulated disk fault")
        return original(path, data)

    volume_module._atomic_write_bytes = failing
    try:
        result = volume.store_all("j", max_redo_slots=4)
    finally:
        volume_module._atomic_write_bytes = original

    assert result["stored_now"] == [0, 1, 2]
    assert result["stored_total"] == [0, 1, 2]
    assert result["complete"] is False
    assert result["manifest_writes"] == 1
    assert result["errors"][0]["index"] == 3


def test_manifest_commit_failure_shows_last_committed_progress(tmp_path, monkeypatch):
    retired = _many_unique_records(6)
    snapshot = _many_unique_records(6, seed=1)
    kept = _many_unique_records(6, seed=2)
    paths = {}
    for name, data in (("snapshot", snapshot), ("retired", retired), ("kept", kept)):
        path = tmp_path / f"{name}.bin"
        path.write_bytes(bytes(data))
        paths[name] = str(path)
    volume = VolumeStore(tmp_path / "vol")
    volume.create_job("j", paths["snapshot"], paths["retired"], paths["kept"], 6 * SLOT_SIZE)

    original = volume_module._atomic_write_json
    calls = {"n": 0}

    def counting(path, payload):
        if Path(path).name == "manifest.json":
            calls["n"] += 1
            if calls["n"] == 1:
                raise OSError("simulated manifest fault")
        return original(path, payload)

    monkeypatch.setattr(volume_module, "_atomic_write_json", counting)
    calls["n"] = 0
    result = volume.store_all("j", max_redo_slots=2)
    assert result["stored_now"] == []  # nothing committed
    assert result["manifest_writes"] == 0
    assert result["errors"][0]["error"] == "progress_commit_failed"

    # Queries still read the creation-time (empty) manifest.
    progress = volume.progress("j")
    assert progress["stored_slots"] == []
    assert progress["pending_slots"] == list(range(6))
    assert progress["quota_used"] == 0


def test_checkpoint_failure_mid_run_keeps_earlier_checkpoint(tmp_path, monkeypatch):
    retired = _many_unique_records(8)
    snapshot = _many_unique_records(8, seed=1)
    kept = _many_unique_records(8, seed=2)
    paths = {}
    for name, data in (("snapshot", snapshot), ("retired", retired), ("kept", kept)):
        path = tmp_path / f"{name}.bin"
        path.write_bytes(bytes(data))
        paths[name] = str(path)
    volume = VolumeStore(tmp_path / "vol")
    volume.create_job("j", paths["snapshot"], paths["retired"], paths["kept"], 8 * SLOT_SIZE)

    original = volume_module._atomic_write_json
    calls = {"n": 0}

    def counting(path, payload):
        if Path(path).name == "manifest.json":
            calls["n"] += 1
            if calls["n"] == 2:
                raise OSError("simulated second checkpoint fault")
        return original(path, payload)

    monkeypatch.setattr(volume_module, "_atomic_write_json", counting)
    calls["n"] = 0
    result = volume.store_all("j", max_redo_slots=2)
    # First checkpoint (slots 0,1) landed; the second did not.
    assert result["stored_now"] == [0, 1]
    assert result["manifest_writes"] == 1
    assert result["errors"][0]["error"] == "progress_commit_failed"
    progress = volume.progress("j")
    assert progress["stored_slots"] == [0, 1]
    assert progress["pending_slots"] == list(range(2, 8))

    # Restart: fresh store resumes the remaining slots, redoing the buffered
    # batch only once (slots 2,3 were written but never committed).
    restarted = VolumeStore(tmp_path / "vol")
    second = restarted.store_all("j", max_redo_slots=2)
    assert second["stored_now"] == list(range(2, 8))
    assert second["complete"] is True
    assert second["quota_used"] == 8 * SLOT_SIZE
    assert restarted.issue_permit("j")["slots"] == list(range(8))


def test_restart_after_interruption_redoes_at_most_n_slots(tmp_path):
    """Drop the last manifest write and prove resume redos <= N slots."""
    retired = _many_unique_records(9)
    snapshot = _many_unique_records(9, seed=1)
    kept = _many_unique_records(9, seed=2)
    paths = {}
    for name, data in (("snapshot", snapshot), ("retired", retired), ("kept", kept)):
        path = tmp_path / f"{name}.bin"
        path.write_bytes(bytes(data))
        paths[name] = str(path)
    volume = VolumeStore(tmp_path / "vol")
    volume.create_job("j", paths["snapshot"], paths["retired"], paths["kept"], 9 * SLOT_SIZE)

    original = volume_module._atomic_write_json
    calls = {"n": 0}

    def drop_last(path, payload):
        if Path(path).name == "manifest.json":
            calls["n"] += 1
            # N=3, M=9 -> checkpoints at 3,6,9.  Simulate the process dying
            # right as the third (final) checkpoint hits the disk.
            if calls["n"] == 3:
                raise OSError("simulated crash at final checkpoint")
        return original(path, payload)

    volume_module._atomic_write_json = drop_last
    try:
        first = volume.store_all("j", max_redo_slots=3)
    finally:
        volume_module._atomic_write_json = original
    assert first["stored_now"] == [0, 1, 2, 3, 4, 5]
    assert first["pending_slots"] == [6, 7, 8]

    restarted = VolumeStore(tmp_path / "vol")
    second = restarted.store_all("j", max_redo_slots=3)
    # Slots 6..8 are the only work redone; each charged exactly once.
    assert second["stored_now"] == [6, 7, 8]
    assert second["stored_total"] == list(range(9))
    assert second["quota_used"] == 9 * SLOT_SIZE
    assert second["manifest_writes"] == 1
    restarted.issue_permit("j")


def test_legacy_manifest_without_checkpoint_metadata_resumes(tmp_path, triple):
    """Volumes written by the old per-slot-commit code keep working."""
    paths, expected = triple
    volume = VolumeStore(tmp_path / "vol")
    volume.create_job("legacy", paths["snapshot"], paths["retired"], paths["kept"], 3 * SLOT_SIZE)
    # Hand-craft the pre-change layout: a slot committed by old code.
    record = volume._record(volume.get_job("legacy"), 3)
    data = volume._frozen_original(volume.get_job("legacy"), 3)
    volume._write_and_verify_slot("legacy", record, data)
    legacy_manifest = {
        "job_id": "legacy",
        "stored": {"3": {"sha256": record.sha256, "size": record.size}},
        "permit": None,
    }
    (tmp_path / "vol" / "jobs" / "legacy" / "manifest.json").write_text(
        json.dumps(legacy_manifest)
    )

    result = volume.store_all("legacy", max_redo_slots=2)
    assert result["stored_now"] == [4, 5]
    assert result["stored_total"] == list(expected)
    assert result["quota_used"] == 3 * SLOT_SIZE
    permit = volume.issue_permit("legacy")
    assert permit["slots"] == list(expected)


def test_single_slot_preserve_judges_committed_progress_only(tmp_path, triple):
    paths, expected = triple
    volume = VolumeStore(tmp_path / "vol")
    volume.create_job("j1", paths["snapshot"], paths["retired"], paths["kept"], 3 * SLOT_SIZE)
    # A slot file left behind by a batch whose checkpoint never landed is not
    # committed progress: single-slot preservation redoes (and commits) it.
    record = volume._record(volume.get_job("j1"), 3)
    volume._write_and_verify_slot("j1", record, volume._frozen_original(volume.get_job("j1"), 3))
    assert volume.progress("j1")["stored_slots"] == []

    result = volume.store_slot("j1", 3)
    assert result.index == 3
    progress = volume.progress("j1")
    assert progress["stored_slots"] == [3]
    assert progress["quota_used"] == SLOT_SIZE


M_QUOTA = 3 * SLOT_SIZE
