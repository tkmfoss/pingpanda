"""Tests for checkpoint persistence and validation."""

import json

import pytest

from pingpanda.checkpoint import (
    CheckpointError,
    CheckpointJournal,
    checkpoint_journal_path,
    load_checkpoint,
    save_checkpoint,
)


def test_checkpoint_round_trip_preserves_completed_results(tmp_path, make_result):
    urls = ["https://first.test", "second.test"]
    results = {
        0: make_result(url=urls[0], url_id=0, status=200),
        1: make_result(url="https://second.test", url_id=1, status=404),
    }
    path = tmp_path / "state" / "scan.json"

    save_checkpoint(path, urls, results)
    restored = load_checkpoint(path, urls)

    assert list(restored) == [0, 1]
    assert restored[0] == results[0]
    assert restored[1] == results[1]


def test_checkpoint_round_trip_preserves_attempt_count(tmp_path, make_result):
    urls = ["https://example.com"]
    result = make_result(url=urls[0], attempts=3)
    path = tmp_path / "scan.json"

    save_checkpoint(path, urls, {0: result})

    assert load_checkpoint(path, urls)[0].attempts == 3


def test_checkpoint_rejects_changed_or_reordered_input(tmp_path, make_result):
    urls = ["https://first.test", "https://second.test"]
    path = tmp_path / "scan.json"
    save_checkpoint(path, urls, {0: make_result(url=urls[0], url_id=0)})

    with pytest.raises(CheckpointError, match="different ordered URL list"):
        load_checkpoint(path, list(reversed(urls)))


def test_checkpoint_rejects_corrupt_json(tmp_path):
    path = tmp_path / "scan.json"
    path.write_text("{not-json", encoding="utf-8")

    with pytest.raises(CheckpointError, match="Could not read checkpoint"):
        load_checkpoint(path, ["https://example.com"])


def test_checkpoint_rejects_invalid_result_fields(tmp_path, make_result):
    urls = ["https://example.com"]
    path = tmp_path / "scan.json"
    save_checkpoint(path, urls, {0: make_result(url=urls[0], url_id=0)})

    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["completed"]["0"]["elapsed"] = float("nan")
    path.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(CheckpointError, match="Invalid checkpoint result"):
        load_checkpoint(path, urls)


def test_checkpoint_rejects_unsupported_version(tmp_path):
    path = tmp_path / "scan.json"
    path.write_text(
        json.dumps(
            {
                "version": 999,
                "input_hash": "unused",
                "urls": ["https://example.com"],
                "completed": {},
            }
        ),
        encoding="utf-8",
    )

    with pytest.raises(CheckpointError, match="Unsupported checkpoint version"):
        load_checkpoint(path, ["https://example.com"])


def test_save_checkpoint_rejects_result_for_another_url(tmp_path, make_result):
    urls = ["https://example.com"]
    result = make_result(url="https://different.test", url_id=0)

    with pytest.raises(CheckpointError, match="does not match"):
        save_checkpoint(tmp_path / "scan.json", urls, {0: result})



def test_journal_appends_without_rewriting_snapshot(tmp_path, make_result):
    urls = ["https://first.test", "https://second.test"]
    path = tmp_path / "scan.json"
    store = CheckpointJournal(path, urls, reset=True, compact_after=10)
    original_snapshot = path.read_bytes()

    first = make_result(url=urls[0], url_id=0, status=200)
    store.record({0: first})

    assert path.read_bytes() == original_snapshot
    assert checkpoint_journal_path(path).exists()
    assert load_checkpoint(path, urls) == {0: first}


def test_journal_compacts_after_threshold(tmp_path, make_result):
    urls = ["https://first.test", "https://second.test"]
    path = tmp_path / "scan.json"
    store = CheckpointJournal(path, urls, reset=True, compact_after=2)

    first = make_result(url=urls[0], url_id=0, status=200)
    second = make_result(url=urls[1], url_id=1, status=201)

    store.record({0: first})
    assert checkpoint_journal_path(path).exists()

    store.record({0: first, 1: second})

    assert not checkpoint_journal_path(path).exists()
    assert load_checkpoint(path, urls) == {0: first, 1: second}


