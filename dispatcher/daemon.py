"""The dispatcher daemon: poll, claim, launch, gate, review, PR, write-back, caps."""

from __future__ import annotations

import fcntl
import os
import re
import shlex
import signal
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

from . import config as cfgmod
from . import infra, nodes, releases, slackthread, tagging, touches, triage
from . import pr as prmod
from .cleanup import process_closed_prs, sync_deleted_tasks, watch_open_prs
from .config import Config
from .db import ACTIVE_STATES, Ledger
from .log import get
from .notify import Slack, next_step
from .ntree import Ntree, NtreeError
from .proc import kill_group
from .procenv import load_env_file
from .prompt import (
    FRESH_SESSION_NOTE,
    commit_or_discard_prompt,
    continue_prompt,
    previous_attempt_section,
    retry_prompt_review,
    retry_prompt_tests,
    task_slug,
    worker_prompt,
)
from .review import (
    GateTimeout,
    adversarial_review,
    has_work,
    head_sha,
    run_tests,
    working_tree_dirty,
)
from .stream import SessionResult, blocked_reason, parse_lines
from .vikunja import Vikunja, open_blockers
from .worker import launch

log = get("daemon")

CLEANUP_INTERVAL = 300  # poll open PRs every 5 min


@dataclass
class _Run:
    """Mutable per-task state threaded through the gate helpers."""
    result: SessionResult
    session_id: str


Stop = tuple[str, str]  # ("cancel" | "block" | "wait", reason); wait = back to Ready for a release repair

# Seconds to wait before retrying a session that failed for a transient reason.
TRANSIENT_BACKOFF_S = (30.0, 120.0)
_TRANSIENT = re.compile(
    r"overloaded|\b529\b|\b50[234]\b|rate.?limit|too many requests|econnreset|etimedout|"
    r"enotfound|eai_again|network|connection (?:reset|refused|error|closed)|temporar|try again",
    re.IGNORECASE)
# Credentials problems fail EVERY task identically: pause dispatching instead of draining
# the whole queue into Blocked.
_AUTH = re.compile(
    r"not logged in|please run /login|invalid api key|authentication|unauthori[sz]ed|"
    r"oauth token|credit balance|\b401\b", re.IGNORECASE)
TICK_FAILURES_BEFORE_ALERT = 3
# Blocks that leave a worker's progress in the workspace: a re-queue resumes instead of wiping.
# Blocks that keep the workspace and session on a re-queue. Permission denials are here because
# the worker is usually done (or nearly) when it starts poking at the environment; throwing away its
# committed work to start again costs a whole worker run. `_resume_workspace` still starts fresh if
# there is no work to resume.
_RESUMABLE = ("cap: turns", "cap: wall-clock", "cap: task cost", "permission denials")
# What a task is doing, by ledger state, for the "still working" heartbeat.
_STAGE = {"claimed": "setting up", "working": "the worker is coding", "testing": "running tests",
          "reviewing": "under review"}

# Blocks where the worker's job was already done: a re-queue only re-runs the gates.
_GATES_ONLY = ("environment:", "review error:")

POOL_CEILING = 32  # hard cap on threads; live concurrency is gated by cfg.max_workers


