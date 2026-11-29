"""Review triage (OpenSpec change review-triage): what a review block means and who can fix it.

Pure functions, no network. The class is a comparison of the findings' files with the ticket's
`Touches:` line, using the conflict check's path rule without hot-path globs; severities and
notes are never read. The `triage:` comment written here is the bus the planner reads
(planner's integration spec, "Triage comment").
"""

from __future__ import annotations

import html
import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from . import touches as touchesmod
from .notify import RESTART_HINT
from .prompt import _strip_html

WORKER_FAULT = "worker-fault"
TICKET_FAULT = "ticket-fault"
REVIEWER_FAULT = "reviewer-fault"
UNCLASSIFIED = "unclassified"
CLASSES = (WORKER_FAULT, TICKET_FAULT, REVIEWER_FAULT, UNCLASSIFIED)

COMMENT_PREFIX = "triage:"
EMPTY_DIFF = "empty diff against base"      # the reviewer's marker when nothing was changed

# Reviewer self-findings and other non-path placeholders in the `file` field.
_NON_PATHS = frozenset({"", "-", "?", "n/a", "na", "none", "null", "general", "multiple",
                        "various", "several", "all", "unknown", "overall"})
# Conventional root files without an extension: real paths, not markers.
_ROOT_FILES = frozenset({"makefile", "dockerfile", "procfile", "justfile", "rakefile", "gemfile",
                         "pipfile", "vagrantfile", "brewfile", "license", "licence"})
# Notes review.py writes for its own failures (lowercase substrings). A marker-only block whose
# notes are none of these is the reviewer's prose about the work (a missed criterion with no file),
# which the worker must still see: it is `unclassified`, not the reviewer's fault.
_OWN_MARKERS = ("empty diff against base", "reviewer session failed", "no valid json verdict",
                "reviewer saw only the first")
_REQUEUE_LINE = re.compile(r"^requeue:\s*automatic\s+(\d+)\s*/\s*\d+", re.IGNORECASE)
_SEP = " — "
_FINDING_LINE = re.compile(r"^-\s*\[(?P<sev>[^\]]*)\]\s*(?P<file>\S+?):(?P<line>-?\d+)\s*[—–-]+\s*(?P<note>.*)$")
_META = re.compile(r"attempt-cost:\s*(?P<cost>[\d.]+)\s+lifetime:\s*(?P<life>[\d.]+)\s+"
                   r"auto-requeues:\s*(?P<k>\d+)/(?P<max>\d+)")
_LINE_REFS = re.compile(r"(?i)\b(?:lines?|ln|l)\.?\s*\d+(?:\s*[-–]\s*\d+)?|:\d+(?::\d+)?\b")


@dataclass(frozen=True)
class Triage:
    cls: str
    inside: list[dict] = field(default_factory=list)      # findings inside the Touches line
    outside: list[dict] = field(default_factory=list)     # findings outside it
    markers: list[dict] = field(default_factory=list)     # findings that name no repository path

    @property
    def real(self) -> list[dict]:
        return self.inside + self.outside

    def reason(self) -> str:
        """One sentence saying why the class is what it is (for Slack)."""
        n = len(self.real)
        plural = "s" if n != 1 else ""
        if self.cls == REVIEWER_FAULT:
            notes = "; ".join(str(m.get("note") or "").strip() for m in self.markers) or "no findings"
            return f"no finding names a repository path ({notes})"
        if self.cls == UNCLASSIFIED:
            return f"the ticket has no Touches line, so its {n} finding{plural} cannot be placed"
        if self.cls == WORKER_FAULT:
            return f"all {n} finding{plural} {'are' if n != 1 else 'is'} inside the ticket's Touches line"
        k = len(self.outside)
        return (f"{k} of {n} finding{plural} {'are' if k != 1 else 'is'} outside the ticket's "
                "Touches line")


@dataclass(frozen=True)
class ParsedComment:
    cls: str
    attempt_cost: float
    lifetime: float
    auto_requeues: int
    max_auto_requeues: int
    findings: list[dict]


