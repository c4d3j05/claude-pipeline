## ADDED Requirements

### Requirement: Triage on the task page
The task detail SHALL show the class of the last review block, its findings, and
`auto-requeues k/N`, when the ledger holds them.

#### Scenario: Blocked task opened
- **WHEN** the owner opens a task blocked `ticket-fault`
- **THEN** the page shows the class, the finding lines and `auto-requeues 0/1`
