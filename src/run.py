"""CLI entry: orchestrates 5 phase. Usage:
harness-pr-review <owner>/<repo> <pr> [--skip-human] [--force] [--no-post]
                  [--fixtures DIR] [--dry-run]
harness-pr-review doctor
harness-pr-review clean [--dry-run]
"""
import argparse
import importlib.metadata
import json
import sys
from pathlib import Path

from src.config import PROVIDERS, load_config
from src.gh import gh_available, run_gh
from src.claims import all_inferred
from src import checkpoint, retry_state, review_timing
from src.review_budget import ReviewIncomplete
from src.review_proc import (EXIT_INCOMPLETE, format_elapsed,
                             list_running_processes, review_lock_alive,
                             stop_all_processes, stop_by_pid, stop_review,
                             stop_autoreview)
from src.human_gate import run_gate
from src.session_clean import clean_sessions
from src.synthesize import (build_comment, build_ping, build_report,
                            build_start_ping, find_report_comment,
                            post_comment, post_ping)
from src.verify import run_verify, setup_workspace


def _doctor() -> int:
    """Check readiness: Python, gh, the selected backend, config. Exit 0 if ready."""
    import platform

    ok = True
    py = platform.python_version_tuple()
    if (int(py[0]), int(py[1])) >= (3, 10):
        print(f"✓ Python 3.10+ ({platform.python_version()})")
    else:
        print(f"✗ Python 3.10+ required, found {platform.python_version()}")
        ok = False

    if gh_available():
        try:
            user = run_gh(["api", "user"])
            print(f"✓ gh CLI installed + authenticated ({user.get('login', '?')})")
        except RuntimeError:
            print("✗ gh CLI installed but not authenticated — run `gh auth login`")
            ok = False
    else:
        print("✗ gh CLI not installed — install GitHub CLI and run `gh auth login`")
        ok = False

    cfg = load_config()
    if cfg.provider not in PROVIDERS:
        print(f"✗ HARNESS_PROVIDER={cfg.provider!r} unknown — expected one of: "
              f"{', '.join(PROVIDERS)}")
        ok = False
    elif cfg.provider == "claude":
        print(f"✓ provider: claude (model {cfg.claude_model})")
        from src import claude_cli

        installed = claude_cli.version() if claude_cli.available() else ""
        if installed:
            print(f"✓ claude CLI installed ({installed})")
            print("· the CLI carries its own credentials — no API key needed here")
        else:
            print("✗ claude CLI not found on PATH — install Claude Code: "
                  "https://claude.com/claude-code")
            ok = False
    elif cfg.provider == "codex":
        print(f"✓ provider: codex (model {cfg.codex_model})")
        from src import codex_cli

        installed = codex_cli.version() if codex_cli.available() else ""
        if installed:
            print(f"✓ codex CLI installed ({installed})")
            print("· the CLI carries its own credentials — no API key needed here")
        else:
            print("✗ codex CLI not found on PATH — install Codex CLI")
            ok = False
    elif cfg.provider == "agy":
        print(f"✓ provider: agy (model {cfg.agy_model})")
        from src import agy_cli

        installed = agy_cli.version() if agy_cli.available() else ""
        if installed:
            print(f"✓ agy CLI installed ({installed})")
            print("· the CLI carries its own credentials — no API key needed here")
        else:
            print("✗ agy CLI not found on PATH — install Antigravity CLI")
            ok = False
    else:
        print(f"✓ provider: deepseek (model {cfg.model})")
        if cfg.api_key:
            print("✓ DEEPSEEK_API_KEY set")
        else:
            print("✗ DEEPSEEK_API_KEY not set — see .env.example")
            ok = False

        try:
            importlib.metadata.version("deepseek-harness-sdk")
            print(f"✓ deepseek-harness-sdk installed "
                  f"({importlib.metadata.version('deepseek-harness-sdk')})")
        except importlib.metadata.PackageNotFoundError:
            print("✗ deepseek-harness-sdk not installed — run `pip install -e '.[dev]'`")
            ok = False

    from src.autoreview_config import load_config as load_autoreview_config

    config_path = Path("autoreview.yml")
    if config_path.exists():
        try:
            acfg = load_autoreview_config(config_path)
            print(f"✓ autoreview.yml valid ({len(acfg['repos'])} repos)")
        except (ValueError, OSError) as e:
            print(f"✗ autoreview.yml invalid: {e}")
            ok = False
    else:
        print("· autoreview.yml not found (optional — only needed for auto review)")

    if ok:
        print("\nReady. Run: harness-pr-review owner/repo 123")
        print("Web dashboard: harness-pr-review web  →  http://127.0.0.1:6789")
    return 0 if ok else 1


