"""Read sessions/ data into PR and repo metric records. Pure logic, no HTTP."""
import json
import sys
import time
from datetime import datetime
from pathlib import Path

from src import code_review, review_timing
from src.claims import all_inferred
from src.review_proc import format_elapsed
from src.synthesize import _overall_verdict, summary_counts, verdict_label

_PHASE_LABELS = {
    "snapshot": "Snapshot",
    "claims": "Claims",
    "workspace": "Workspace",
    "verify": "Verify",
    "report": "Report",
}

VERDICTS = ("ACCURATE", "PARTIAL", "CONTRADICTED", "NO_CLAIMS",
            "NO_DESCRIPTION", "INCONSISTENT")
REQUIRED_FILES = ("snapshot.json", "findings.json")


def _warn(msg: str) -> None:
    print(f"[metrics] {msg}", file=sys.stderr)


def _read_json(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text())
        return data if isinstance(data, dict) else None
    except (json.JSONDecodeError, OSError):
        _warn(f"skipping corrupt file: {path}")
        return None


def _read_json_list(path: Path) -> list:
    # An absent optional artifact (claims.json on an old session) is not a
    # corruption — only warn about files that exist and fail to parse.
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text())
        return data if isinstance(data, list) else []
    except (json.JSONDecodeError, OSError):
        _warn(f"skipping corrupt file: {path}")
        return []


def _verdict_key(verdict: str) -> str:
    """Normalize verdict names to safe dict keys (NO CLAIMS -> NO_CLAIMS)."""
    return verdict.replace(" ", "_")


def _session_dirs(root: Path) -> list[Path]:
    if not root.exists():
        return []
    return sorted(
        d for d in root.glob("*/*/pr-*")
        if d.is_dir() and all((d / f).exists() for f in REQUIRED_FILES))


def _session_updated(session_dir: Path) -> str:
    try:
        return datetime.fromtimestamp(session_dir.stat().st_mtime).strftime(
            "%Y-%m-%d %H:%M")
    except OSError:
        return ""


def list_repos(session_root: Path) -> list[tuple[str, str]]:
    """Return sorted [(owner, repo)] pairs with review data."""
    pairs = sorted({(d.parent.parent.name, d.parent.name)
                    for d in _session_dirs(session_root)})
    return pairs


def _format_iso_short(iso: str | None) -> str:
    return (iso or "").replace("T", " ")


def _format_hhmm(iso: str | None) -> str:
    text = iso or ""
    if "T" in text and len(text) >= 16:
        return text[11:16]
    return ""


def _format_phases(phases: list | None) -> list[dict]:
    if not isinstance(phases, list):
        return []
    out = []
    for ph in phases:
        if not isinstance(ph, dict):
            continue
        name = str(ph.get("name") or "")
        dur = ph.get("duration_s")
        out.append({
            "name": name,
            "label": _PHASE_LABELS.get(name, name.capitalize()),
            "status": str(ph.get("status") or "pending"),
            "duration_s": dur,
            "duration_label": format_elapsed(dur) if dur is not None else "",
            "started_ts": ph.get("started_ts"),
            "detail": str(ph.get("detail") or ""),
        })
    return out


def _timing_tooltip(entry: dict) -> str:
    parts = []
    if entry.get("started_display"):
        parts.append(f"Started {entry['started_display']}")
    if entry.get("finished_display"):
        parts.append(f"Finished {entry['finished_display']}")
    if entry.get("duration_label"):
        suffix = f" ({entry['attempts']} passes)" if entry.get("attempts", 1) > 1 else ""
        parts.append(f"Duration {entry['duration_label']}{suffix}")
    return " · ".join(parts)


