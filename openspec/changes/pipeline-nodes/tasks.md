Each task ends with `uv run pytest` and `uv run ruff check dispatcher tests` green.

- [x] 1 `dispatcher/nodes.py` and config (design 1, 2). Tests: helpers and config.
- [x] 2 Atomic claim and release owner in the daemon; worker role skips the passes and non-release tickets (design 3). Tests: claim race, release owner, worker role.
- [x] 3 CLI `release-owner`, `node`/`role` in status and `/api/pipeline.json` (design 4).
- [x] 4 Dashboard nodes reader, Node column, totals (design 5). Tests: dashboard.
- [x] 5 Install and docs (design 6).
- [ ] 6 (owner) Second VM: install, `PIPELINE_ROLE=worker`, nightly timer enabled (the worker runs the nightly too); coordinator `.env`: `DASHBOARD_NODES`; restart both.
- [x] 7 Follow-ups: `release-claim` CLI; worker skips a tracker-less release; release-branch sync retries a push race; worker runs the nightly (Slack prefix); release owner confirmed by a second read.
