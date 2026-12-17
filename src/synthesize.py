"""Phase 5: synthesize the report + post an English comment on the PR."""
import time
from pathlib import Path

from src import code_review
from src.claims import all_inferred
from src.gh import run_gh

MARKER = "<!-- harness-pr-review -->"
# Deliberately not a superstring of MARKER: post_comment PATCHes the first
# comment containing MARKER, so a ping carrying it would be overwritten by the
# next full report. test_ping_marker_is_not_confused_with_main_marker pins this.
PING_MARKER = "<!-- harness-pr-review-ping -->"
# Same rule for the start notice: it must never be mistaken for the report.
START_MARKER = "<!-- harness-pr-review-start -->"
STATUS_LABELS = {"PASS": "Matches", "FAIL": "Mismatch", "PARTIAL": "Partial",
                 "UNVERIFIED": "Unverified"}


def _cell(text, max_len=200):
    text = str(text or "")
    if len(text) > max_len:
        text = text[:max_len] + "…"
    return text.replace("|", "\\|").replace("\n", "<br>")


def _bullet(text, max_len=100):
    text = str(text or "")
    if len(text) > max_len:
        text = text[:max_len] + "…"
    return text.replace("\n", " ")


def summary_counts(findings: dict) -> dict:
    """Headline numbers, shared by the full comment, the ping and the dashboard.

    `bugs` are things established as wrong: a claim the code contradicts, a
    requirement it breaks, a BLOCKER or MAJOR code defect the verify agent did
    not refute. `attention` is what needs a human look without being shown
    wrong: a partly-true claim, a risk to a requirement.

    Both used to be summed as "risks". Across 34 real reviews only 9 of ~90
    "risks" were the code being wrong — the rest were imprecise descriptions
    and statements the agent could not check — so the headline number said
    little about the thing a reader wanted to know.
    """
    claims = findings.get("claims", [])
    impact = findings.get("impact", [])
    docs = findings.get("docs", [])
    by_status = {k: sum(1 for c in claims if c.get("status") == k)
                 for k in ("PASS", "FAIL", "PARTIAL", "UNVERIFIED")}
    code = code_review.code_counts(findings)
    bug_breakdown = {
        "claims_fail": by_status["FAIL"],
        "impact_broken": sum(1 for i in impact if i.get("impact") == "BROKEN"),
        "code_blocker": code["blocker"],
        "code_major": code["major"],
    }
    attention_breakdown = {
        "claims_partial": by_status["PARTIAL"],
        "impact_risk": sum(1 for i in impact if i.get("impact") == "RISK"),
    }
    doc_breakdown = {s.lower(): sum(1 for d in docs if d.get("status") == s)
                     for s in ("WRONG", "FABRICATED", "STALE")}
    return {
        "claims": len(claims),
        "by_status": by_status,
        "bugs": sum(bug_breakdown.values()),
        "bug_breakdown": bug_breakdown,
        "attention": sum(attention_breakdown.values()),
        "attention_breakdown": attention_breakdown,
        "doc_errors": sum(doc_breakdown.values()),
        "doc_breakdown": doc_breakdown,
        "code": code,
    }


def _overall_verdict(findings: dict, claims: list[dict] | None = None) -> str:
    """The description axis of the review.

    CONTRADICTED, not "misleading": the verdict names what was measured — a
    claim the code contradicts — and nothing about the author's intent or the
    description's overall quality. One wrong claim out of twenty trips it, so a
    word implying the whole description is bad would itself be misleading. The
    proportion lives in verdict_label(), which every surface shows.

    When claims were inferred from the code (the PR had no usable description),
    this scale does not apply — there is no description to be accurate about —
    so those PRs get their own two verdicts. INCONSISTENT is the loud one: the
    code contradicts what the code itself implies.
    """
    statuses = [c["status"] for c in findings.get("claims", [])]
    if not statuses:
        return "NO CLAIMS"
    # A claims agent that died takes its shard's verdicts with it. Those claims
    # were never checked, so they weigh exactly as much as UNVERIFIED — without
    # this, a review that lost a third of its claims and passed the rest still
    # reported ACCURATE, which is the one thing the verdict must never do.
    missing = max(0, len(claims or []) - len(statuses))
    if all_inferred(claims):
        return "INCONSISTENT" if any(s == "FAIL" for s in statuses) else "NO DESCRIPTION"
    if any(s == "FAIL" for s in statuses):
        return "CONTRADICTED"
    if missing or any(s in ("PARTIAL", "UNVERIFIED") for s in statuses):
        return "PARTIAL"
    return "ACCURATE"