def _format_run_entry(entry: dict | None, *, now: float | None = None) -> dict | None:
    if not isinstance(entry, dict):
        return None
    started_at = str(entry.get("started_at") or "")
    started_ts = entry.get("started_ts")
    if started_ts is None:
        started_ts = review_timing.parse_iso_timestamp(started_at)
    prior = max(0, int(entry.get("prior_duration_s") or 0))
    eff_ts = entry.get("effective_started_ts")
    if eff_ts is None and started_ts is not None:
        eff_ts = int(started_ts) - prior
    finished_at = str(entry.get("finished_at") or "")
    finished_ts = entry.get("finished_ts")
    if finished_ts is None and finished_at:
        finished_ts = review_timing.parse_iso_timestamp(finished_at)
    dur = entry.get("duration_s")
    status = str(entry.get("status") or "")
    ref_now = time.time() if now is None else now
    elapsed_s = None
    if status == "running" and eff_ts is not None:
        elapsed_s = max(0, int(ref_now - float(eff_ts)))
    phases = _format_phases(entry.get("phases"))
    phases_summary = " · ".join(
        f"{ph['label']} {ph['duration_label']}"
        for ph in phases
        if ph["duration_label"] and ph["status"] != "skipped"
    )
    formatted = {
        "round": entry.get("round"),
        "head_sha": str(entry.get("head_sha") or "")[:7],
        "status": status,
        "started_at": started_at,
        "started_display": _format_iso_short(started_at),
        "started_hhmm": _format_hhmm(started_at),
        "started_ts": int(started_ts) if started_ts is not None else None,
        "effective_started_ts": int(eff_ts) if eff_ts is not None else None,
        "elapsed_seconds": elapsed_s,
        "elapsed_label": format_elapsed(elapsed_s) if elapsed_s is not None else "",
        "finished_at": finished_at,
        "finished_display": _format_iso_short(finished_at),
        "finished_ts": int(finished_ts) if finished_ts is not None else None,
        "finished_rel": review_timing.format_relative_time(finished_ts, now=ref_now),
        "duration_s": dur,
        "duration_label": format_elapsed(dur) if dur is not None else "",
        "attempts": max(1, int(entry.get("attempts") or 1)),
        "prior_duration_s": prior,
        "current_phase": entry.get("current_phase"),
        "phases": phases,
        "phases_summary": phases_summary,
    }
    formatted["tooltip"] = _timing_tooltip(formatted)
    return formatted


def pr_timing_view(session_dir: Path, *, running_info: dict | None = None,
                   now: float | None = None) -> dict:
    """Normalized timing view for dashboard cards, repo table, PR detail, and live API."""
    raw = review_timing.load(session_dir) or {}
    cur_raw = raw.get("current") if isinstance(raw.get("current"), dict) else None
    completed_raw = raw.get("last_completed") if isinstance(raw.get("last_completed"), dict) else None
    hist_raw = raw.get("history") if isinstance(raw.get("history"), list) else []

    active = None
    if running_info:
        if cur_raw and cur_raw.get("status") == "running":
            active = _format_run_entry(cur_raw, now=now)
        else:
            started_at = str(running_info.get("started_at") or "")
            started_ts = running_info.get("started_ts")
            if started_ts is None:
                started_ts = review_timing.parse_iso_timestamp(started_at)
            active = _format_run_entry({
                "status": "running",
                "started_at": started_at,
                "started_ts": started_ts,
                "effective_started_ts": started_ts,
                "phases": [],
            }, now=now)

    completed = _format_run_entry(completed_raw, now=now)
    latest = _format_run_entry(cur_raw, now=now)
    history = [h for h in (_format_run_entry(item, now=now) for item in hist_raw) if h]
    return {
        "active": active,
        "completed": completed,
        "latest": latest,
        "history": history,
    }


def _read_rounds(session_dir: Path) -> int:
    """Rounds from rounds.txt; fallback 1 for legacy sessions; garbage → 1."""
    path = session_dir / "rounds.txt"
    if not path.exists():
        return 1
    try:
        return max(1, int(path.read_text().strip()))
    except (OSError, ValueError):
        return 1