def _web() -> int:
    """Launch the web dashboard on 127.0.0.1:6789."""
    try:
        import uvicorn
    except ModuleNotFoundError:
        print("Web dashboard requires the 'web' extras. "
              "Reinstall with:\n"
              "  pip install -U 'deepseek-harness-pr-review[web] @ "
              "git+https://github.com/nexpeakcore/deepseek-harness-pr-review.git'\n"
              "(or re-run the one-liner installer, which includes them)",
              file=sys.stderr)
        return 1

    from web.server import app

    uvicorn.run(app, host="127.0.0.1", port=6789)
    return 0


def _load_or_skip(name: str, session_dir: Path, force: bool) -> dict | list | None:
    path = session_dir / name
    if path.exists() and not force:
        return json.loads(path.read_text())
    return None


def _write_failed_report(session_dir: Path, error: Exception) -> None:
    lines = [
        "# Review FAILED",
        "",
        f"- Error: {error}",
        f"- Failed phase: see stderr",
        f"- Existing artifacts: {[p.name for p in sorted(session_dir.iterdir()) if p.is_file()]}",
        "",
    ]
    (session_dir / "report.md").write_text("\n".join(lines))


def _post_inline_review(owner: str, repo: str, num: int, snapshot: dict,
                        findings: dict) -> None:
    """Post confirmed blocker/major code issues on their lines. Never fails the review.

    The report comment already carries every issue; inline comments are the
    delivery on top. GitHub rejecting one — a line that moved, a permission —
    must not cost the review that produced it.
    """
    from src.code_review import post_inline_review

    try:
        result = post_inline_review(owner, repo, num, snapshot, findings)
    except (RuntimeError, OSError) as e:
        print(f"warning: could not post inline code comments: {e}", file=sys.stderr)
        return
    skipped = ", ".join(f"{n} {why.replace('_', ' ')}"
                        for why, n in result["skipped"].items() if n)
    if result["posted"] or skipped:
        print(f"Inline code comments: {result['posted']} posted"
              + (f" (skipped: {skipped})" if skipped else "") + ".")


def _post_round_ping(owner: str, repo: str, num: int, snapshot: dict,
                     findings: dict, session_dir: Path,
                     claims: list[dict] | None = None,
                     duration_s: int | None = None) -> None:
    """Post the short per-round comment. Never fails the review.

    The full report comment is edited in place and GitHub notifies nobody about
    an edit, so this new comment is the only thing that actually reaches a
    subscriber. Losing the ping is annoying; losing the review because the ping
    failed would be worse.
    """
    try:
        report = find_report_comment(owner, repo, num)
        post_ping(owner, repo, num,
                  build_ping(snapshot, findings,
                             rounds=_read_rounds(session_dir),
                             report_url=(report or {}).get("html_url"),
                             claims=claims,
                             duration_s=duration_s))
        print("Posted round ping.")
    except (RuntimeError, OSError) as e:
        print(f"warning: could not post round ping: {e}", file=sys.stderr)


START_STATE = "start-ping.json"


def _post_start_ping(owner: str, repo: str, num: int, snapshot: dict,
                     session_dir: Path) -> None:
    """Announce that a review round has started. Never fails the review.

    Posted once per round and head. The poller resumes a review that ran out
    of time and retries one that failed; both are the same round, and saying
    "started" again on every pass would bury the PR in identical comments.
    """
    state = {"head_sha": snapshot.get("head_sha", ""),
             "round": (_read_rounds(session_dir) or 0) + 1}
    path = session_dir / START_STATE
    try:
        if json.loads(path.read_text()) == state:
            return
    except (OSError, json.JSONDecodeError):
        pass
    try:
        post_ping(owner, repo, num,
                  build_start_ping(snapshot, rounds=state["round"]))
    except (RuntimeError, OSError) as e:
        print(f"warning: could not post start comment: {e}", file=sys.stderr)
        return
    try:
        path.write_text(json.dumps(state))
    except OSError:
        pass  # worst case the next attempt announces the round twice
    print("Posted start comment.", flush=True)


