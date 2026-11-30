# Tasks: verification section contract

## 1. Docs and spec
- [x] 1.1 `AUTHORING.md`: "Ticket structure" and the template name the Verification section, its place
      and that it is not a criterion (done in this change)
- [x] 1.2 `tests/test_pipeline.py`: a planner description with `### Verification` (Steps, Expected,
      Data state, Previous attempt) before `### Definition of Done`; `acceptance_criteria` returns the
      Definition of Done items only, and `worker_prompt` contains the Data state sentence
- [x] 1.3 `uv run pytest`, `uv run ruff check dispatcher tests` green

## 2. Before archiving
- [ ] 2.1 `repowise risk main..HEAD` and `repowise impacted-tests main..HEAD` reported
- [ ] 2.2 planner's integration spec carries D21 and the "Verification section" requirement (planner
      change `verification-section`); explorer `recheck-evidence` present
