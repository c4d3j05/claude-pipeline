"""Configuration, loaded from a .env file (falling back to the environment).

`load()` re-reads the file every call, with **file values winning**, so the dashboard
can edit .env and the daemon picks the change up on its next tick (hot-reload).
"""

from __future__ import annotations

import dataclasses
import os
import socket
from dataclasses import dataclass
from pathlib import Path

# Every service of the three repos on the host, as installed by their scripts/install.sh.
MERGE_METHODS = ("merge", "squash", "rebase")
DEFAULT_DASHBOARD_UNITS = ("claude-pipeline-dispatcher", "claude-pipeline-nightly.timer", "claude-pipeline-web",
                           "claude-planner", "explorer-serve", "explorer-nightly.timer")


class ConfigError(ValueError):
    """A setting has a value the pipeline cannot run with."""


ROLES = ("coordinator", "worker")


def _nodes(raw: str) -> tuple[tuple[str, str], ...]:
    """`name=http://host:8090,name2=url` -> (("name", "url"), ...); malformed entries are skipped."""
    out: list[tuple[str, str]] = []
    for part in raw.split(","):
        name, sep, url = part.partition("=")
        name, url = name.strip(), url.strip().rstrip("/")
        if sep and name and url:
            out.append((name, url))
    return tuple(out)


def _read_dotenv(path: Path) -> dict[str, str]:
    vals: dict[str, str] = {}
    if not path.exists():
        return vals
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        vals[key.strip()] = value.strip().strip('"').strip("'")
    return vals


def _src(env_file: str | None) -> dict[str, str]:
    """Merged config source: env-file values win over the process environment."""
    fv = _read_dotenv(Path(env_file)) if env_file else {}
    return {**os.environ, **fv}


def _int(src: dict, name: str, default: int) -> int:
    try:
        return int((src.get(name, "") or "").strip() or default)
    except ValueError:
        return default


def _float(src: dict, name: str, default: float) -> float:
    try:
        return float((src.get(name, "") or "").strip() or default)
    except ValueError:
        return default


def _str(src: dict, name: str, default: str = "") -> str:
    return (src.get(name, default) or default).strip()


