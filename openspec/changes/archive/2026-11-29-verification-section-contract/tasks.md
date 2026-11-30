# Tasks: verification section contract

## 1. Docs and spec
- [x] 1.1 `AUTHORING.md`: "Ticket structure" and the template name the Verification section, its place
      and that it is not a criterion (done in this change)
- [x] 1.2 `tests/test_pipeline.py`: a planner description with `### Verification` (Steps, Expected,
      Data state, Previous attempt) before `### Definition of Done`; `acceptance_criteria` returns the
      Definition of Done items only, and `worker_prompt` contains the Data state sentence
- [x] 1.3 `uv run pytest`, `uv run ruff check dispatcher tests` green

## 2. Before archiving
- [x] 2.1 `repowise risk main..HEAD` and `repowise impacted-tests main..HEAD` reported (2026-11-29).
      Merged change (`a9732cb..main`, PR #51): risk 67th percentile of recent commits by diff size,
      +146/-0 lines, 6 files, 4 dirs, 3 subsystems, entropy 2.26, diff-size score 8.1/10; bug-fix record:
      `tests/test_pipeline.py` (29 lines, 1.0 recency-weighted prior fix). impacted-tests: no recorded
      test covers the changed lines directly; inferred candidate `tests/test_pipeline.py` (changed-test);
      `AUTHORING.md` and the four change files have no per-test coverage, run the full suite.
      Archive branch (`main..HEAD`, this commit): risk 34th percentile, no bug-fix history in the files it
      touches, +39/-2 lines, 5 files, 3 dirs, 1 subsystem, entropy 0.66, diff-size score 5.9/10.
      impacted-tests: no recorded test covers the changed lines; the 9 changed paths (archive move and
      `openspec/specs/ticket-description/spec.md`) have no per-test coverage, run the full suite.
      Full suite and `uv run ruff check dispatcher tests` green.
- [x] 2.2 planner's integration spec carries D21 and the "Verification section" requirement (planner
      change `verification-section`); explorer `recheck-evidence` present (checked 2026-11-29: planner's
      active change `verification-section` has `### Requirement: Verification section` and D21 in its
      integration delta, `planner/openspec/changes/verification-section/specs/integration/spec.md`;
      explorer's active change `recheck-evidence` is present with proposal, design, specs and tasks)
