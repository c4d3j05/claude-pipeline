# Review triage: say what the reviewer found, retry only when a retry can help

## Why
On 2026-11-28 task 859 (R-4, occurrence period) failed the review gate twice and went to Blocked.
The Slack post said `gate: review blocking`, `$3.80`, "drag the card back to Ready". The findings
were only in a Vikunja comment. Reading them by hand showed the block was a *ticket* defect: the
reviewer demanded a fix in `backend/app/compliance/api/views.py`, and the ticket's Fault placement
said "RunInstantiationService.instantiate only", so the worker rightly left the view alone. A retry
from scratch would have failed the same way for another four dollars. The owner had to read the
comment, verify the finding against the repo, amend the ticket and press r. That is the babysitting
this change removes.

Today (facts from the code, 2026-11-28):
- One in-session review retry (`MAX_REVIEW_RETRIES=1`), then `_block("gate: review blocking")`,
  resumable 0 (`dispatcher/daemon.py:938-967`, `:1227-1247`).
- Findings are not persisted: they live in the final `gate:` comment, which `retry_task` deletes on
  requeue (`dispatcher/dashboard.py:25,165-183`). Nothing can tell that a new attempt hit the same
  finding.
- No attempt counter; `upsert_claim` resets per-attempt fields, keeps `lifetime_cost`
  (`dispatcher/db.py:114-129,178-194`). `_over_task_budget` is per attempt (`daemon.py:618-623`).
- `task_blocked` carries reason, spend and a generic next step, never the findings
  (`dispatcher/notify.py:103-114`).
- Touches is parsed and matched for conflicts (`dispatcher/touches.py`) but never compared with the
  reviewer's files. No module parses Fault placement or Out of scope.
- The reviewer marks its own problems with `file: "-", line: 0` (empty diff, no verdict, truncated
  diff) (`dispatcher/review.py:114-167`). Severity is free text.

## What changes
- **Triage** on every review block: each finding is placed against the ticket's Touches line with
  the same matching rule the conflict check uses. All findings inside Touches → `worker-fault`.
  Any finding outside Touches → `ticket-fault`. Only reviewer self-findings (`file: "-"`) →
  `reviewer-fault`. No Touches line → `unclassified`. Severity plays no part.
- **One Slack post** in the task's planner thread (webhook fallback as today) that says the class,
  why in one sentence, the findings verbatim (capped), spend against the task and lifetime caps,
  and what happens next: retrying automatically (n/N), waiting for the planner's amendment, or
  waiting for the owner.
- **Automatic requeue for `worker-fault` only**, from scratch, with the previous findings carried
  into the worker prompt. Guardrails, all deterministic: `MAX_AUTO_REQUEUES` (default 1) per
  ticket, reset to 0 by a human requeue; never when the finding set equals the previous attempt's;
  never when `lifetime_cost + cost of the blocked attempt > TASK_LIFETIME_CAP_USD` (default 20);
  the daily cap applies as for any claim.
- **Findings persisted** in the ledger (`findings` JSON, `triage`, `auto_requeues`, plus two
  markers for the pipeline's own moves) so the identical-finding rule and the dashboard work across
  attempts, and seeded from the `triage:` comment when another node claims the task.
- **A `triage:` comment** on the task, in a documented format, after the `gate:` comment and before
  `blocked:`. It is the bus the planner reads for `ticket-fault` (planner change
  `ticket-amendment`). It is deleted with the other pipeline comments on requeue.
- **Stale comments are deleted on any re-claim** of a blocked row, after the new claim is posted
  (so other nodes never see a clean task), so a requeue by the planner's bot leaves the card as
  clean as the dashboard's r.
- **Cold review 2026-11-29**: eighteen gaps found against the code and folded into design.md
  (counter bookkeeping, restart and r-in-the-window races, per-node ledger, claim race, path
  prefixes, zero findings, cap-plus-block, hot-path false positives, comment escaping, Slack
  wording for hand-written tickets, dashboard phase, explorer's `closed without merge` rule).
- **Settings page**: `MAX_REVIEW_RETRIES`, `MAX_AUTO_REQUEUES`, `TASK_LIFETIME_CAP_USD` become
  editable, hot-reloaded, with the cross-check `TASK_CAP_USD <= TASK_LIFETIME_CAP_USD`.
- The card detail shows the class, the findings and `auto-requeues k/N`.

Not in this change: resuming the blocked session instead of a fresh attempt (cheaper, but the
in-session retry already failed on these findings; revisit once the fresh-attempt success rate is
known); reading Fault placement or Out of scope text (not machine-checkable; Touches is the
contract); drafting the amendment (planner's job).

## Impact
repowise `get_risk` / `get_health` (index at 6b72f33, health at bb93c5d, 2026-11-28):
- `dispatcher/daemon.py` — health 1.0, churn hotspot top 1%, 3 fixes in 6 months, 6 dependents,
  `run_pipeline` has 48 independent paths (critical). This change adds one call in the review loop,
  one in `_block`, one in the re-claim path. The classification, the comment text and the guards
  live in a new `dispatcher/triage.py` so `run_pipeline` grows by lines, not by branches.
  **Open question for the owner: refactor `run_pipeline` first, or build on top?** The proposal
  builds on top; a split of the review loop into `_review_gate()` is a reasonable 1.0 task if the
  owner prefers refactor-first.
- `dispatcher/db.py` — health 8.85, 15 dependents, `_migrate` is the fix magnet: three columns, one
  migration step, covered by the existing migration tests.
- `dispatcher/config.py` — health 6.0, 19 dependents, churn hotspot: three fields, three HOT_KEYS.
- `dispatcher/notify.py` — health 9.8, 6 dependents: one new method, `task_blocked` untouched.
- `dispatcher/dashboard.py` — health 7.0, 53% coverage: `retry_task` gains one ledger call; the
  comment-deletion list moves to a shared constant used by the claim path too.
- `dispatcher/touches.py` — health 8.9, 100% coverage: reused unchanged (`parse`, `clashes`).
- `dispatcher/web/settings.py` — health 7.6: three `_p` rows and one cross-check pair.
- `dispatcher/prompt.py` — health 9.1: one optional section.
- Also `dispatcher/detail.py`, `.env.example`, `README.md`.
- Repos: pipeline (this change), planner (`ticket-amendment`: reads `triage:`, amends, requeues;
  integration spec deltas live there). Explorer: unaffected; a Blocked → Ready move is already a
  retry for its finding links.
