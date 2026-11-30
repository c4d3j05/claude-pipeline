# Proposal

## Why

On 2026-11-29 the owner decided (planner integration spec, D21) that planner writes a `### Verification`
section on every bug ticket: the finding's steps and expected result verbatim, a `Data state:` sentence on
rows created before the fix, and the previous attempt when a fix did not hold. The reason is R-4: task
859's fix was complete, but nobody had written down that pre-fix rows keep the old behaviour and that
verification needs a fresh record. The worker and the reviewer are two of the three readers of that
sentence, and they read it from the description.

This change records what the pipeline does with the section, which is nothing new, and documents it
where ticket authors look (`AUTHORING.md`). No code changes.

repowise findings (alias `pipeline`, index at a9732cb):
- `get_context(dispatcher/prompt.py)`: health 8.03, 11 dependents, one fix in 6 months
  (`REVIEW_INSTRUCTION`, 2026-11-29). `acceptance_criteria` (:42-68) is called by `worker_prompt` (:98)
  and `pr.build_body` (`dispatcher/pr.py:48`) and tested at `tests/test_pipeline.py:28-73,209-226`.
- `get_why(dispatcher/prompt.py)`: no decision record; the docstring and commits 7a807b93 ("stop at the
  next heading or a Source line", 2026-11-11) and 3cf6d0f7 ("stop at ticket trailer lines",
  2026-11-28) give the rule: the checklist starts at the Definition of Done heading and ends at the next
  heading, a trailer line or a short colon line. A section placed **before** the heading is never read.
- `worker_prompt` (:93-111) gives the worker `_strip_html(description)` whole, then the checklist copied
  verbatim; `review_prompt` (:149-173) gives the reviewer the task description as `spec`. Both already
  receive any section planner adds; nothing selects sections.
- `get_health(dispatcher/prompt.py)`: 8.03, `acceptance_criteria` has 13 paths (medium). Untouched.
- `get_risk(changed_files=[AUTHORING.md])`: reach localized, no tests, no downstream file.

## What Changes

- `AUTHORING.md` "Ticket structure" and the task template name the optional **Verification** section
  (planner writes it on bug tickets), where it sits (before Definition of Done) and that its bullets are
  context for the worker and the reviewer, not acceptance criteria.
- A new spec `ticket-description` records the description contract as the pipeline reads it: the whole
  stripped description reaches the worker and the reviewer; acceptance criteria are the Definition of
  Done bullets, bounded as the code bounds them; the Verification section and the fixed planner items
  are passed through unchanged.
- `tests/test_pipeline.py` gains one fixture with a Verification section asserting that
  `acceptance_criteria` returns the Definition of Done items only. This is the only test, and it asserts
  current behaviour; it is listed so the contract has a measured test.

## Impact

`get_risk(targets=[dispatcher/prompt.py, AUTHORING.md])`: `prompt.py` is high-coupling (11 dependents)
and is not edited; `AUTHORING.md` has one commit (2026-09-27) and no dependents.

Affected repos:
- **pipeline**: this change (docs, spec, one test of existing behaviour).
- **planner**: linked change `verification-section` writes the section and the fixed Definition-of-Done
  items; owns the integration spec (MODIFIED "Description layout", "Section names"; ADDED "Verification
  section", "Fixed Definition-of-Done items").
- **explorer**: linked change `recheck-evidence` reads the section and skips the fixed items when judging
  a recheck.