def verdict_label(verdict: str, findings: dict,
                  claims: list[dict] | None = None) -> str:
    """Human-facing verdict text, carrying the proportion behind it.

    A bare label hides the difference between 1 wrong claim out of 23 and 20 out
    of 23 — the reader needs the ratio to know whether to skim or to stop.

    The denominator comes from the claims that were *planned*, not the verdicts
    that came back: a claims agent that dies takes its shard's verdicts with it,
    and counting only survivors would quietly shrink the denominator and
    overstate how much of the description was checked.
    """
    statuses = [c.get("status") for c in findings.get("claims", [])]
    total = max(len(statuses), len(claims or []))
    noun = "claim" if total == 1 else "claims"
    fails = sum(1 for s in statuses if s == "FAIL")
    # Claims whose agent died never came back with a status; they are unproven
    # in the only sense that matters — nobody looked at them.
    unproven = (sum(1 for s in statuses if s in ("PARTIAL", "UNVERIFIED"))
                + max(0, total - len(statuses)))
    return {
        "ACCURATE": f"All {total} {noun} verified",
        "PARTIAL": f"{unproven} of {total} {noun} unproven",
        "CONTRADICTED": f"{fails} of {total} {noun} contradicted",
        "NO CLAIMS": "No claims",
        "NO DESCRIPTION": f"No description — {total} {noun} inferred from code",
        "INCONSISTENT": (f"No description — {fails} of {total} inferred "
                         f"{noun} contradicted"),
    }.get(verdict, verdict)


def _suggested_description(claims: list[dict]) -> list[str]:
    """The description the author should have written, as bullets."""
    return [f"- {c.get('text', '')}" for c in claims if c.get("text")]


def _verified_text(issue: dict) -> str:
    """confirmed / unconfirmed for issues the verify agent checks; — for MINOR."""
    if issue.get("severity") not in code_review.VERIFIED_SEVERITIES:
        return "—"
    return "confirmed" if issue.get("verified") is True else "unconfirmed"


def _code_report_lines(findings: dict) -> list[str]:
    lines = [f"## Code review — {code_review.code_verdict_label(findings)}", ""]
    if not code_review.reviewed(findings):
        return lines + ["The code axis did not run for this review.", ""]
    issues = findings.get("code", [])
    if not issues:
        lines += ["No defects found in the changed code.", ""]
    else:
        lines += ["| ID | Severity | Category | Location | Issue | Scenario | Verified |",
                  "|---|---|---|---|---|---|---|"]
        for i in code_review.by_severity(issues):
            where = f"{i.get('file', '')}:{i.get('line', '')}"
            lines.append(
                f"| {i.get('id', '')} | {i.get('severity', '')} | "
                f"{i.get('category', '')} | {_cell(where)} | {_cell(i.get('title'))} | "
                f"{_cell(i.get('scenario'))} | {_verified_text(i)} |")
        lines.append("")
    rejected = findings.get("code_rejected") or []
    if rejected:
        lines += [f"{len(rejected)} more reported issue"
                  f"{'' if len(rejected) == 1 else 's'} rejected by the verify "
                  f"agent and not shown.", ""]
    patchless = (findings.get("code_meta") or {}).get("patchless_files") or []
    if patchless:
        lines += [f"Not reviewed — GitHub sent no diff (too large): "
                  f"{', '.join(patchless)}", ""]
    return lines


