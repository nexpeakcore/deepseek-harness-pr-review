"""Per-PR review timing: live phase progress, final durations, and history.

Written atomically to ``sessions/<owner>/<repo>/pr-<N>/timing.json`` so the
dashboard can read live phase progress during a run and GitHub Actions-style
durations after it finishes, without risking torn JSON reads or ever breaking a
review on a filesystem error.
"""
from contextlib import contextmanager
from datetime import datetime
import json
import os
from pathlib import Path
import time
from typing import Callable

FILENAME = "timing.json"
PHASES = ("snapshot", "claims", "workspace", "verify", "report")
MAX_HISTORY = 20


def _iso_from_ts(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%dT%H:%M:%S")


def parse_iso_timestamp(value: str | None) -> int | None:
    """Parse ``YYYY-MM-DDTHH:MM:SS`` (local time, matching review.lock) to epoch seconds."""
    if not value:
        return None
    try:
        return int(datetime.strptime(value, "%Y-%m-%dT%H:%M:%S").timestamp())
    except ValueError:
        return None


def format_relative_time(ts: int | float | None, *, now: float | None = None) -> str:
    """Human-friendly relative time like GitHub Actions (``5m ago``, ``yesterday``, ``Nov 20``)."""
    if ts is None:
        return ""
    ref = time.time() if now is None else now
    delta = ref - float(ts)
    if delta < 60:
        return "just now"
    minutes = int(delta // 60)
    if minutes < 60:
        return f"{minutes}m ago"
    hours = int(delta // 3600)
    if hours < 24:
        return f"{hours}h ago"
    if hours < 48:
        return "yesterday"
    days = int(delta // 86400)
    if days < 7:
        return f"{days}d ago"
    return datetime.fromtimestamp(float(ts)).strftime("%b %d")


def load(session_dir: Path) -> dict | None:
    """Read ``timing.json`` for a PR session, or None when missing/corrupt."""
    path = session_dir / FILENAME
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _save(session_dir: Path, data: dict) -> None:
    """Best-effort atomic write of ``timing.json``."""
    try:
        session_dir.mkdir(parents=True, exist_ok=True)
        path = session_dir / FILENAME
        tmp = session_dir / f".{FILENAME}.{os.getpid()}.tmp"
        tmp.write_text(json.dumps(data, indent=2))
        os.replace(tmp, path)
    except OSError:
        pass


def _initial_phases() -> list[dict]:
    return [
        {"name": name, "status": "pending", "duration_s": None,
         "started_ts": None, "detail": ""}
        for name in PHASES
    ]


def _prepend_history(history: list[dict], entry: dict) -> list[dict]:
    """Insert ``entry`` at the front, replacing a superseded incomplete pass of the same round."""
    items = [dict(h) for h in history if isinstance(h, dict)]
    if items:
        head = items[0]
        same_round = head.get("round") == entry.get("round")
        same_sha = (
            not head.get("head_sha")
            or not entry.get("head_sha")
            or head.get("head_sha") == entry.get("head_sha")
        )
        if head.get("status") == "incomplete" and same_round and same_sha:
            items.pop(0)
    items.insert(0, dict(entry))
    return items[:MAX_HISTORY]


class _PhaseHandle:
    """Mutable handle yielded by ``RunTimer.phase`` so callers can attach a short detail."""

    def __init__(self, phase_dict: dict):
        self._phase = phase_dict

    @property
    def detail(self) -> str:
        return self._phase.get("detail", "")

    @detail.setter
    def detail(self, value: str) -> None:
        self._phase["detail"] = value


class RunTimer:
    """Tracks one review execution's phases and persists live progress to ``timing.json``."""

    def __init__(
        self,
        session_dir: Path,
        *,
        round_num: int | None = None,
        resume: bool = False,
        now: Callable[[], float] = time.time,
        mono: Callable[[], float] = time.monotonic,
    ):
        self.session_dir = session_dir
        self._round = round_num
        self._resume = resume
        self._now = now
        self._mono = mono
        self._start_mono: float = 0.0
        self._finished = False
        self._last_phase_name: str | None = None
        self._prior_incomplete_sha: str = ""
        self._data: dict = {"current": None, "last_completed": None, "history": []}

    def start(self) -> dict:
        """Open a new ``running`` timing record on disk."""
        existing = load(self.session_dir) or {}
        last_completed = existing.get("last_completed")
        if not isinstance(last_completed, dict):
            last_completed = None
        history = existing.get("history")
        if not isinstance(history, list):
            history = []

        prior_duration_s = 0
        attempts = 1
        prev = existing.get("current")
        if (
            self._resume
            and isinstance(prev, dict)
            and prev.get("status") == "incomplete"
            and (self._round is None or prev.get("round") == self._round)
        ):
            prior_duration_s = max(0, int(prev.get("duration_s") or 0))
            attempts = max(1, int(prev.get("attempts") or 1)) + 1
            self._prior_incomplete_sha = str(prev.get("head_sha") or "")

        now_ts = self._now()
        self._start_mono = self._mono()
        started_ts = int(now_ts)
        current = {
            "round": self._round,
            "head_sha": "",
            "status": "running",
            "started_at": _iso_from_ts(now_ts),
            "started_ts": started_ts,
            "effective_started_ts": started_ts - prior_duration_s,
            "finished_at": None,
            "finished_ts": None,
            "duration_s": None,
            "pass_duration_s": None,
            "prior_duration_s": prior_duration_s,
            "attempts": attempts,
            "current_phase": None,
            "phases": _initial_phases(),
        }
        self._data = {
            "current": current,
            "last_completed": last_completed,
            "history": history,
        }
        _save(self.session_dir, self._data)
        return current

    @property
    def current(self) -> dict | None:
        return self._data.get("current")

    def elapsed_seconds(self) -> int:
        """Total active elapsed seconds for this run (including prior resumed passes)."""
        cur = self._data.get("current")
        prior = max(0, int((cur or {}).get("prior_duration_s") or 0))
        return prior + max(0, int(round(self._mono() - self._start_mono)))

    def set_head_sha(self, head_sha: str) -> None:
        """Record the reviewed commit SHA; drop prior resumed duration if the head moved."""
        cur = self._data.get("current")
        if not isinstance(cur, dict):
            return
        cur["head_sha"] = head_sha or ""
        if (
            self._prior_incomplete_sha
            and head_sha
            and head_sha != self._prior_incomplete_sha
        ):
            cur["prior_duration_s"] = 0
            cur["attempts"] = 1
            cur["effective_started_ts"] = cur["started_ts"]
            self._prior_incomplete_sha = ""
        _save(self.session_dir, self._data)

    def _phase_entry(self, name: str) -> dict:
        cur = self._data["current"]
        for ph in cur["phases"]:
            if ph["name"] == name:
                return ph
        ph = {"name": name, "status": "pending", "duration_s": None,
              "started_ts": None, "detail": ""}
        cur["phases"].append(ph)
        return ph

    def _enter_phase(self, name: str, detail: str = "") -> tuple[dict, float]:
        cur = self._data["current"]
        ph = self._phase_entry(name)
        ph["status"] = "running"
        ph["started_ts"] = int(self._now())
        if detail:
            ph["detail"] = detail
        cur["current_phase"] = name
        self._last_phase_name = name
        _save(self.session_dir, self._data)
        return ph, self._mono()

    def mark_skipped(self, name: str, detail: str = "") -> None:
        """Record a phase that reused cached artifacts and did not need to run."""
        cur = self._data.get("current")
        if not isinstance(cur, dict):
            return
        ph = self._phase_entry(name)
        ph["status"] = "skipped"
        ph["duration_s"] = 0
        if detail:
            ph["detail"] = detail
        _save(self.session_dir, self._data)

    @contextmanager
    def phase(self, name: str, detail: str = ""):
        """Time a pipeline phase, flushing start and completion states to disk."""
        ph, start_mono = self._enter_phase(name, detail=detail)
        handle = _PhaseHandle(ph)
        try:
            yield handle
        except BaseException:
            ph["duration_s"] = max(0, int(round(self._mono() - start_mono)))
            ph["status"] = "failed"
            self._data["current"]["current_phase"] = None
            _save(self.session_dir, self._data)
            raise
        else:
            ph["duration_s"] = max(0, int(round(self._mono() - start_mono)))
            ph["status"] = "done"
            self._data["current"]["current_phase"] = None
            _save(self.session_dir, self._data)

    def finish(self, status: str) -> dict | None:
        """Finalize the run as ``completed``, ``incomplete``, ``failed``, etc."""
        cur = self._data.get("current")
        if not isinstance(cur, dict):
            return None
        if self._finished:
            return cur
        self._finished = True

        now_ts = self._now()
        pass_duration_s = max(0, int(round(self._mono() - self._start_mono)))
        prior = max(0, int(cur.get("prior_duration_s") or 0))
        total_duration_s = prior + pass_duration_s

        for ph in cur.get("phases") or []:
            if ph.get("status") == "running":
                ph_start = ph.get("started_ts")
                ph["duration_s"] = (
                    max(0, int(round(now_ts - ph_start)))
                    if ph_start is not None else 0
                )
                ph["status"] = status
            elif (
                status == "incomplete"
                and ph.get("name") == self._last_phase_name
                and ph.get("status") == "failed"
            ):
                ph["status"] = "incomplete"

        cur["status"] = status
        cur["current_phase"] = None
        cur["finished_at"] = _iso_from_ts(now_ts)
        cur["finished_ts"] = int(now_ts)
        cur["pass_duration_s"] = pass_duration_s
        cur["duration_s"] = total_duration_s

        if status == "completed":
            self._data["last_completed"] = json.loads(json.dumps(cur))
        self._data["history"] = _prepend_history(
            self._data.get("history") or [], json.loads(json.dumps(cur))
        )
        _save(self.session_dir, self._data)
        return cur


def record_interrupted(
    session_dir: Path,
    *,
    status: str = "stopped",
    now: Callable[[], float] = time.time,
) -> dict | None:
    """Finalize an externally terminated review (timeout or Stop button)."""
    now_ts = now()
    data = load(session_dir) or {}
    last_completed = data.get("last_completed")
    if not isinstance(last_completed, dict):
        last_completed = None
    history = data.get("history")
    if not isinstance(history, list):
        history = []

    cur = data.get("current")
    if isinstance(cur, dict) and cur.get("status") == "running":
        started_ts = cur.get("started_ts")
        if started_ts is None:
            started_ts = parse_iso_timestamp(cur.get("started_at")) or int(now_ts)
        pass_duration_s = max(0, int(round(now_ts - float(started_ts))))
        prior = max(0, int(cur.get("prior_duration_s") or 0))
        for ph in cur.get("phases") or []:
            if ph.get("status") == "running":
                ph_start = ph.get("started_ts")
                ph["duration_s"] = (
                    max(0, int(round(now_ts - float(ph_start))))
                    if ph_start is not None else pass_duration_s
                )
                ph["status"] = status
        cur["status"] = status
        cur["current_phase"] = None
        cur["finished_at"] = _iso_from_ts(now_ts)
        cur["finished_ts"] = int(now_ts)
        cur["pass_duration_s"] = pass_duration_s
        cur["duration_s"] = prior + pass_duration_s
        entry = cur
    elif isinstance(cur, dict):
        # Process already finalized itself (e.g. SIGTERM handler wrote "stopped").
        # Only upgrade a just-stopped run to "timeout" when the kill came from timeout.
        fin_ts = cur.get("finished_ts")
        if (
            status == "timeout"
            and cur.get("status") == "stopped"
            and fin_ts is not None
            and abs(now_ts - float(fin_ts)) <= 15
        ):
            cur["status"] = "timeout"
            for ph in cur.get("phases") or []:
                if ph.get("status") == "stopped":
                    ph["status"] = "timeout"
            if history and isinstance(history[0], dict) and history[0].get("finished_ts") == fin_ts:
                history[0] = json.loads(json.dumps(cur))
            new_data = {
                "current": cur,
                "last_completed": last_completed,
                "history": history,
            }
            _save(session_dir, new_data)
            return cur
        return None
    else:
        lock = session_dir / "review.lock"
        if not lock.exists():
            return None
        try:
            meta = json.loads(lock.read_text())
            started_at = str(meta.get("started_at") or "")
        except (OSError, json.JSONDecodeError, AttributeError):
            return None
        started_ts = parse_iso_timestamp(started_at)
        if started_ts is None:
            return None
        duration_s = max(0, int(round(now_ts - float(started_ts))))
        entry = {
            "round": None,
            "head_sha": "",
            "status": status,
            "started_at": started_at,
            "started_ts": started_ts,
            "effective_started_ts": started_ts,
            "finished_at": _iso_from_ts(now_ts),
            "finished_ts": int(now_ts),
            "duration_s": duration_s,
            "pass_duration_s": duration_s,
            "prior_duration_s": 0,
            "attempts": 1,
            "current_phase": None,
            "phases": _initial_phases(),
        }

    new_data = {
        "current": entry,
        "last_completed": last_completed,
        "history": _prepend_history(history, json.loads(json.dumps(entry))),
    }
    _save(session_dir, new_data)
    return entry
