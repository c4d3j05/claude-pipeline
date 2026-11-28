# web-dashboard Specification

## Purpose
The factory's web dashboard (`claude-pipeline web`): one page over the pipeline, planner and explorer
status JSON files with tabs for tasks, findings, batches, services, lanes and settings. Read-only unless
DASHBOARD_ACTIONS is on; no login, so it is bound to a trusted network. Secrets are never shown or changed.

## Requirements

### Requirement: Read-only by default
`claude-pipeline web` SHALL serve a dashboard on `DASHBOARD_HOST:DASHBOARD_PORT` (default
127.0.0.1:8090) that only reads by default: GET routes only, no change to the ledger, Vikunja, claude-planner or
explorer. Superseded in part by the later settings and actions requirements below: with
`DASHBOARD_ACTIONS` on, the dashboard also shows buttons and forms and accepts POST on `/action/...`
and the settings routes; with it off (the default) the dashboard stays read-only.

#### Scenario: A write is refused
- **WHEN** a client sends POST to any dashboard route and `DASHBOARD_ACTIONS` is off
- **THEN** the server refuses it (405, or 404 for `/action/...`) and nothing changes

### Requirement: Factory-wide tabs
The dashboard SHALL show these five base tabs (the Services, Lanes and Settings requirements below add more), each refreshed by HTMX every `DASHBOARD_REFRESH_SEC`:
- Overview: health, spend against caps, and alerts
- Board: Vikunja tasks by bucket
- Pipeline: workers and tickets
- Planner: investigations and filed tickets
- Explorer: UAT commit, runs, findings by state, questions, batches and hotfixes

#### Scenario: Escalated findings
- **WHEN** explorer reports a finding in state `escalated`
- **THEN** the overview shows an alert, and the Explorer tab can be filtered to escalated findings

### Requirement: Status JSON sources
The dashboard SHALL read claude-planner and explorer by running `uv run <cli> status --json` in
`DASHBOARD_PLANNER_DIR` and `DASHBOARD_EXPLORER_DIR`. It SHALL accept only `schema` 1, SHALL ignore
fields it does not know, and SHALL reuse each source's answer for `DASHBOARD_REFRESH_SEC`.

#### Scenario: Many browsers
- **WHEN** five browsers refresh within one period
- **THEN** each source is read once

### Requirement: A broken source does not break the page
A source that is not configured, cannot be run, times out, exits non-zero, prints no JSON or reports
another schema SHALL be shown as a card with the reason. The rest of the dashboard SHALL keep working.

#### Scenario: explorer unreachable
- **WHEN** `explorer status --json` times out
- **THEN** the Explorer tab shows "could not be read" with the reason, and the overview raises an alert

### Requirement: Services tab
The dashboard SHALL show, for each unit in `DASHBOARD_UNITS`, what `systemctl --user status` shows:
- its state and since when, main PID, memory, CPU and restarts
- a timer's last and next run
- the processes running in the unit's cgroup

It SHALL only read: `systemctl --user show` and files under `/sys/fs/cgroup` and `/proc`. On a host
without systemd it SHALL say so instead of failing.

#### Scenario: Release tests running
- **WHEN** the dispatcher is running a release's tests
- **THEN** the Services tab lists `ntree run release-r-1 -- scripts/worker-test.sh` under `claude-pipeline-dispatcher`

#### Scenario: Service down
- **WHEN** `explorer-serve` is enabled but has failed
- **THEN** the Overview shows an alert that it has failed, with systemd's result

#### Scenario: No systemd
- **WHEN** the dashboard runs on macOS
- **THEN** the Services tab says there is no systemd on this host

### Requirement: Lanes table
The Explorer tab SHALL show, above the Findings card, one row per entry of the `lanes` list in
`explorer status --json`, in the given order: the lane, its focus as `<batch> · <settled>/<total>` or `—`,
its last run as elapsed time, its next run as time remaining, today's spend as `$spent / $budget`, and its
open findings.

#### Scenario: Two lanes, one in focus
- **WHEN** billing has focus `{batch: "B-4", settled: 2, total: 6}` and accounts-contacts has `focus: null`
- **THEN** the billing row shows `B-4 · 2/6` and the accounts-contacts row shows `—`

#### Scenario: Spend against the share
- **WHEN** a lane has `spent_today: 3.2` and `budget: 10.0`
- **THEN** its row shows `$3.20 / $10.00`

### Requirement: Lanes table tolerates old and bad data
The Lanes table SHALL be absent when `lanes` is missing, is not a list, or is empty, and SHALL skip an
entry without a `lane` string. Lanes SHALL NOT change the Overview tab's alerts, spend or health.

#### Scenario: explorer before lanes
- **WHEN** `status --json` has no `lanes` key
- **THEN** the Explorer tab renders exactly as before, with no Lanes card

#### Scenario: A malformed entry
- **WHEN** `lanes` holds a number and one valid lane
- **THEN** the table shows only the valid lane

### Requirement: Settings tab
With `DASHBOARD_ACTIONS` on, the dashboard SHALL let the owner change an allow-list of operational settings in
the pipeline's, the planner's and explorer's `.env`, each validated, backed up, logged, and labelled with whether
it applies now or after a restart. No other line of those files SHALL appear in a page, a response or a log.

#### Scenario: A longer recheck limit
- **WHEN** the owner sets explorer's RECHECK_WALL_CLOCK_MIN to 25
- **THEN** explorer's .env has `RECHECK_WALL_CLOCK_MIN=25`, a backup exists, and the page offers Restart explorer-serve

#### Scenario: A secret in the file
- **WHEN** explorer's .env holds SLACK_BOT_TOKEN
- **THEN** the Settings tab never shows it and it cannot be saved

### Requirement: Dashboard actions
With `DASHBOARD_ACTIONS` on, the dashboard SHALL offer: run explorer now, answer an explorer escalation
question, send, hold or unhold a batch, retry a blocked ticket, and restart a service. Each action SHALL ask
for confirmation, show its outcome, and be logged with its time and origin.

#### Scenario: Recheck after answering
- **WHEN** the owner answers an escalation A and presses Run now
- **THEN** explorer gets a run request and the outcome reads "run requested"

### Requirement: Unsafe actions refused
A restart SHALL be refused with the reason while the service is busy: explorer with an active run, the
dispatcher with tickets building, the planner with an investigation working. Timers are never restarted.

#### Scenario: Explorer busy
- **WHEN** explorer is running B-3 rechecks and Restart explorer-serve is pressed
- **THEN** nothing restarts and the dashboard says why
