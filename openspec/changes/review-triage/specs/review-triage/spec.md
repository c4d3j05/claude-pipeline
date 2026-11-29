# review-triage Specification

## Purpose
When the adversarial review gate blocks a task, the pipeline SHALL say in Slack what the reviewer
found and whether a retry can help, retry by itself only when it can, and leave a machine-readable
verdict on the task for the planner and for other nodes. Classification is a comparison of the
findings' files with the ticket's Touches line; it never reads severities or free text.

## ADDED Requirements

### Requirement: Every review block is classified
Whenever the reviewer's verdict is `block`, pipeline SHALL classify the findings against the task's
Touches line using the conflict check's path rule without hot-path globs (same path, or under a
directory entry), after normalising each finding's path (strip `./`, `a/`, `b/`, a leading `/`, the
worktree root). The class is `reviewer-fault` when no finding names a repository path, `unclassified`
when the description has no Touches line, `worker-fault` when every finding is inside Touches, and
`ticket-fault` when any finding is outside. Severity and note text SHALL NOT affect the class.

#### Scenario: Finding outside Touches
- **WHEN** Touches is `backend/app/compliance/services/run_instantiation_service.py, backend/app/compliance/tests/` and the finding is in `backend/app/compliance/api/views.py`
- **THEN** the class is `ticket-fault`

#### Scenario: Mixed findings
- **WHEN** one finding is inside Touches and one outside
- **THEN** the class is `ticket-fault`

#### Scenario: Diff-header prefix
- **WHEN** the finding's file is `b/backend/app/compliance/services/run_instantiation_service.py` and Touches names that path
- **THEN** the finding counts as inside

#### Scenario: Finding under a directory entry
- **WHEN** Touches lists `backend/app/compliance/tests/` and the finding is in `backend/app/compliance/tests/test_runs.py`
- **THEN** that finding counts as inside

#### Scenario: Hot path in another app
- **WHEN** Touches lists `backend/app/x/migrations/0001.py` and the finding is in `backend/app/y/migrations/0007.py`
- **THEN** the finding counts as outside

#### Scenario: No findings
- **WHEN** the verdict is `block` with an empty findings list
- **THEN** the class is `reviewer-fault` and no automatic requeue happens

#### Scenario: Blocked by the cap as well
- **WHEN** the review verdict is `block` and the attempt's cost has reached `TASK_CAP_USD`
- **THEN** the block reason is the cap, and the `gate:` and `triage:` comments and the ledger findings are still written

### Requirement: Reviewer faults keep the gate-only path
A block whose only findings are the reviewer's markers SHALL be resumable at the gates when the
worktree holds work, and SHALL use the restart step when the marker is `empty diff against base`.
pipeline SHALL NOT send marker-only findings back to the worker.

#### Scenario: No verdict
- **WHEN** the reviewer returned no JSON verdict after the second ask and the tree has commits
- **THEN** the task is blocked `reviewer-fault`, resumable at the gates, and the worker is not re-run

### Requirement: Findings survive the attempt and the node
pipeline SHALL store the final blocking findings, the class, an automatic-requeue counter and an
automatic-requeue marker on the task's ledger row. A new attempt SHALL NOT clear findings or the
counter; the next block overwrites the findings; completion clears them. When a node claims a task
for which it holds no findings, it SHALL seed findings, class and counter from the task's `triage:`
comment before deleting that comment.

#### Scenario: Requeued after a block
- **WHEN** a task blocked with findings is claimed again on the same node
- **THEN** the previous findings are readable from the ledger during the new attempt

#### Scenario: Another node claims
- **WHEN** node B claims a task that node A blocked with `auto-requeues: 1/1` in its `triage:` comment
- **THEN** node B's ledger shows the findings and counter 1 and a further worker fault does not requeue automatically

### Requirement: Triage comment
Whenever the verdict is `block`, after the `gate: review blocking` comment and before the `blocked:`
comment, pipeline SHALL post a comment whose first line is `triage: <class>`, second line
`attempt-cost: <usd> lifetime: <usd> auto-requeues: <k>/<max>`, then one finding per line as
`- [severity] file:line — note` with the note collapsed to one line and HTML-escaped and `-:0` for a
missing file or line.

#### Scenario: Ticket-fault block
- **WHEN** task 859 is blocked with one finding outside Touches after spending $3.80 on its first attempt
- **THEN** the task carries `triage: ticket-fault` / `attempt-cost: 3.80 lifetime: 3.80 auto-requeues: 0/1` / the finding line

### Requirement: Slack says what happened and what is next
For a review block pipeline SHALL post one message to the task's thread (webhook fallback), after
any automatic move, with: the class and how many findings fall outside Touches; the findings up to
`TRIAGE_SLACK_FINDINGS` lines (default 8) with a count of the rest; attempt and lifetime spend
against `TASK_LIFETIME_CAP_USD`; the link; and one next step.

