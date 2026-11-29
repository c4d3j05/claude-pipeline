# Design: review triage

Revised 2026-11-29 after a cold review against the code (18 gaps; all folded in below, marked G<n>).

## Classification is a file comparison, nothing else
```
touches  = touches.parse(description)                   # [] when no Touches line
paths    = [normalise(f.file) for f in findings]
real     = [f for f in findings if is_path(f.file)]     # drops "-", "", "general", "multiple", non-paths
if not real:                    class = reviewer-fault   # G8: zero findings is never the worker's fault
elif not touches:               class = unclassified
elif all(inside(p)):            class = worker-fault
else:                           class = ticket-fault
```
`normalise` strips a leading `./`, `a/`, `b/`, `/`, and the worktree root when the path is absolute
inside it (G7). `REVIEW_INSTRUCTION` gains "file: repo-relative, as in the diff header without a/ b/".
`inside(path)` is `touches.clashes([path], touches, hot=())`: same path, or under a directory entry
with a trailing `/`. Hot-path globs are **not** used (G11): `*/migrations/*` would make a finding in
another app's migration "inside". `severity` and `note` are never read. Mixed findings are
`ticket-fault`: the out-of-scope ones cannot be fixed by a retry under the current ticket.

`reviewer-fault` handling (G10): `review error:` (no verdict, `error` set) stays `_GATES_ONLY`,
resumable 2. A block whose only findings are markers: with work in the tree (`-:0 … no valid JSON
verdict`) → resumable 2, only the gates re-run; `empty diff against base` → nothing to resume,
RESTART_HINT. The worker retry loop is skipped for marker-only blocks: telling the worker to fix
the reviewer is wasted.

Triage is computed and stored **whenever `verdict == "block"`**, before the task-budget check (G9).
When the cap wins, the block reason stays `cap: task cost …` but the `gate:` and `triage:` comments
and the ledger findings are written, so the owner sees the findings that exist.

## What is stored
Ledger `tasks` gains, by migration:
- `findings TEXT` — JSON list of the final blocking findings of the last block (normalised paths).
  Not reset by `upsert_claim`; overwritten at the next block; cleared when the task is done.
- `triage TEXT` — the class of the last block.
- `auto_requeues INTEGER NOT NULL DEFAULT 0` — automatic requeues since the last human decision.
- `auto_requeued INTEGER NOT NULL DEFAULT 0` — set by the pipeline's own requeue, cleared at claim.
  It is how the claim path tells the pipeline's move from everyone else's (G1, G2): a blocked row in
  Ready with the flag set keeps the counter; without it (owner's r or drag, planner's ✅ move) the
  counter is reset to 0. The planner's integration delta is amended to match: a ✅ is a human
  decision and resets the counter.
- `requeue_pending INTEGER NOT NULL DEFAULT 0` — set before the automatic move, cleared after (G3).

Identical findings: two sets are equal when the multiset of `(file, normalised note)` matches, where
normalised = lowercase, whitespace collapsed, line numbers removed. A superset is not identical.

Multi-node (G5): the ledger is per node. When a node claims a task and has no local findings for it
(a fresh row, or a row without findings) it parses the task's `triage:` comment **before** deleting it
and seeds `findings`, `triage` and `auto_requeues` from it. The comment therefore carries
`auto-requeues: k/max`. Node B continues where node A stopped.

## The automatic requeue
Only for `worker-fault`, and only when all four hold:
1. `auto_requeues < MAX_AUTO_REQUEUES`.
2. the finding set differs from `findings` stored by the task's previous block — including after a
   human r (G16): identical findings after a human retry are exactly when a retry is wasted.
3. `lifetime_cost` (which already includes this attempt, G15) + this attempt's cost again
   ≤ `TASK_LIFETIME_CAP_USD`: the next attempt is assumed to cost what this one did.
4. dispatching is not paused and the daily cap is not hit (checked again at claim, as for any task).

