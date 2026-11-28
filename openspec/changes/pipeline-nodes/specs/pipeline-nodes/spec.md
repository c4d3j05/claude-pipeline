## ADDED Requirements

### Requirement: Several nodes share the queue
Dispatchers on several machines (nodes) SHALL build tickets from one Vikunja project. A node is named by
`PIPELINE_NODE` and has the role `coordinator` (default; exactly one) or `worker`. A claim SHALL be atomic:
the earliest `dispatched:` comment on a ticket wins and a losing node withdraws.

#### Scenario: Two nodes claim the same ticket
- **WHEN** two nodes post `dispatched:` comments on one Ready ticket within a poll
- **THEN** only the node whose comment is earliest builds it; the other deletes its comment and claims nothing

### Requirement: A release is built by one node
The first node to claim a ticket of release R-n SHALL record itself with a `release-owner: node=<node>`
comment on R-n's tracker ticket, and every other node SHALL skip R-n's tickets while that comment stands.

#### Scenario: Second ticket of an owned release
- **WHEN** a node reads a `release-owner:` comment naming another node on R-n's tracker
- **THEN** it skips every Ready ticket of R-n

#### Scenario: Owner node is gone
- **WHEN** the owner runs `claude-pipeline release-owner R-n --clear`
- **THEN** the next node to claim a ticket of R-n becomes its owner

#### Scenario: Owner comment is confirmed
- **WHEN** a node posts `release-owner:` and wins the first read
- **THEN** it reads again after a pause; a lower id then deletes its comment, and no visible owner comment leaves the owner unknown for the tick

### Requirement: A ticket claim can be released by hand
`claude-pipeline release-claim <task-id> [--clear]` SHALL show or delete the `dispatched:` comments of a ticket.

#### Scenario: Workspace on a dead node
- **WHEN** the operator moves the ticket to Ready and runs `release-claim N --clear`
- **THEN** any node may claim it fresh

### Requirement: Worker role
A worker SHALL run no release pass or tag pass, SHALL run the nightly for its own workspaces, and SHALL claim
no ticket without a `Release:` line nor of a release that has no tracker ticket.

#### Scenario: Nightly on a worker
- **WHEN** the nightly runs on a worker, or on any node when several exist
- **THEN** its Slack summary is prefixed `node <name>: `

#### Scenario: Release without a tracker
- **WHEN** a worker sees a Ready ticket of a release with no tracker ticket
- **THEN** it skips it and the coordinator builds it

#### Scenario: Hotfix on a worker
- **WHEN** a Ready ticket has no `Release:` line and the node is a worker
- **THEN** it is not claimed there; the coordinator claims it

### Requirement: Dashboard shows every node
The coordinator's dashboard SHALL list the tasks and today's spend of each node named in `DASHBOARD_NODES`,
read from that node's `/api/pipeline.json`, with the total.

#### Scenario: A node is unreachable
- **WHEN** a node's `/api/pipeline.json` cannot be read
- **THEN** the Pipeline tab shows that node as unreachable with the error and the other nodes normally
