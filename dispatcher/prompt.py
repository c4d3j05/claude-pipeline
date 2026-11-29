"""Slug derivation and worker/review prompt construction."""

from __future__ import annotations

import html
import re

MAX_SLUG_WORDS = 5


def _strip_html(text: str) -> str:
    text = re.sub(r"<br\s*/?>", "\n", text or "", flags=re.IGNORECASE)
    text = re.sub(r"</(p|li|h[1-6]|ul|ol|div)>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"<li[^>]*>", "- ", text, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", "", text)
    return html.unescape(text).strip()


def slugify(title: str) -> str:
    words = re.sub(r"[^a-z0-9\s-]", "", title.lower()).split()
    return "-".join(words[:MAX_SLUG_WORDS]) or "task"


def task_slug(task_id: int, title: str) -> str:
    """`task-123-short-title` — the branch name and workspace name."""
    return f"task-{task_id}-{slugify(title)}"


_SOURCE_LINE = re.compile(r"^source:\s", re.IGNORECASE)
# A planner trailer line (`Release: R-4 · branch ...`, `Touches: a, b`): an unbulleted `Key: value`.
_TRAILER_LINE = re.compile(r"^[A-Za-z][A-Za-z ]{0,19}:\s+\S")
_CHECKBOX = re.compile(r"^\[[ xX]\]\s*")


def _mark_headings(text: str) -> str:
    """Turn HTML headings into Markdown `#` lines so they survive tag stripping."""
    return re.sub(r"<h([1-6])[^>]*>(.*?)</h\1>",
                  lambda m: f"\n{'#' * int(m.group(1))} {m.group(2)}\n",
                  text or "", flags=re.IGNORECASE | re.DOTALL)


def acceptance_criteria(description_html: str) -> list[str]:
    """Best-effort pull of the Definition of Done / acceptance checklist items.

    The section runs from its heading to the next heading (HTML `<hN>` or Markdown `#`), a short
    line ending in a colon (older hand-written tasks), or a trailer line (`Release:`, `Source:`, `Touches:`, any unbulleted `Key: value`; written by
    claude-planner after the checklist). Anything after that is not a criterion.
    """
    text = _strip_html(_mark_headings(description_html))
    raw = [r.strip() for r in text.splitlines()]
    lines = [ln.strip("-• \t") for ln in raw]
    items: list[str] = []
    capture = False
    for ln, r in zip(lines, raw):
        low = ln.lower()
        if not capture and any(h in low for h in ("definition of done", "acceptance criteria")):
            capture = True
            continue
        if capture:
            if not ln:
                continue
            bulleted = r[:1] in "-•"
            if ln.startswith("#") or _SOURCE_LINE.match(ln) or (not bulleted and _TRAILER_LINE.match(ln)):
                break
            if ln.endswith(":") and len(ln) < 40:  # a short heading-like line ends the section
                break
            items.append(ln)
    return [c for c in (_CHECKBOX.sub("", i).strip() for i in items) if c]


PREAMBLE = """\
You are an autonomous worker in an unattended pipeline. No human is watching this
session, so never wait for input — if you cannot proceed, stop as described below.

Workspace:
- Branch name and workspace slug: {slug}
- You are already inside the git worktree for this branch.
- NTREE_WORKSPACE and $PORT exist in the environment; use them for anything that
  binds a port or names a database/queue. Never hardcode ports or DB names.

Rules:
- Commit as you go. Do NOT push. Do NOT open a PR — the pipeline does that.
- Do not modify migrations that already exist. Do not delete tests.
- Do not touch .env*, secrets/, infra/, or the pipeline's own .claude/ files.
- If blocked, write "BLOCKED: <reason>" as your final message and stop. Never guess
  at a missing requirement.

Definition of done: tests pass, no new lint errors, every acceptance criterion met,
all changes committed (nothing left uncommitted, nothing pushed).
"""