class Dispatcher:
    def __init__(self, cfg: Config, env_file: str = ".env"):
        self.cfg = cfg
        self.env_file = env_file
        self.vk = Vikunja(cfg.vikunja_url, cfg.vikunja_token)
        self.ledger = Ledger(cfg.db_path)
        self.slack = Slack(cfg.slack_webhook, cfg.slack_bot_token, thread_for=self.ledger.thread,
                           progress=cfg.notify_progress)
        self.ntree = Ntree(cfg.repo_path, cfg.base_branch)
        # Pool has a fixed ceiling; the tick gate limits real concurrency to
        # cfg.max_workers, so changing MAX_WORKERS live (hot-reload) takes effect.
        self.pool = ThreadPoolExecutor(max_workers=POOL_CEILING, thread_name_prefix="worker")
        self.logs_root = Path("logs")
        self.view_id = 0
        self.buckets: dict[str, dict] = {}
        self._stop = threading.Event()
        self._last_cleanup = 0.0
        self._waiting_logged: dict[int, list[int]] = {}   # task -> blockers last logged
        self._last_said: dict[int, float] = {}            # task -> when it last posted (monotonic)
        self._clash_logged: dict[int, list[int]] = {}     # task -> tasks it shares files with
        self._label_id = 0
        self._gate_sem = threading.BoundedSemaphore(cfg.max_gates)
        self._baseline_lock = threading.Lock()
        self._tick_failures = 0
        # Releases: git on release branches happens in a scratch worktree, one release at a time.
        self.rgit = releases.ReleaseGit(cfg.repo_path, cfg.db_path.resolve().parent / "release-scratch",
                                        base=cfg.base_branch)
        self._release_locks: dict[str, threading.Lock] = {}
        self._release_locks_guard = threading.Lock()
        self._release_pass_running = threading.Event()
        self._repair_logged: dict[int, str] = {}           # task -> release it waits for
        self._mismatch_said: dict[str, str] = {}           # release -> mismatch already alerted
        self.tagger = tagging.Tagger(cfg, slack=self.slack, ledger=self.ledger)
        self._last_tag_pass = float("-inf")
        self._tag_pass_running = threading.Event()
        self._owner_cache: dict[str, str] = {}            # release -> owning node (this tick)
        self._no_tracker_logged: set[str] = set()         # releases already logged as tracker-less
        self._owner_logged: dict[int, str] = {}           # task -> owner it was last skipped for

    # --- bucket / label resolution --------------------------------------
    def refresh_board(self) -> None:
        self.view_id = self.vk.kanban_view_id(self.cfg.project_id)
        bmap = self.vk.bucket_map(self.cfg.project_id, self.view_id)
        resolved = {}
        for key, title in self.cfg.bucket_names.items():
            b = bmap.get(title.strip().lower())
            if not b:
                raise NtreeError(  # reuse as a generic startup error
                    f"bucket '{title}' not found in project {self.cfg.project_id}; "
                    f"available: {sorted(bmap)}"
                )
            resolved[key] = b
        self.buckets = resolved
        self._label_id = self.vk.ensure_label(self.cfg.claude_label)

    def move(self, task_id: int, bucket_key: str) -> None:
        b = self.buckets[bucket_key]
        self.vk.move_task(self.cfg.project_id, self.view_id, b["id"], task_id)

    def comment(self, task_id: int, text: str) -> None:
        try:
            self.vk.comment(task_id, f"<p>{text}</p>")
        except Exception as e:  # noqa: BLE001
            log.warning("comment on task %s failed: %s", task_id, e)

    def _say(self, task_id: int, text: str, *, beat: bool = False) -> None:
        """A progress update for the human. Never raises: Slack must not affect a task.
        A heartbeat (`beat`) does not count as the task having spoken."""
        if not beat:
            self._last_said[task_id] = time.monotonic()
        try:
            self.slack.progress(task_id, text)
        except Exception as e:  # noqa: BLE001
            log.warning("progress message for task %s failed: %s", task_id, e)

    def task_link(self, task_id: int) -> str:
        root = self.cfg.vikunja_url.rsplit("/api/", 1)[0]
        return f"{root}/tasks/{task_id}"

    # --- main loop -------------------------------------------------------
    def run(self) -> None:
        self._lock_fh = _acquire_instance_lock(self.cfg.db_path.with_suffix(".lock"))
        self.refresh_board()
        self.ntree.clear_stale_git_locks()   # leftovers from a previous crash/kill
        self.reap_orphans()
        try:  # tickets deleted while the dispatcher was down
            sync_deleted_tasks(self.cfg, self.ledger, self.ntree, self.vk, self.logs_root)
        except Exception:
            log.exception("startup sync of deleted tickets failed")
        log.info("node %s, role %s", self.cfg.pipeline_node, self.cfg.pipeline_role)
        if self.cfg.pipeline_role == "coordinator":
            log.warning("role is coordinator: exactly one coordinator may run per project")
        log.info(
            "dispatcher up: project=%s view=%s max_workers=%s repo=%s",
            self.cfg.project_id, self.view_id, self.cfg.max_workers, self.cfg.repo_path,
        )
        signal.signal(signal.SIGTERM, self._on_signal)
        signal.signal(signal.SIGINT, self._on_signal)

        while not self._stop.is_set():
            self._guarded_tick()
            self._stop.wait(self.cfg.poll_interval)

        log.info("shutting down; waiting for %d running task(s) to finish…",
                 self.ledger.active_count())
        self.pool.shutdown(wait=True)
        self.ledger.close()

    def _guarded_tick(self) -> None:
        """One poll; repeated failures (expired Vikunja token, API down) alert the human."""
        try:
            self.tick()
        except Exception as e:
            self._tick_failures += 1
            log.exception("tick failed (%d in a row)", self._tick_failures)
            if self._tick_failures == TICK_FAILURES_BEFORE_ALERT:
                self.slack.alert(f"dispatcher poll has failed {self._tick_failures}x in a row: {e}")
            return
        if self._tick_failures >= TICK_FAILURES_BEFORE_ALERT:
            self.slack.alert("dispatcher poll recovered")
        self._tick_failures = 0

    def _on_signal(self, signum, _frame) -> None:
        """First signal drains (finish running tasks); a second one stops workers and exits."""
        if self._stop.is_set():
            self._force_stop()
        log.info("signal %s: draining running tasks (send again to stop them and exit)", signum)
        self._stop.set()

    def _force_stop(self) -> None:
        log.warning("second signal: stopping workers and exiting now")
        for row in self.ledger.active():
            if row["pid"] and _is_claude_proc(row["pid"]):
                kill_group(row["pid"], grace=5)
        os._exit(1)  # ledger rows stay active; the next start reaps/blocks them

    def _reload_config(self) -> None:
        """Hot-reload the operational knobs from .env (dashboard edits them live).

        Structural fields (Vikunja URL/token/project, DB path, repo) keep their
        startup values; only the HOT_KEYS take effect without a restart.
        """
        try:
            self.cfg = cfgmod.hot_reload(self.cfg, self.env_file)
        except Exception:  # noqa: BLE001
            log.warning("config reload failed; keeping current config")

    def _honor_cancels(self) -> None:
        for row in self.ledger.pending_cancels():
            pid = row["pid"]
            if pid and _is_claude_proc(pid):
                log.warning("cancel requested for task %s — killing worker pid %s",
                            row["task_id"], pid)
                kill_group(pid)
            # run_pipeline will see cancel_requested after the worker dies and finalize.

    def tick(self) -> None:
        self._reload_config()
        self._honor_cancels()
        self._owner_cache.clear()
        worker = self.cfg.pipeline_role == "worker"      # a worker runs no release/tag pass

        now = time.monotonic()
        if now - self._last_cleanup >= CLEANUP_INTERVAL:
            self._last_cleanup = now
            self.refresh_board()
            process_closed_prs(self.cfg, self.ledger, self.ntree, self.vk, self.buckets, self.slack)
            watch_open_prs(self.cfg, self.ledger, self.vk, self.slack)
            if not worker and not self._release_pass_running.is_set():
                self._release_pass_running.set()
                self.pool.submit(self._safe_release_pass)

        if not worker:
            self._maybe_tag(now)

        # Operator pause (from the dashboard): keep running workers, stop claiming.
        if self.ledger.is_paused():
            return

        # Budget: stop claiming when the daily cap is reached.
        spent = self.ledger.today_cost()
        if spent >= self.cfg.daily_cap_usd:
            if not self.ledger.cap_already_notified():
                self.slack.daily_cap(spent, self.cfg.daily_cap_usd)
                self.ledger.mark_cap_notified()
                log.warning("daily cap reached (%.2f/%.2f) — pausing claims", spent, self.cfg.daily_cap_usd)
            return

        free = self.cfg.max_workers - self.ledger.active_count()
        if free <= 0:
            return

        for task in self.ready_tasks(limit=free):
            try:
                self.claim_and_dispatch(task)
            except Exception:
                log.exception("could not claim task %s", task.get("id"))

    def ready_tasks(self, limit: int) -> list[dict]:
        """Tasks in the ready bucket carrying the claude label, not already claimed."""
        board = self.vk.board(self.cfg.project_id, self.view_id)
        ready = next(
            (b for b in board if b["title"].strip().lower() == self.cfg.bucket_ready.strip().lower()),
            None,
        )
        if not ready:
            return []
        out: list[dict] = []
        holding = self._files_held()
        repairs = releases.open_repairs(board)
        for t in self.vk.tasks_in_bucket(ready):
            if len(out) >= limit:
                break
            if t.get("done") or releases.is_tracker(t):
                continue           # a release's tracking task is bookkeeping, never work
            if self.cfg.claude_label.lower() not in self.vk.task_labels(t):
                continue
            waiting = open_blockers(t)
            if waiting:
                # A `blocked` relation to a task that is not done: leave it in Ready. It is looked
                # at again on every poll, so it starts on the first poll after its last blocker is
                # marked done.
                if self._waiting_logged.get(t["id"]) != waiting:
                    self._waiting_logged[t["id"]] = waiting
                    log.info("task %s waits for %s (not done); not claiming", t["id"], waiting)
                continue
            self._waiting_logged.pop(t["id"], None)
            row = self.ledger.get(t["id"])
            if row is not None:
                # In flight, PR open, or finished: never re-claim. A *blocked* row sitting
                # in Ready means a human re-queued it — that is a deliberate retry.
                if row["state"] in (*ACTIVE_STATES, "pr_open", "done"):
                    continue
            elif not self._claimable(t["id"]):
                continue  # claimed by a run whose ledger row is gone; don't double-claim
            worker = self.cfg.pipeline_role == "worker"
            target = self._target(t, bool(repairs or holding) or worker)
            if worker and target is None:
                continue           # hotfix and DM tickets stay on the coordinator
            if target and self._owned_elsewhere(t["id"], target.release, board):
                continue
            if target and repairs.get(target.release) not in (None, t["id"]):
                if self._repair_logged.get(t["id"]) != target.release:
                    self._repair_logged[t["id"]] = target.release
                    log.info("task %s waits for the repair of release %s (task %s)", t["id"], target.release,
                             repairs[target.release])
                continue
            self._repair_logged.pop(t["id"], None)
            planned = self._planned(t, bool(holding))
            # Work for main never waits on a release ticket: the overlap is settled when main is
            # next merged into the release branch.
            relevant = [(o, f) for o, f, tgt in holding if target is not None or not releases.is_release_branch(tgt)]
            clash = self._clash(t["id"], planned, relevant)
            if clash:
                continue
            if planned:
                holding.append((t["id"], planned, target.branch if target else None))
            out.append(t)
        in_ready = {t["id"] for t in self.vk.tasks_in_bucket(ready)}
        self._owner_logged = {k: v for k, v in self._owner_logged.items() if k in in_ready}
        return out

    def _release_owner(self, release: str, board: list[dict]) -> str:
        """The node that builds `release` (cached for the tick); this node when it cannot tell."""
        me = self.cfg.pipeline_node
        if release not in self._owner_cache:
            tracker = releases.trackers(board).get(release)
            if tracker is None:
                worker = self.cfg.pipeline_role == "worker"
                if release not in self._no_tracker_logged:
                    self._no_tracker_logged.add(release)
                    if worker:
                        log.info("release %s has no tracker; a worker leaves it to the coordinator", release)
                    else:
                        log.info("release %s has no tracker; building it on node %s", release, me)
                if worker:
                    return ""            # unknown: skipped (owned elsewhere), not cached
                owner = me
            else:
                try:
                    owner = nodes.release_owner(self.vk, tracker["id"], me)
                except Exception as e:  # noqa: BLE001
                    log.warning("could not read the owner of release %s: %s", release, e)
                    return ""            # unknown: claim nothing of it this tick, and do not cache
            self._owner_cache[release] = owner
        return self._owner_cache[release]

    def _owned_elsewhere(self, tid: int, release: str, board: list[dict]) -> bool:
        owner = self._release_owner(release, board)
        if owner == "":
            return True
        if owner == self.cfg.pipeline_node:
            return False
        if self._owner_logged.get(tid) != owner:
            self._owner_logged[tid] = owner
            log.info("task %s: release %s is built by node %s; not claiming", tid, release, owner)
        return True

    def _target(self, task: dict, needed: bool) -> releases.Target | None:
        """The ticket's release (its `Release:` line); the description is fetched only if needed."""
        desc = task.get("description")
        if desc is None and needed:
            try:
                desc = self.vk.task(task["id"]).get("description")
            except Exception as e:  # noqa: BLE001
                log.warning("could not read task %s: %s", task["id"], e)
        return releases.target_of(desc)

    def _files_held(self) -> list[tuple[int, list[str], str | None]]:
        """(task, files, target branch) for work in progress or in review: what the diff changed
        once there is a PR, otherwise what the task planned."""
        held = []
        for row in self.ledger.occupied():
            files = touches.load(row["changed"]) or touches.load(row["touches"])
            if files:
                held.append((row["task_id"], files, row["target"]))
        return held

    def _planned(self, task: dict, needed: bool) -> list[str]:
        """The `Touches:` of a Ready task. The description is fetched only when something holds files."""
        desc = task.get("description")
        if desc is None and needed:
            desc = self.vk.task(task["id"]).get("description")
        return touches.parse(desc)

    def _clash(self, tid: int, planned: list[str], holding: list[tuple[int, list[str]]]) -> list[int]:
        """Tasks whose files overlap this one's plan; logs once per change. Never raises."""
        blockers = sorted({other for other, files in holding
                           if planned and touches.clashes(planned, files, self.cfg.hot_paths)})
        if blockers:
            if self._clash_logged.get(tid) != blockers:
                self._clash_logged[tid] = blockers
                log.info("task %s shares files with task(s) %s (in progress or review); not claiming yet",
                         tid, blockers)
        else:
            self._clash_logged.pop(tid, None)
        return blockers

    def _claimable(self, tid: int) -> bool:
        """A Ready ticket with no ledger row may be claimed unless a `dispatched:` comment of
        another run is on it. This process's own comments alone (a claim whose read-back was
        stale) do not hold it back: the next claim finishes what that one started."""
        try:
            cs = self.vk.comments(tid)
        except Exception as e:  # noqa: BLE001
            log.warning("task %s: could not read its comments (%s); not claimed this poll", tid, e)
            return False
        return not nodes.with_prefix(cs, nodes.DISPATCHED) or nodes.only_ours(cs, self.cfg.pipeline_node, os.getpid())

    def claim_and_dispatch(self, task: dict) -> None:
        tid = task["id"]
        title = task.get("title", f"task-{tid}")
        slug = task_slug(tid, title)
        me, pid = self.cfg.pipeline_node, os.getpid()
        had_row = self.ledger.get(tid) is not None
        if had_row:
            # A human (or the pipeline's own requeue) re-queued a ticket this node built before: no
            # race, whatever node name the old comments carry (the node may have been renamed). The
            # new claim goes on the card BEFORE the older comments are deleted (_after_claim), so
            # another node never sees a clean task.
            self.comment(tid, nodes.claim_line(me, slug, pid))
            self.move(tid, "in_progress")
        else:
            # Settle the claim first; the bucket moves only for the winner. A node is told apart
            # from a namesake by its pid, so two clones both called `debian` cannot both win.
            try:
                if not nodes.mine(nodes.with_prefix(self.vk.comments(tid), nodes.DISPATCHED), me, pid):
                    self.vk.comment(tid, f"<p>{nodes.claim_line(me, slug, pid)}</p>")
                outcome = nodes.resolve_claim(self.vk, tid, me, pid=pid)
            except Exception as e:  # noqa: BLE001
                log.warning("task %s: could not settle the claim (%s); left in Ready", tid, e)
                nodes.withdraw(self.vk, tid, me, pid)
                return
            if outcome == nodes.UNKNOWN:
                log.warning("task %s: claim comment not visible yet; finished on the next poll", tid)
                return
            if outcome == nodes.LOST:
                log.info("task %s claimed by another node first; withdrawing", tid)
                return
            try:
                self.move(tid, "in_progress")
            except Exception as e:  # noqa: BLE001
                log.warning("task %s: won the claim but could not move it (%s); withdrawing", tid, e)
                nodes.withdraw(self.vk, tid, me, pid)
                return
        self.ledger.upsert_claim(tid, slug, slug)
        self._after_claim(tid, had_row)
        self._remember_thread(task)
        log.info("claimed task %s -> %s", tid, slug)
        self._say(tid, f":inbox_tray: Picked up task {tid}: *{title}*. Setting up an isolated workspace.")
        self.pool.submit(self._safe_pipeline, task, slug)

    def _after_claim(self, tid: int, had_row: bool) -> None:
        """Bookkeeping once the claim is on the card (review-triage). Never fails the claim.

        The automatic-requeue marker tells the pipeline's own move from everyone else's: only its
        own keeps the counter. When this node holds no findings for the task (another node blocked
        it), they are seeded from the card's `triage:` comment. Then the pipeline's older comments
        (below the new claim) are deleted, so the card is as clean as after the dashboard's r.
        """
        own = self.ledger.consume_auto_marker(tid)
        if had_row:
            row = self.ledger.get(tid)
            log.info("task %s: %s", tid, f"automatic retry {row['auto_requeues']}/"
                     f"{self.cfg.max_auto_requeues} claimed" if own else
                     "re-queued by hand; the automatic-retry counter restarts")
        me, pid = self.cfg.pipeline_node, os.getpid()
        try:
            cs = self.vk.comments(tid)
        except Exception as e:  # noqa: BLE001
            log.warning("task %s: could not read its comments (%s); older comments kept", tid, e)
            return
        ours = nodes.mine(nodes.with_prefix(cs, nodes.DISPATCHED), me, pid)
        if not ours:
            log.warning("task %s: our claim is not visible yet; older comments kept", tid)
            return
        claim_id = max(c.get("id", 0) for c in ours)
        if not self.ledger.findings(tid):
            parsed = [(c.get("id", 0), triage.parse_comment(c.get("comment"))) for c in cs]
            parsed = [(i, p) for i, p in parsed if p is not None and i < claim_id]
            if parsed:
                _, p = max(parsed, key=lambda ip: ip[0])
                # The triage comment holds the counter before the requeue; the `requeue:` lines
                # below the claim hold the count after it.
                counts = [triage.parse_requeue_count(c.get("comment")) for c in cs
                          if c.get("id", 0) < claim_id]
                k = max([p.auto_requeues] + [n for n in counts if n is not None])
                self.ledger.seed_triage(tid, p.findings, p.cls, k)
                log.info("task %s: triage seeded from the card (%s, %d finding(s), auto-requeues %d)",
                         tid, p.cls, len(p.findings), k)
        for c in cs:
            if c.get("id", 0) >= claim_id or not nodes.is_pipeline_comment(c):
                continue
            # Known gap: a foreign `dispatched:` below ours is deleted too. It is stale after a
            # node rename or a human requeue (wanted), but in the one-second window where another
            # node claimed fresh while this node still held a blocked row it is live. The had-row
            # path does not run the claim race; see review-triage tasks.md 7.1.
            try:
                self.vk.delete_comment(tid, c["id"])
            except Exception as e:  # noqa: BLE001
                log.warning("task %s: could not delete comment %s: %s", tid, c.get("id"), e)

    def _remember_thread(self, task: dict) -> None:
        """Store the planner thread named by the task's `Source:` line, if any, so its events are
        posted there. Never fails the claim."""
        tid = task["id"]
        try:
            desc = task.get("description")
            if desc is None:
                desc = self.vk.task(tid).get("description") or ""
            self.ledger.update(tid, touches=touches.dump(touches.parse(desc)))
            target = releases.target_of(desc)
            self.ledger.update(tid, target=target.branch if target else None)
            found = slackthread.parse_source(desc)
            self.ledger.update(tid, slack_channel=found.channel if found else None,
                               slack_thread=found.ts if found else None)
            if found:
                log.info("task %s reports into Slack thread %s/%s", tid, found.channel, found.ts)
        except Exception as e:  # noqa: BLE001
            log.warning("could not read the Slack thread of task %s: %s", tid, e)

    # --- per-task pipeline ----------------------------------------------
    def _safe_pipeline(self, task: dict, slug: str) -> None:
        tid = task["id"]
        done = threading.Event()
        threading.Thread(target=self._heartbeat, args=(tid, done), daemon=True,
                         name=f"heartbeat-{tid}").start()
        try:
            self.run_pipeline(task, slug)
        except Exception as e:
            log.exception("pipeline crashed for task %s", tid)
            self._block(tid, f"pipeline error: {e}")
        finally:
            done.set()

    def _heartbeat(self, tid: int, done: threading.Event) -> None:
        """While a task runs, say every PROGRESS_INTERVAL_MIN minutes that it is still alive: a
        long worker session or test run is otherwise silent for tens of minutes."""
        began = time.monotonic()
        while True:
            interval = self.cfg.progress_interval_min * 60
            if interval <= 0:
                if done.wait(60):                     # re-read the setting: it hot-reloads
                    return
                continue
            if done.wait(interval):
                return
            row = self.ledger.get(tid)
            if row is None or row["state"] not in _STAGE:
                return
            if time.monotonic() - self._last_said.get(tid, 0.0) < interval:
                continue            # the task said something recently: that already shows it is alive
            self._say(tid, f":hourglass_flowing_sand: Still working on task {tid}: "
                           f"{_STAGE[row['state']]} · {(time.monotonic() - began) / 60:.0f} min "
                           f"since pickup · ${row['cost_usd']:.2f} spent.", beat=True)

    def _session_log(self, slug: str, name: str) -> Path:
        return self.logs_root / slug / name

    def _account_cost(self, tid: int, result, resumed: bool = False) -> None:
        """Add this session's NEW spend to the ledger.

        `total_cost_usd` is cumulative over a resumed conversation (verified: the resumed
        result's modelUsage equals the earlier session's plus this invocation's), so adding
        it as-is double counts every resume (test retries, review retries, continuations).
        `session_cum` remembers the cumulative figure already accounted.
        """
        row = self.ledger.get(tid)
        prev = (row["session_cum"] if row else 0.0) if resumed else 0.0
        cum = result.cost_usd or 0.0
        delta = cum - prev if cum >= prev else cum   # cum < prev: the counter restarted
        self.ledger.update(tid, session_id=result.session_id or None,
                           session_cum=max(cum, prev) if resumed else cum)
        self.ledger.add_cost(tid, delta)

    def _launch(self, tid, worktree, slug, prompt, logname, resume_session=""):
        """Run one worker session, account its cost, always clear the stored PID.

        A transient failure (API overloaded, network blip, rate limit) is retried with
        backoff instead of blocking the task; every attempt's cost is accounted.
        """
        attempts = 1 + max(0, self.cfg.transient_retries)
        started = time.monotonic()
        self._say(tid, f":hammer_and_wrench: Worker {'resumed' if resume_session else 'started'} "
                       f"({self.cfg.worker_model}; up to {self.cfg.max_turns} turns / "
                       f"{self.cfg.wall_clock_limit_min} min).")
        for attempt in range(attempts):
            try:
                result, rc = launch(
                    worktree=worktree,
                    prompt=prompt,
                    settings_file=self.cfg.settings_file,
                    session_log=self._session_log(slug, logname),
                    max_turns=self.cfg.max_turns,
                    wall_clock_limit_min=self.cfg.wall_clock_limit_min,
                    model=self.cfg.worker_model,
                    permission_mode=self.cfg.permission_mode,
                    resume_session=resume_session,
                    on_pid=lambda p: self.ledger.update(tid, pid=p),
                    extra_env=workspace_env(worktree, slug),
                )
            finally:
                self.ledger.update(tid, pid=None)  # a stale PID could be reused later
            self._account_cost(tid, result, resumed=bool(resume_session))
            if attempt + 1 >= attempts or not self._is_transient(result, rc):
                break
            if self.ledger.cancel_requested(tid):
                break
            delay = TRANSIENT_BACKOFF_S[min(attempt, len(TRANSIENT_BACKOFF_S) - 1)]
            log.warning("transient failure for task %s (rc=%s); retry %d/%d in %.0fs",
                        tid, rc, attempt + 1, attempts - 1, delay)
            self.comment(tid, f"transient error, retrying in {delay:.0f}s "
                              f"({attempt + 1}/{attempts - 1})")
            if self._stop.wait(delay):
                break
        row = self.ledger.get(tid)
        self._say(tid, f":white_flag: Worker finished after {(time.monotonic() - started) / 60:.0f} min "
                       f"(${row['cost_usd']:.2f} spent so far).")
        return result, rc

    def _is_transient(self, result, rc: int) -> bool:
        if rc == 124 or result.num_turns >= self.cfg.max_turns:
            return False
        if rc == 0 and not result.is_error:
            return False
        text = f"{result.result_text} {result.last_message}"
        return bool(_TRANSIENT.search(text)) and not _AUTH.search(text)

    def _cap_hit(self, result, rc: int) -> str | None:
        if rc == 124:
            return f"cap: wall-clock {self.cfg.wall_clock_limit_min}m"
        if result.num_turns >= self.cfg.max_turns:
            return f"cap: turns={self.cfg.max_turns}"
        if len(result.permission_denials) >= 3:
            return f"permission denials (x{len(result.permission_denials)}): {result.permission_denials[-1]}"
        if rc != 0 or result.is_error:
            # Auth expired, API overloaded, crash… Don't feed a dead session to the gates.
            detail = (result.result_text or result.last_message or "no output").strip()
            return f"worker error (rc={rc}): {detail[:200]}"
        return None

    def _over_task_budget(self, tid: int) -> str | None:
        cap = self.cfg.task_cap_usd
        row = self.ledger.get(tid)
        if cap and row and row["cost_usd"] >= cap:
            return f"cap: task cost ${row['cost_usd']:.2f} >= ${cap:.2f}"
        return None

    def _stop_reason(self, tid: int, result, rc: int) -> Stop | None:
        """Why the task must stop after a worker session, or None to carry on."""
        if self.ledger.cancel_requested(tid):
            return ("cancel", "")
        reason = blocked_reason(result)
        if reason:
            return ("block", reason)
        cap = self._cap_hit(result, rc)
        over = self._over_task_budget(tid)
        if cap and over and cap.startswith("cap: turns"):
            cap += " and " + over.removeprefix("cap: ")   # say both, not just the first that hit
        cap = cap or over
        if cap and cap.startswith("worker error") and _AUTH.search(cap):
            self.ledger.set_paused(True)
            self.slack.alert(f"credentials problem ({cap[:120]}); dispatching is PAUSED — "
                             "fix the login, then resume from the dashboard")
            cap += " — dispatching paused until credentials are fixed"
        return ("block", cap) if cap else None

    def _halt(self, tid: int, slug: str, stop: Stop) -> None:
        kind, reason = stop
        if kind == "cancel":
            return self._cancelled(tid, slug)
        if kind == "wait":
            _safe_call(lambda: self.ntree.rm(slug))
            return self._wait_for_repair(tid, reason)
        return self._block(tid, reason)

    def _resume_step(self, tid, worktree, slug, run: _Run, prompt: str) -> Stop | None:
        result, rc = self._launch(tid, worktree, slug, prompt, "session.jsonl", run.session_id)
        run.result = result
        run.session_id = result.session_id or run.session_id  # resume may fork a new id
        return self._stop_reason(tid, result, rc)

    def _tests(self, tid: int, slug: str) -> tuple[bool, str]:
        """The test gate, announced: it is the longest silent stretch of a task."""
        self._say(tid, ":test_tube: Running the test suite on the worker's changes.")
        t0 = time.monotonic()
        green, tail = self._gate(slug)
        mins = (time.monotonic() - t0) / 60
        self._say(tid, f":white_check_mark: Tests passed ({mins:.0f} min)." if green
                  else f":x: Tests failed ({mins:.0f} min).")
        return green, tail

    def _gate(self, slug: str) -> tuple[bool, str]:
        """Run the test gate, at most MAX_GATES at a time (the queue wait is not timed)."""
        with self._gate_sem:
            return run_tests(self.cfg, self.ntree, slug)

    def _verify(self, tid, worktree, slug, run: _Run) -> Stop | None:
        try:
            return self._verify_inner(tid, worktree, slug, run)
        except GateTimeout as e:
            return ("block", f"gate: {e}")

    def _verify_and_remember(self, tid, worktree, slug, run: _Run, base_ref: str | None = None) -> Stop | None:
        """_verify, then record the commit the tests passed on (lets a review-only recovery
        skip the 11-minute gate when nothing has changed) and the files changed so far, so other
        tasks are held back by what this one really touches, not only by what was planned."""
        stop = self._verify(tid, worktree, slug, run)
        if stop is None:
            self.ledger.update(tid, tested_sha=head_sha(worktree))
            self._snapshot_changed(tid, worktree, base_ref)
        return stop

    def _snapshot_changed(self, tid, worktree, base_ref: str | None) -> None:
        """Record the files the branch has changed so far. Never fails the task."""
        if not base_ref:
            return
        try:
            files = prmod.changed_files(worktree, base_ref)
            if files:
                self.ledger.update(tid, changed=touches.dump(files))
        except Exception as e:  # noqa: BLE001
            log.warning("could not record the changed files of task %s: %s", tid, e)

    def _baseline(self, tid, worktree, slug, base_ref: str) -> Stop | None:
        """Run the gate on the untouched base once per commit; red base = environment problem.

        Without this a broken environment sends a paid worker off to "fix" unrelated
        failures. The result is cached per base SHA, so only the first task pays the time.
        """
        if not self.cfg.baseline_check:
            return None
        sha = self.ntree.rev(base_ref) or base_ref
        boot = infra.boot_id()
        try:
            with self._baseline_lock:  # single-flight: concurrent tasks reuse the result
                row = self.ledger.get_baseline(sha, boot)
                if row is None:
                    self._say(tid, ":microscope: Checking that the base branch passes its tests before "
                                   "any work starts (the whole suite runs once per commit; this can "
                                   "take several minutes).")
                    t0 = time.monotonic()
                    green, tail = self._gate(slug)
                    if green:
                        self._say(tid, f":white_check_mark: Base branch is green "
                                       f"({(time.monotonic() - t0) / 60:.0f} min).")
                    problem = None if green else infra.detect(tail)
                    if problem:
                        # A down service says nothing about the base commit: don't cache it.
                        return ("block", (f"environment: {problem.summary}. Start it and re-queue; "
                                          f"no work was started.\n{tail[-400:]}"))
                    self.ledger.set_baseline(sha, green, tail, boot)
                else:
                    green, tail = bool(row["green"]), row["tail"]
                    if green:
                        self._say(tid, ":white_check_mark: Base branch already verified green for "
                                       "this commit.")
        except GateTimeout as e:
            return ("block", f"baseline: {e}")
        if green:
            return None
        return ("block", (f"baseline red: tests already fail on {base_ref} ({sha[:9]}) before any "
                          f"change — fix the base branch or environment, then re-queue\n"
                          f"{tail[-600:]}"))

    def _verify_inner(self, tid, worktree, slug, run: _Run) -> Stop | None:
        """GATE 1: tests green AND working tree clean, re-checked after every worker turn.

        Pushing only sends commits, so a green run on a dirty tree proves nothing about
        what the PR will contain; a discard can likewise invalidate an earlier green.
        """
        cfg = self.cfg
        self.ledger.update(tid, state="testing")
        settled = False
        rerun_done = False   # one free re-run of the gate for a service that came back
        while True:
            if self.ledger.cancel_requested(tid):
                return ("cancel", "")
            green, tail = self._tests(tid, slug)
            while not green:
                problem = infra.detect(tail)
                if problem:
                    # The gate could not reach a service. Resuming the worker cannot fix that
                    # (it is usually unable to start services) and just burns budget.
                    if problem.reachable() is not False and not rerun_done:
                        rerun_done = True
                        self.comment(tid, f"gate: {problem.summary}, but it answers now - "
                                          f"re-running the gate without using a retry")
                        green, tail = self._tests(tid, slug)
                        continue
                    return ("block", (f"environment: {problem.summary}. Start it, then re-queue: "
                                      f"the work is saved and only the gates re-run.\n{tail[-400:]}"))
                row = self.ledger.get(tid)
                if row["test_retries"] >= cfg.max_test_retries:
                    return ("block", "gate: tests red")
                n = row["test_retries"] + 1
                self.ledger.update(tid, test_retries=n)
                self.comment(tid, f"gate: tests red, retry {n}/{cfg.max_test_retries}")
                self._say(tid, f":repeat: Sending the failing tests back to the worker "
                               f"(retry {n}/{cfg.max_test_retries}).")
                stop = self._resume_step(tid, worktree, slug, run, retry_prompt_tests(tail))
                if stop:
                    return stop
                if self.ledger.cancel_requested(tid):
                    return ("cancel", "")
                green, tail = self._tests(tid, slug)
            if not working_tree_dirty(worktree):
                return None
            if settled:
                return ("block", "gate: uncommitted changes after commit-or-discard turn")
            settled = True
            stop = self._resume_step(tid, worktree, slug, run, commit_or_discard_prompt())
            if stop:
                return stop

    def _review(self, tid, worktree, slug, spec: str, base_ref: str) -> dict:
        self._say(tid, ":mag: Independent review started.")
        t0 = time.monotonic()
        review = adversarial_review(
            self.cfg, worktree, spec, self._session_log(slug, "review.jsonl"), base_ref)
        self.ledger.add_cost(tid, review.get("cost_usd", 0.0))  # review spend counts too
        mins = (time.monotonic() - t0) / 60
        if review.get("error"):
            pass                                  # the block message that follows explains it
        elif review.get("verdict") == "block":
            n = len(review.get("findings") or [])
            self._say(tid, f":no_entry_sign: Review found {n} blocking issue{'s' if n != 1 else ''} "
                           f"({mins:.0f} min).")
        else:
            self._say(tid, f":white_check_mark: Review passed ({mins:.0f} min).")
        return review

    def _resume_workspace(self, tid: int, slug: str, base_ref: str) -> Path | None:
        """The existing workspace if this task was blocked mid-work and can be resumed."""
        row = self.ledger.get(tid)
        if not row or not row["resumable"] or not row["session_id"]:
            return None
        try:
            wt = self.ntree.path(slug)
        except NtreeError:
            return None
        if not wt.exists() or not has_work(wt, base_ref):
            return None
        return wt

    def _summary_from_log(self, slug: str) -> SessionResult:
        """The worker's last reported result, read back from its session log."""
        try:
            lines = (self._session_log(slug, "session.jsonl")).read_text(errors="ignore").splitlines()
        except OSError:
            return SessionResult()
        return parse_lines(lines)

    def _worth_continuing(self, tid: int, worktree: Path, base_ref: str) -> bool:
        """Resume a turn-capped worker only if it produced something and budget remains."""
        return (not self.ledger.cancel_requested(tid)
                and self._over_task_budget(tid) is None
                and has_work(worktree, base_ref))

    def run_pipeline(self, task: dict, slug: str) -> None:
        tid = task["id"]
        title = task.get("title", f"task-{tid}")
        desc = task.get("description", "") or ""
        cfg = self.cfg

        base_ref = self.ntree.base_ref()   # fetched, so workers never fork from a stale main
        target = releases.target_of(desc)
        repair = target is not None and releases.repair_release(task) == target.release
        if target:
            base_ref, stop = self._release_base(tid, target, repair)
            if stop:
                return self._halt(tid, slug, stop)
        resume_wt = self._resume_workspace(tid, slug, base_ref)
        row0 = self.ledger.get(tid)
        # resumable == 2: blocked by the environment after the worker had finished, so only
        # the gates need to run again - no point paying for a worker session.
        gates_only = bool(resume_wt and row0 and row0["resumable"] == 2)
        if resume_wt:
            # Blocked mid-work (cap) or by the environment: keep the workspace and session.
            worktree = resume_wt
            log.info("task %s: resuming the existing workspace%s", tid,
                     " (gates only)" if gates_only else " and session")
            self.comment(tid, "re-running the test gates on the finished work (the environment "
                              "problem is fixed; no worker session needed)" if gates_only else
                              "resuming the previous session in the existing workspace "
                              "(no restart from scratch)")
        else:
            # Start pristine. A leftover worktree AND its branch from a prior run would
            # otherwise be reused stale (ntree new is a no-op if the workspace exists).
            self.ntree.rm(slug)
            self.ntree.remove_branch(slug)
            worktree = self.ntree.new(slug, base_ref)
            self.ledger.update(tid, tested_sha=None)
        self.ledger.update(tid, state="working", workspace=slug, resumable=0)

        # A cancel requested during setup (minutes of installs) must not cost a worker run.
        if self.ledger.cancel_requested(tid):
            return self._cancelled(tid, slug)
        if not resume_wt and not repair:  # a resumed workspace is not pristine; a repair's base is red
            stop = self._baseline(tid, worktree, slug, base_ref)
            if stop and target and stop[1].startswith("baseline red"):
                # The release head is red: that is the release's problem, not this ticket's.
                rid = self._file_repair(target, tail=stop[1])
                if rid:
                    stop = ("wait", f"release {target.release}: tests fail on {target.branch}; repair task #{rid}")
            if stop:
                return self._halt(tid, slug, stop)
        if self.ledger.cancel_requested(tid):
            return self._cancelled(tid, slug)

        # First worker attempt (or resume of the interrupted one). The findings that blocked the
        # last attempt (if any) go into the brief so they do not recur.
        task_prompt = worker_prompt(tid, title, desc, slug, previous=self.ledger.findings(tid))
        if gates_only:
            sid = row0["session_id"] or ""
            result = self._summary_from_log(slug)       # the worker's last summary, for the PR
            run = _Run(result=result, session_id=sid)
            stop = None
        elif resume_wt:
            sid = self.ledger.get(tid)["session_id"]
            result, rc = self._launch(tid, worktree, slug, self._continue_prompt(tid), "session.jsonl", sid)
            if rc != 0 and "no conversation found" in f"{result.result_text} {result.last_message}".lower():
                log.warning("task %s: session %s cannot be resumed; fresh session on the same files",
                            tid, sid)
                result, rc = self._launch(tid, worktree, slug, task_prompt + FRESH_SESSION_NOTE,
                                          "session.jsonl")
        else:
            result, rc = self._launch(tid, worktree, slug, task_prompt, "session.jsonl")
        if not gates_only:
            self.comment(tid, f"dispatched: node={cfg.pipeline_node} session={result.session_id} "
                              f"pid={os.getpid()} workspace={slug}")
            run = _Run(result=result, session_id=result.session_id)
            stop = self._stop_reason(tid, result, rc)
        # Out of turns but making progress: resume the same session (bounded) instead of
        # discarding the work. Stuck workers (no changes) and over-budget tasks still block.
        continuations = 0
        while (stop and stop[0] == "block" and stop[1].startswith("cap: turns")
               and continuations < cfg.max_continuations
               and self._worth_continuing(tid, worktree, base_ref)):
            continuations += 1
            self.comment(tid, f"turn limit reached with work in progress; resuming the same "
                              f"session ({continuations}/{cfg.max_continuations})")
            stop = self._resume_step(tid, worktree, slug, run, self._continue_prompt(tid))
        if stop:
            return self._halt(tid, slug, stop)

        # GATE 1: tests + clean tree (the dispatcher runs them; it does not trust the worker)
        if (gates_only and row0["tested_sha"] and row0["tested_sha"] == head_sha(worktree)
                and not working_tree_dirty(worktree)):
            self.comment(tid, "the tests already passed on this exact commit; going straight "
                              "to the review")
            stop = None
        else:
            stop = self._verify_and_remember(tid, worktree, slug, run, base_ref)
        if stop:
            return self._halt(tid, slug, stop)

        # GATE 2: adversarial review
        spec = f"{title}\n\n{desc}"
        if self.ledger.cancel_requested(tid):  # cancelled during the test gate
            return self._cancelled(tid, slug)
        self.ledger.update(tid, state="reviewing")
        prev_findings = self.ledger.findings(tid)   # the previous attempt's final block, if any
        review = self._review(tid, worktree, slug, spec, base_ref)
        while True:
            if review.get("error"):  # the reviewer itself failed — not the worker's fault
                return self._block(tid, "review error: the reviewer produced no verdict, even "
                                        "when asked for one")
            # Every block is classified and stored, before the budget check: when the cap wins the
            # owner still sees the findings that exist (review-triage).
            tri = self._triage(tid, review, desc, worktree) if review.get("verdict") == "block" else None
            over = self._over_task_budget(tid)
            if over:
                if tri is not None:
                    self._review_comments(tid, review, tri)
                return self._block(tid, over)
            if tri is None:
                break
            row = self.ledger.get(tid)
            # Marker-only findings are the reviewer's problem: telling the worker to fix the
            # reviewer is wasted, so the retry loop is skipped.
            if tri.cls == triage.REVIEWER_FAULT or row["review_retries"] >= cfg.max_review_retries:
                self._review_comments(tid, review, tri)
                return self._block_review(tid, review, tri, prev_findings, desc, worktree, base_ref)
            n = row["review_retries"] + 1
            self.ledger.update(tid, review_retries=n)
            self.comment(tid, "gate: review blocking, retry")
            self._say(tid, f":repeat: Sending the review findings back to the worker "
                           f"(retry {n}/{cfg.max_review_retries}).")
            stop = self._resume_step(
                tid, worktree, slug, run, retry_prompt_review(review.get("findings", [])))
            if not stop:
                stop = self._verify_and_remember(tid, worktree, slug, run, base_ref)  # tests + clean tree again
            if stop:
                return self._halt(tid, slug, stop)
            self.ledger.update(tid, state="reviewing")
            review = self._review(tid, worktree, slug, spec, base_ref)

        if self.ledger.cancel_requested(tid):  # cancelled while the review was running
            return self._cancelled(tid, slug)

        # PASS -> open the PR
        row = self.ledger.get(tid)
        needs_qa = "manual qa" in desc.lower()
        body = prmod.build_body(
            cfg=cfg, task_id=tid, task_title=title, description_html=desc,
            worker_summary=run.result.result_text or run.result.last_message,
            review=review, session_id=run.session_id, cost_usd=row["cost_usd"],
        )
        pr_url = prmod.push_and_create(
            cfg=cfg, worktree=worktree, branch=slug,
            title=title, body=body, needs_qa=needs_qa, base=target.branch if target else None,
        )
        self.move(tid, "review")
        self.comment(tid, f"pr: {pr_url}")
        self.ledger.update(tid, state="pr_open", pr_url=pr_url,
                           changed=touches.dump(prmod.changed_files(worktree, base_ref)))
        self.slack.pr_opened(tid, pr_url)
        log.info("task %s -> PR %s", tid, pr_url)
        if target:
            self._auto_merge(tid, worktree, slug, target, pr_url, run, title, body, needs_qa, repair)

    # --- releases --------------------------------------------------------
    def _release_lock(self, release: str) -> threading.Lock:
        with self._release_locks_guard:
            return self._release_locks.setdefault(release, threading.Lock())

    def _release_base(self, tid: int, target: releases.Target, repair: bool) -> tuple[str, Stop | None]:
        """The ref a release ticket forks from: its release branch, created from main if needed and
        with main merged in (a repair builds on the branch as it is). A conflict files a repair."""
        with self._release_lock(target.release):
            if repair:
                ok = self.rgit.ensure(target.branch)
                fail = ("block", f"release {target.release}: cannot read {target.branch}")
                return f"origin/{target.branch}", (None if ok else fail)
            sync = self.rgit.sync(target.branch)
        if sync.ok:
            if sync.merged:
                self._say(tid, f":twisted_rightwards_arrows: Merged main into `{target.branch}` first.")
            return f"origin/{target.branch}", None
        if sync.conflict:
            rid = self._file_repair(target, conflict=sync.conflict)
            why = (f"release {target.release}: main conflicts with {target.branch} in "
                   f"{', '.join(sync.conflict[:5])}")
            return "", (("wait", f"{why}; repair task #{rid}") if rid else ("block", why))
        return "", ("block", f"release {target.release}: {sync.error}")

    def _wait_for_repair(self, tid: int, reason: str) -> None:
        """Put a release ticket back in Ready: it starts again once the release's repair is done."""
        log.info("task %s waits: %s", tid, reason)
        self.ledger.update(tid, state="blocked")
        try:
            self.move(tid, "ready")
        except Exception as e:  # noqa: BLE001
            log.warning("could not move task %s back to ready: %s", tid, e)
        self.comment(tid, f"waiting: {reason}. Picked up again once the repair is done.")
        self._say(tid, f":construction: Waiting: {reason}. It starts again once the repair is done.")

    def _file_repair(self, target: releases.Target, *, conflict: list[str] | None = None, tail: str = "") -> int | None:
        """A "Repair release R-n" ticket inside the release, unless one is already open. Never raises."""
        try:
            board = self.vk.board(self.cfg.project_id, self.view_id)
            existing = releases.open_repairs(board).get(target.release)
            if existing:
                return existing
            created = self.vk.create_task(self.cfg.project_id, f"Repair release {target.release}",
                                          releases.repair_description(target, conflict=conflict, tail=tail))
            rid = created["id"]
            self.vk.apply_label(rid, self._label_id or self.vk.ensure_label(self.cfg.claude_label))
            self.vk.apply_label(rid, self.vk.ensure_label(f"release:{target.release}"))
            tracker = releases.trackers(board).get(target.release)
            if tracker:
                self.vk.relate(tracker["id"], rid, "subtask")
            self.move(rid, "ready")
            why = (f"main conflicts with {target.branch} in {', '.join((conflict or [])[:5])}" if conflict
                   else f"tests fail on the head of {target.branch}")
            self.slack.alert(f"release {target.release}: {why}. Filed repair task #{rid}; the release's other "
                             f"tickets wait for it ({self.task_link(rid)})")
            log.warning("release %s: %s; repair task %s filed", target.release, why, rid)
            return rid
        except Exception:
            log.exception("could not file a repair ticket for release %s", target.release)
            return None

    def _auto_merge(self, tid, worktree, slug, target, pr_url, run, title, body, needs_qa, repair) -> None:
        """Merge a release ticket's PR into its release branch, when RELEASE_AUTO_MERGE is on. If the
        release moved since the ticket branched, take the new head and pass the tests again first.
        A conflict, a red gate or a refused merge leaves the PR open for a human. Never into main."""
        if not releases.auto_merge_allowed(tickets=self.cfg.release_auto_merge, to_main=self.cfg.release_merge_to_main,
                                           head=None, base=target.branch, base_branch=self.cfg.base_branch):
            return
        with self._release_lock(target.release):
            up = self.rgit.update_ticket(worktree, target.branch)
            if not up.ok:
                msg = (f"not merged: {target.branch} moved and conflicts with this branch in "
                       f"{', '.join(up.conflict[:5])}" if up.conflict else f"not merged: {up.error}")
                self.comment(tid, f"{msg}; a human resolves and merges it ({pr_url})")
                self.slack.pr_needs_attention(tid, msg, pr_url)
                return
            if up.merged:
                self._say(tid, f":arrows_counterclockwise: `{target.branch}` moved; testing on its new head before merging.")
                green, tail = self._tests(tid, slug)
                if not green:
                    self.comment(tid, f"not merged: tests fail once {target.branch}'s new head is merged in; "
                                      f"a human resolves it ({pr_url})\n{tail[-400:]}")
                    self.slack.pr_needs_attention(tid, "tests fail on the moved release head", pr_url)
                    return
                prmod.push_and_create(cfg=self.cfg, worktree=worktree, branch=slug, title=title, body=body,
                                      needs_qa=needs_qa, base=target.branch)
            ok, msg = prmod.merge_into_release(self.cfg, pr_url, target.branch, head_sha(worktree),
                                               merge_commit=repair)
        if ok:
            self.comment(tid, f"merged into {target.branch} by the pipeline (tests and review passed)")
            self._say(tid, f":twisted_rightwards_arrows: Merged into `{target.branch}`.")
        else:
            self.comment(tid, f"auto-merge into {target.branch} failed: {msg}; merge it by hand ({pr_url})")
            self.slack.pr_needs_attention(tid, f"auto-merge failed: {msg}", pr_url)

    def _maybe_tag(self, now: float) -> None:
        """Release tags (D17): one pass at most every TAG_POLL_MIN while RELEASE_TAGS is on."""
        if not self.cfg.release_tags or self._tag_pass_running.is_set():
            return
        if now - self._last_tag_pass < self.cfg.tag_poll_min * 60:
            return
        self._last_tag_pass = now
        self._tag_pass_running.set()
        self.tagger.cfg = self.cfg                      # hot-reloaded settings
        self.pool.submit(self._safe_tag_pass)

    def _safe_tag_pass(self) -> None:
        try:
            self.tagger.run_pass()
        except Exception:
            log.exception("release tag pass failed")
        finally:
            self._tag_pass_running.clear()

    def _safe_release_pass(self) -> None:
        try:
            self.release_pass()
        except Exception:
            log.exception("release pass failed")
        finally:
            self._release_pass_running.clear()

    def release_pass(self) -> None:
        """Every cleanup interval: close merged releases, and open the release PR of a release whose
        tickets are all done and whose head is green (main merged in first)."""
        board = self.vk.board(self.cfg.project_id, self.view_id)
        trk = releases.trackers(board)
        if not trk:
            return
        prs = prmod.release_prs(self.cfg)
        for pr in prs:
            rel = pr.get("headRefName", "")
            if pr.get("state") != "MERGED" or not releases.is_release_branch(rel):
                continue
            t = trk.get(rel.removeprefix("release/").upper())
            if t is None or t.get("done"):
                continue
            sha = (prmod.merge_sha(pr) or "")[:9]
            self.move(t["id"], "done")
            self.comment(t["id"], f"merged:{' ' + sha if sha else ''} into {self.cfg.base_branch} ({pr.get('url')})")
            deleted = self.rgit.delete(rel)
            self.slack.alert(f"release {rel.removeprefix('release/').upper()} merged into {self.cfg.base_branch}"
                             + ("" if deleted else f"; could not delete {rel}"))
            log.info("release %s merged; tracker %s done", rel, t["id"])
        open_heads = {p.get("headRefName") for p in prs if p.get("state") == "OPEN"}
        repairs = releases.open_repairs(board)
        for rel, t in trk.items():
            if t.get("done"):
                continue
            branch = f"release/{rel.lower()}"
            task = self.vk.task(t["id"])
            subs = (task.get("related_tasks") or {}).get("subtask") or []
            self._check_mismatch(rel, {s["id"] for s in subs}, board)
            if not subs or any(not s.get("done") for s in subs) or branch in open_heads or rel in repairs:
                continue
            target = releases.Target(rel, branch)
            with self._release_lock(rel):
                sync = self.rgit.sync(branch)
            if not sync.ok:
                if sync.conflict:
                    self._file_repair(target, conflict=sync.conflict)
                else:
                    log.warning("release %s: %s", rel, sync.error)
                continue
            green, tail = self._release_head_green(rel, branch)
            if not green:
                self._file_repair(target, tail=tail)
                continue
            url = prmod.create_release_pr(self.cfg, branch, f"Release {rel}",
                                          _release_body(rel, t, subs, self.task_link,
                                                        batch=releases.batch_of(task.get("description"))))
            self.comment(t["id"], f"pr: {url}")
            outcome, why = (prmod.merge_release_into_main(self.cfg, url, branch, self.rgit.sha(f"origin/{branch}"))
                            if self.cfg.release_merge_to_main else ("off", ""))
            note, alert = releases.merge_messages(rel, url, self.cfg.base_branch, outcome, why)
            if note:
                self.comment(t["id"], note)
            self.slack.alert(alert)
            log.info("release %s -> PR %s (%s)", rel, url, outcome)

    def _release_head_green(self, rel: str, branch: str) -> tuple[bool, str]:
        """The test gate (and RELEASE_CHECK_CMD) on the release head, once per head commit."""
        sha = self.rgit.sha(f"origin/{branch}")
        boot = infra.boot_id()
        row = self.ledger.get_baseline(sha, boot) if sha else None
        if row is not None:
            return bool(row["green"]), row["tail"]
        slug = f"release-{rel.lower()}"
        try:
            self.ntree.rm(slug)
            self.ntree.remove_branch(slug)
            self.ntree.new(slug, f"origin/{branch}")
            green, tail = self._gate(slug)
            if green and self.cfg.release_check_cmd:
                cp = self.ntree.run(slug, shlex.split(self.cfg.release_check_cmd), timeout=self.cfg.gate_timeout_min * 60)
                green = cp.returncode == 0
                tail = "\n".join(((cp.stdout or "") + (cp.stderr or "")).splitlines()[-40:])
        except (NtreeError, GateTimeout) as e:
            return False, str(e)
        finally:
            _safe_call(lambda: self.ntree.rm(slug))
            _safe_call(lambda: self.ntree.remove_branch(slug))
        if sha:
            self.ledger.set_baseline(sha, green, tail, boot)
        return green, tail

    def _check_mismatch(self, rel: str, sub_ids: set[int], board: list[dict]) -> None:
        """A ticket with the release's line but no subtask relation, or the reverse, is half removed
        from the release: say so once (it still counts as part of the release)."""
        lined = {t["id"] for b in board for t in b.get("tasks") or []
                 if not releases.is_tracker(t) and (releases.target_of(t.get("description")) or
                                                    releases.Target("", "")).release == rel}
        no_rel = sorted(lined - sub_ids)
        no_line = sorted(i for i in sub_ids - lined
                         if any(t["id"] == i for b in board for t in b.get("tasks") or []))
        sig = f"{no_rel}|{no_line}"
        if (no_rel or no_line) and self._mismatch_said.get(rel) != sig:
            self._mismatch_said[rel] = sig
            self.slack.alert(f"release {rel}: tickets half removed. " +
                             (f"Release line but no subtask relation: {no_rel}. " if no_rel else "") +
                             (f"Subtask without the Release line: {no_line}. " if no_line else "") +
                             "Remove both (or neither) to take a ticket out of the release.")
        elif not (no_rel or no_line):
            self._mismatch_said.pop(rel, None)

    def _cancelled(self, task_id: int, slug: str) -> None:
        log.warning("task %s cancelled by operator", task_id)
        self.ledger.clear_cancel(task_id)
        _safe_call(lambda: self.ntree.rm(slug))
        _safe_call(lambda: self.ntree.remove_branch(slug))
        try:
            self.move(task_id, "blocked")
        except Exception as e:  # noqa: BLE001
            log.warning("could not move cancelled task %s to blocked: %s", task_id, e)
        self.comment(task_id, "blocked: cancelled by operator")
        self.ledger.update(task_id, state="blocked")
        self.slack.task_blocked(task_id, "cancelled by operator", self.task_link(task_id))

    # --- review triage (OpenSpec review-triage) -----------------------------------------
    def _continue_prompt(self, tid: int) -> str:
        """`continue_prompt`, plus the previous block's findings when a cap-blocked task resumes:
        the worker must not re-review blind."""
        prev = self.ledger.findings(tid)
        return continue_prompt() + (previous_attempt_section(prev) if prev else "")

    def _triage(self, tid: int, review: dict, desc: str, worktree: Path) -> triage.Triage:
        """Classify a blocking review against the ticket's Touches line and store the findings
        (repo-relative paths) and the class on the ledger row."""
        findings = triage.normalise_findings(review.get("findings"), worktree)
        review["findings"] = findings
        tri = triage.classify(findings, touches.parse(desc))
        # Stored by `_review_comments`, i.e. only on a final block: an intermediate block the
        # worker then fixed must not linger as "the last block's findings".
        log.info("task %s: review block classified %s (%d inside, %d outside, %d marker(s))",
                 tid, tri.cls, len(tri.inside), len(tri.outside), len(tri.markers))
        return tri

    def _review_comments(self, tid: int, review: dict, tri: triage.Triage) -> None:
        """`gate: review blocking` with the findings, then the `triage:` comment the planner reads."""
        findings = review.get("findings") or []
        self.ledger.set_findings(tid, findings, tri.cls)
        row = self.ledger.get(tid)
        self.comment(tid, f"gate: review blocking\n{_fmt_findings(findings)}")
        self.comment(tid, triage.comment_text(
            tri.cls, row["cost_usd"] if row else 0.0, row["lifetime_cost"] if row else 0.0,
            row["auto_requeues"] if row else 0, self.cfg.max_auto_requeues, findings))

    def _block_review(self, tid: int, review: dict, tri: triage.Triage, prev: list[dict],
                      desc: str, worktree: Path, base_ref: str) -> None:
        """A review block: move to Blocked with the `blocked:` comment, requeue a worker fault by
        itself when the guards allow, then one Slack post saying what happened and what is next."""
        reason = "gate: review blocking"
        findings = review.get("findings") or []
        log.warning("task %s blocked: %s (%s)", tid, reason, tri.cls)
        marker_note = "; ".join(str(m.get("note") or "").strip() for m in tri.markers)
        if tri.cls == triage.REVIEWER_FAULT and not triage.is_empty_diff(findings) \
                and has_work(worktree, base_ref):
            self.ledger.update(tid, resumable=2)      # the work is done: only the gates re-run
        try:
            self.move(tid, "blocked")
        except Exception as e:  # noqa: BLE001
            log.warning("could not move task %s to blocked: %s", tid, e)
        self.ledger.update(tid, state="blocked")
        row = self.ledger.get(tid)
        cost, lifetime, k = row["cost_usd"], row["lifetime_cost"], row["auto_requeues"]
        n = self.cfg.max_auto_requeues
        planner = self.slack.has_thread(tid) and slackthread.has_planner_marker(desc)
        guard = marker_note if tri.cls == triage.REVIEWER_FAULT else None
        if tri.cls == triage.WORKER_FAULT:
            guard = self._requeue_guard(tid, findings, prev, cost, lifetime)
        step = triage.next_step(tri.cls, guard, planner, k=k + 1 if guard is None else k, n=n)
        self.comment(tid, f"blocked: {reason} ({tri.cls})<br>Spent ${cost:.2f} this attempt. {step}")
        if tri.cls == triage.WORKER_FAULT and guard is None:
            guard = self._requeue_now(tid)
            row = self.ledger.get(tid)
            k = row["auto_requeues"]
            step = triage.next_step(tri.cls, guard, planner, k=k, n=n)
        self.slack.task_blocked_review(
            tid, slug=row["slug"], cls=tri.cls, reason=tri.reason(),
            findings=[triage.finding_line(f) for f in findings],
            max_lines=self.cfg.triage_slack_findings, cost=cost, lifetime=lifetime,
            cap=self.cfg.task_lifetime_cap_usd, step=step, link=self.task_link(tid))

    def _requeue_guard(self, tid: int, findings: list[dict], prev: list[dict], cost: float,
                       lifetime: float) -> str | None:
        """Why a worker-fault block is NOT retried automatically; None when it may be."""
        row = self.ledger.get(tid)
        k, n = (row["auto_requeues"] if row else 0), self.cfg.max_auto_requeues
        if k >= n:
            return f"automatic retries used up ({k}/{n})"
        if triage.same_findings(findings, prev):
            return "same findings as the last attempt"
        cap = self.cfg.task_lifetime_cap_usd
        if cap and lifetime + cost > cap:
            return (f"lifetime cap: ${lifetime:.2f} spent on this task so far, and another attempt "
                    f"like this one (${cost:.2f}) would exceed ${cap:.2f}")
        if self.ledger.is_paused():
            return "dispatching is paused"
        if self.ledger.today_cost() >= self.cfg.daily_cap_usd:
            return "the daily cap is reached"
        return None

    def _bucket_of(self, tid: int) -> str | None:
        """The lowercased title of the bucket holding the card right now; None when unknown."""
        try:
            board = self.vk.board(self.cfg.project_id, self.view_id)
        except Exception as e:  # noqa: BLE001
            log.warning("task %s: could not read the board: %s", tid, e)
            return None
        for b in board:
            if any(t.get("id") == tid for t in b.get("tasks") or []):
                return (b.get("title") or "").strip().lower()
        return None

    def _requeue_now(self, tid: int) -> str | None:
        """The automatic requeue: marker + counter in one statement, then the move only if the
        card is still in Blocked (the owner may have pressed r in the window). None when moved."""
        k = self.ledger.begin_auto_requeue(tid)
        bucket = self._bucket_of(tid)
        if bucket != self.cfg.bucket_blocked.strip().lower():
            self.ledger.end_auto_requeue(tid, moved=False)
            why = "the card was moved by hand in the meantime" if bucket else "the board could not be read"
            log.info("task %s: automatic requeue skipped: %s", tid, why)
            return why
        return self._finish_requeue(tid, k)

    def _finish_requeue(self, tid: int, k: int) -> str | None:
        try:
            self.move(tid, "ready")
        except Exception as e:  # noqa: BLE001
            log.warning("task %s: automatic requeue could not move the card: %s", tid, e)
            self.ledger.end_auto_requeue(tid, moved=False)
            return "the card could not be moved to Ready"
        self.comment(tid, f"requeue: automatic {k}/{self.cfg.max_auto_requeues}")
        self.ledger.end_auto_requeue(tid)
        log.info("task %s: requeued automatically (%d/%d)", tid, k, self.cfg.max_auto_requeues)
        return None

    def _block(self, task_id: int, reason: str) -> None:
        log.warning("task %s blocked: %s", task_id, reason)
        if reason.startswith(_GATES_ONLY):
            self.ledger.update(task_id, resumable=2)    # resume at the gates, skip the worker
        elif reason.startswith(_RESUMABLE):
            self.ledger.update(task_id, resumable=1)
        try:
            self.move(task_id, "blocked")
        except Exception as e:  # noqa: BLE001
            log.warning("could not move task %s to blocked: %s", task_id, e)
        self.ledger.update(task_id, state="blocked")
        row = self.ledger.get(task_id)
        cost = row["cost_usd"] if row else None
        resumable = bool(row and row["resumable"])
        spent = f"<br>Spent ${cost:.2f} this attempt. " if cost is not None else "<br>"
        self.comment(task_id, f"blocked: {reason}{spent}{next_step(reason, resumable)}")
        self.slack.task_blocked(
            task_id, reason, self.task_link(task_id), slug=row["slug"] if row else "",
            cost=cost, lifetime=row["lifetime_cost"] if row else None, resumable=resumable)

    # --- restart recovery ------------------------------------------------
    def reap_orphans(self) -> None:
        """A dispatcher restart reaps workers it no longer owns and unsticks their cards."""
        # Snapshot before the orphan pass: a row that was moved and claimed before the crash is
        # reaped as an orphan below, and must not then be requeued as if still blocked.
        pending = self.ledger.pending_requeues()
        for row in self.ledger.active():
            tid, pid = row["task_id"], row["pid"]
            # Verify it's still a claude process: a recycled PID must never be killed.
            if pid and _is_claude_proc(pid):
                log.info("reaping orphan pid %s from task %s", pid, tid)
                kill_group(pid)
            self.ledger.update(tid, state="blocked", pid=None)
            try:
                self.move(tid, "blocked")  # otherwise the card sits in In Progress forever
            except Exception as e:  # noqa: BLE001
                log.warning("could not move interrupted task %s to blocked: %s", tid, e)
            self.comment(tid, "blocked: dispatcher restarted; worker interrupted — "
                              "move this card back to Ready to retry")
        # An automatic requeue decided before the restart is finished: moved if the card is still
        # in Blocked, otherwise only the pending flag is cleared (review-triage).
        blocked = self.cfg.bucket_blocked.strip().lower()
        for row in pending:
            tid, k = row["task_id"], row["auto_requeues"]
            if row["state"] != "blocked":
                self.ledger.end_auto_requeue(tid)      # moved and claimed before the crash
                continue
            bucket = self._bucket_of(tid)
            if bucket is None:
                log.warning("task %s: board unreadable; the pending requeue waits", tid)
                continue                               # neither "still in Blocked" nor "moved"
            if bucket == blocked:
                if self._finish_requeue(tid, k) is None:
                    self._say(tid, f":repeat: Retrying task {tid} automatically "
                                   f"({k}/{self.cfg.max_auto_requeues}); finished after a restart.")
            else:
                self.ledger.end_auto_requeue(tid, moved=False)   # a human moved it: not our move