def build_report(snapshot: dict, claims: list[dict], findings: dict,
                 answers: list[dict], session_dir: Path) -> str:
    """Write report.md. Returns the report content."""
    verdict = _overall_verdict(findings, claims)
    inferred = all_inferred(claims)
    text_by_id = {cl["id"]: cl.get("text", "") for cl in claims}
    lines = [
        f"# Review PR #{snapshot['pr']} — {snapshot['title']}",
        "",
        f"- Author: {snapshot['author']} | Base: {snapshot['base']} → Head: {snapshot['head']}",
        f"- Files changed: {len(snapshot['files'])} | Commits: {len(snapshot['commits'])}",
        f"## Verdict: {verdict_label(verdict, findings, claims)}",
        "",
    ]
    if inferred:
        lines += [
            "> This PR has no usable description. The claims below were "
            "reconstructed from the code, commits and linked issues, then "
            "verified against the code for internal consistency.",
            "",
            "## Suggested description",
            "",
            *_suggested_description(claims),
            "",
        ]
    lines += _code_report_lines(findings)
    lines += [
        "## Claims" + (" (inferred from code)" if inferred else ""),
        "",
        "| Claim | Content | Status | Evidence | Notes |",
        "|---|---|---|---|---|",
    ]
    for c in findings.get("claims", []):
        text = text_by_id.get(c["id"], c.get("text", ""))
        lines.append(
            f"| {c['id']} | {_cell(text)} | {STATUS_LABELS.get(c['status'], c['status'])} | "
            f"{_cell(', '.join(c.get('evidence', [])) or '-')} | {_cell(c.get('note', ''))} |")
    lines += [
        "", "## Docs vs reality", "",
        "| Doc | Status | Difference |", "|---|---|---|",
    ]
    for d in findings.get("docs", []):
        lines.append(f"| {_cell(d['path'])} | {d['status']} | {_cell(d.get('what', ''))} |")
    lines += [
        "", "## Requirement impact", "",
        "| Requirement | Impact | Detail |", "|---|---|---|",
    ]
    for i in findings.get("impact", []):
        lines.append(f"| {_cell(i['requirement'])} | {i['impact']} | {_cell(i.get('detail', ''))} |")
    lines += [
        "", "## Review threads", "",
        "| Comment | Status | Notes |", "|---|---|---|",
    ]
    for t in findings.get("threads", []):
        lines.append(f"| {_cell(t['text'], max_len=120)} | {t['status']} | {_cell(t.get('note', ''))} |")
    lines += ["", "## Confirmation log", ""]
    for a in answers:
        lines.append(f"- **{a['question']}** → {a['answer']}")
    if not answers:
        lines.append("- (none)")
    report = "\n".join(lines) + "\n"

    session_dir.mkdir(parents=True, exist_ok=True)
    (session_dir / "report.md").write_text(report)
    return report


VERDICT_COLOR = {
    "ACCURATE": "#27ae60",
    "PARTIAL": "#b9770e",
    "CONTRADICTED": "#c0392b",
    "NO CLAIMS": "#6b7280",
    "NO DESCRIPTION": "#b9770e",
    "INCONSISTENT": "#c0392b",
}
STATUS_COLORS = {
    "MATCHES": "#27ae60", "PASS": "#27ae60", "RESOLVED": "#27ae60",
    "FIXED": "#27ae60", "MATCH": "#27ae60",
    "PARTIAL": "#b9770e", "STALE": "#b9770e", "STILL_VALID": "#b9770e",
    "RISK": "#b9770e", "CHANGED": "#b9770e", "OUTDATED": "#b9770e",
    "MISMATCH": "#c0392b", "FAIL": "#c0392b", "WRONG": "#c0392b",
    "CONTRADICTED": "#c0392b",
    "FABRICATED": "#8e1c1c", "BROKEN": "#c0392b",
    "UNVERIFIED": "#6b7280", "NO_CLAIMS": "#6b7280",
    "INFERRED": "#b9770e", "STATED": "#6b7280",
    "UNAFFECTED": "#6b7280",
    "BLOCKER": "#c0392b", "MAJOR": "#d35400", "MINOR": "#6b7280",
    "CONFIRMED": "#27ae60", "UNCONFIRMED": "#6b7280",
}
CODE_VERDICT_COLOR = {"BLOCKER": "#c0392b", "MAJOR": "#d35400",
                      "CLEAN": "#27ae60", "NOT_RUN": "#6b7280"}


def _badge(text: str, color: str) -> str:
    """Badge with a colored dot + tinted background (GitHub allows inline styles)."""
    return (f'<span style="background-color:{color}1A;color:{color};'
            f'padding:2px 10px;border-radius:10px;font-size:12px;'
            f'font-weight:600">● {text}</span>')


