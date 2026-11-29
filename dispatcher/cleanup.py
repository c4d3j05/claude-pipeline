"""Cleanup: tear down a task's resources when its PR closes, plus the nightly pass."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

from . import touches
from .config import Config
from .db import Ledger
from .log import get
from .notify import Slack
from .ntree import Ntree
from .pr import merge_sha, open_pr_files, open_worker_prs
from .procenv import clean_env

log = get("cleanup")

_BRANCH_RE = re.compile(r"task-(\d+)-")


def task_id_from_branch(branch: str) -> int | None:
    m = _BRANCH_RE.match(branch or "")
    return int(m.group(1)) if m else None


def _dropdb(cfg: Config, slug: str) -> None:
    """Best-effort drop of the per-workspace database (name from DB_NAME_TEMPLATE).

    No-op if `dropdb` isn't installed (e.g. Postgres runs in Docker and per-workspace
    test DBs are created/dropped by the test runner). Never raises.
    """
    db = cfg.db_name_template.format(slug=slug.replace("-", "_"))
    try:
        cp = subprocess.run(["dropdb", "--if-exists", db], capture_output=True, text=True,
                            env=clean_env("plain"))
        if cp.returncode != 0:
            log.debug("dropdb %s: %s", db, cp.stderr.strip())
    except FileNotFoundError:
        log.debug("dropdb not on PATH; skipping drop of %s", db)


def _safe(label: str, slug: str, fn) -> None:
    """Run a teardown step; log and swallow any failure so the task still finishes."""
    try:
        fn()
    except Exception as e:  # noqa: BLE001
        log.warning("teardown step '%s' failed for %s: %s", label, slug, e)


def closed_prs_to_process(prs: list[dict]) -> list[dict]:
    """Merged/closed PRs, minus any whose branch has a newer OPEN PR.

    A re-queued task reuses its branch name, so an old closed PR must not tear down
    the workspace backing the new open one.
    """
    open_heads = {p.get("headRefName") for p in prs if p.get("state") == "OPEN"}
    return [p for p in prs
            if p.get("state") in ("MERGED", "CLOSED") and p.get("headRefName") not in open_heads]


_BAD_CHECKS = ("FAILURE", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED", "ERROR")


def pr_problem(pr: dict) -> str:
    """Why an open PR needs a human, or '' if it looks healthy."""
    reasons: list[str] = []
    if pr.get("mergeable") == "CONFLICTING":
        reasons.append("merge conflicts with the base branch")
    bad = sorted({
        c.get("name") or c.get("context") or "check"
        for c in (pr.get("statusCheckRollup") or [])
        if (c.get("conclusion") or c.get("state") or "").upper() in _BAD_CHECKS
    })
    if bad:
        reasons.append("failing checks: " + ", ".join(bad[:5]))
    if pr.get("reviewDecision") == "CHANGES_REQUESTED":
        reasons.append("changes requested by a reviewer")
    return "; ".join(reasons)


def watch_open_prs(cfg: Config, ledger: Ledger, vikunja, slack: Slack) -> None:
    """Tell the human when a pipeline PR gets conflicts, failing CI, or requested changes.

    The pipeline never touches an open PR, so without this a PR can rot unnoticed. Posts
    a card comment (and Slack) once per change of status, not on every poll.
    """
    files = None
    for pr in open_worker_prs(cfg):
        if pr.get("state") != "OPEN":
            continue
        task_id = task_id_from_branch(pr.get("headRefName", ""))
        row = ledger.get(task_id) if task_id is not None else None
        if row is None or row["state"] != "pr_open" or row["pr_url"] != pr.get("url"):
            continue
        # Keep the files this task holds in step with its PR, which anyone can push to.
        if files is None:
            files = open_pr_files(cfg)
        now = files.get(pr.get("number"))
        if now and touches.dump(sorted(now)) != touches.dump(sorted(touches.load(row["changed"]))):
            ledger.update(task_id, changed=touches.dump(now))
        problem = pr_problem(pr)
        if problem == (row["pr_status"] or ""):
            continue
        ledger.update(task_id, pr_status=problem)
        text = f"PR needs attention: {problem}" if problem else "PR looks healthy again"
        try:
            vikunja.comment(task_id, f"<p>{text} ({pr.get('url')})</p>")
        except Exception as e:  # noqa: BLE001
            log.warning("could not comment on task %s: %s", task_id, e)
        if problem:
            slack.pr_needs_attention(task_id, problem, pr.get("url") or "")


def prune_logs(cfg: Config, ledger: Ledger, logs_root: Path) -> int:
    """Delete session logs of tasks that finished more than LOG_RETENTION_DAYS ago."""
    n = 0
    for row in ledger.finished_before(cfg.log_retention_days):
        d = logs_root / row["slug"]
        if d.is_dir():
            shutil.rmtree(d, ignore_errors=True)
            n += 1
    return n


def process_closed_prs(cfg: Config, ledger: Ledger, ntree: Ntree, vikunja, buckets, slack: Slack) -> None:
    """Poll worker PRs; for any that closed, tear down and update Vikunja.

    `buckets` is the {ready/in_progress/review/done/blocked -> bucket dict} map,
    `vikunja` is the Vikunja client. `view_id` comes from buckets via caller.
    """
    for pr in closed_prs_to_process(open_worker_prs(cfg)):
        branch = pr.get("headRefName", "")
        task_id = task_id_from_branch(branch)
        if task_id is None:
            continue
        row = ledger.get(task_id)
        # Only the PR of the *current* attempt may tear anything down. A re-queued task
        # reuses its branch name, so an old closed PR must not destroy the new attempt's
        # running workspace (state working/testing/…) or be mistaken for its PR.
        if row is None or row["state"] != "pr_open":
            continue
        if row["pr_url"] and row["pr_url"] != pr.get("url"):
            continue

        merged = pr.get("state") == "MERGED"
        slug = row["slug"]
        log.info("PR %s for task %s %s — tearing down", pr.get("number"), task_id,
                 "merged" if merged else "closed unmerged")

        # Resource teardown — each step best-effort so one failure can't strand the
        # task (the Vikunja move + ledger update below MUST still run, else we loop).
        _safe("ntree rm", slug, lambda slug=slug: ntree.rm(slug))       # frees ports, removes worktree
        _safe("dropdb", slug, lambda slug=slug: _dropdb(cfg, slug))          # drop per-workspace DB
        _safe("branch -D", slug, lambda branch=branch: subprocess.run(  # local branch
            ["git", "branch", "-D", branch], cwd=cfg.repo_path, capture_output=True, text=True,
            env=clean_env("plain")))
        _safe("push --delete", slug, lambda branch=branch: subprocess.run(  # remote (if auto-delete off)
            ["git", "push", "origin", "--delete", branch], cwd=cfg.repo_path,
            capture_output=True, text=True, env=clean_env("github")))

        # Vikunja: move + comment
        target = buckets["done"] if merged else buckets["blocked"]
        try:
            vikunja.move_task(cfg.project_id, target["project_view_id"], target["id"], task_id)
            sha = (merge_sha(pr) or "")[:9]
            into = pr.get("baseRefName") or ""
            if not merged:
                note = "closed without merge"
            else:
                note = f"merged: {sha}" if sha else "merged"
                if sha and into and into != cfg.base_branch:
                    note += f" into {into}"
            vikunja.comment(task_id, f"<p>{note} ({pr.get('url')})</p>")
        except Exception as e:  # noqa: BLE001
            log.warning("vikunja update on close failed for task %s: %s", task_id, e)

        ledger.update(task_id, state="done" if merged else "blocked", pr_url=pr.get("url"))
        if merged:
            ledger.clear_triage(task_id)    # a done task carries no findings or retry counter
        if merged and slack is not None:
            slack.task_merged(task_id, pr.get("url") or "", row["cost_usd"], row["lifetime_cost"])


def prune_stale(cfg: Config, ledger: Ledger, ntree: Ntree) -> list[str]:
    """Tear down workspaces of tasks blocked longer than BLOCKED_RETENTION_DAYS.

    Blocked tasks keep their worktree for debugging; without this they would hold a
    worktree, ports and a database forever. Returns the slugs removed.
    """
    removed: list[str] = []
    for row in ledger.stale_blocked(cfg.blocked_retention_days):
        slug = row["slug"]
        _safe("ntree rm", slug, lambda slug=slug: ntree.rm(slug))
        _safe("dropdb", slug, lambda slug=slug: _dropdb(cfg, slug))
        _safe("branch -D", slug, lambda slug=slug: ntree.remove_branch(slug))
        ledger.update(row["task_id"], pruned=1)
        removed.append(slug)
    return removed


def sync_deleted_tasks(cfg: Config, ledger: Ledger, ntree: Ntree, vikunja,
                       logs_root: Path | None = None) -> list[int]:
    """Forget tasks whose Vikunja ticket was deleted (or trashed).

    The ledger is only a mirror of the board, so a deleted ticket leaves a blocked/done row
    that nothing will ever advance, plus its workspace, branch and logs. Remove all of it.

    Only finished rows (blocked/done) are considered: a running task, or one with an open
    PR, is never touched. Only a definite 404 counts as deleted; an unreachable Vikunja
    leaves everything alone.
    """
    logs_root = logs_root or Path("logs")
    removed: list[int] = []
    for row in ledger.all_tasks():
        if row["state"] not in ("blocked", "done"):
            continue
        if vikunja.task_exists(row["task_id"]) is not False:
            continue
        slug, tid = row["slug"], row["task_id"]
        log.info("task %s: ticket was deleted in Vikunja — removing its row, workspace, branch "
                 "and logs", tid)
        _safe("ntree rm", slug, lambda slug=slug: ntree.rm(slug))
        _safe("dropdb", slug, lambda slug=slug: _dropdb(cfg, slug))
        _safe("branch -D", slug, lambda slug=slug: ntree.remove_branch(slug))
        shutil.rmtree(logs_root / slug, ignore_errors=True)
        ledger.delete_task(tid)
        removed.append(tid)
    return removed


def nightly(cfg: Config, ntree: Ntree, slack: Slack, ledger: Ledger | None = None,
            logs_root: Path | None = None, vikunja=None) -> str:
    """ntree doctor + prune + report. Returns a human summary (also sent to Slack by caller)."""
    lines: list[str] = []
    swept = ntree.clear_stale_git_locks()
    if swept:
        lines.append(f"removed {len(swept)} stale git lock(s)")
    if ledger is not None:
        pruned = prune_stale(cfg, ledger, ntree)
        lines.append(f"pruned {len(pruned)} stale blocked workspace(s)"
                     + (f": {', '.join(pruned)}" if pruned else ""))
        if vikunja is not None:
            gone = sync_deleted_tasks(cfg, ledger, ntree, vikunja, logs_root)
            lines.append(f"removed {len(gone)} task(s) whose ticket was deleted"
                         + (f": {', '.join(f'#{t}' for t in gone)}" if gone else ""))
        n = prune_logs(cfg, ledger, logs_root or Path("logs"))
        lines.append(f"pruned {n} old task log folder(s)")
    doc = ntree.doctor()
    lines.append("ntree doctor: " + ("ok" if doc.returncode == 0 else "issues"))
    if doc.stdout.strip():
        lines.append(doc.stdout.strip()[-500:])
    summary = "\n".join(lines)
    log.info("nightly summary:\n%s", summary)
    return summary
