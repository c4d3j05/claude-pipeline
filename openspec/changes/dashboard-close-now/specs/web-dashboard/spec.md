## ADDED Requirements

### Requirement: Close a lane's batch now
With actions on, the Lanes table SHALL offer **Close now** for a lane that is not in focus, while no
explorer run is in progress, and that has open findings; otherwise the cell SHALL say why not. The
button SHALL run `explorer batch close --lane <lane> --if-idle` and show explorer's answer. The lane
SHALL match `^[a-z][a-z0-9-]{0,39}$` or the action is refused.

#### Scenario: Idle lane
- **WHEN** billing is not in focus, no run is active and it has 3 open findings
- **THEN** Close now is shown and, confirmed, runs the guarded close for billing

#### Scenario: Busy lane
- **WHEN** billing is in focus or a run is in progress
- **THEN** the cell reads "batch in flight" or "run in progress" and no button is shown

### Requirement: Escalation answers accept D
The answer action SHALL pass letters A to D to explorer, which validates the letter against the
question's options; any other letter is refused.

#### Scenario: Mark it fixed from the dashboard
- **WHEN** the owner clicks D on a failed-fixes escalation question
- **THEN** `explorer answer <id> D` runs; E is refused before anything runs