def workspace_env(worktree: Path, slug: str) -> dict[str, str]:
    """The per-workspace environment `ntree` wrote (NTREE_WORKSPACE, PORT, API_PORT, …).

    The dispatcher launches `claude` directly, not through `ntree run`, so without this the
    worker's Stop hook (`ntree run "$NTREE_WORKSPACE" -- …`) fails at once and the worker has
    no per-workspace ports or database name. NTREE_WORKSPACE falls back to the slug.
    """
    return {"NTREE_WORKSPACE": slug, **load_env_file(worktree / ".env.workspace")}


def _fmt_findings(findings: list[dict]) -> str:
    return "\n".join(
        f"- [{f.get('severity','?')}] {f.get('file','?')}:{f.get('line','?')} — {f.get('note','')}"
        for f in findings
    ) or "(no details)"


def _safe_call(fn) -> None:
    try:
        fn()
    except Exception as e:  # noqa: BLE001
        log.warning("teardown step failed: %s", e)


def _acquire_instance_lock(path: Path):
    """Exclusive lock so two dispatchers can't double-claim the same board."""
    fh = open(path, "w")  # noqa: SIM115 — must stay open for the process lifetime
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        raise SystemExit(f"another dispatcher already holds {path}; refusing to start") from None
    fh.write(str(os.getpid()))
    fh.flush()
    return fh


def _is_claude_proc(pid: int) -> bool:
    """True only if `pid` is alive AND is a claude process (guards against PID reuse)."""
    try:
        out = subprocess.run(["ps", "-p", str(pid), "-o", "args="],
                             capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return False
    return "claude" in out


def _release_body(rel: str, tracker: dict, subs: list[dict], link, batch: str = "") -> str:
    lines = [(f"Release {rel}: every ticket below is merged into `release/{rel.lower()}` and the head passed "
              "the test gate."), "",
             ("**Merge with a merge commit, not a squash**: explorer checks each ticket's merge commit is on UAT, "
              "and a squash hides them."), "", f"Tracker: #{tracker['id']} ({link(tracker['id'])})",
             *([f"Batch: {batch}"] if batch else []), "", "Tickets:"]
    lines += [f"- #{s['id']} {s.get('title', '')}" for s in subs]
    return "\n".join(lines) + "\n"