def _read_rounds(session_dir: Path) -> int | None:
    """Current review-round count, or None if unknown/unreadable."""
    try:
        return int((session_dir / "rounds.txt").read_text().strip())
    except (OSError, ValueError):
        return None


def _bump_rounds(session_dir: Path) -> None:
    """Increment the review-round counter for a session (after a verify pass)."""
    path = session_dir / "rounds.txt"
    try:
        current = int(path.read_text().strip() or "0")
    except (OSError, ValueError):
        current = 0
    path.write_text(str(current + 1))


def _phase(step: int, title: str, detail: str = "") -> None:
    """One line per phase, flushed.

    The dashboard tails review.log live, but a review used to print nothing at
    all until it finished — so for the several minutes that verify takes, the
    panel read "(no output yet)" and a healthy review was indistinguishable
    from a hung one.
    """
    print(f"[{step}/5] {title}" + (f" — {detail}" if detail else ""), flush=True)


def _review_lock_path(session_dir: Path) -> Path:
    return session_dir / "review.lock"


def _acquire_review_lock(session_dir: Path) -> bool:
    """Create the per-PR review lock (JSON {pid, started_at}).

    Same file the web dashboard and the autoreview poller read, so manual CLI
    reviews, web-triggered reviews, and the poller mutually exclude each other
    on the same PR (shared workspace, shared comment). Returns False if a live
    review already holds the lock.

    A lock whose PID is dead is stale (review crashed / was SIGKILLed) and is
    reclaimed: otherwise one hard crash would wedge that PR forever for the
    CLI and the poller, which call this directly and have no dashboard to
    clean up after them.
    """
    import os as _os
    import time as _time

    lock = _review_lock_path(session_dir)
    lock.parent.mkdir(parents=True, exist_ok=True)
    for attempt in (1, 2):
        try:
            fd = _os.open(lock, _os.O_CREAT | _os.O_EXCL | _os.O_WRONLY)
        except FileExistsError:
            if attempt == 2 or review_lock_alive(lock):
                return False
            print("[harness] reclaiming stale review.lock (PID dead — "
                  "previous review crashed)", file=sys.stderr)
            try:
                lock.unlink()
            except FileNotFoundError:
                pass  # another process won the race; retry decides
            except OSError:
                return False
            continue
        now_ts = _time.time()
        with _os.fdopen(fd, "w") as f:
            json.dump({"pid": _os.getpid(),
                       "started_at": _time.strftime("%Y-%m-%dT%H:%M:%S",
                                                    _time.localtime(now_ts)),
                       "started_ts": int(now_ts)}, f)
        return True
    return False


def _release_review_lock(session_dir: Path) -> None:
    try:
        _review_lock_path(session_dir).unlink()
    except FileNotFoundError:
        pass


def _version() -> int:
    """Print the installed version."""
    try:
        ver = importlib.metadata.version("deepseek-harness-pr-review")
    except importlib.metadata.PackageNotFoundError:
        ver = "dev (not installed via pip)"
    print(ver)
    return 0


def _update() -> int:
    """Self-update from GitHub: pip install -U git+URL."""
    import subprocess

    try:
        old = importlib.metadata.version("deepseek-harness-pr-review")
    except importlib.metadata.PackageNotFoundError:
        old = "dev (not installed via pip)"
    print(f"Current version: {old}")
    print("Updating from GitHub...")
    proc = subprocess.run(
        [sys.executable, "-m", "pip", "install", "-U",
         "deepseek-harness-pr-review[web] @ "
         "git+https://github.com/nexpeakcore/deepseek-harness-pr-review.git"],
        capture_output=True, text=True)
    if proc.returncode != 0:
        print(f"Update failed:\n{proc.stderr[-2000:]}", file=sys.stderr)
        return 1
    try:
        new = importlib.metadata.version("deepseek-harness-pr-review")
    except importlib.metadata.PackageNotFoundError:
        new = "?"
    print(f"Updated: {old} → {new}")
    print("Note: restart a running web dashboard to pick up the new code.")
    return 0