# --- paths ----------------------------------------------------------------------------------------
def normalise_path(file: object, worktree: Path | str | None = None) -> str:
    """A repository-relative path: strips `./`, `a/`, `b/`, a leading `/` and the worktree root
    when the path is absolute inside it. Non-strings and placeholders come back as given (stripped)."""
    path = str(file or "").strip().replace("\\", "/")
    if not path:
        return ""
    if worktree and path.startswith("/"):
        root = str(worktree).rstrip("/") + "/"
        path = path.removeprefix(root)
    for prefix in ("./", "a/", "b/"):
        if path.startswith(prefix) and len(path) > len(prefix):
            path = path[len(prefix):]
            break
    path = path.lstrip("/")
    while path.startswith("./"):
        path = path[2:]
    return path


def is_path(file: object) -> bool:
    """Does the `file` field name a repository path? The reviewer marks its own problems with `-`
    and sometimes writes `general` or `multiple`; a token with whitespace is prose, not a path."""
    path = normalise_path(file)
    if path.lower() in _NON_PATHS or any(ch.isspace() for ch in path):
        return False
    return "/" in path or "." in path or path.lower() in _ROOT_FILES


def own_marker(finding: dict) -> bool:
    """Is this marker one review.py wrote about itself (no diff, no verdict, truncated)?"""
    note = str(finding.get("note") or "").lower()
    return any(m in note for m in _OWN_MARKERS)


def parse_requeue_count(text: str | None) -> int | None:
    """The k of a `requeue: automatic k/N` comment, or None."""
    for ln in _strip_html(text or "").splitlines():
        m = _REQUEUE_LINE.match(ln.strip())
        if m:
            return int(m.group(1))
    return None


def normalise_findings(findings: list[dict] | None, worktree: Path | str | None = None) -> list[dict]:
    """Copies of the findings with their `file` made repository-relative (placeholders kept)."""
    out: list[dict] = []
    for f in findings or []:
        if not isinstance(f, dict):
            continue
        g = dict(f)
        g["file"] = normalise_path(f.get("file"), worktree) if is_path(f.get("file")) else \
            (str(f.get("file") or "").strip() or "-")
        out.append(g)
    return out


# --- classification -------------------------------------------------------------------------------
def inside(path: str, touches: list[str]) -> bool:
    """Same path as a Touches entry, or under a directory entry ending in `/`. No hot-path globs:
    a finding in another app's migration is outside, whatever HOT_PATHS says."""
    return bool(touches) and bool(touchesmod.clashes([path], touches, hot=()))


def classify(findings: list[dict] | None, touches: list[str] | None,
             worktree: Path | str | None = None) -> Triage:
    normalised = normalise_findings(findings, worktree)
    markers = [f for f in normalised if not is_path(f.get("file"))]
    real = [f for f in normalised if is_path(f.get("file"))]
    if not real:
        # Only the reviewer's own markers (or no findings at all) are its fault; a file-less note
        # about the work stays unclassified so the worker is still told.
        own = all(own_marker(f) for f in markers)
        return Triage(REVIEWER_FAULT if own else UNCLASSIFIED, markers=markers)
    if not touches:
        return Triage(UNCLASSIFIED, outside=real, markers=markers)
    ins = [f for f in real if inside(f["file"], touches)]
    outs = [f for f in real if not inside(f["file"], touches)]
    return Triage(WORKER_FAULT if not outs else TICKET_FAULT, inside=ins, outside=outs, markers=markers)


def is_empty_diff(findings: list[dict] | None) -> bool:
    return any(EMPTY_DIFF in str(f.get("note") or "") for f in findings or [] if isinstance(f, dict))


# --- identical findings ---------------------------------------------------------------------------
def _norm_note(note: object) -> str:
    text = _LINE_REFS.sub(" ", str(note or "").lower())
    return " ".join(text.split())


def _key(f: dict) -> tuple[str, str]:
    return normalise_path(f.get("file")).lower(), _norm_note(f.get("note"))