@dataclass(frozen=True)
class Config:
    # Vikunja
    vikunja_url: str
    vikunja_token: str
    project_id: int
    claude_label: str
    bucket_ready: str
    bucket_in_progress: str
    bucket_review: str
    bucket_done: str
    bucket_blocked: str

    # Target repo
    repo_path: Path
    base_branch: str
    pr_label: str
    test_cmd: str

    # Workers (hot-reloadable)
    max_workers: int
    poll_interval: int
    max_turns: int
    wall_clock_limit_min: int
    max_test_retries: int
    max_review_retries: int
    worker_model: str
    review_model: str
    permission_mode: str

    # Budget (hot-reloadable)
    daily_cap_usd: float
    task_cap_usd: float

    # Notifications / paths
    slack_webhook: str
    slack_bot_token: str   # claude-planner's bot: posts task events into its Slack threads
    db_path: Path
    log_level: str

    # Capacity: test gates are CPU/DB heavy, so they run at most MAX_GATES at a time.
    max_gates: int = 1
    gate_timeout_min: int = 30
    # Transient API/network failures are retried before a task is blocked.
    transient_retries: int = 2
    # A worker that hits the turn cap with work in progress is resumed this many times.
    max_continuations: int = 2
    # Upper bound on the reviewer's turns; the actual budget grows with the size of the diff.
    review_max_turns: int = 30
    # Review triage (OpenSpec review-triage): a `worker-fault` block is requeued by the pipeline
    # itself at most this many times per ticket (reset by any human requeue), and never when the
    # task's lifetime cost plus the cost of another attempt like the last would exceed the lifetime
    # cap. Both hot-reloaded. TRIAGE_SLACK_FINDINGS caps the finding lines quoted in Slack.
    max_auto_requeues: int = 1
    task_lifetime_cap_usd: float = 20.0
    triage_slack_findings: int = 8
    # Run the gate once per base commit before spending on a worker (red base = env problem).
    baseline_check: bool = True
    # Progress messages in Slack: where a task's stage-by-stage updates go.
    #   all    = its planner thread, or the webhook channel if it has none (default)
    #   thread = only tasks that have a planner thread
    #   off    = none (PR opened / blocked / merged are always sent)
    notify_progress: str = "all"
    progress_interval_min: int = 30   # "still working" heartbeat during long stages; 0 = none
    # File globs where any two tasks collide even if their files differ (migration numbers, the
    # router). A task is not claimed while a task in progress or review overlaps its `Touches:`.
    hot_paths: tuple[str, ...] = ("*/migrations/*", "*/router/*", "*/config/settings/*")

    # Housekeeping
    log_retention_days: int = 30
    blocked_retention_days: int = 7
    db_name_template: str = "app_{slug}"   # per-workspace DB dropped on teardown

    settings_file: str = ".claude/worker-settings.json"

    # Releases (explorer's release-batches): tickets with a `Release:` line build on release/r-n.
    # The pipeline merges a ticket PR into a release branch itself only when this is on. A ticket
    # PR into main is never merged by the pipeline, whatever these say.
    release_auto_merge: bool = False
    # How the pipeline merges a ticket PR into its release branch: merge (a merge commit, the
    # default: many repos allow only that), squash or rebase. A repair ticket always uses merge.
    release_ticket_merge_method: str = "merge"
    # Merge the release PR (release/r-n -> main) itself, with a merge commit, once every ticket is
    # done and the release head is green. Off: the release PR waits for a human.
    release_merge_to_main: bool = False
    release_pr_label: str = "claude-release"
    # Extra check on a release head after the test suite (e.g. a migrations consistency check),
    # run inside the release workspace; empty = none.
    release_check_cmd: str = ""

    # Release tags (integration D17): tag the target repo on the commit explorer marks
    # `explorer/batch-settled`. Off: nothing is ever tagged.
    release_tags: bool = False
    tag_prefix: str = "v"
    tag_scan_commits: int = 30         # first-parent commits read when no tag exists yet
    tag_poll_min: int = 10

    # Web dashboard (`claude-pipeline web`): read-only, no login, so bind it to a trusted network.
    dashboard_host: str = "127.0.0.1"
    dashboard_port: int = 8090
    dashboard_planner_dir: str = ""    # claude-planner checkout on this host; empty = not shown
    dashboard_explorer_dir: str = ""   # explorer checkout on this host; empty = not shown
    dashboard_refresh_sec: int = 15
    # Actions on the dashboard (run explorer now, answer, batches, retry, restart); false = read-only.
    dashboard_actions: bool = True
    dashboard_action_log: Path = Path("logs/dashboard-actions.jsonl")
    # systemd user units shown on the Services tab (read with `systemctl --user show` only)
    dashboard_units: tuple[str, ...] = DEFAULT_DASHBOARD_UNITS
    # Several nodes share one Vikunja queue (dispatcher/nodes.py). Neither is hot-reloaded.
    pipeline_node: str = ""            # this machine's name; "" only for a hand-built Config
    pipeline_role: str = "coordinator"  # coordinator (exactly one) | worker
    # Other nodes' dashboards, ((name, url), ...): the Pipeline tab merges their /api/pipeline.json.
    dashboard_nodes: tuple[tuple[str, str], ...] = ()
    # The .env this config was loaded from (the dashboard's Settings tab edits it); "" = none.
    env_file: str = ""

    # Knobs the dashboard may edit and the daemon hot-reloads each tick.
    HOT_KEYS = (
        "MAX_WORKERS", "POLL_INTERVAL", "DAILY_CAP_USD", "TASK_CAP_USD",
        "WORKER_MODEL", "REVIEW_MODEL", "PERMISSION_MODE",
        "MAX_TURNS", "WALL_CLOCK_LIMIT_MIN", "MAX_TEST_RETRIES", "MAX_REVIEW_RETRIES",
        "MAX_AUTO_REQUEUES", "TASK_LIFETIME_CAP_USD",
        "RELEASE_TAGS",
    )

    @property
    def bucket_names(self) -> dict[str, str]:
        return {
            "ready": self.bucket_ready,
            "in_progress": self.bucket_in_progress,
            "review": self.bucket_review,
            "done": self.bucket_done,
            "blocked": self.bucket_blocked,
        }


