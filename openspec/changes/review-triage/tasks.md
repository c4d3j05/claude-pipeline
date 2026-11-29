# Tasks: review triage

## 1. Ledger
- [ ] 1.1 `dispatcher/db.py`: migration adds `findings TEXT`, `triage TEXT`, `auto_requeues INTEGER NOT NULL DEFAULT 0`; `upsert_claim` leaves all three alone; `set_findings`, `findings`, `bump_auto_requeues`, `reset_auto_requeues`; cleared on done
- [ ] 1.2 `dispatcher/dashboard.py` `retry_task` and the human Blocked → Ready detection in `daemon.ready_tasks` reset `auto_requeues`

## 2. Triage
- [ ] 2.1 New `dispatcher/triage.py`: `classify(findings, touches, hot_paths) -> Triage(cls, inside, outside, own)`, `same_findings(a, b)`, `comment_text(...)`, `parse_comment(text)` (the reader planner will mirror)
- [ ] 2.2 `dispatcher/daemon.py` review loop: on the final block compute the class, store findings and class, post `gate:` then `triage:` then `blocked:`; `_block` takes the class for the Slack text
- [ ] 2.3 Automatic requeue: the four guards from design.md, `requeue: automatic k/N` comment, move to Ready, `auto_requeues += 1`; a guard failure is named in the Slack post
- [ ] 2.4 Re-claim of a blocked row deletes the pipeline's own comments (`_PIPELINE_PREFIXES` + `triage:`, `requeue:`) before posting the claim; `retry_task` keeps doing it too
- [ ] 2.5 `dispatcher/prompt.py`: `## Previous attempt` section when the ledger holds findings for the task

## 3. Slack and card
- [ ] 3.1 `dispatcher/notify.py`: `task_blocked_review(task_id, cls, reason_line, findings, cost, lifetime, lifetime_cap, next_step, link)`; findings capped at `TRIAGE_SLACK_FINDINGS`; other blocks keep `task_blocked`
- [ ] 3.2 `dispatcher/detail.py` and the web task page show class, findings and `auto-requeues k/N`

## 4. Settings
- [ ] 4.1 `dispatcher/config.py`: `max_auto_requeues` (default 1), `task_lifetime_cap_usd` (default 20.0), `triage_slack_findings` (default 8); the first two and `max_review_retries` in `HOT_KEYS`
- [ ] 4.2 `dispatcher/web/settings.py`: register `MAX_REVIEW_RETRIES` (0..3), `MAX_AUTO_REQUEUES` (0..5), `TASK_LIFETIME_CAP_USD`; cross-check `TASK_CAP_USD <= TASK_LIFETIME_CAP_USD`
- [ ] 4.3 `.env.example` and `README.md` (status write-back table gains `triage:` and `requeue:`; Slack section shows the new post; settings table)

## 5. Tests
- [ ] 5.1 `tests/test_triage.py`: four classes, mixed → ticket-fault, hot path inside, directory entry, no Touches, `file: "-"` only, severity ignored, `same_findings` ignores line numbers and case
- [ ] 5.2 Daemon tests: auto requeue happens once; second identical block does not requeue; lifetime cap blocks the requeue; human r resets the counter; comments deleted on re-claim; `## Previous attempt` in the next prompt
- [ ] 5.3 Settings tests: new keys editable, cross-check refuses `TASK_CAP_USD > TASK_LIFETIME_CAP_USD`
- [ ] 5.4 `uv run pytest`, `ruff check` green; `repowise risk main..HEAD`

## 6. Owner
- [ ] 6.1 Deploy with planner `ticket-amendment` or before it: the `triage:` comment is harmless unread. Restart `claude-pipeline-dispatcher` and `claude-pipeline-web`
- [ ] 6.2 Set `MAX_AUTO_REQUEUES` and `TASK_LIFETIME_CAP_USD` on the settings page if the defaults do not suit