def worker_prompt(task_id: int, title: str, description_html: str, slug: str,
                  previous: list[dict] | None = None) -> str:
    """The brief. `previous` are the review findings that blocked the task's last attempt (from
    the ledger): a fresh attempt must not repeat them."""
    body = _strip_html(description_html)
    criteria = acceptance_criteria(description_html)
    checklist = (
        "\n".join(f"- [ ] {c}" for c in criteria)
        if criteria
        else "(no explicit acceptance criteria — infer from the description)"
    )
    text = (
        PREAMBLE.format(slug=slug)
        + f"\n\n# Task {task_id}: {title}\n\n{body}\n\n"
        + f"## Acceptance criteria (copied verbatim)\n{checklist}\n"
    )
    if previous:
        text += previous_attempt_section(previous)
    return text


def format_finding(f: dict) -> str:
    """`- [severity] file:line — note`, as written on the card and in the prompts."""
    return f"- [{f.get('severity', '?')}] {f.get('file', '?')}:{f.get('line', '?')} — {f.get('note', '')}"


def previous_attempt_section(findings: list[dict]) -> str:
    return (
        "\n## Previous attempt\n"
        "The review gate blocked the last attempt. Those findings must not recur:\n"
        + "\n".join(format_finding(f) for f in findings) + "\n"
    )


def retry_prompt_tests(tail: str) -> str:
    return (
        "The test gate is still red. Fix the failures, commit, and finish.\n\n"
        f"Last test output:\n```\n{tail}\n```"
    )


def retry_prompt_review(findings: list[dict]) -> str:
    lines = [format_finding(f) for f in findings]
    return (
        "The review gate blocked this change. Address every finding below, commit, "
        "and finish. Do not push or open a PR.\n\n" + "\n".join(lines)
    )


def commit_or_discard_prompt() -> str:
    return (
        "You have uncommitted changes but the session ended. Either commit them with a "
        "clear message or discard them, then finish. Do not push."
    )


REVIEW_INSTRUCTION = """\
You are a code reviewer. You did NOT write this code. Review it read-only.

Find reasons this should NOT merge. Judge ONLY correctness, security, or a missed
acceptance criterion. Style is a note, not a block.

Task description and acceptance criteria:
{spec}

Diff under review:
```diff
{diff}
```

Output ONLY JSON matching the schema: {{"verdict": "pass"|"block",
"findings": [{{"severity": "...", "file": "...", "line": 0, "note": "..."}}]}}.
"file" is the repository-relative path exactly as in the diff header, without the a/ or b/
prefix (e.g. backend/app/views.py). Always name the file where the fix belongs; for a missed
acceptance criterion, the file that should implement it. Never write "-" as the file.
Block only on correctness, security, or a missed acceptance criterion.
"""


def review_prompt(spec: str, diff: str) -> str:
    return REVIEW_INSTRUCTION.format(spec=spec, diff=diff)


def continue_prompt() -> str:
    """Sent when a worker is resumed after running out of turns (same session, fresh turns)."""
    return (
        "You ran out of turns before you finished, but everything you did is still in this "
        "workspace: check `git status` and `git diff`. Do NOT start over and do not redo work "
        "that is already done. Finish the remaining acceptance criteria, run the test command, "
        "commit all your changes, and stop. If nothing remains, just make sure everything is "
        "committed. Do not push and do not open a PR."
    )


FRESH_SESSION_NOTE = (
    "\n\nNOTE: a previous attempt at this task already made changes in this workspace "
    "(see `git status` and `git diff`). Build on them; do not start over."
)


def verdict_now_prompt() -> str:
    """Sent to a reviewer that ran out of turns (or answered in prose) without a verdict."""
    return (
        "You are out of turns. Do not investigate further. Based on everything you have "
        "already read, output ONLY the JSON verdict now, nothing else: "
        '{"verdict": "pass"|"block", "findings": [{"severity": "...", "file": "...", '
        '"line": 0, "note": "..."}]}. Block only on correctness, security, or a missed '
        "acceptance criterion; list any concern you did not finish checking as a finding."
    )