def _html_cell(text, color=None):
    if color:
        return (f'<td style="padding:6px 10px;border:1px solid #e3e8ee;'
                f'font-size:13px;vertical-align:top">'
                f'<span style="color:{color};font-weight:600">{_html_escape(text)}</span></td>')
    return (f'<td style="padding:6px 10px;border:1px solid #e3e8ee;'
            f'font-size:13px;vertical-align:top">{_html_escape(text)}</td>')


def _html_escape(text) -> str:
    """Escape and sanitize for HTML table cells."""
    import html as _html

    return _html.escape(str(text or ""))


def _summary_table(headers: list[str], rows: list[list[str]],
                   color_cols: set[int]) -> str:
    """HTML table with colored status cells for the comment."""
    head = "".join(
        f'<th style="padding:6px 10px;border:1px solid #e3e8ee;'
        f'background:#f6f8fa;text-align:left;font-size:12px">{_html_escape(h)}</th>'
        for h in headers)
    body = ""
    for row in rows:
        cells = []
        for idx, val in enumerate(row):
            color = STATUS_COLORS.get(str(val).upper()) if idx in color_cols else None
            cells.append(_html_cell(val, color))
        body += f"<tr>{''.join(cells)}</tr>"
    return (f'<table style="border-collapse:collapse;width:100%">'
            f'<thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>')


def _comment_section(title: str, icon: str, table: str, open: bool = False,
                     count: int = 0) -> str:
    suffix = f" ({count})" if count else ""
    state = " open" if open else ""
    return (f'<details{state}><summary style="cursor:pointer;'
            f'font-weight:600;font-size:14px;margin:8px 0">{icon} '
            f'{_html_escape(title)}{suffix}</summary>\n\n{table}\n\n</details>')


def _completion_line(snapshot: dict, rounds: int | None,
                     completed_at: str | None,
                     duration_s: int | None = None) -> str:
    """One line telling the reader this round finished, when, and on what commit.

    The comment is edited in place on every re-review so a PR only ever carries
    one of them. GitHub sends no notification for an edit, so without this line
    a reader has no way to tell a finished re-review from the previous round's
    text — and no way to tell whether it covered their latest push.
    """
    from src.review_proc import format_elapsed

    when = completed_at or time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime())
    parts = [f"**Review complete** · {when}"]
    if rounds:
        parts.append(f"round {rounds}")
    sha = (snapshot.get("head_sha") or "")[:7]
    if sha:
        parts.append(f"commit `{sha}`")
    if duration_s is not None and duration_s >= 0:
        parts.append(f"took {format_elapsed(duration_s)}")
    return (f"✅ {' · '.join(parts)} — this comment is updated in place on each "
            f"re-review, so check the timestamp instead of waiting for a "
            f"notification.")