def _setup_signal_handler() -> None:
    """Ensure SIGTERM / SIGINT raise SystemExit so 'finally' blocks execute."""
    import signal

    def _handler(signum, frame):
        sys.exit(128 + signum)

    try:
        signal.signal(signal.SIGTERM, _handler)
        signal.signal(signal.SIGINT, _handler)
    except (ValueError, OSError):
        pass


def _cmd_ps(session_root: Path) -> int:
    """List running review processes and background autoreview daemon."""
    procs = list_running_processes(session_root)
    if not procs:
        print("No active review or autoreview processes.")
        return 0

    print(f"{'PID':<8} {'TYPE':<12} {'TARGET':<26} {'ELAPSED':<10} CURRENT PHASE / LOG")
    for p in procs:
        pid = str(p["pid"])
        ptype = p["type"]
        target = str(p["target"])
        elapsed = format_elapsed(p["elapsed_seconds"])
        last_log = p.get("last_log") or ""
        if len(last_log) > 60:
            last_log = last_log[:57] + "..."
        print(f"{pid:<8} {ptype:<12} {target:<26} {elapsed:<10} {last_log}")
    return 0


def _cmd_ps_entry(argv: list[str], session_root: Path) -> int:
    parser = argparse.ArgumentParser(
        prog="harness-pr-review ps",
        description="List currently running review and background processes.")
    parser.parse_args(argv)
    return _cmd_ps(session_root)


def _cmd_stop(argv: list[str], session_root: Path) -> int:
    parser = argparse.ArgumentParser(
        prog="harness-pr-review stop",
        description="Stop running review or background processes.")
    parser.add_argument("target", nargs="?",
                        help="PID, owner/repo, owner/repo#n, or 'autoreview'")
    parser.add_argument("pr_number", nargs="?", type=int,
                        help="PR number (if target is owner/repo)")
    parser.add_argument("--all", action="store_true",
                        help="stop all running review and background processes")
    args = parser.parse_args(argv)

    if args.all or args.target in ("all", "--all"):
        stopped = stop_all_processes(session_root)
        if not stopped:
            print("No running processes to stop.")
            return 0
        print(f"Stopped {len(stopped)} process{'es' if len(stopped) != 1 else ''}:")
        for s in stopped:
            print(f"  - {s.get('message', '')}")
        return 0

    if not args.target:
        procs = list_running_processes(session_root)
        if not procs:
            print("No running processes to stop.")
            return 0
        print("Specify a process to stop, or use --all:")
        print("usage: harness-pr-review stop <pid | owner/repo#n | autoreview | --all>\n")
        print("Currently running:")
        _cmd_ps(session_root)
        return 1

    target = args.target.strip()
    if target.isdigit():
        res = stop_by_pid(session_root, int(target))
        print(res["message"])
        return 0 if res["ok"] else 1

    if target.lower() in ("autoreview", "daemon"):
        res = stop_autoreview()
        print(res["message"])
        return 0 if res["ok"] else 1

    from src.repo_ref import parse_pr, parse_repo
    try:
        if "#" in target or "/pull/" in target:
            owner, repo, pr_num = parse_pr(target)
        elif args.pr_number is not None:
            owner, repo = parse_repo(target)
            pr_num = args.pr_number
        else:
            owner, repo, pr_num = parse_pr(target)
    except ValueError as e:
        print(f"error: cannot parse PR or process target: {target!r} ({e})",
              file=sys.stderr)
        return 2

    res = stop_review(session_root, owner, repo, int(pr_num))
    print(res["message"])
    return 0 if res["ok"] else 1


