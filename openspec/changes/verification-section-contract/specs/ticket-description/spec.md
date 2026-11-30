# ticket-description Specification

## Purpose
What the pipeline reads from a task description, and what it passes through untouched. planner's
integration spec owns the description contract (`../planner/openspec/specs/integration/`, "Description
layout", "Section names", "Verification section", "Fixed Definition-of-Done items"); this spec records
the pipeline's side of it.

## ADDED Requirements

### Requirement: The whole description reaches the worker and the reviewer
The pipeline SHALL give the worker the task's description with HTML stripped, whole, followed by the
acceptance checklist copied verbatim, and SHALL give the reviewer the task's title and description as the
spec to judge the diff against. It SHALL not select or drop sections.

#### Scenario: Verification section present
- **WHEN** a planner bug ticket has a `### Verification` section with `Steps:`, `Expected:`,
  `Data state:` and `Previous attempt:` bullets before its Definition of Done
- **THEN** the worker's brief and the reviewer's spec both contain those bullets

### Requirement: Acceptance criteria are the Definition of Done bullets
The pipeline SHALL take acceptance criteria from the `Definition of Done` (or `Acceptance criteria`)
heading to the next heading, a `Source:` line, an unbulleted `Key: value` trailer line or a short line
ending in a colon. A section before that heading SHALL never contribute a criterion. The fixed items
planner writes at the end of the checklist SHALL be criteria like any other.

#### Scenario: Verification is not a criterion
- **WHEN** `acceptance_criteria` reads a description whose `### Verification` section precedes
  `### Definition of Done` with items `one` and `two`
- **THEN** it returns `["one", "two"]`

#### Scenario: Fixed items
- **WHEN** the checklist ends with planner's four fixed items
- **THEN** all four are in the worker's checklist and the reviewer may block on any of them
