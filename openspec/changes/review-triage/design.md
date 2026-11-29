# Design: review triage

## Classification is a file comparison, nothing else
```
touches  = touches.parse(description)            # [] when no Touches line
own      = [f for f in findings if f.file in ("-", "", None)]   # reviewer self-findings
real     = [f for f in findings if f not in own]
if not real and own:            class = reviewer-fault
elif not touches:               class = unclassified
elif all(inside(f.file)):       class = worker-fault
else:                           class = ticket-fault
```
`inside(path)` is `touches.clashes([path], touches, HOT_PATHS)`: same path, or under a directory entry
with a trailing `/`. Hot-path globs are included on purpose: a finding in a hot path the ticket
already touches is the worker's to fix. `severity` and `note` are never read. Mixed findings are
`ticket-fault`: the out-of-scope ones cannot be fixed by a retry under the current ticket, so a retry
is wasted.

`reviewer-fault` is today's "review error" when `error` is set, and a block with only an
`empty diff` finding otherwise. Both keep their current handling (resumable 2 / RESTART_HINT); the
only addition is the Slack wording and the `triage:` comment.

## What is stored
Ledger `tasks` gains, by migration:
- `findings TEXT` — JSON list of the final blocking findings of the last attempt. Written at block
  time, read at the next claim for the identical-finding rule and the worker prompt. Not reset by
  `upsert_claim`; overwritten at the next block; cleared when the task is done.
- `triage TEXT` — the class of the last block.
- `auto_requeues INTEGER NOT NULL DEFAULT 0` — automatic requeues since the last human decision.
  `retry_task` (dashboard r, TUI r) sets it to 0. A human drag Blocked → Ready is detected as today
  (blocked row in Ready, no auto marker) and also resets it. An automatic requeue increments it.

Identical findings: two sets are equal when the multiset of `(file, normalised note)` matches, where
normalised = lowercase, whitespace collapsed, line numbers removed. Line numbers move between
attempts; notes rarely do.

## The automatic requeue
Only for `worker-fault`, and only when all four hold:
1. `auto_requeues < MAX_AUTO_REQUEUES`.
2. the finding set differs from `findings` stored by the previous block of this task.
3. `lifetime_cost + cost_usd(this attempt) <= TASK_LIFETIME_CAP_USD` (the next attempt is assumed to
   cost what this one did).
4. dispatching is not paused and the daily cap is not hit (checked again at claim, as for any task).

Then: `_block` as today (comments, Slack, Blocked), `auto_requeues += 1`, and the card is moved to
Ready by the dispatcher itself with a `requeue: automatic k/N` comment. The next tick claims it as a
blocked row in Ready. The claim path deletes the pipeline's old comments (`dispatched:`, `gate:`,
`triage:`, `blocked:`, `requeue:`, `pr:`, `cap:`) exactly as `retry_task` does, then posts the claim.

The worker prompt of an attempt that follows a review block gains a section:
```
## Previous attempt
The review gate blocked the last attempt. Those findings must not recur:
- [severity] file:line — note
```
This applies to every attempt after a review block, automatic or human, since the findings are now
in the ledger. A ticket amended by the planner therefore starts fresh with both the new scope and
the reviewer's words.

When any of 1–3 fails the class stays `worker-fault` but the post says why no retry happens
("same findings as the last attempt", "lifetime cap", "auto-requeues used up") and the card waits
for the owner.

## The Slack post
One message, `post_for_task`, replacing today's `task_blocked` text for review blocks:
```
:no_entry: Task 859 *blocked by the review gate* (task-859-engagement-…)
*Class:* ticket-fault — 1 of 1 findings is outside the ticket's Touches line
*Findings:*
- [important] backend/app/compliance/api/views.py:256 — Identical buggy get_or_create …
*Spent:* $3.80 this attempt ($3.80 over the task's life, cap $20.00)
*Next:* the planner will propose an amendment to the ticket in this thread; ✅ there re-queues it.
<link>
```
`worker-fault` with a retry: `*Next:* retrying automatically (1/1) with the findings in the brief.`
`worker-fault` without: `*Next:* no automatic retry: <reason>. Drag the card back to Ready (or r)
after a look.` `reviewer-fault`: today's "review error" next step. `unclassified`: `*Next:* the
ticket has no Touches line, so the block cannot be classified; …RESTART_HINT`. Findings are capped at
`TRIAGE_SLACK_FINDINGS` (8) lines, then "and N more on the card".

## The `triage:` comment
```
<p>triage: ticket-fault
attempt-cost: 3.80 lifetime: 3.80 auto-requeues: 0/1
- [important] backend/app/compliance/api/views.py:256 — Identical buggy get_or_create …</p>
```
First line `triage: <class>`, second line three `key: value` pairs, then the findings in the `gate:`
format. Readers strip HTML and split on newlines; a line that is not a finding (does not start with
`- [`) is metadata. The format is fixed in the integration spec (planner repo).

## Order of writes on a review block
1. `gate: review blocking` + findings (unchanged, for the README status table).
2. `triage: …` (new).
3. `blocked: gate: review blocking …` (unchanged).
4. Slack post (new text).
5. If automatic requeue: `requeue: automatic k/N`, move to Ready.

## Settings
`MAX_AUTO_REQUEUES` int 0..5 default 1; `TASK_LIFETIME_CAP_USD` float default 20.0;
`MAX_REVIEW_RETRIES` int 0..3 (already a config key, now editable). All hot. Cross-checks:
`TASK_CAP_USD <= TASK_LIFETIME_CAP_USD`. `TRIAGE_SLACK_FINDINGS` is `.env` only.

## Why not resume the session
The blocked worktree still holds the partial fix. Resuming would save a few dollars when the ticket
was amended. But the resume path exists only for caps and gate-only blocks, the session has already
been told these findings once and failed, and a stale worktree against a moved release branch is a
new failure mode. Fresh attempt with the findings in the brief is the safe v1; the ledger now has
what a later change needs to make the resume decision.
