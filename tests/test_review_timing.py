"""Tests for src.review_timing — per-PR timing persistence & helpers."""
import json
from datetime import datetime

import pytest

from src import review_timing


class FakeClock:
    """Deterministic wall + monotonic clock for timing tests."""

    def __init__(self, wall: float = 1_765_600_000.0, mono: float = 100.0):
        self.wall = wall
        self.mono = mono

    def advance(self, seconds: float) -> None:
        self.wall += seconds
        self.mono += seconds

    def now(self) -> float:
        return self.wall

    def monotonic(self) -> float:
        return self.mono


def test_full_run_records_phases_current_last_completed_and_history(tmp_path):
    clock = FakeClock()
    timer = review_timing.RunTimer(
        tmp_path, round_num=1, now=clock.now, mono=clock.monotonic)
    timer.start()

    with timer.phase("snapshot") as p:
        clock.advance(3)
        p.detail = "28 files, 2 commits"
    timer.set_head_sha("abc1234567890")

    with timer.phase("claims") as p:
        clock.advance(12)
        p.detail = "10 claims from description"

    with timer.phase("workspace"):
        clock.advance(5)

    with timer.phase("verify"):
        clock.advance(200)
        # Mid-run state is already flushed to disk for live dashboard reads.
        mid = review_timing.load(tmp_path)
        assert mid["current"]["status"] == "running"
        assert mid["current"]["current_phase"] == "verify"
        by_name = {ph["name"]: ph for ph in mid["current"]["phases"]}
        assert by_name["snapshot"]["status"] == "done"
        assert by_name["snapshot"]["duration_s"] == 3
        assert by_name["snapshot"]["detail"] == "28 files, 2 commits"
        assert by_name["verify"]["status"] == "running"
        assert by_name["report"]["status"] == "pending"

    with timer.phase("report"):
        clock.advance(2)

    entry = timer.finish("completed")
    assert entry["status"] == "completed"
    assert entry["duration_s"] == 222
    assert entry["pass_duration_s"] == 222
    assert entry["attempts"] == 1
    assert entry["round"] == 1
    assert entry["head_sha"] == "abc1234567890"
    assert entry["current_phase"] is None

    saved = review_timing.load(tmp_path)
    assert saved["current"]["duration_s"] == 222
    assert saved["last_completed"]["duration_s"] == 222
    assert len(saved["history"]) == 1
    assert [ph["duration_s"] for ph in saved["last_completed"]["phases"]] == [
        3, 12, 5, 200, 2
    ]


def test_skipped_phases_recorded_with_zero_duration(tmp_path):
    clock = FakeClock()
    timer = review_timing.RunTimer(
        tmp_path, round_num=1, now=clock.now, mono=clock.monotonic)
    timer.start()
    timer.mark_skipped("snapshot", detail="cached")
    timer.mark_skipped("claims", detail="cached")
    with timer.phase("report"):
        clock.advance(1)
    timer.finish("completed")

    saved = review_timing.load(tmp_path)
    by_name = {ph["name"]: ph for ph in saved["last_completed"]["phases"]}
    assert by_name["snapshot"]["status"] == "skipped"
    assert by_name["snapshot"]["duration_s"] == 0
    assert by_name["claims"]["status"] == "skipped"
    assert by_name["report"]["status"] == "done"
    assert by_name["report"]["duration_s"] == 1


def test_failed_run_preserves_previous_last_completed(tmp_path):
    clock = FakeClock()
    t1 = review_timing.RunTimer(
        tmp_path, round_num=1, now=clock.now, mono=clock.monotonic)
    t1.start()
    with t1.phase("verify"):
        clock.advance(90)
    t1.finish("completed")

    clock.advance(60)
    t2 = review_timing.RunTimer(
        tmp_path, round_num=2, now=clock.now, mono=clock.monotonic)
    t2.start()
    with pytest.raises(RuntimeError):
        with t2.phase("verify"):
            clock.advance(30)
            raise RuntimeError("boom")
    t2.finish("failed")

    saved = review_timing.load(tmp_path)
    assert saved["current"]["status"] == "failed"
    assert saved["current"]["duration_s"] == 30
    by_name = {ph["name"]: ph for ph in saved["current"]["phases"]}
    assert by_name["verify"]["status"] == "failed"
    assert by_name["verify"]["duration_s"] == 30
    # Earlier completed round stays intact.
    assert saved["last_completed"]["round"] == 1
    assert saved["last_completed"]["duration_s"] == 90
    assert len(saved["history"]) == 2
    assert saved["history"][0]["status"] == "failed"
    assert saved["history"][1]["status"] == "completed"


