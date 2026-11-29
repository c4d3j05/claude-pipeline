# claude-pipeline

Turn a Vikunja task marked **ready** into a reviewed pull request without anyone at
a terminal. One Claude Code worker per task, N tasks in parallel on one machine (macOS or Linux), each in
its own [ntree](https://github.com/c4d3j05/ntree) git worktree with its own ports and
database namespace.

This repo is the **dispatcher** — the only new code in the design. The rest is Claude
Code, ntree, `gh`, and hooks wired together. See [`spec.md`](spec.md) and
[`claude_worker_pipeline.pdf`](claude_worker_pipeline.pdf) for the full design.

## What it does

- Polls Vikunja for tasks labelled `claude` in the **Ready** bucket, claims one per
  free worker slot, and runs a `claude -p` session per task inside a fresh worktree.
- Refuses to open a PR until the branch's **tests pass** and an independent
  **review** session signs off.
- Writes every state change back to Vikunja (bucket move + one comment) and Slack.
- Caps spend per task (turns + wall-clock) and per day.

It deliberately does **not** merge (a human does), coordinate workers (tasks are
independent), or run in the cloud (everything is local).

## Flow

```
Vikunja (Ready + label:claude)
   → claim (move to In Progress, comment "dispatched: …")
   → ntree new task-<id>-<slug>            # worktree + ports + deps
   → claude -p (--permission-mode acceptEdits, Stop hook runs tests)
   → GATE 1: dispatcher runs tests         # up to 2 red retries
   → working-tree check (commit or discard)
   → GATE 2: adversarial review (cheaper model, read-only)  # up to 1 block retry
   → git push + gh pr create               # move to Review, comment "pr: <url>"
   → human merges  → cleanup → Done / Blocked
```

## Install

```bash
cd claude-pipeline
uv sync
cp .env.example .env && $EDITOR .env      # Vikunja token, project id, target repo, Slack
uv run claude-pipeline selftest           # verify Vikunja, buckets, ntree, gh, claude
```

### Prepare a target repo

A repo is eligible once it has a `CLAUDE.md`, an `.ntreerc` with
`NTREE_WORKSPACE`-aware DB naming, and `.claude/worker-settings.json`:

```bash
TARGET_REPO_PATH=/path/to/repo uv run claude-pipeline prepare-repo
# then edit CLAUDE.md (layout, test command, isolation rules) and .ntreerc
```

The target repo's Vikunja project needs a **Kanban** view with buckets named
`Ready`, `In Progress`, `Review`, `Done`, `Blocked` (names configurable in `.env`).

### Run

```bash
uv run claude-pipeline run                # foreground
./scripts/install.sh                      # or: install as a service (daemon + nightly 03:00)
                                          #   macOS → launchd agents, Linux → systemd --user units
```

### Linux (Debian/Ubuntu)

Needs `git`, `gh`, `jq`, `lsof`, `netcat-openbsd`, `bubblewrap`, `socat` (Claude Code's
sandbox on Linux; the worker settings set `failIfUnavailable`), `uv`, the `claude` CLI, and a Linux-capable
[ntree](https://github.com/c4d3j05/ntree) (branch `feature/linux-support` or later).
`scripts/install.sh` installs `systemd --user` units from `systemd/`. User services stop at
logout unless you run `sudo loginctl enable-linger $USER`. Logs: `journalctl --user -u
claude-pipeline-dispatcher -f` or `logs/dispatcher.err.log`.

## Limits and recovery

- **Budget:** `TASK_CAP_USD` (default 10) covers the worker, retries *and* the review; the
  daily cap counts everything. Cost history survives a retry (`lifetime_cost`).
- **Capacity:** test gates are CPU/DB heavy, so at most `MAX_GATES` (default 1) run at once
  and each is cut off after `GATE_TIMEOUT_MIN` (default 30) with its **whole process tree**
  stopped. Size `MAX_WORKERS` to the machine (default 2). The worker's own Stop-hook gate runs
  inside `claude` and is not queued; keep its `timeout` above your gate's duration.
- **Baseline check:** before a worker is launched, the gate runs once on the untouched base
  commit (result cached per SHA, `BASELINE_CHECK=false` to disable). A red base blocks the
  task for free instead of a worker "fixing" an environment problem.
- **Credentials are scoped** per subprocess, read fresh from `~/.worker.env` for every task
  (`WORKER_ENV_FILE` to override): the Claude token reaches only `claude`; `GH_TOKEN` reaches
  only `gh` and git operations against the remote; the test gate, `ntree` and local git get
  none (the gate runs worker-written code). The template also denies workers `Read` access to
  `~/.worker.env`, `~/.ssh`, `~/.aws`, `~/.config/gh` and similar.
- **Failures:** a transient API/network error is retried with backoff (`TRANSIENT_RETRIES`);
  a credentials problem (not logged in, bad key) is not retried and **pauses dispatching**
  with an alert. Any other errored session blocks with the real reason. Permission denials
  come from the result event, so a shell printing "Permission denied" does not count.
- **Cancel** is honoured at every phase: before the first worker launch, between gate and
  review, and while a worker runs. (A cancel during the minutes-long `ntree new` setup takes
  effect as soon as setup returns.)
- **Gates re-verify:** tests and a clean working tree are re-checked after every worker turn;
  a truncated review diff is flagged. Workers fork from a freshly fetched `origin/<base>`, and
  a failing `NTREE_SETUP_CMD` fails the task.
- **Git locks:** workers are stopped with SIGTERM + a 15 s grace (git removes its own locks on
  SIGTERM); stale locks are swept at startup/nightly; `ntree new` retries on a lock error.
- **Restart:** interrupted tasks go to *Blocked*; drag the card back to **Ready** to retry with
  a fresh budget. One dispatcher per `PIPELINE_DB`. Stopping drains running tasks; a second
  SIGTERM/Ctrl-C stops the workers and exits.
- **Open PRs are watched:** merge conflicts, failing CI and requested changes are posted to the
  card (and Slack) once per change. Closing or merging a PR tears down its workspace; only the
  *current* attempt's PR can do that.
- **Alerts:** 3 failed polls in a row (expired Vikunja token, API down) alert via Slack.
- **Slack on a review block** (the task's planner thread, else the webhook), one message, posted after
  any automatic move so it reports what happened:
  ```
  :no_entry: Task 859 *blocked by the review gate* (task-859-engagement-…)
  *Class:* ticket-fault — 1 of 1 finding is outside the ticket's Touches line
  *Findings:*
  - [important] backend/app/compliance/api/views.py:256 — Identical buggy get_or_create …
  *Spent:* $3.80 this attempt ($3.80 over the task's life, cap $20.00)
  *Next:* the planner will post a proposed amendment in this thread; ✅ *that* post re-queues the card.
  <link>
  ```
  At most `TRIAGE_SLACK_FINDINGS` (8) finding lines, then "… and N more on the card". *Next* says
  "retrying automatically (k/N)" for a worker fault, why not when a guard stopped it ("same findings
  as the last attempt", the lifetime cap, …), "amend the description by hand" for a hand-written ticket,
  and the review-error or restart step for a reviewer fault. Other blocks keep today's message.
- **Housekeeping (nightly):** blocked workspaces after `BLOCKED_RETENTION_DAYS`, task logs after
  `LOG_RETENTION_DAYS`, stale git locks.
- `prepare-repo` renders the worker's Stop hook from `TEST_CMD`; **commit** the generated
  files to the base branch (`selftest` checks this).

Not covered: automatically *fixing* a PR after CI/review feedback (the human is notified, the
pipeline does not act), rebasing a PR when the base moves, and sandboxing the dispatcher's own
test run beyond removing credentials from it.

## Commands

| Command | What it does |
|---|---|
| `run` | Start the dispatcher daemon (poll → claim → work → gate → PR → write-back). |
| `selftest` | Verify config, Vikunja connectivity, bucket names, and required tools. |
| `cleanup` | Run one PR-close cleanup pass (teardown + Vikunja Done/Blocked) and exit. |
| `nightly` | Run the nightly maintenance pass (`ntree doctor` + report). |
| `prepare-repo` | Drop `worker-settings.json` + `CLAUDE.md` template into `TARGET_REPO_PATH`. |
| `dashboard` | Terminal control panel: live worker status + edit config + pause/retry/cancel (`--once` for a one-shot text snapshot). |
| `web` | Web dashboard for the whole factory (read-only unless `DASHBOARD_ACTIONS` is on): pipeline, the Vikunja board, claude-planner and explorer. |
| `release-claim` | `release-claim N [--clear]`: show or delete the `dispatched:` claim comments of ticket N (see Several nodes). |
| `release-owner` | `release-owner R-n [--set NODE \| --clear]`: show or repair the node that builds a release (see Several nodes). |
| `tag` | One release-tag pass now (`RELEASE_TAGS`); `--dry-run` prints the tag, commit, batches and notes it would create. |

## Dashboard

A Textual TUI control panel (`uv sync --group dashboard` once to install it):

```bash
uv run claude-pipeline dashboard          # interactive TUI
uv run claude-pipeline dashboard --once   # one-shot text status (no TUI)
```

It reads the same SQLite ledger the daemon writes, so status is always accurate.
Keys: `p` pause/resume dispatching · `r` retry a blocked task · `c` cancel an in-flight
task · `o` open the selected PR · `e` edit config · `q` quit. Config edits (`MAX_WORKERS`,
`DAILY_CAP_USD`, `POLL_INTERVAL`, models, permission mode) are written to `.env` and the
daemon **hot-reloads them each tick** — no restart, no interrupted workers. Controls go
through a `control` row / `cancel_requested` flag in the ledger that the daemon honors.

## Web dashboard

A page for the whole factory (read-only unless `DASHBOARD_ACTIONS` is on, see below), so you can see what is going on without logging into the
host (OpenSpec change `web-dashboard`). One tab per area, each refreshed by HTMX every
`DASHBOARD_REFRESH_SEC`:

| Tab | Shows |
|---|---|
| Overview | Each service's health, today's spend against its cap, and alerts: blocked tasks, a paused dispatcher, main ahead of UAT, a batch the planner has not picked up, findings waiting for your answer, a service that cannot be read |
| Board | The Vikunja board by bucket, release trackers first, each task linked |
| Pipeline | Busy workers (stage, elapsed, spend, last activity) and every ticket's history |
| Planner | Open investigations and what was filed, with links to the Slack thread and the Vikunja tasks |
| Explorer | UAT's commit, runs, findings filtered by state (including escalated), open and answered questions, batches and hotfixes, a Lanes table (focus, last and next run, today's spend against the lane's share, open findings) once explorer reports lanes |
| Services | What `systemctl --user status` shows for every unit in `DASHBOARD_UNITS`: state, since when, PID, memory, CPU, restarts, timers' last and next run, and the processes running inside each one (a release test, a worker session); Restart buttons when actions are on |

```bash
uv sync --group web                 # once
uv run claude-pipeline web          # http://DASHBOARD_HOST:DASHBOARD_PORT
```

Reading never writes: the ledger and Vikunja are only read by the pages, and claude-planner and explorer are asked for
`status --json` (schema 1, in planner's integration spec) by running `uv run <cli> status --json` in
`DASHBOARD_PLANNER_DIR` and `DASHBOARD_EXPLORER_DIR` on the same host. Each answer is reused for
`DASHBOARD_REFRESH_SEC`, so open browsers do not multiply the work. A service that cannot be read
shows an error card; the rest of the page keeps working. `/api/<source>.json` returns the raw data
and `/healthz` answers for a monitor.

**There is no login.** Anyone who can reach the port sees tasks, findings and costs. On a VM that
only your local network reaches, set `DASHBOARD_HOST=0.0.0.0`; otherwise keep `127.0.0.1` and use an
SSH tunnel. On Linux, `scripts/install.sh` installs `claude-pipeline-web.service` but leaves it off:

```bash
systemctl --user enable --now claude-pipeline-web.service
```

### Dashboard actions

With `DASHBOARD_ACTIONS=true` (the default) the dashboard has buttons (OpenSpec change
`dashboard-actions`). Each asks for confirmation in the browser, shows its outcome at the top of the
page, and is appended to `DASHBOARD_ACTION_LOG` (default `logs/dashboard-actions.jsonl`: time, client
address, action, target, result). The Overview tab lists the last 20. All of them are `POST /action/...`.

| Where | Button | What it does |
|---|---|---|
| Explorer | Run now (per lane, plus Global run, once explorer reports lanes) | `explorer request-run [--global \| --lane <id>] --by dashboard`: explorer starts within a few minutes, after any run in progress. Needs explorer's `request-run` |
| Explorer, open escalation questions | A / B / C / D (the question's options) | `explorer answer <question> <letter>`; the option text is the confirmation and the tooltip |
| Explorer, lanes | Close now (a lane not in focus, no run in progress, open findings) | `explorer batch close --lane <lane> --if-idle`: explorer re-checks and refuses with the reason. Otherwise the cell says why not |
| Explorer, batches | Send / Hold (state `veto`), Unhold (held) | `explorer batch send\|hold\|unhold <batch>` |
| Pipeline, blocked tickets | Retry | The dashboard's existing retry: back to Ready, claimed again. Refused unless the ticket is `blocked` |
| Services, each non-timer unit | Restart | `systemctl --user restart <unit>`. The web unit restarts itself 2 s later via `systemd-run`; reload the page |

A restart is **refused, with the reason,** while the service is busy: `explorer-serve` with an active
run, `claude-pipeline-dispatcher` with tickets building, `claude-planner` with an investigation
provisioning, working or filing. If the busy state cannot be read, the restart is refused too. Timers
and units outside `DASHBOARD_UNITS` are never restarted. Ids, letters, lanes and units are checked
against fixed patterns or the unit list before anything runs, and commands are argument lists (no
shell); no route runs an arbitrary command.

**There is still no password.** Anyone who can reach the port can press these buttons, so keep the
dashboard on the local network (or behind an SSH tunnel). Set `DASHBOARD_ACTIONS=false` to make it
read-only again: the buttons disappear and every `/action/...` answers 404. Forms need
`python-multipart` (in the `web` group: `uv sync --group web`).

### Dashboard settings

The Settings tab (OpenSpec change `dashboard-settings`) edits a fixed allow-list of operational settings
in three `.env` files: this repo's, planner's (`DASHBOARD_PLANNER_DIR/.env`) and explorer's
(`DASHBOARD_EXPLORER_DIR/.env`). Each row shows the current value (or `default (<code default>)`), a help
line and whether a change applies now (the pipeline's hot-reloaded settings) or needs a restart of a named
unit. Saving asks for confirmation, checks the kind, range and caps (for example a lane's daily cap may not
exceed the daily cap, and `TASK_CAP_USD` may not exceed `TASK_LIFETIME_CAP_USD`), copies the file to
`.env.bak-YYYYMMDDHHMMSS` next to it (the newest 10 are kept),
rewrites only that one line (or appends it) atomically, logs `settings/save` in the action log, and offers
the Restart button when one is needed. A service whose checkout is not configured shows "not configured";
with `DASHBOARD_ACTIONS=false` the tab is read-only and the POST answers 404.

**Never secrets.** Only the allow-listed keys are read, shown, written or logged; tokens, passwords and
webhooks in those files are skipped by the parser and cannot be saved through the dashboard.

## Authoring tasks

How to scope and structure tasks so a batch runs in parallel safely (conflicts surface at
*merge*, so scoping is everything) and each task yields a clean PR:
**[`AUTHORING.md`](AUTHORING.md)** — includes a copy-paste ticket template.

## Configuration

All via `.env` (see [`.env.example`](.env.example)). Key knobs: `MAX_WORKERS` (4),
`MAX_TURNS` (60), `WALL_CLOCK_LIMIT_MIN` (45), `MAX_TEST_RETRIES` (2),
`MAX_REVIEW_RETRIES` (1), `MAX_AUTO_REQUEUES` (1), `TASK_LIFETIME_CAP_USD` (20),
`TRIAGE_SLACK_FINDINGS` (8), `DAILY_CAP_USD` (50), `WORKER_MODEL` / `REVIEW_MODEL`
(the review runs the cheaper model).

### Review triage

When the review gate blocks a task (OpenSpec change `review-triage`), the findings are placed against
the ticket's `Touches:` line with the conflict check's path rule (same file, or under a directory
entry; no hot-path globs), after stripping `./`, `a/`, `b/`, a leading `/` and the worktree root.
Severity and note text play no part:

| Class | When | What happens |
|---|---|---|
| `worker-fault` | every finding is inside Touches | requeued by the pipeline itself, from scratch, with the findings in the worker's brief (`## Previous attempt`) — at most `MAX_AUTO_REQUEUES` times, never with the same findings as the last attempt (file plus note, line numbers aside), never when `lifetime_cost` plus another attempt like this one exceeds `TASK_LIFETIME_CAP_USD`, never while dispatching is paused or the daily cap is hit |
| `ticket-fault` | any finding is outside Touches | waits: the planner proposes an amendment in the task's thread (planner change `ticket-amendment`), or the owner amends the description by hand and drags the card to Ready |
| `reviewer-fault` | no finding names a repository path (`-`, empty, `general`) | the worker is not re-run; resumable at the gates when the tree holds work, restart for an empty diff |
| `unclassified` | the description has no Touches line | waits for the owner |

The findings, the class and the counter live on the ledger row (`findings`, `triage`,
`auto_requeues`); a new attempt keeps them, completion clears them. Only the pipeline's own move keeps
the counter: the dashboard's r, a drag or the planner's ✅ reset it at claim. The `triage:` comment
carries the same data for the planner and for another node, which seeds its ledger from it when it
claims the task. The task detail (`claude-pipeline dashboard --once --task N`, the TUI) shows the class,
the findings and `auto-requeues k/N`; a card the pipeline put back in Ready shows
`queued: automatic retry k/N` instead of "blocked - needs a decision".

## Releases

A ticket whose description has `Release: R-n · branch release/r-n` builds on that release branch,
not on main. claude-planner files these for a batch of explorer findings: a "Release R-n" tracking
task (label `release-tracker`, never claimed) with every ticket as its subtask. The full contract is
planner's integration spec (`openspec/specs/integration/spec.md`); [`RELEASES.md`](RELEASES.md)
describes what this repo does with it and which settings turn it on.

Who merges what (the owner's decisions of 2026-11-22): ticket PRs into `release/r-n` are merged by
the pipeline with `RELEASE_AUTO_MERGE=true`; the release PR into `main` is merged by the pipeline,
with a merge commit, with `RELEASE_MERGE_TO_MAIN=true`. A release is then verified by explorer on
UAT after it merges. A ticket PR into `main` (a DM ticket, a hotfix) is always a human's to merge.
Unset, these settings are `false` (the code default); `.env.example` shows this deployment's values.

## Several nodes

Several machines can build from one Vikunja project. Each is a node: `PIPELINE_NODE` names it (default:
the hostname) and `PIPELINE_ROLE` is `coordinator` (the default; run exactly one) or `worker`. They
share nothing but Vikunja:

- **Claim.** The `dispatched:` comment carries `node=<name>`. After posting it a node re-reads the
  comments; the earliest wins and a loser deletes its own comment and builds nothing.
- **One node per release.** The first node to claim a ticket of R-n posts `release-owner: node=<name>`
  on R-n's tracker; other nodes skip R-n's tickets while it stands. If a node is gone, run
  `claude-pipeline release-owner R-n --clear` (or `--set NODE`) and the next claimant takes over.
- **Worker role.** Runs no release pass or tag pass, and claims only tickets with a `Release:`
  line; hotfix and DM tickets stay on the coordinator. It does run the nightly, for its own
  workspaces (ledger-local); with several nodes the Slack summary is prefixed `node <name>: `.
  A worker skips a release that has no tracker ticket (the coordinator builds those).
- **Release owner is confirmed.** After posting `release-owner:` a node waits 1 s and reads again; a
  lower id on that read, or none visible, means it does not own the release this tick.
- **Branch sync retries.** The release-branch merge push is retried up to 3 times when the branch
  moved under it; conflicts are not retried.
- **Ticket whose node died.** Its workspace lives on the dead node, so no other node can resume it.
  Move the ticket to Ready on the board, then `claude-pipeline release-claim N` (shows the
  `dispatched:` comments) and `claude-pipeline release-claim N --clear` (deletes them); any node
  may then claim it fresh.
- **One coordinator.** Run exactly one (the dispatcher warns at start); two would both run release and
  tag passes. A release's owner stays until `release-owner R-n --clear`, also when the owner is a
  dead worker: nothing expires it.
- **Caps.** `DAILY_CAP_USD` and `MAX_WORKERS` are per node.
- **Dashboard.** On the coordinator set `DASHBOARD_NODES=name=http://host:8090,...`; the Pipeline tab
  then adds each node's tickets (Node column), its spend today and the total, read from that node's
  `/api/pipeline.json` (read in parallel, 2 s connect and 3 s read; an unreachable node is shown as such and not asked again for 60 s). Each node runs its own
  `web` service. `/api/pipeline.json` and `dashboard --once` report `node` and `role`.

Second VM: install the pipeline (target repo clone, ntree, Postgres, Redis, `~/.worker.env`), set
`PIPELINE_NODE` and `PIPELINE_ROLE=worker` in its `.env`, then `scripts/install.sh`.

## Release tags

With `RELEASE_TAGS=true` the target repo is tagged once every merged release is settled and checked:
when every finding of a batch is resolved or dismissed, explorer runs a release check on that UAT commit
(every promoted script, the permission probe, the state probes) and marks the commit with a commit status,
`explorer/batch-settled` or, per module lane, `explorer/batch-settled/<lane>`: `success` only when the
check passed, `failure` otherwise. Only the latest status of each context on a commit counts, and a batch
with a `failure` on a commit is not settled there. The release PR body carries the line `Batch: B-n`
copied from the release tracker. At most every `TAG_POLL_MIN` the dispatcher reads the statuses of the
base branch's first-parent commits since the last `TAG_PREFIX` tag and the merged release PRs, and tags
the newest commit with a settled batch at which every batch release merged up to it has a success for
its own batch id from its merge onward (lanes are not compared; releases without a `Batch:` line and
direct merges never block). It creates an annotated tag named after the local date (`v2026.11.24`, `.2`
for a second the same day), pushes it, creates a GitHub Release (the settled batches with their lanes,
then every PR merged since the previous tag) and posts one line in Slack. A failure is alerted once and
retried. When every settled commit is blocked nothing is tagged and one `blocked by R-n (B-n, PR #n,
merged <sha9>): ...` line per blocking release is logged (and printed by `claude-pipeline tag
--dry-run`); it is never posted to Slack.

A tag is never moved or deleted, and only commits on the first-parent history of the base branch
are tagged. So `v*` tags exist only on settled commits whose release check passed, and a production deploy can
follow tags later. `claude-pipeline tag --dry-run` shows what the next pass would do. The contract
is D17 in planner's integration spec.

## Status write-back

| Event | Bucket | Comment |
|---|---|---|
| Claimed | In Progress | `dispatched: session=… pid=… workspace=…` |
| Tests failed (retry n) | In Progress | `gate: tests red, retry n/2` |
| Review blocked (retry) | In Progress | `gate: review blocking, retry` |
| Review blocked (final) | Blocked | `gate: review blocking` + the findings, then `triage: <class>` / `attempt-cost: … lifetime: … auto-requeues: k/N` / one `- [severity] file:line — note` per finding (the planner reads it), then `blocked: gate: review blocking (<class>)` |
| Worker fault requeued by the pipeline | Ready | `requeue: automatic k/N` (after `blocked:`; the next claim deletes the pipeline's older comments) |
| PR opened | Review | `pr: <url>` |
| Worker wrote BLOCKED / cap hit | Blocked | `blocked: <reason>` / `blocked: cap: …` |
| PR merged / closed | Done / Blocked | `merged: <sha>` (`merged: <sha> into release/r-n` for a release ticket) / `closed without merge` |
| Release branch conflicts with main | Ready | `waiting: release R-n: …; repair task #N` |

## Layout

```
dispatcher/        the daemon (poll, claim, prompt, worker, gate, review, PR, cleanup)
  config.py        env-driven configuration + validation
  db.py            SQLite ledger (restart recovery + cost)
  vikunja.py       REST client (buckets, moves, comments, labels)
  ntree.py         thin wrapper over the ntree contract (worktree/ports/env)
  prompt.py        slug derivation + worker/review prompt construction
  worker.py        launch `claude -p`, stream-json capture, wall-clock kill
  stream.py        parse stream-json (session id, cost, turns, denials, summary)
  review.py        the gate: independent tests + adversarial review session
  pr.py            git push + `gh pr create` + PR body assembly + release merges and PRs
  releases.py      release branches: Release lines, sync with main, repairs, the auto-merge guard
  tagging.py       release tags on commits explorer marks `explorer/batch-settled` (D17)
  cleanup.py       PR-close teardown + nightly maintenance
  nodes.py         several nodes on one queue: claim race, release owner (comment protocol)
  daemon.py        the main loop and per-task pipeline
  dashboard.py     terminal dashboard data + controls (gather_status)
  web/             web dashboard (read-only unless DASHBOARD_ACTIONS): sources (cache), views (alerts), app (FastAPI + HTMX)
templates/         worker-settings.json + CLAUDE.md template dropped into target repos
launchd/           dispatcher (KeepAlive) + nightly (03:00) agents
scripts/install.sh install the launchd agents
tests/             unit tests for the pure logic
```

## Development

```bash
uv run ruff check dispatcher tests
uv run pytest
```
