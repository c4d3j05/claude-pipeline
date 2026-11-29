# Tasks: review triage

## 1. Ledger
- [x] 1.1 `dispatcher/db.py`: migration adds `findings TEXT`, `triage TEXT`, `auto_requeues INTEGER NOT NULL DEFAULT 0`, `auto_requeued INTEGER NOT NULL DEFAULT 0`, `requeue_pending INTEGER NOT NULL DEFAULT 0`; `upsert_claim` leaves them alone; `set_findings`, `findings`, `begin_auto_requeue` (one statement: pending=1, counter+1, marker=1), `end_auto_requeue`, `consume_auto_marker` (returns whether it was set, clears it, resets the counter when it was not); cleared on done
- [x] 1.2 `dispatcher/dashboard.py`: `_PIPELINE_PREFIXES` gains `triage:`, `requeue:`, `waiting:`, `closed without merge`; `retry_task` unchanged otherwise (the claim path resets the counter)

## 2. Triage
- [x] 2.1 New `dispatcher/triage.py`: `normalise_path(file, worktree)`, `is_path`, `classify(findings, touches) -> Triage(cls, inside, outside, markers)` (no hot paths), `same_findings(a, b)`, `comment_text(cls, cost, lifetime, k, max, findings)` (escaped, one line per finding, `-:0`), `parse_comment(text)`, `next_step(cls, guard, has_planner_thread)`
- [x] 2.2 `dispatcher/daemon.py` review loop: on `verdict == "block"` compute and store triage before the budget check; marker-only findings skip the worker retry; final block writes `gate:`, `triage:`, `blocked:`; `_block` resumability per design (markers with work → 2)
- [x] 2.3 Automatic requeue after `_block`: four guards, `begin_auto_requeue`, board re-read (skip if not in Blocked), move, `requeue:` comment, `end_auto_requeue`, then the Slack post; `reap_orphans` finishes `requeue_pending` rows
- [x] 2.4 Claim of a blocked row: post `dispatched:` first, seed findings/class/counter from `triage:` when the ledger has none, then delete older pipeline comments; `consume_auto_marker`
- [x] 2.5 `dispatcher/prompt.py`: `## Previous attempt` section; `REVIEW_INSTRUCTION` asks for repo-relative file paths

## 3. Slack and card
- [x] 3.1 `dispatcher/notify.py`: `task_blocked_review(...)` with class, reason line, capped findings, spend vs lifetime cap, next step; `has_thread(task_id)`; other blocks keep `task_blocked`
- [x] 3.2 `dispatcher/detail.py`, `dispatcher/dashboard.py` phase: "queued: automatic retry k/N" when `auto_requeued` and the card is in Ready; task page shows class, findings, counter

## 4. Settings and docs
- [x] 4.1 `dispatcher/config.py`: `max_auto_requeues` (1), `task_lifetime_cap_usd` (20.0), `triage_slack_findings` (8); the first two in `HOT_KEYS`
- [x] 4.2 `dispatcher/web/settings.py`: `MAX_REVIEW_RETRIES` (0..3), `MAX_AUTO_REQUEUES` (0..5), `TASK_LIFETIME_CAP_USD`; cross-check `("TASK_CAP_USD", "TASK_LIFETIME_CAP_USD")`
- [x] 4.3 `.env.example`; `README.md` status write-back table gains `triage:` and `requeue:`, the Slack section shows the new post, the settings table the new keys

## 5. Tests
- [x] 5.1 `tests/test_triage.py`: four classes, mixed, directory entry, `b/` and absolute paths, hot path in another app is outside, no Touches, markers only, empty findings, severity ignored, `same_findings` ignores line numbers and case, superset differs, comment round-trip with `<`, `&` and multi-line notes
- [x] 5.2 Daemon tests: cap and block together still write triage; auto requeue once; identical findings stop, also after a human r; lifetime cap stops; planner/human move resets the counter, own move keeps it; owner's r in the window skips the move; restart finishes a pending requeue; claim posts before deleting; node B seeds from the comment
- [x] 5.3 Settings tests: new keys editable and hot; cross-check refuses `TASK_CAP_USD > TASK_LIFETIME_CAP_USD`
- [x] 5.4 `uv run pytest`, `ruff check` green; `repowise risk main..HEAD` and `repowise impacted-tests main..HEAD` reported

## 6. Owner
- [ ] 6.1 Deploy before planner `ticket-amendment`: the `triage:` comment is harmless unread. Restart `claude-pipeline-dispatcher` and `claude-pipeline-web` on every node
- [ ] 6.2 Set `MAX_AUTO_REQUEUES` and `TASK_LIFETIME_CAP_USD` on the settings page if the defaults do not suit

## 7. Known gaps after the cold review of the build (2026-11-29)
- [ ] 7.1 Re-claim of a blocked row deletes a foreign `dispatched:` below the new claim. Wanted after a node rename or a human requeue; wrong in the one-second window where another node claimed fresh while this node still held a blocked row (the had-row path skips the claim race). Fix candidate: run `_claimable` for blocked rows when a foreign claim is present and withdraw on loss. Narrow; left for a follow-up change
- [ ] 7.2 The `blocked:` comment names the planned retry before the move; when the board is unreadable or the owner moved the card, the Slack post is right and the card text is stale. Append a second line on skip
- [ ] 7.3 `normalise_path` strips a real top-level `a/` or `b/` directory. No such directory in kauby; guard when a Touches entry starts with `a/` or `b/`