def test_truncated_final_journal_record_is_ignored_and_repaired(
    tmp_path, make_result
):
    urls = ["https://first.test", "https://second.test"]
    path = tmp_path / "scan.json"
    first = make_result(url=urls[0], url_id=0)
    second = make_result(url=urls[1], url_id=1)

    store = CheckpointJournal(path, urls, reset=True, compact_after=10)
    store.record({0: first})

    journal = checkpoint_journal_path(path)
    with journal.open("ab") as handle:
        handle.write(b'{"version":1,"input_hash":"truncated')

    assert load_checkpoint(path, urls) == {0: first}

    resumed = CheckpointJournal(
        path,
        urls,
        {0: first},
        reset=False,
        compact_after=10,
    )
    resumed.record({0: first, 1: second})

    assert load_checkpoint(path, urls) == {0: first, 1: second}


def test_complete_record_without_final_newline_is_recovered(
    tmp_path, make_result
):
    urls = ["https://example.test"]
    path = tmp_path / "scan.json"
    result = make_result(url=urls[0], url_id=0)

    store = CheckpointJournal(path, urls, reset=True, compact_after=10)
    store.record({0: result})

    journal = checkpoint_journal_path(path)
    data = journal.read_bytes()
    assert data.endswith(b"\n")
    journal.write_bytes(data[:-1])

    assert load_checkpoint(path, urls) == {0: result}

    CheckpointJournal(
        path,
        urls,
        {0: result},
        reset=False,
        compact_after=10,
    )
    assert journal.read_bytes().endswith(b"\n")


def test_duplicate_journal_record_after_compaction_crash_is_idempotent(
    tmp_path, make_result
):
    urls = ["https://example.test"]
    path = tmp_path / "scan.json"
    result = make_result(url=urls[0], url_id=0)

    store = CheckpointJournal(path, urls, reset=True, compact_after=10)
    store.record({0: result})
    old_journal = checkpoint_journal_path(path).read_bytes()

    # Simulate a crash after the new snapshot is atomically replaced but
    # before the old journal is deleted.
    save_checkpoint(path, urls, {0: result})
    checkpoint_journal_path(path).write_bytes(old_journal)

    assert load_checkpoint(path, urls) == {0: result}


def test_conflicting_duplicate_journal_record_is_rejected(
    tmp_path, make_result
):
    urls = ["https://example.test"]
    path = tmp_path / "scan.json"
    first = make_result(url=urls[0], url_id=0, status=200)
    changed = make_result(url=urls[0], url_id=0, status=503)

    store = CheckpointJournal(path, urls, reset=True, compact_after=10)
    store.record({0: first})

    # Replace the snapshot with a different value while leaving the original
    # journal in place to simulate inconsistent persisted state.
    journal_bytes = checkpoint_journal_path(path).read_bytes()
    save_checkpoint(path, urls, {0: changed})
    checkpoint_journal_path(path).write_bytes(journal_bytes)

    with pytest.raises(CheckpointError, match="Conflicting duplicate"):
        load_checkpoint(path, urls)


def test_finalize_leaves_single_compact_snapshot(tmp_path, make_result):
    urls = ["https://first.test", "https://second.test"]
    path = tmp_path / "scan.json"
    first = make_result(url=urls[0], url_id=0)
    second = make_result(url=urls[1], url_id=1)

    store = CheckpointJournal(path, urls, reset=True, compact_after=10)
    store.record({0: first})
    store.finalize({0: first, 1: second})

    assert not checkpoint_journal_path(path).exists()
    assert load_checkpoint(path, urls) == {0: first, 1: second}


def test_reset_discards_stale_journal_from_previous_scan(
    tmp_path, make_result
):
    old_urls = ["https://old.test"]
    new_urls = ["https://new.test"]
    path = tmp_path / "scan.json"

    old = make_result(url=old_urls[0], url_id=0)
    old_store = CheckpointJournal(path, old_urls, reset=True, compact_after=10)
    old_store.record({0: old})
    assert checkpoint_journal_path(path).exists()

    CheckpointJournal(path, new_urls, reset=True, compact_after=10)

    assert not checkpoint_journal_path(path).exists()
    assert load_checkpoint(path, new_urls) == {}


@pytest.mark.parametrize("compact_after", [0, -1, 1.5, "2", True])
def test_journal_rejects_invalid_compaction_threshold(
    tmp_path, compact_after
):
    with pytest.raises(ValueError, match="positive integer"):
        CheckpointJournal(
            tmp_path / "scan.json",
            ["https://example.test"],
            reset=True,
            compact_after=compact_after,
        )