def load(env_file: str | None = ".env") -> Config:
    src = _src(env_file)
    repo = _str(src, "TARGET_REPO_PATH")
    role = _str(src, "PIPELINE_ROLE", "coordinator").lower()
    if role not in ROLES:
        raise ConfigError(f"PIPELINE_ROLE must be one of {', '.join(ROLES)} (got {role!r})")
    node = _str(src, "PIPELINE_NODE") or socket.gethostname()
    if any(ch.isspace() for ch in node):
        raise ConfigError(f"PIPELINE_NODE must not contain whitespace (got {node!r})")
    return Config(
        pipeline_node=node,
        pipeline_role=role,
        dashboard_nodes=_nodes(_str(src, "DASHBOARD_NODES")),
        vikunja_url=_str(src, "VIKUNJA_URL").rstrip("/"),
        vikunja_token=_str(src, "VIKUNJA_API_TOKEN"),
        project_id=_int(src, "VIKUNJA_PROJECT_ID", 0),
        claude_label=_str(src, "CLAUDE_LABEL", "claude"),
        bucket_ready=_str(src, "BUCKET_READY", "Ready"),
        bucket_in_progress=_str(src, "BUCKET_IN_PROGRESS", "In Progress"),
        bucket_review=_str(src, "BUCKET_REVIEW", "Review"),
        bucket_done=_str(src, "BUCKET_DONE", "Done"),
        bucket_blocked=_str(src, "BUCKET_BLOCKED", "Blocked"),
        repo_path=Path(repo).expanduser() if repo else Path.cwd(),
        base_branch=_str(src, "BASE_BRANCH", "main"),
        pr_label=_str(src, "PR_LABEL", "claude-worker"),
        test_cmd=_str(src, "TEST_CMD", "uv run pytest -x -q"),
        max_workers=_int(src, "MAX_WORKERS", 2),
        poll_interval=_int(src, "POLL_INTERVAL", 60),
        max_turns=_int(src, "MAX_TURNS", 60),
        wall_clock_limit_min=_int(src, "WALL_CLOCK_LIMIT_MIN", 45),
        max_test_retries=_int(src, "MAX_TEST_RETRIES", 2),
        max_review_retries=_int(src, "MAX_REVIEW_RETRIES", 1),
        worker_model=_str(src, "WORKER_MODEL"),
        review_model=_str(src, "REVIEW_MODEL"),
        permission_mode=_str(src, "PERMISSION_MODE", "acceptEdits"),
        daily_cap_usd=_float(src, "DAILY_CAP_USD", 50.0),
        task_cap_usd=_float(src, "TASK_CAP_USD", 10.0),
        blocked_retention_days=_int(src, "BLOCKED_RETENTION_DAYS", 7),
        log_retention_days=_int(src, "LOG_RETENTION_DAYS", 30),
        max_gates=max(1, _int(src, "MAX_GATES", 1)),
        gate_timeout_min=_int(src, "GATE_TIMEOUT_MIN", 30),
        transient_retries=_int(src, "TRANSIENT_RETRIES", 2),
        max_continuations=_int(src, "MAX_CONTINUATIONS", 2),
        review_max_turns=max(4, _int(src, "REVIEW_MAX_TURNS", 30)),
        max_auto_requeues=max(0, _int(src, "MAX_AUTO_REQUEUES", 1)),
        task_lifetime_cap_usd=max(0.0, _float(src, "TASK_LIFETIME_CAP_USD", 20.0)),
        triage_slack_findings=max(1, _int(src, "TRIAGE_SLACK_FINDINGS", 8)),
        baseline_check=_str(src, "BASELINE_CHECK", "true").lower() not in ("0", "false", "no", "off"),
        notify_progress=(_str(src, "NOTIFY_PROGRESS", "all").lower()
                         if _str(src, "NOTIFY_PROGRESS", "all").lower() in ("all", "thread", "off") else "all"),
        progress_interval_min=max(0, _int(src, "PROGRESS_INTERVAL_MIN", 30)),
        hot_paths=tuple(p.strip() for p in _str(src, "HOT_PATHS", "*/migrations/*,*/router/*,*/config/settings/*").split(",")
                        if p.strip()),
        db_name_template=_str(src, "DB_NAME_TEMPLATE", "app_{slug}"),
        release_auto_merge=_str(src, "RELEASE_AUTO_MERGE", "false").lower() in ("1", "true", "yes", "on"),
        release_ticket_merge_method=(_str(src, "RELEASE_TICKET_MERGE_METHOD", "merge").lower()
                                     if _str(src, "RELEASE_TICKET_MERGE_METHOD", "merge").lower()
                                     in MERGE_METHODS else "merge"),
        release_merge_to_main=_str(src, "RELEASE_MERGE_TO_MAIN", "false").lower() in ("1", "true", "yes", "on"),
        release_pr_label=_str(src, "RELEASE_PR_LABEL", "claude-release"),
        release_check_cmd=_str(src, "RELEASE_CHECK_CMD"),
        release_tags=_str(src, "RELEASE_TAGS", "false").lower() in ("1", "true", "yes", "on"),
        tag_prefix=_str(src, "TAG_PREFIX", "v"),
        tag_scan_commits=max(1, _int(src, "TAG_SCAN_COMMITS", 30)),
        tag_poll_min=max(1, _int(src, "TAG_POLL_MIN", 10)),
        dashboard_host=_str(src, "DASHBOARD_HOST", "127.0.0.1"),
        dashboard_port=_int(src, "DASHBOARD_PORT", 8090),
        dashboard_planner_dir=_str(src, "DASHBOARD_PLANNER_DIR"),
        dashboard_explorer_dir=_str(src, "DASHBOARD_EXPLORER_DIR"),
        dashboard_refresh_sec=max(5, _int(src, "DASHBOARD_REFRESH_SEC", 15)),
        dashboard_actions=_str(src, "DASHBOARD_ACTIONS", "true").lower() in ("1", "true", "yes", "on"),
        dashboard_action_log=Path(_str(src, "DASHBOARD_ACTION_LOG", "logs/dashboard-actions.jsonl"))
        .expanduser(),
        dashboard_units=tuple(u.strip() for u in _str(src, "DASHBOARD_UNITS", ",".join(DEFAULT_DASHBOARD_UNITS))
                              .split(",") if u.strip()),
        env_file=env_file or "",
        slack_webhook=_str(src, "SLACK_WEBHOOK_URL"),
        slack_bot_token=_str(src, "SLACK_BOT_TOKEN"),
        db_path=Path(_str(src, "PIPELINE_DB", "pipeline.db")).expanduser(),
        log_level=_str(src, "LOG_LEVEL", "INFO").upper(),
    )


