"""Terminal control panel for the pipeline.

`gather_status()` reads the same SQLite ledger the daemon writes (plus each worker's
stream log), so status is always accurate. Controls go through the ledger's `control`
row / `cancel_requested` flag, which the daemon honors each tick — the TUI never
touches the daemon's threads directly.

Textual is imported lazily so `dashboard --once` and the tests work without it.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import json
import shutil
import subprocess
import sys
from pathlib import Path

from . import nodes
from .config import Config
from .db import ACTIVE_STATES, Ledger
from .vikunja import Vikunja

_PIPELINE_PREFIXES = nodes.PIPELINE_PREFIXES   # shared with the daemon's claim path


# --- filtering ------------------------------------------------------------
# name -> ledger states shown. Order is the order the TUI's `f` key cycles through.
FILTERS: dict[str, tuple[str, ...] | None] = {
    "all": None,
    "active": ACTIVE_STATES,            # claimed / working / testing / reviewing
    "blocked": ("blocked",),            # needs a human decision
    "pr_open": ("pr_open",),            # waiting for a human to review/merge
    "done": ("done",),
}


def filter_tasks(tasks: list[dict], name: str = "all") -> list[dict]:
    """Keep only the tasks whose state belongs to the named filter."""
    states = FILTERS.get(name)
    return list(tasks) if states is None else [t for t in tasks if t["state"] in states]


# --- data gathering -----------------------------------------------------
def _elapsed(started_at: str | None) -> str:
    if not started_at:
        return "-"
    try:
        start = dt.datetime.fromisoformat(started_at)
    except ValueError:
        return "-"
    secs = int((dt.datetime.now() - start).total_seconds())
    if secs < 0:
        return "-"
    h, rem = divmod(secs, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


ACTIVITY_MAX = 4000      # the web dashboard shows it whole; the terminal views cut it to SHORT
SHORT = 80


def _last_message(logs_root: Path, slug: str) -> str:
    path = logs_root / slug / "session.jsonl"
    if not path.exists():
        return ""
    last = ""
    try:
        lines = path.read_text(errors="ignore").splitlines()[-150:]
    except OSError:
        return ""
    for ln in lines:
        try:
            ev = json.loads(ln)
        except json.JSONDecodeError:
            continue
        if ev.get("type") == "assistant":
            for b in ev.get("message", {}).get("content", []) or []:
                if isinstance(b, dict) and b.get("type") == "text" and b.get("text"):
                    last = b["text"].strip().replace("\n", " ")
        elif ev.get("type") == "result" and ev.get("result"):
            last = "✓ " + str(ev["result"]).strip().replace("\n", " ")
    return last[:ACTIVITY_MAX]


def _short(text: str) -> str:
    return text if len(text) <= SHORT else text[:SHORT - 1] + "…"


def gather_status(cfg: Config, ledger: Ledger, logs_root: Path = Path("logs")) -> dict:
    tasks = []
    active = 0
    for row in ledger.all_tasks():
        d = dict(row)
        if d["state"] in ACTIVE_STATES:
            active += 1
        # The pipeline's own requeue leaves the row `blocked` until the claim; the card is in Ready.
        phase = (f"queued: automatic retry {d.get('auto_requeues') or 0}/{cfg.max_auto_requeues}"
                 if d["state"] == "blocked" and d.get("auto_requeued") else "")
        tasks.append({
            "task_id": d["task_id"],
            "slug": d["slug"],
            "state": d["state"],
            "cost": d["cost_usd"],
            "retries": f"{d['test_retries']}/{d['review_retries']}",
            "pr_url": d["pr_url"] or "",
            "elapsed": _elapsed(d["started_at"]) if d["state"] in ACTIVE_STATES else "-",
            "cancel": bool(d["cancel_requested"]),
            "activity": _last_message(logs_root, d["slug"]) if d["state"] in ACTIVE_STATES else phase,
            "phase": phase,
            "triage": d.get("triage") or "",
        })
    return {
        "node": cfg.pipeline_node,
        "role": cfg.pipeline_role,
        "paused": ledger.is_paused(),
        "today_cost": ledger.today_cost(),
        "cap": cfg.daily_cap_usd,
        "max_workers": cfg.max_workers,
        "active": active,
        "tasks": tasks,
    }


def snapshot_text(cfg: Config, ledger: Ledger, logs_root: Path = Path("logs"),
                  state: str = "all") -> str:
    """Plain-text one-shot status (used by `dashboard --once`; no Textual needed)."""
    st = gather_status(cfg, ledger, logs_root)
    total = len(st["tasks"])
    st["tasks"] = filter_tasks(st["tasks"], state)
    header = (
        f"workers {st['active']}/{st['max_workers']}  |  "
        f"today ${st['today_cost']:.2f}/${st['cap']:.0f}  |  "
        f"{'PAUSED' if st['paused'] else 'running'}"
    )
    lines = [header, "-" * len(header)]
    if state != "all":
        lines.insert(1, f"filter: {state} ({len(st['tasks'])} of {total})")
    if not st["tasks"]:
        lines.append("(no tasks yet)" if state == "all" else f"(no {state} tasks)")
    for t in st["tasks"]:
        pr = t["pr_url"].rsplit("/", 1)[-1] if t["pr_url"] else ""
        lines.append(
            f"{t['task_id']:>5}  {t['state']:<10} {t['elapsed']:>8}  ${t['cost']:>5.2f}  "
            f"r{t['retries']:<5} {('#'+pr) if pr else '':<6} {_short(t['activity'])}"
        )
    return "\n".join(lines)


# --- control operations -------------------------------------------------
def toggle_pause(ledger: Ledger) -> bool:
    new = not ledger.is_paused()
    ledger.set_paused(new)
    return new


def request_cancel(ledger: Ledger, task_id: int) -> None:
    ledger.request_cancel(task_id)


def open_pr(pr_url: str) -> None:
    if pr_url:
        opener = "open" if sys.platform == "darwin" else shutil.which("xdg-open")
        if opener:
            subprocess.run([opener, pr_url], capture_output=True)


def retry_task(cfg: Config, ledger: Ledger, task_id: int) -> str:
    """Reset a blocked task so the dispatcher re-claims it: drop the pipeline's
    comments (so the re-claim guard clears), move it back to Ready, clear its row."""
    vk = Vikunja(cfg.vikunja_url, cfg.vikunja_token)
    view = vk.kanban_view_id(cfg.project_id)
    bmap = vk.bucket_map(cfg.project_id, view)
    ready = bmap.get(cfg.bucket_ready.strip().lower())
    if not ready:
        return "no Ready bucket"
    for c in vk.comments(task_id):
        if nodes.is_pipeline_comment(c):
            with contextlib.suppress(Exception):
                vk.delete_comment(task_id, c["id"])
    vk.move_task(cfg.project_id, view, ready["id"], task_id)
    # Keep the row (and its lifetime cost): a blocked row sitting in Ready is re-claimed
    # with a fresh budget by upsert_claim.
    ledger.update(task_id, state="blocked", pr_url=None)
    return "re-queued"


def sync_deleted(cfg: Config, ledger: Ledger) -> str:
    """Drop rows (and workspaces/branches/logs) of tickets deleted in Vikunja."""
    from .cleanup import sync_deleted_tasks
    from .ntree import Ntree

    gone = sync_deleted_tasks(cfg, ledger, Ntree(cfg.repo_path, cfg.base_branch),
                              Vikunja(cfg.vikunja_url, cfg.vikunja_token))
    return ("removed " + ", ".join(f"#{t}" for t in gone)) if gone else "nothing to remove"


def set_config(env_file: str, updates: dict[str, str]) -> None:
    from . import config as cfgmod
    cfgmod.set_values(env_file, updates)


# --- Textual TUI --------------------------------------------------------
def run(env_file: str = ".env") -> int:
    try:
        from .tui import DashboardApp
    except ModuleNotFoundError as e:
        if e.name in ("textual", "rich"):     # rich comes with textual; tui.py imports it first
            print("The dashboard needs Textual. Install it with:\n"
                  "  uv sync --group dashboard\nOr use `claude-pipeline dashboard --once`.")
            return 1
        raise
    from . import config as cfgmod

    cfg = cfgmod.load(env_file)
    DashboardApp(cfg, env_file).run()
    return 0