Order of writes on a review block:
1. `gate: review blocking` + findings (unchanged, for the README status table).
2. `triage: …` (new).
3. `blocked: gate: review blocking …` + move to Blocked (as today).
4. If requeueing: `requeue_pending=1`, `auto_requeues = auto_requeues + 1` as one SQL statement
   (G4), `auto_requeued=1`; re-read the board and **skip when the card is no longer in Blocked**
   (the owner pressed r in the window, G4); move to Ready; `requeue: automatic k/N` comment;
   `requeue_pending=0`.
5. Slack post, written after the move so it reports what happened (G3).
At startup (`reap_orphans`) a row with `requeue_pending=1` is finished: card still in Blocked → move
and comment; otherwise clear the flag.

The claim path for a blocked row: post the new `dispatched:` comment **first**, then delete the
pipeline's older comments (id below the new claim) (G6): `dispatched:`, `gate:`, `triage:`,
`blocked:`, `requeue:`, `waiting:`, `pr:`, `cap:` and `closed without merge` (G17, G18). Deleting
first would let another node's `_claimable` see a clean task and race for it. `retry_task` keeps
today's order: a human intends any node to take it.

The worker prompt of an attempt that follows a review block gains:
```
## Previous attempt
The review gate blocked the last attempt. Those findings must not recur:
- [severity] file:line — note
```
When any guard fails the class stays `worker-fault` but the post says why no retry happens.

## The Slack post
One message, `post_for_task`, replacing today's `task_blocked` text for review blocks:
```
:no_entry: Task 859 *blocked by the review gate* (task-859-engagement-…)
*Class:* ticket-fault — 1 of 1 findings is outside the ticket's Touches line
*Findings:*
- [important] backend/app/compliance/api/views.py:256 — Identical buggy get_or_create …
*Spent:* $3.80 this attempt ($3.80 over the task's life, cap $20.00)
*Next:* the planner will post a proposed amendment in this thread; ✅ *that* post re-queues the card.
<link>
```
Next-step wording (G13): "the planner will post…" only when the task has a planner thread (Source
line with `investigation <iid> · ticket <key>`); otherwise "no planner ticket: amend the description
by hand, then drag the card to Ready (or r)". `worker-fault` with a retry: "retrying automatically
(1/1) with the findings in the brief" (posted after the move succeeded). `worker-fault` without:
"no automatic retry: <guard>. Drag the card back to Ready (or r) after a look." `reviewer-fault`:
the review-error or restart step per G10. `unclassified`: "the ticket has no Touches line, so the
block cannot be classified; " + RESTART_HINT. Findings capped at `TRIAGE_SLACK_FINDINGS` (8) lines,
then "and N more on the card".

## The `triage:` comment
```
<p>triage: ticket-fault
attempt-cost: 3.80 lifetime: 3.80 auto-requeues: 0/1
- [important] backend/app/compliance/api/views.py:256 — Identical buggy get_or_create …</p>
```
First line `triage: <class>`, second line three `key: value` pairs, then one finding per line in the
`gate:` format. Notes are collapsed to one line, HTML-escaped, and a missing file or line is written
`-:0` (G12). Readers strip HTML, split on newlines, and treat a line not starting with `- [` as
metadata. The format is fixed in the integration spec (planner repo).

## Dashboard
A row with `auto_requeued=1` whose card is in Ready shows phase "queued: automatic retry k/N", not
"blocked - needs a decision" (G14). The task page shows class, findings and the counter.

## Settings
`MAX_AUTO_REQUEUES` int 0..5 default 1; `TASK_LIFETIME_CAP_USD` float default 20.0;
`MAX_REVIEW_RETRIES` int 0..3 (already hot, now editable). Cross-check
`TASK_CAP_USD <= TASK_LIFETIME_CAP_USD`. `TRIAGE_SLACK_FINDINGS` is `.env` only.

## Why not resume the session
The blocked worktree still holds the partial fix. Resuming would save a few dollars when the ticket
was amended. But the session has already been told these findings once and failed, and a stale
worktree against a moved release branch is a new failure mode. Fresh attempt with the findings in
the brief is the safe v1; the ledger now has what a later change needs to make the resume decision.