def hot_reload(current: Config, env_file: str | None = ".env") -> Config:
    """Re-read `env_file`, taking only the HOT_KEYS; structural fields keep `current`'s values.

    The daemon's Vikunja client, ledger, and ntree are bound to the startup values, so
    letting e.g. VIKUNJA_PROJECT_ID change mid-run would split the pipeline across two
    projects. Those need a restart.
    """
    fresh = load(env_file)
    return dataclasses.replace(
        current, **{k.lower(): getattr(fresh, k.lower()) for k in Config.HOT_KEYS}
    )


def set_values(env_file: str, updates: dict[str, str]) -> None:
    """Rewrite the given keys in the .env file in place (used by the dashboard).

    Preserves comments/order; appends any key not already present.
    """
    path = Path(env_file)
    lines = path.read_text().splitlines() if path.exists() else []
    remaining = dict(updates)
    out: list[str] = []
    for line in lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            key = stripped.split("=", 1)[0].strip()
            if key in remaining:
                out.append(f"{key}={remaining.pop(key)}")
                continue
        out.append(line)
    for key, value in remaining.items():
        out.append(f"{key}={value}")
    path.write_text("\n".join(out) + "\n")


def validate(cfg: Config) -> list[str]:
    problems: list[str] = []
    if not cfg.vikunja_url:
        problems.append("VIKUNJA_URL is not set")
    if not cfg.vikunja_token:
        problems.append("VIKUNJA_API_TOKEN is not set")
    if not cfg.project_id:
        problems.append("VIKUNJA_PROJECT_ID is not set")
    if not cfg.repo_path.exists():
        problems.append(f"TARGET_REPO_PATH does not exist: {cfg.repo_path}")
    elif not (cfg.repo_path / ".git").exists():
        problems.append(f"TARGET_REPO_PATH is not a git repo: {cfg.repo_path}")
    return problems