def pr_record(session_root: Path, owner: str, repo: str, n: int) -> dict | None:
    """Build one PR metric record. None if missing/corrupt data."""
    session_dir = session_root / owner / repo / f"pr-{n}"
    if not session_dir.is_dir():
        return None
    snapshot = _read_json(session_dir / "snapshot.json")
    findings = _read_json(session_dir / "findings.json")
    if snapshot is None or findings is None:
        return None

    answers = _read_json_list(session_dir / "answers.json")

    report = session_dir / "report.md"
    failed = report.exists() and report.read_text(
        errors="replace").startswith("# Review FAILED")

    claims = findings.get("claims", [])
    # claims.json carries the provenance (stated vs inferred) that decides
    # which verdict scale applies; findings.json only carries statuses.
    claims_json = _read_json_list(session_dir / "claims.json")
    # The same counts the PR comment shows — computed in one place so the
    # dashboard and the comment can never disagree about a number.
    counts = summary_counts(findings)
    tv = pr_timing_view(session_dir)
    completed_timing = tv["completed"]

    return {
        "pr": n,
        "title": snapshot.get("title", ""),
        "author": snapshot.get("author", ""),
        "base": snapshot.get("base", ""),
        "head": snapshot.get("head", ""),
        "verdict": _verdict_key(_overall_verdict(findings, claims_json)),
        # Rendered once here so the dashboard and the PR comment can never
        # disagree about what a verdict says.
        "verdict_label": verdict_label(
            _overall_verdict(findings, claims_json), findings, claims_json),
        "inferred": all_inferred(claims_json),
        "claims_total": len(claims),
        "bugs": counts["bugs"],
        "bug_breakdown": counts["bug_breakdown"],
        "attention": counts["attention"],
        "attention_breakdown": counts["attention_breakdown"],
        "doc_errors": counts["doc_errors"],
        "doc_breakdown": counts["doc_breakdown"],
        "code_verdict": code_review.code_verdict(findings),
        "code_label": code_review.code_verdict_label(findings),
        "code_counts": counts["code"],
        "open_questions": sum(1 for a in answers
                              if a.get("answer") in ("SKIPPED", "")),
        "rounds": _read_rounds(session_dir),
        "updated_at": _session_updated(session_dir),
        "failed": failed,
        "duration_s": completed_timing["duration_s"] if completed_timing else None,
        "duration_label": completed_timing["duration_label"] if completed_timing else "",
        "attempts": completed_timing["attempts"] if completed_timing else 1,
        "started_at": completed_timing["started_at"] if completed_timing else "",
        "finished_at": completed_timing["finished_at"] if completed_timing else "",
        "finished_rel": completed_timing["finished_rel"] if completed_timing else "",
        "timing_tooltip": completed_timing["tooltip"] if completed_timing else "",
    }


def repo_record(session_root: Path, owner: str, repo: str) -> dict | None:
    """Build one repo aggregate record. None if repo has no review data."""
    dirs = [d for d in _session_dirs(session_root)
            if d.parent.parent.name == owner and d.parent.name == repo]
    if not dirs:
        return None
    prs = []
    for d in dirs:
        n = int(d.name.split("-")[1])
        rec = pr_record(session_root, owner, repo, n)
        if rec is not None:
            prs.append(rec)
    prs.sort(key=lambda r: r["updated_at"], reverse=True)
    verdict_count = {v: 0 for v in VERDICTS}
    for r in prs:
        if not r["failed"]:
            verdict_count[r["verdict"]] = verdict_count.get(r["verdict"], 0) + 1
    return {
        "owner": owner,
        "repo": repo,
        "prs_total": len(prs),
        "bugs_total": sum(r["bugs"] for r in prs),
        "attention_total": sum(r["attention"] for r in prs),
        "doc_errors_total": sum(r["doc_errors"] for r in prs),
        "verdict_count": verdict_count,
        "prs": prs,
    }


def pr_detail(session_root: Path, owner: str, repo: str, n: int) -> dict | None:
    """Full data for the PR detail page (claims merged with claim text)."""
    rec = pr_record(session_root, owner, repo, n)
    if rec is None:
        return None
    session_dir = session_root / owner / repo / f"pr-{n}"
    snapshot = _read_json(session_dir / "snapshot.json")
    findings = _read_json(session_dir / "findings.json")
    claims_json = _read_json_list(session_dir / "claims.json")
    by_id = {c.get("id"): c for c in claims_json if isinstance(c, dict)}

    claims = []
    for fc in findings.get("claims", []):
        base = by_id.get(fc.get("id"), {})
        claims.append({
            "id": fc.get("id", ""),
            "text": base.get("text", ""),
            "category": base.get("category", ""),
            "source": base.get("source", "stated"),
            "status": fc.get("status", ""),
            "evidence": fc.get("evidence", []),
            "note": fc.get("note", ""),
        })

    answers = _read_json_list(session_dir / "answers.json")
    running_info = review_process_info(session_dir)

    return {
        "pr": rec,
        "title": snapshot.get("title", ""),
        "body": snapshot.get("body", ""),
        "head_sha": snapshot.get("head_sha", ""),
        "code_reviewed": code_review.reviewed(findings),
        "code": code_review.by_severity(findings.get("code") or []),
        "code_rejected": findings.get("code_rejected") or [],
        "claims": claims,
        "docs": findings.get("docs", []),
        "impact": findings.get("impact", []),
        "threads": findings.get("threads", []),
        "answers": answers,
        "timing": pr_timing_view(session_dir, running_info=running_info),
    }


