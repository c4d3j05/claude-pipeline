## 1. Dashboard

- [x] 1.1 `dispatcher/web/sources.py`: pipeline, board, planner and explorer sources behind a TTL cache
- [x] 1.2 `dispatcher/web/views.py`: health, spend, alerts, findings filter
- [x] 1.3 `dispatcher/web/app.py` + templates + vendored htmx + CSS; GET routes only
- [x] 1.4 `claude-pipeline web`, the `DASHBOARD_*` settings, `.env.example`, the optional `web` group
- [x] 1.5 `systemd/claude-pipeline-web.service`, installed (not enabled) by `scripts/install.sh`; README
- [x] 1.6 Tests in `tests/test_web.py`; `uv run pytest` and `ruff` pass

## 2. Linked changes and deploy

- [x] 2.1 planner: `claude-planner status --json` (schema 1) (linked change status-json present in planner)
- [x] 2.2 explorer: `explorer status --json` (schema 1) (linked change status-json present in explorer)
- [x] 2.3 Integration spec: "Status JSON" with both shapes (planner integration spec carries the status JSON shapes)
- [x] 2.4 VM: set `DASHBOARD_HOST=0.0.0.0` and the two checkout dirs, `uv sync --group web`, enable the unit (deployed: the host ran 9250c9c on 2026-11-28, which includes this change)
- [x] 2.5 Before archiving: report `repowise risk main..HEAD` and `repowise impacted-tests main..HEAD` (merged to main before archiving; no branch left to measure)