def build_comment(snapshot: dict, claims: list[dict], findings: dict,
                  answers: list[dict], report_content: str | None = None,
                  rounds: int | None = None,
                  completed_at: str | None = None,
                  duration_s: int | None = None) -> str:
    """Build the English comment (single one, with marker).

    Colored, collapsible sections (GitHub allows inline styles; scripts are
    stripped so tabs are rendered as <details> blocks).

    completed_at is injectable so tests get a deterministic body.
    """
    verdict = _overall_verdict(findings, claims)
    inferred = all_inferred(claims)
    v_color = VERDICT_COLOR.get(verdict, "#6b7280")
    v_text = verdict_label(verdict, findings, claims)

    # Claims table: id, text, category, status, evidence, note
    text_by_id = {cl.get("id"): cl for cl in claims}
    claim_rows = []
    for c in findings.get("claims", []):
        base = text_by_id.get(c.get("id"), {})
        claim_rows.append([
            c.get("id", ""),
            f"{base.get('text', '')}",
            base.get("category", ""),
            c.get("status", ""),
            ", ".join(c.get("evidence", [])) or "—",
            c.get("note", ""),
        ])
    claims_table = _summary_table(
        ["Claim", "Content", "Category", "Status", "Evidence", "Notes"],
        claim_rows, color_cols={3}) or "- none"

    docs_table = _summary_table(
        ["Doc", "Status", "Difference"],
        [[d.get("path", ""), d.get("status", ""), d.get("what", "")]
         for d in findings.get("docs", [])],
        color_cols={1}) or "- none"

    impact_table = _summary_table(
        ["Requirement", "Impact", "Detail"],
        [[i.get("requirement", ""), i.get("impact", ""), i.get("detail", "")]
         for i in findings.get("impact", [])],
        color_cols={1}) or "- none"

    thread_table = _summary_table(
        ["Comment", "Status", "Note"],
        [[t.get("text", ""), t.get("status", ""), t.get("note", "")]
         for t in findings.get("threads", [])],
        color_cols={1}) or "- none"

    confirm_rows = [[a.get("question", ""), a.get("answer", "")]
                    for a in answers]
    confirm_table = _summary_table(
        ["Question", "Answer"], confirm_rows, color_cols=set()) or "- none"

    sections = []
    if inferred:
        sections.append(_comment_section(
            "Suggested description", "📝",
            "<p>This PR has no description. Reconstructed from the code — "
            "please confirm or correct:</p>\n\n"
            + "\n".join(_suggested_description(claims)),
            open=True, count=len(claims)))
    code_issues = code_review.by_severity(findings.get("code") or [])
    code_verdict = code_review.code_verdict(findings)
    if not code_review.reviewed(findings):
        code_table = "<p>The code axis did not run for this review.</p>"
    elif not code_issues:
        code_table = "<p>No defects found in the changed code.</p>"
    else:
        code_table = _summary_table(
            ["ID", "Severity", "Category", "Location", "Issue", "Scenario",
             "Verified"],
            [[i.get("id", ""), i.get("severity", ""), i.get("category", ""),
              f"{i.get('file', '')}:{i.get('line', '')}", i.get("title", ""),
              i.get("scenario", ""), _verified_text(i)] for i in code_issues],
            color_cols={1, 6})
    # "No defects found" must not stand alone when part of the change was
    # never seen: name what the reader still has to check by hand.
    patchless = (findings.get("code_meta") or {}).get("patchless_files") or []
    if patchless and code_review.reviewed(findings):
        code_table += ("<p>Not reviewed — GitHub sent no diff (too large): "
                       + ", ".join(_html_escape(p) for p in patchless) + "</p>")

    sections += [
        _comment_section("Code review", "🛠", code_table,
                         open=code_verdict in ("BLOCKER", "MAJOR"),
                         count=len(code_issues)),
        _comment_section("Claims" + (" (inferred from code)" if inferred else ""),
                         "🟢", claims_table, open=True,
                         count=len(findings.get("claims", []))),
        _comment_section("Docs vs reality", "📄", docs_table,
                         count=len(findings.get("docs", []))),
        _comment_section("Requirement impact", "🎯", impact_table,
                         count=len(findings.get("impact", []))),
        _comment_section("Review threads", "💬", thread_table,
                         count=len(findings.get("threads", []))),
        _comment_section("Confirm log", "✅", confirm_table,
                         count=len(answers)),
    ]

    counts = summary_counts(findings)
    bugs, attention = counts["bugs"], counts["attention"]
    doc_errors = counts["doc_errors"]
    # Clean but partial is not green: part of the change was never reviewed.
    code_color = ("#b9770e" if code_verdict == "CLEAN"
                  and "partial" in code_review.code_verdict_label(findings)
                  else CODE_VERDICT_COLOR.get(code_verdict, "#6b7280"))
    summary = (
        f"{_badge(v_text, v_color)} "
        f"{_badge(code_review.code_verdict_label(findings), code_color)} "
        f"{_badge(f'Bugs: {bugs}', '#c0392b' if bugs else '#6b7280')} "
        f"{_badge(f'Needs a look: {attention}', '#b9770e' if attention else '#6b7280')} "
        f"{_badge(f'Doc errors: {doc_errors}', '#b9770e' if doc_errors else '#6b7280')}"
    )
    return (
        f"## Harness PR Review — Verdict: {summary}\n\n"
        f"{_completion_line(snapshot, rounds, completed_at, duration_s=duration_s)}\n\n"
        f"{chr(10).join(sections)}\n\n{MARKER}"
    )