def _cmd_clean(argv: list[str], session_root: Path) -> int:
    """Delete the sessions of PRs that are closed or merged."""
    parser = argparse.ArgumentParser(
        prog="harness-pr-review clean",
        description="Delete review sessions whose PR is closed or merged. "
                    "Sessions of open PRs, of PRs GitHub can't be asked about, "
                    "and of reviews still running are kept.")
    parser.add_argument("--dry-run", action="store_true",
                        help="list what would be removed, delete nothing")
    args = parser.parse_args(argv)
    if not gh_available():
        print("gh CLI not installed or not authenticated (gh auth login)",
              file=sys.stderr)
        return 2
    res = clean_sessions(session_root, dry_run=args.dry_run)
    verb = "Would remove" if args.dry_run else "Removed"
    for path in res["removed"]:
        print(f"{verb} {path}")
    for path in res["busy"]:
        print(f"Skipped (review running) {path}")
    for path in res["unknown"]:
        print(f"Skipped (PR state unavailable) {path}")
    print(f"{verb}: {len(res['removed'])} closed/merged session(s); "
          f"kept {res['open']} open, {len(res['busy'])} busy, "
          f"{len(res['unknown'])} unknown.")
    return 0


def main(argv: list[str] | None = None) -> int:
    raw_args = list(argv) if argv is not None else sys.argv[1:]
    if raw_args and raw_args[0] == "clean":
        cfg = load_config()
        return _cmd_clean(raw_args[1:], cfg.session_root)
    if raw_args and raw_args[0] in ("ps", "list"):
        cfg = load_config()
        return _cmd_ps_entry(raw_args[1:], cfg.session_root)
    if raw_args and raw_args[0] == "stop":
        cfg = load_config()
        return _cmd_stop(raw_args[1:], cfg.session_root)

    parser = argparse.ArgumentParser(prog="harness-pr-review")
    parser.add_argument("pr", nargs="?", help="<owner>/<repo> <pr-number> or owner/repo#n")
    parser.add_argument("number", nargs="?", type=int,
                        help="PR number (omit if pr = owner/repo#n)")
    parser.add_argument("--skip-human", action="store_true",
                        help="don't ask, mark as SKIPPED")
    parser.add_argument("--force", action="store_true",
                        help="re-run phases that already have results")
    parser.add_argument("--resume", action="store_true",
                        help="with --force: keep the snapshot, claims and finished "
                             "agents of an interrupted review of the same head, "
                             "and run only what is missing")
    parser.add_argument("--no-post", action="store_true",
                        help="don't post a comment on the PR")
    parser.add_argument("--no-ping", action="store_true",
                        help="don't post the short per-round comment")
    parser.add_argument("--dry-run", action="store_true",
                        help="only build the report, don't post")
    parser.add_argument("--fixtures", type=Path, default=None,
                        help="directory containing snapshot.json/claims.json/findings.json "
                             "(for e2e, skips gh & model)")
    parser.add_argument("--version", action="store_true",
                        help="print the installed version")
    parser.add_argument("--all", action="store_true",
                        help="stop all running review processes (with stop)")
    parser.add_argument("doctor", nargs="?",
                        help="check readiness (Python, gh, agent backend)")
    parser.add_argument("update", nargs="?", help="self-update from GitHub")
    parser.add_argument("web", nargs="?", help="open the web dashboard at http://127.0.0.1:6789")
    parser.add_argument("ps", nargs="?",
                        help="list running review and background processes (alias: list)")
    parser.add_argument("stop", nargs="?",
                        help="stop a running review or process (by PID, repo#n, or --all)")
    parser.add_argument("clean", nargs="?",
                        help="delete sessions of closed/merged PRs (--dry-run to preview)")
    args = parser.parse_args(argv)

    if args.version:
        return _version()
    if args.doctor == "doctor" or args.pr == "doctor":
        return _doctor()
    if args.update == "update" or args.pr == "update":
        return _update()
    if args.web == "web" or args.pr == "web":
        return _web()
    if args.ps == "ps" or args.pr in ("ps", "list"):
        cfg = load_config()
        return _cmd_ps_entry([], cfg.session_root)
    if args.stop == "stop" or args.pr == "stop":
        cfg = load_config()
        return _cmd_stop(raw_args[1:] if raw_args else [], cfg.session_root)
    if args.pr is None:
        parser.print_help()
        return 2

    from src.repo_ref import parse_pr, parse_repo

    try:
        if "#" in args.pr or "/pull/" in args.pr:
            owner, repo, pr_num = parse_pr(args.pr)
        elif args.number is not None:
            owner, repo = parse_repo(args.pr)
            pr_num = args.number
        else:
            owner, repo, pr_num = parse_pr(args.pr)
        num = str(pr_num)
    except ValueError as e:
        print(f"usage: harness-pr-review <owner>/<repo> <pr-number> "
              f"(or GitHub URL / owner/repo#n)", file=sys.stderr)
        print(f"error: {e}", file=sys.stderr)
        return 2
    if not num.isdigit():
        print(f"invalid PR number: {num}", file=sys.stderr)
        return 2

    cfg = load_config()
    if cfg.provider not in PROVIDERS:
        print(f"unknown HARNESS_PROVIDER={cfg.provider!r} — expected one of: "
              f"{', '.join(PROVIDERS)}", file=sys.stderr)
        return 2
    if cfg.needs_deepseek_key and not cfg.api_key and args.fixtures is None:
        print("DEEPSEEK_API_KEY not set (see .env.example)", file=sys.stderr)
        return 3
    if not gh_available() and args.fixtures is None:
        print("gh CLI not installed or not authenticated (gh auth login)", file=sys.stderr)
        return 2

    session_dir = cfg.session_root / owner / repo / f"pr-{num}"
    session_dir.mkdir(parents=True, exist_ok=True)

    # Per-PR lock: manual CLI, web trigger, và poller loại trừ nhau trên cùng
    # một PR (workspace dùng chung, comment idempotent). Fixtures mode không
    # chạy verify nên không cần lock.
    locked = False
    timer: review_timing.RunTimer | None = None
    if args.fixtures is None:
        if not _acquire_review_lock(session_dir):
            print("review already running for this PR "
                  "(review.lock held)", file=sys.stderr)
            return 1
        locked = True
        _setup_signal_handler()
        will_verify = args.force or not (session_dir / "findings.json").exists()
        projected_round = ((_read_rounds(session_dir) or 0) + 1
                           if will_verify else _read_rounds(session_dir))
        timer = review_timing.RunTimer(
            session_dir, round_num=projected_round, resume=args.resume)
        timer.start()

    try:
        if args.fixtures is not None:
            for name in ("snapshot.json", "claims.json", "findings.json"):
                src = args.fixtures / name
                if not src.exists():
                    print(f"missing fixture: {src}", file=sys.stderr)
                    return 2
                (session_dir / name).write_text(src.read_text())
            findings = json.loads((session_dir / "findings.json").read_text())
        else:
            from src.snapshot import build_snapshot
            from src.claims import extract_claims

            # --force re-runs everything; --resume is --force that keeps what an
            # interrupted review of this same head already produced. It is the
            # poller's retry of a review that was killed or ran out of time.
            fresh = args.force and not args.resume
            if fresh:
                checkpoint.clear(session_dir)
            snapshot = _load_or_skip("snapshot.json", session_dir, fresh)
            if snapshot is None:
                with timer.phase("snapshot") as p:
                    _phase(1, "snapshot", f"{owner}/{repo}#{num}")
                    snapshot = build_snapshot(owner, repo, int(num), session_dir)
                    p.detail = (f"{len(snapshot['files'])} files, "
                                f"{len(snapshot['commits'])} commits")
            else:
                timer.mark_skipped(
                    "snapshot",
                    detail=f"{len(snapshot['files'])} files, "
                           f"{len(snapshot['commits'])} commits (cached)")
            timer.set_head_sha(snapshot.get("head_sha", ""))
            _phase(1, "snapshot", f"{len(snapshot['files'])} files, "
                                  f"{len(snapshot['commits'])} commits")
            # Only when verify is going to run: re-posting a cached review is
            # not a new round and has nothing to announce.
            if not (args.dry_run or args.no_post or args.no_ping) and (
                    args.force or not (session_dir / "findings.json").exists()):
                _post_start_ping(owner, repo, int(num), snapshot, session_dir)

            claims = _load_or_skip("claims.json", session_dir, fresh)
            if claims is None:
                with timer.phase("claims") as p:
                    _phase(2, "claims", "reading the PR description")
                    claims = extract_claims(snapshot, cfg.phase_cfg(), session_dir)
                    source = "inferred from code" if all_inferred(claims) else "from description"
                    p.detail = f"{len(claims)} claims {source}"
            else:
                source = "inferred from code" if all_inferred(claims) else "from description"
                timer.mark_skipped("claims", detail=f"{len(claims)} claims {source} (cached)")
            _phase(2, "claims", f"{len(claims)} claims {source}")

            findings = _load_or_skip("findings.json", session_dir, args.force)
            if findings is None:
                workspace = session_dir / "workspace"
                with timer.phase("workspace"):
                    _phase(3, "workspace", "cloning + checking out the PR head")
                    from src.verify import StaleSnapshotError

                    try:
                        setup_workspace(owner, repo, int(num), workspace,
                                        head_sha=snapshot.get("head_sha"))
                    except StaleSnapshotError:
                        # The snapshot names a commit a force-push removed. Drop it
                        # and the claims read from it, so the next run — the same
                        # command again, or the poller's — starts from the PR as it
                        # is now instead of from the missing commit.
                        for name in ("snapshot.json", "claims.json"):
                            (session_dir / name).unlink(missing_ok=True)
                        raise
                head = snapshot.get("head_sha", "")
                spent = retry_state.incomplete_count(session_dir, head)
                try:
                    with timer.phase("verify"):
                        _phase(4, "verify", "starting agents")
                        # The last allowed attempt ships what it has, gaps and
                        # all: a review that defers forever is no review.
                        findings = run_verify(
                            cfg.phase_cfg(), workspace, session_dir, snapshot,
                            claims,
                            may_defer=spent + 1 < retry_state.MAX_INCOMPLETE_ATTEMPTS)
                except ReviewIncomplete as e:
                    retry_state.record_incomplete(session_dir, head)
                    timer.finish("incomplete")
                    print(f"[harness] {e}. Finished agents are saved; the next "
                          f"pass resumes (attempt {spent + 1} of "
                          f"{retry_state.MAX_INCOMPLETE_ATTEMPTS}).", flush=True)
                    return EXIT_INCOMPLETE
                (session_dir / "findings.json").write_text(
                    json.dumps(findings, indent=2))
                _bump_rounds(session_dir)
                checkpoint.clear(session_dir)
                retry_state.clear(session_dir)
            else:
                timer.mark_skipped("workspace", detail="cached")
                timer.mark_skipped("verify", detail="cached")

        report_detail = (f"{len(findings.get('claims', []))} claims, "
                         f"{len(findings.get('docs', []))} docs, "
                         f"{len(findings.get('impact', []))} impact")
        _phase(5, "report", report_detail)
        if timer is not None:
            report_ctx = timer.phase("report", detail=report_detail)
        else:
            from contextlib import nullcontext
            report_ctx = nullcontext()

        with report_ctx:
            answers = _load_or_skip("answers.json", session_dir, args.force)
            if answers is None:
                answers = run_gate(findings, session_dir,
                                   interactive=not args.skip_human)

            snapshot = json.loads((session_dir / "snapshot.json").read_text())
            claims = json.loads((session_dir / "claims.json").read_text())
            report = build_report(snapshot, claims, findings, answers, session_dir)
            print(f"Report: {session_dir / 'report.md'}")

            if not (args.dry_run or args.fixtures is not None or args.no_post):
                duration_s = timer.elapsed_seconds() if timer is not None else None
                body = build_comment(snapshot, claims, findings, answers,
                                     report_content=report,
                                     rounds=_read_rounds(session_dir),
                                     duration_s=duration_s)
                if post_comment(owner, repo, int(num), body):
                    print("Posted comment to PR.")
                else:
                    print("Comment exists — updated with full report.")
                _post_inline_review(owner, repo, int(num), snapshot, findings)
                if not args.no_ping:
                    _post_round_ping(owner, repo, int(num), snapshot, findings,
                                     session_dir, claims,
                                     duration_s=duration_s)
        if timer is not None:
            timer.finish("completed")
        return 0
    except (RuntimeError, ValueError, OSError) as e:
        if timer is not None:
            timer.finish("failed")
        print(f"Error: {e}", file=sys.stderr)
        _write_failed_report(session_dir, e)
        return 1
    finally:
        if timer is not None:
            timer.finish("stopped")
        if locked:
            _release_review_lock(session_dir)


if __name__ == "__main__":
    sys.exit(main())