#### Scenario: Planner ticket
- **WHEN** task 859, whose Source line carries a planner marker, is blocked `ticket-fault`
- **THEN** the post quotes the view finding, shows $3.80 of $20.00, and says the planner will post a proposed amendment in this thread and that ✅ on that post re-queues the card

#### Scenario: Hand-written ticket
- **WHEN** a task without a planner marker is blocked `ticket-fault`
- **THEN** the post says to amend the description by hand and drag the card to Ready

#### Scenario: Automatic retry
- **WHEN** a `worker-fault` block is requeued automatically
- **THEN** the post says "retrying automatically (1/1)" and is sent after the card is in Ready

### Requirement: Automatic requeue for worker faults only
pipeline SHALL requeue a `worker-fault` block by itself, from a clean workspace, only when all of
these hold: the counter is below `MAX_AUTO_REQUEUES` (default 1); the finding set differs from the
one stored by the task's previous block (file plus normalised note, line numbers ignored), whoever
requeued in between; lifetime cost plus this attempt's cost again does not exceed
`TASK_LIFETIME_CAP_USD` (default 20); dispatching is not paused. Other classes SHALL never requeue
automatically.

#### Scenario: First worker fault
- **WHEN** a task blocks `worker-fault` for the first time with $4 spent and defaults
- **THEN** it is back in Ready within a tick, the counter is 1, and the post says "retrying automatically (1/1)"

#### Scenario: Same findings again
- **WHEN** the next attempt blocks with the same file and note, line numbers aside
- **THEN** no requeue happens, the post says "same findings as the last attempt", the card stays Blocked

#### Scenario: Lifetime cap
- **WHEN** a task's lifetime cost is $12 after a $9 attempt and the cap is $20
- **THEN** no requeue happens and the post names the lifetime cap

### Requirement: The requeue is atomic and restart-safe
Before moving the card pipeline SHALL set a pending marker and increment the counter in one
statement, re-read the board and skip the move when the card is no longer in Blocked. The move,
the `requeue: automatic <k>/<max>` comment and clearing the marker follow. At startup pipeline SHALL
finish any pending requeue: move if still in Blocked, otherwise clear the marker.

#### Scenario: Owner presses r in the window
- **WHEN** the owner retries the task between the block and the automatic move
- **THEN** pipeline skips its move and posts no `requeue:` comment

#### Scenario: Restart mid-requeue
- **WHEN** the dispatcher dies after the pending marker and before the move
- **THEN** on restart the card is moved to Ready and the comment posted once

### Requirement: Only the pipeline's own move keeps the counter
When pipeline claims a blocked row sitting in Ready, it SHALL keep the counter only when its own
automatic-requeue marker is set, and clear the marker. Any other move — the dashboard, the TUI, a
drag, the planner's ✅ — SHALL reset the counter to 0.

#### Scenario: Automatic requeue claimed
- **WHEN** the task requeued automatically is claimed
- **THEN** the counter stays 1 and the dashboard showed "queued: automatic retry 1/1" meanwhile

#### Scenario: Planner moves the card
- **WHEN** the planner moves an amended task to Ready
- **THEN** the counter is 0 at claim

### Requirement: Re-claim cleans the pipeline's comments after claiming
When pipeline claims a task whose ledger row is blocked, it SHALL post the new `dispatched:`
comment first, then delete its earlier comments with a lower id: `dispatched:`, `gate:`, `triage:`,
`blocked:`, `requeue:`, `waiting:`, `pr:`, `cap:` and `closed without merge`.

#### Scenario: Two nodes
- **WHEN** node A re-claims a task it blocked while node B polls
- **THEN** node B sees A's new claim at every moment and never posts its own

### Requirement: The next attempt knows the findings
When a task is claimed and the ledger holds findings from a previous block, the worker prompt SHALL
include a `## Previous attempt` section quoting them.

#### Scenario: Amended ticket retried
- **WHEN** task 859 is claimed after its ticket was amended
- **THEN** the brief shows the new Touches line and the finding about `views.py`

### Requirement: Triage settings
`MAX_REVIEW_RETRIES` (0..3), `MAX_AUTO_REQUEUES` (0..5) and `TASK_LIFETIME_CAP_USD` SHALL be
editable on the settings page and hot-reloaded. The page SHALL refuse
`TASK_CAP_USD > TASK_LIFETIME_CAP_USD`.

#### Scenario: Cap below task cap
- **WHEN** the owner sets `TASK_LIFETIME_CAP_USD` to 5 while `TASK_CAP_USD` is 10
- **THEN** the page refuses with the reason and nothing is written