def build_ping(snapshot: dict, findings: dict, rounds: int | None = None,
               report_url: str | None = None,
               completed_at: str | None = None,
               claims: list[dict] | None = None,
               duration_s: int | None = None) -> str:
    """Short per-round comment carrying the headline numbers.

    Exists purely to raise a notification. The full report lives in one comment
    that is edited in place, and GitHub notifies nobody about an edit, so
    without a fresh comment a finished re-review is invisible until someone
    happens to open the PR. Kept to two lines so a PR with many pushes reads as
    a round log rather than as spam.
    """
    from src.review_proc import format_elapsed

    c = summary_counts(findings)
    when = completed_at or time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime())
    verdict = verdict_label(_overall_verdict(findings, claims), findings, claims)
    st = c["by_status"]
    breakdown = ", ".join(
        f"{n} {STATUS_LABELS[k].lower()}"
        for k, n in st.items() if n)

    head = f"round {rounds}" if rounds else "review"
    sha = (snapshot.get("head_sha") or "")[:7]
    where = f" · commit `{sha}`" if sha else ""
    took = (f" · took {format_elapsed(duration_s)}"
            if duration_s is not None and duration_s >= 0 else "")
    line1 = f"🔍 **Harness review — {head} done**{where} · {when}{took}"
    line2 = (f"{verdict} · {code_review.code_verdict_label(findings)} · "
             f"**{c['bugs']}** bug{'' if c['bugs'] == 1 else 's'} · "
             f"**{c['attention']}** to look at · "
             f"**{c['doc_errors']}** doc error"
             f"{'' if c['doc_errors'] == 1 else 's'} · "
             f"{c['claims']} claim{'' if c['claims'] == 1 else 's'}"
             f"{f' ({breakdown})' if breakdown else ''}")
    link = (f"\n\n[Full report ↑]({report_url})" if report_url else "")
    return f"{line1}\n\n{line2}{link}\n\n{PING_MARKER}"


def build_start_ping(snapshot: dict, rounds: int | None = None,
                     started_at: str | None = None) -> str:
    """Short comment announcing that a review round has started.

    A review takes minutes, and until the round ping lands the PR looks
    untouched — nobody can tell a queued review from one that never got
    picked up. The commit tells an author who pushes meanwhile whether the
    round under way includes their change.
    """
    when = started_at or time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime())
    head = f"round {rounds}" if rounds else "review"
    sha = (snapshot.get("head_sha") or "")[:7]
    where = f" · commit `{sha}`" if sha else ""
    n = len(snapshot.get("files") or [])
    return (f"⏳ **Harness review — {head} started**{where} · {when}\n\n"
            f"Reviewing {n} changed file{'' if n == 1 else 's'}. Results "
            f"follow in a new comment when the round is done.\n\n"
            f"{START_MARKER}")


def find_report_comment(owner: str, repo: str, n: int, *, gh=run_gh,
                        list_comments=None) -> dict | None:
    """The single marked report comment, or None. Never matches a ping."""
    if list_comments is None:
        list_comments = lambda: gh(
            ["api", f"repos/{owner}/{repo}/issues/{n}/comments", "--paginate"])
    for c in list_comments():
        if MARKER in c.get("body", ""):
            return c
    return None


def post_ping(owner: str, repo: str, n: int, body: str, *, gh=run_gh) -> None:
    """Post the round ping as a NEW comment — that is what notifies people."""
    _post_body(gh, ["api", f"repos/{owner}/{repo}/issues/{n}/comments"], body)


def _post_body(gh, args_prefix: list[str], body: str) -> None:
    """POST/PATCH with the body read from a temp file.

    `-F body=@file` keeps the payload out of the argv, so a very large HTML
    comment (many claims/docs) cannot hit ARG_MAX or shell-quoting limits.
    """
    import os
    import tempfile

    fd, path = tempfile.mkstemp(prefix="hpr-comment-", suffix=".md")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(body)
        gh([*args_prefix, "-F", f"body=@{path}"])
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


def post_comment(owner: str, repo: str, n: int, body: str, *,
                 gh=run_gh, list_comments=None) -> bool:
    """Post a comment if there is no marker; otherwise UPDATE the existing comment (keep a single comment).

    Returns True if a new one was created, False if an existing comment was updated.
    """
    if list_comments is None:
        list_comments = lambda: gh(["api", f"repos/{owner}/{repo}/issues/{n}/comments", "--paginate"])
    for c in list_comments():
        if MARKER in c.get("body", ""):
            _post_body(gh, ["api", f"repos/{owner}/{repo}/issues/comments/{c['id']}",
                            "-X", "PATCH"], body)
            return False
    _post_body(gh, ["api", f"repos/{owner}/{repo}/issues/{n}/comments"], body)
    return True