def same_findings(a: list[dict] | None, b: list[dict] | None) -> bool:
    """Two finding sets are the same when the multisets of (file, normalised note) match: lowercase,
    whitespace collapsed, line numbers removed. A superset is not the same."""
    return Counter(_key(f) for f in a or [] if isinstance(f, dict)) == \
        Counter(_key(f) for f in b or [] if isinstance(f, dict))


# --- the `triage:` comment ------------------------------------------------------------------------
def _line_no(value: object) -> int:
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0


def finding_line(f: dict, escape: bool = False) -> str:
    """`- [severity] file:line — note`, the note on one line; `-:0` for a missing file or line."""
    file = normalise_path(f.get("file")) if is_path(f.get("file")) else "-"
    sev = " ".join(str(f.get("severity") or "?").split()) or "?"
    note = " ".join(str(f.get("note") or "").split())
    if escape:
        file, sev, note = (html.escape(x, quote=False) for x in (file, sev, note))
    return f"- [{sev}] {file}:{_line_no(f.get('line'))}{_SEP}{note}"


def comment_text(cls: str, cost: float, lifetime: float, k: int, max_requeues: int,
                 findings: list[dict] | None) -> str:
    lines = [f"{COMMENT_PREFIX} {cls}",
             f"attempt-cost: {cost:.2f} lifetime: {lifetime:.2f} auto-requeues: {k}/{max_requeues}"]
    lines += [finding_line(f, escape=True) for f in findings or [] if isinstance(f, dict)]
    return "\n".join(lines)


def parse_comment(text: str | None) -> ParsedComment | None:
    """The inverse of `comment_text`, after stripping HTML. None when the text is not a triage
    comment. Lines that do not start with `- [` are metadata."""
    lines = [ln.strip() for ln in _strip_html(text or "").splitlines() if ln.strip()]
    if not lines or not lines[0].lower().startswith(COMMENT_PREFIX):
        return None
    cls = lines[0][len(COMMENT_PREFIX):].strip().split()[0].lower() if lines[0][len(COMMENT_PREFIX):].strip() else ""
    if cls not in CLASSES:
        return None
    cost = life = 0.0
    k = mx = 0
    findings: list[dict] = []
    for ln in lines[1:]:
        m = _FINDING_LINE.match(ln)
        if m:
            findings.append({"severity": m.group("sev").strip() or "?", "file": m.group("file"),
                             "line": int(m.group("line")), "note": m.group("note").strip()})
            continue
        meta = _META.search(ln)
        if meta:
            cost, life = float(meta.group("cost")), float(meta.group("life"))
            k, mx = int(meta.group("k")), int(meta.group("max"))
    return ParsedComment(cls, cost, life, k, mx, findings)


# --- what happens next ----------------------------------------------------------------------------
def next_step(cls: str, guard: str | None, has_planner_thread: bool, *, k: int = 0, n: int = 0) -> str:
    """One sentence for the Slack post and the card. `guard` is None when a `worker-fault` block is
    being retried automatically, else why not; for `reviewer-fault` it is the marker's note."""
    if cls == WORKER_FAULT:
        if guard is None:
            return f"retrying automatically ({k}/{n}) with the findings in the brief."
        return (f"no automatic retry: {guard}. Drag the card back to Ready (or press r in the "
                "dashboard) after a look.")
    if cls == TICKET_FAULT:
        if has_planner_thread:
            return ("the planner will post a proposed amendment in this thread; ✅ *that* post "
                    "re-queues the card.")
        return ("no planner ticket: amend the description (its Touches line) by hand, then drag "
                "the card to Ready (or press r in the dashboard).")
    if cls == REVIEWER_FAULT:
        if guard and EMPTY_DIFF in guard:
            return ("the worker changed nothing, so there is nothing to resume. " + RESTART_HINT)
        return (f"the reviewer, not the worker, failed ({guard or 'no usable verdict'}). Drag the "
                "card back to Ready (or press r in the dashboard): the work is saved and only the "
                "gates re-run.")
    return "the ticket has no Touches line, so the block cannot be classified; " + RESTART_HINT