def open_prs(session_root: Path, owner: str, repo: str, gh=None) -> list[dict]:
    """Merge GitHub open PRs with session state.

    Returns rows: {pr, title, draft, status, rounds, bugs, doc_errors,
    unavailable} sorted by pr desc.
    status: reviewed | reviewing | failed | not_reviewed.
    gh failure → rows for reviewed sessions only, unavailable=True.
    """
    if gh is None:
        from src.gh import run_gh
        gh = run_gh
    rows = []
    unavailable = False
    try:
        prs = gh(["api", f"repos/{owner}/{repo}/pulls?state=open", "--paginate"])
    except (RuntimeError, OSError):
        prs = []
        unavailable = True

    session_dir = session_root / owner / repo
    seen = set()
    for p in prs:
        if not isinstance(p, dict) or "number" not in p:
            continue
        try:
            n = int(p["number"])
        except (ValueError, TypeError):
            continue
        seen.add(n)
        d = session_dir / f"pr-{n}"
        info = review_process_info(d)
        if info:  # lock sống → đang review/re-review (kể cả khi đã có findings)
            rec = pr_record(session_root, owner, repo, n) if (d / "findings.json").exists() else None
            bugs = rec["bugs"] if rec else None
            attention = rec["attention"] if rec else None
            doc_errors = rec["doc_errors"] if rec else None
            issues = (bugs + attention + doc_errors) if rec else None
            active_t = pr_timing_view(d, running_info=info)["active"] or {}
            rows.append({
                "pr": n, "title": p.get("title", ""),
                "draft": bool(p.get("draft")),
                "status": "reviewing", "rounds": None,
                "pid": info["pid"],
                "started_at": info["started_at"],
                "started_hhmm": active_t.get("started_hhmm", ""),
                "started_ts": active_t.get("started_ts"),
                "effective_started_ts": active_t.get("effective_started_ts"),
                "elapsed_seconds": active_t.get("elapsed_seconds"),
                "elapsed_label": active_t.get("elapsed_label", ""),
                "current_phase": active_t.get("current_phase"),
                "attempts": active_t.get("attempts", 1),
                "duration_s": None,
                "duration_label": "",
                "finished_rel": "",
                "timing_tooltip": active_t.get("tooltip", ""),
                "bugs": bugs,
                "attention": attention,
                "doc_errors": doc_errors,
                "issues": issues,
                "unavailable": unavailable,
            })
        elif (d / "findings.json").exists():
            rec = pr_record(session_root, owner, repo, n)
            bugs = rec["bugs"] if rec else 0
            attention = rec["attention"] if rec else 0
            doc_errors = rec["doc_errors"] if rec else 0
            issues = bugs + attention + doc_errors
            rows.append({
                "pr": n, "title": p.get("title", ""),
                "draft": bool(p.get("draft")),
                "status": "reviewed",
                "rounds": _read_rounds(d),
                "duration_s": rec["duration_s"] if rec else None,
                "duration_label": rec["duration_label"] if rec else "",
                "attempts": rec["attempts"] if rec else 1,
                "started_at": rec["started_at"] if rec else "",
                "finished_at": rec["finished_at"] if rec else "",
                "finished_rel": rec["finished_rel"] if rec else "",
                "timing_tooltip": rec["timing_tooltip"] if rec else "",
                "bugs": bugs,
                "attention": attention,
                "doc_errors": doc_errors,
                "issues": issues,
                "unavailable": unavailable,
            })
        elif d.exists():
            # Session tồn tại nhưng không có findings và không có review đang
            # chạy → review bị gián đoạn (crash/SIGKILL/treo) → đánh dấu failed
            # thay vì "reviewing" vĩnh viễn.
            latest_t = pr_timing_view(d)["latest"]
            rows.append({
                "pr": n, "title": p.get("title", ""),
                "draft": bool(p.get("draft")),
                "status": "failed", "rounds": None,
                "duration_s": latest_t["duration_s"] if latest_t else None,
                "duration_label": latest_t["duration_label"] if latest_t else "",
                "attempts": latest_t["attempts"] if latest_t else 1,
                "finished_rel": latest_t["finished_rel"] if latest_t else "",
                "timing_status": latest_t["status"] if latest_t else "",
                "timing_tooltip": latest_t["tooltip"] if latest_t else "",
                "bugs": None, "attention": None, "doc_errors": None, "issues": None,
                "unavailable": unavailable,
            })
        else:
            rows.append({
                "pr": n, "title": p.get("title", ""),
                "draft": bool(p.get("draft")),
                "status": "not_reviewed", "rounds": None,
                "duration_s": None, "duration_label": "",
                "attempts": 1, "finished_rel": "", "timing_tooltip": "",
                "bugs": None, "attention": None, "doc_errors": None, "issues": None,
                "unavailable": unavailable,
            })

    if unavailable:
        # gh lỗi → fallback: PR đã review từ sessions
        for d in sorted((session_root / owner / repo).glob("pr-*")):
            n = int(d.name.split("-")[1])
            if n in seen:
                continue
            if (d / "findings.json").exists():
                rec = pr_record(session_root, owner, repo, n)
                bugs = rec["bugs"] if rec else 0
                attention = rec["attention"] if rec else 0
                doc_errors = rec["doc_errors"] if rec else 0
                issues = bugs + attention + doc_errors
                rows.append({
                    "pr": n, "title": "", "draft": False,
                    "status": "reviewed",
                    "rounds": _read_rounds(d),
                    "duration_s": rec["duration_s"] if rec else None,
                    "duration_label": rec["duration_label"] if rec else "",
                    "attempts": rec["attempts"] if rec else 1,
                    "finished_rel": rec["finished_rel"] if rec else "",
                    "timing_tooltip": rec["timing_tooltip"] if rec else "",
                    "bugs": bugs,
                    "attention": attention,
                    "doc_errors": doc_errors,
                    "issues": issues,
                    "unavailable": True,
                })

    rows.sort(key=lambda r: r["pr"], reverse=True)
    return rows