def test_resume_accumulates_duration_across_incomplete_passes(tmp_path):
    clock = FakeClock()
    # Pass 1 hits soft deadline after 900s
    t1 = review_timing.RunTimer(
        tmp_path, round_num=2, now=clock.now, mono=clock.monotonic)
    t1.start()
    t1.set_head_sha("deadbeef")
    with t1.phase("verify"):
        clock.advance(900)
    t1.finish("incomplete")

    # Wait 30s between passes; wall idle time should not count as active time.
    clock.advance(30)

    # Pass 2 resumes same head & round
    t2 = review_timing.RunTimer(
        tmp_path, round_num=2, resume=True, now=clock.now, mono=clock.monotonic)
    t2.start()
    t2.set_head_sha("deadbeef")
    mid = review_timing.load(tmp_path)["current"]
    assert mid["attempts"] == 2
    assert mid["prior_duration_s"] == 900
    assert mid["effective_started_ts"] == mid["started_ts"] - 900

    with t2.phase("verify"):
        clock.advance(300)
    with t2.phase("report"):
        clock.advance(5)
    done = t2.finish("completed")

    assert done["attempts"] == 2
    assert done["pass_duration_s"] == 305
    assert done["duration_s"] == 1205
    saved = review_timing.load(tmp_path)
    assert saved["last_completed"]["duration_s"] == 1205
    assert saved["last_completed"]["attempts"] == 2
    # Superseded incomplete pass is replaced in history so round 2 appears once.
    assert len(saved["history"]) == 1
    assert saved["history"][0]["status"] == "completed"
    assert saved["history"][0]["attempts"] == 2


def test_resume_resets_prior_duration_when_head_sha_changes(tmp_path):
    clock = FakeClock()
    t1 = review_timing.RunTimer(
        tmp_path, round_num=2, now=clock.now, mono=clock.monotonic)
    t1.start()
    t1.set_head_sha("oldsha111")
    clock.advance(500)
    t1.finish("incomplete")

    clock.advance(10)
    t2 = review_timing.RunTimer(
        tmp_path, round_num=2, resume=True, now=clock.now, mono=clock.monotonic)
    t2.start()
    # Force-push changed the head commit — must not inherit old pass duration.
    t2.set_head_sha("newsha222")
    clock.advance(120)
    done = t2.finish("completed")

    assert done["attempts"] == 1
    assert done["prior_duration_s"] == 0
    assert done["duration_s"] == 120


def test_record_interrupted_closes_running_timing_and_preserves_last_completed(tmp_path):
    clock = FakeClock()
    t1 = review_timing.RunTimer(
        tmp_path, round_num=1, now=clock.now, mono=clock.monotonic)
    t1.start()
    clock.advance(60)
    t1.finish("completed")

    clock.advance(100)
    t2 = review_timing.RunTimer(
        tmp_path, round_num=2, now=clock.now, mono=clock.monotonic)
    t2.start()
    t2._enter_phase("verify")
    clock.advance(185)

    # External timeout / Stop kills the process before finish() can run.
    rec = review_timing.record_interrupted(
        tmp_path, status="timeout", now=clock.now)
    assert rec is not None
    assert rec["status"] == "timeout"
    assert rec["duration_s"] == 185
    by_name = {ph["name"]: ph for ph in rec["phases"]}
    assert by_name["verify"]["status"] == "timeout"
    assert by_name["verify"]["duration_s"] == 185

    saved = review_timing.load(tmp_path)
    assert saved["current"]["status"] == "timeout"
    assert saved["last_completed"]["round"] == 1
    assert saved["last_completed"]["duration_s"] == 60
    assert saved["history"][0]["status"] == "timeout"


