# review-triage Specification

## Purpose
When the adversarial review gate blocks a task, the pipeline SHALL say in Slack what the reviewer
found and whether a retry can help, retry by itself only when it can, and leave a machine-readable
verdict on the task for the planner. Classification is a comparison of the findings' files with the
ticket's Touches line; it never reads severities or free text.

## ADDED Requirements

### Requirement: Every review block is classified
On the final review block of an attempt, pipeline SHALL classify the findings against the task's
Touches line using the conflict check's matching rule (same path, or under a directory entry):
- `reviewer-fault` when the only findings are the reviewer's own markers (`file` is `-` or empty);
- `unclassified` when the description has no Touches line;
- `worker-fault` when every finding's file is inside Touches;
- `ticket-fault` when any finding's file is outside Touches.
Severity and note text SHALL NOT affect the class.

#### Scenario: Finding outside Touches
- **WHEN** Touches is `backend/app/compliance/services/run_instantiation_service.py, backend/app/compliance/tests/` and the reviewer's finding is in `backend/app/compliance/api/views.py`
- **THEN** the class is `ticket-fault`

#### Scenario: Mixed findings
- **WHEN** one finding is inside Touches and one outside
- **THEN** the class is `ticket-fault`

#### Scenario: Finding under a directory entry
- **WHEN** Touches lists `backend/app/compliance/tests/` and the finding is in `backend/app/compliance/tests/test_runs.py`
- **THEN** that finding counts as inside

#### Scenario: Reviewer could not review
- **WHEN** the only finding is `- [high] -:0 — empty diff against base`
- **THEN** the class is `reviewer-fault` and the existing review-error handling applies

### Requirement: Findings survive the attempt
pipeline SHALL store the final blocking findings, the class and an automatic-requeue counter on the
task's ledger row. A new attempt SHALL NOT clear them; the next block overwrites them; completion
clears them.

#### Scenario: Requeued after a block
- **WHEN** a task blocked with findings is claimed again
- **THEN** the previous findings are still readable from the ledger during the new attempt

### Requirement: Triage comment
After the `gate: review blocking` comment and before the `blocked:` comment, pipeline SHALL post a
comment whose first line is `triage: <class>`, second line
`attempt-cost: <usd> lifetime: <usd> auto-requeues: <k>/<max>`, followed by the findings one per line
in the `gate:` format (`- [severity] file:line — note`). The comment SHALL be deleted with the other
pipeline comments when the task is claimed again.

#### Scenario: Ticket-fault block
- **WHEN** task 859 is blocked with one finding outside Touches after spending $3.80 on its first attempt
- **THEN** the task carries `triage: ticket-fault` / `attempt-cost: 3.80 lifetime: 3.80 auto-requeues: 0/1` / the finding line

### Requirement: Slack says what happened and what is next
For a review block pipeline SHALL post one message to the task's thread (webhook fallback) with:
the class and a one-sentence reason (how many findings fall outside Touches), the findings verbatim
up to `TRIAGE_SLACK_FINDINGS` lines (default 8) with a count of the rest, the attempt and lifetime
spend against `TASK_LIFETIME_CAP_USD`, the link, and a next step that is one of: retrying
automatically (k/N); no automatic retry with the guard that stopped it; waiting for the planner's
amendment in this thread; the existing review-error step; or, for `unclassified`, that the ticket has
no Touches line.

#### Scenario: Owner reads the post
- **WHEN** task 859 is blocked `ticket-fault`
- **THEN** the Slack post names the view file and line, quotes the reviewer's note, shows $3.80 of $20.00, and says the planner will propose an amendment in the thread

### Requirement: Automatic requeue for worker faults only
pipeline SHALL requeue a `worker-fault` block by itself, from a clean workspace, only when all of
these hold: the task's automatic-requeue counter is below `MAX_AUTO_REQUEUES` (default 1); the
finding set differs from the one stored by the task's previous block (compared as file plus
normalised note, line numbers ignored); `lifetime_cost` plus this attempt's cost does not exceed
`TASK_LIFETIME_CAP_USD` (default 20); dispatching is not paused. The requeue SHALL increment the
counter, post `requeue: automatic <k>/<max>` and move the card to Ready. `ticket-fault`,
`reviewer-fault` and `unclassified` blocks SHALL never requeue automatically.

#### Scenario: First worker fault
- **WHEN** a task blocks `worker-fault` for the first time with $4 spent and defaults
- **THEN** it is back in Ready within a tick, the counter is 1, and the Slack post says "retrying automatically (1/1)"

#### Scenario: Same findings again
- **WHEN** the automatic attempt blocks with the same file and note, line numbers aside
- **THEN** no requeue happens, the Slack post says "same findings as the last attempt", the card stays Blocked

#### Scenario: Lifetime cap
- **WHEN** a task has $12 lifetime cost and blocks `worker-fault` after a $9 attempt with the cap at $20
- **THEN** no requeue happens and the post names the lifetime cap

#### Scenario: Ticket fault
- **WHEN** a task blocks `ticket-fault`
- **THEN** the card stays Blocked until the planner or a human moves it

### Requirement: A human decision resets the counter
A requeue by the dashboard, the TUI or a drag of the card from Blocked to Ready SHALL set the
automatic-requeue counter to 0.

#### Scenario: Owner presses r
- **WHEN** a task with counter 1 is retried with r
- **THEN** the counter is 0 and the next worker fault may requeue automatically once more

### Requirement: Re-claim cleans the pipeline's comments
When pipeline claims a task whose ledger row is blocked, it SHALL delete its own earlier comments
(`dispatched:`, `gate:`, `triage:`, `blocked:`, `requeue:`, `pr:`, `cap:`) before posting the new
claim, whoever moved the card.

#### Scenario: Planner moves the card
- **WHEN** the planner moves an amended task from Blocked to Ready
- **THEN** the old `triage:` and `blocked:` comments are gone once the task is claimed

### Requirement: The next attempt knows the findings
When a task is claimed and the ledger holds findings from a previous block, the worker prompt SHALL
include a `## Previous attempt` section quoting them and saying they must not recur.

#### Scenario: Amended ticket retried
- **WHEN** task 859 is claimed after its ticket was amended
- **THEN** the brief shows the new Touches line and the reviewer's finding about `views.py`

### Requirement: Triage settings
`MAX_REVIEW_RETRIES` (0..3), `MAX_AUTO_REQUEUES` (0..5) and `TASK_LIFETIME_CAP_USD` SHALL be
editable on the settings page and hot-reloaded. The page SHALL refuse
`TASK_CAP_USD > TASK_LIFETIME_CAP_USD`.

#### Scenario: Cap below task cap
- **WHEN** the owner sets `TASK_LIFETIME_CAP_USD` to 5 while `TASK_CAP_USD` is 10
- **THEN** the page refuses with the reason and nothing is written