def repo_open_summary(session_root: Path, owner: str, repo: str, gh=None) -> dict:
    """Aggregate open PRs and issues for the repo card (skipping merged PRs)."""
    rows = open_prs(session_root, owner, repo, gh=gh)
    active = [p for p in rows if p["status"] in ("reviewing", "reviewed", "failed")]
    reviewed = [p for p in rows if p["status"] == "reviewed"]

    bugs_total = sum(p.get("bugs") or 0 for p in reviewed)
    attention_total = sum(p.get("attention") or 0 for p in reviewed)
    doc_errors_total = sum(p.get("doc_errors") or 0 for p in reviewed)
    issues_total = bugs_total + attention_total + doc_errors_total

    return {
        "owner": owner,
        "repo": repo,
        "prs_total": len(active),
        "bugs_total": bugs_total,
        "attention_total": attention_total,
        "doc_errors_total": doc_errors_total,
        "issues_total": issues_total,
        "active_prs": active,
        "active_prs_count": len(active),
        "has_data": len(active) > 0 or (session_root / owner / repo).is_dir(),
    }


def review_process_info(session_dir: Path) -> dict | None:
    """PID + started_at of a running review, or None if not running/stale.

    Reads session_dir/review.lock (JSON {pid, started_at}); lock without a
    live PID is treated as stale (not running).
    """
    lock = session_dir / "review.lock"
    if not lock.exists():
        return None
    try:
        import json as _json

        meta = _json.loads(lock.read_text())
        pid = int(meta.get("pid", 0))
        started_at = meta.get("started_at", "")
        raw_ts = meta.get("started_ts")
        started_ts = (int(raw_ts) if isinstance(raw_ts, (int, float))
                      else review_timing.parse_iso_timestamp(started_at))
    except (ValueError, OSError, _json.JSONDecodeError):
        return None
    if pid <= 0:
        return None
    try:
        import os as _os

        _os.kill(pid, 0)
    except ProcessLookupError:
        return None
    except PermissionError:
        pass
    return {"pid": pid, "started_at": started_at, "started_ts": started_ts}