def test_record_interrupted_falls_back_to_review_lock_started_at(tmp_path):
    start_dt = datetime(2026, 12, 13, 20, 0, 0)
    (tmp_path / "review.lock").write_text(json.dumps({
        "pid": 12345,
        "started_at": start_dt.strftime("%Y-%m-%dT%H:%M:%S"),
    }))
    end_ts = start_dt.timestamp() + 75
    rec = review_timing.record_interrupted(
        tmp_path, status="stopped", now=lambda: end_ts)
    assert rec is not None
    assert rec["status"] == "stopped"
    assert rec["duration_s"] == 75
    assert review_timing.load(tmp_path)["current"]["status"] == "stopped"


def test_history_is_capped_and_newest_first(tmp_path):
    clock = FakeClock()
    for i in range(1, review_timing.MAX_HISTORY + 5):
        t = review_timing.RunTimer(
            tmp_path, round_num=i, now=clock.now, mono=clock.monotonic)
        t.start()
        clock.advance(i)
        t.finish("completed")

    saved = review_timing.load(tmp_path)
    assert len(saved["history"]) == review_timing.MAX_HISTORY
    assert saved["history"][0]["round"] == review_timing.MAX_HISTORY + 4
    assert saved["history"][-1]["round"] == 5


def test_load_missing_and_corrupt_returns_none(tmp_path):
    assert review_timing.load(tmp_path) is None
    (tmp_path / review_timing.FILENAME).write_text("not json")
    assert review_timing.load(tmp_path) is None
    (tmp_path / review_timing.FILENAME).write_text("[1, 2, 3]")
    assert review_timing.load(tmp_path) is None


def test_format_relative_time():
    now = datetime(2026, 12, 13, 21, 0, 0).timestamp()
    assert review_timing.format_relative_time(None, now=now) == ""
    assert review_timing.format_relative_time(now - 20, now=now) == "just now"
    assert review_timing.format_relative_time(now - 300, now=now) == "5m ago"
    assert review_timing.format_relative_time(now - 7200, now=now) == "2h ago"
    assert review_timing.format_relative_time(now - 90000, now=now) == "yesterday"
    assert review_timing.format_relative_time(now - 4 * 86400, now=now) == "4d ago"
    older = datetime(2026, 11, 20, 10, 0, 0).timestamp()
    assert review_timing.format_relative_time(older, now=now) == "Nov 20"


def test_parse_iso_timestamp():
    dt = datetime(2026, 12, 13, 19, 35, 38)
    assert review_timing.parse_iso_timestamp("2026-12-13T19:35:38") == int(dt.timestamp())
    assert review_timing.parse_iso_timestamp("") is None
    assert review_timing.parse_iso_timestamp("not-a-date") is None


def test_elapsed_seconds_includes_prior_resumed_duration(tmp_path):
    clock = FakeClock()
    t1 = review_timing.RunTimer(
        tmp_path, round_num=1, now=clock.now, mono=clock.monotonic)
    t1.start()
    t1.set_head_sha("sha1")
    clock.advance(400)
    t1.finish("incomplete")

    clock.advance(50)
    t2 = review_timing.RunTimer(
        tmp_path, round_num=1, resume=True, now=clock.now, mono=clock.monotonic)
    t2.start()
    t2.set_head_sha("sha1")
    clock.advance(25)
    assert t2.elapsed_seconds() == 425


def test_record_interrupted_does_not_duplicate_already_finished_run(tmp_path):
    clock = FakeClock()
    t = review_timing.RunTimer(
        tmp_path, round_num=1, now=clock.now, mono=clock.monotonic)
    t.start()
    (tmp_path / "review.lock").write_text(json.dumps({
        "pid": 123, "started_at": t.current["started_at"],
    }))
    clock.advance(40)
    t.finish("stopped")

    # Calling record_interrupted after SIGTERM already finalized should not append a second entry.
    assert review_timing.record_interrupted(
        tmp_path, status="stopped", now=clock.now) is None
    assert len(review_timing.load(tmp_path)["history"]) == 1

    # Timeout relabels a just-stopped run so dashboard shows timeout accurately.
    relabelled = review_timing.record_interrupted(
        tmp_path, status="timeout", now=clock.now)
    assert relabelled["status"] == "timeout"
    saved = review_timing.load(tmp_path)
    assert len(saved["history"]) == 1
    assert saved["history"][0]["status"] == "timeout"

