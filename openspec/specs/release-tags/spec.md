# release-tags Specification

## Purpose
When and how the target repo is tagged: an annotated tag and GitHub Release on the newest commit
explorer marked settled (every finding of the batch resolved or dismissed on UAT), named after the
local date, once per settled batch and across lanes (RELEASE_TAGS, owner decisions 2026-11-24).

## Requirements

### Requirement: Tag on a settled batch
With `RELEASE_TAGS` on, the pipeline SHALL, at most every `TAG_POLL_MIN`, read the commit statuses of
the base branch's first-parent commits since the newest `TAG_PREFIX` tag and tag the newest commit
whose latest `explorer/batch-settled` status is `success`. It SHALL never tag a commit outside the
first-parent history of the base branch, and never move or delete a tag. With `RELEASE_TAGS` off it
SHALL tag nothing.

#### Scenario: B-1 settles
- **WHEN** explorer marks main's commit `8a1f…` `explorer/batch-settled` success, "B-1 settled"
- **THEN** the next pass creates an annotated tag on `8a1f…`

#### Scenario: Nothing settled
- **WHEN** no commit since the last tag has a settled status
- **THEN** the pass creates nothing and posts nothing

### Requirement: Tag name
A tag SHALL be named `<TAG_PREFIX>YYYY.MM.DD` after the host's local date, with `.2`, `.3`… for
further tags the same day.

#### Scenario: Second tag in a day
- **WHEN** `v2026.11.24` already exists on another commit
- **THEN** the new tag is `v2026.11.24.2`

### Requirement: Release notes and announcement
Each tag SHALL get a GitHub Release whose notes name the settled batches and the tagged commit, then
list every first-parent commit since the previous tag (PR number and title for a PR merge), and one
Slack line with the tag, the short SHA, the batches and the release link.

#### Scenario: Two releases in one tag
- **WHEN** B-1 settles after R-1 (#635) and R-2 (#640) were merged since the last tag
- **THEN** the release notes list `#640` and `#635` with their titles

### Requirement: Tag failure
A failed fetch, status read, tag, push or release SHALL be logged, alerted in Slack once per commit,
and retried on the next pass. A tag that was created but not yet pushed or released SHALL be
finished on the next pass before anything else is scanned.

#### Scenario: Release creation fails
- **WHEN** the tag is pushed but `gh release create` fails
- **THEN** the owner gets one alert, and the next pass creates the release for the same tag

### Requirement: Tag command
`claude-pipeline tag` SHALL run one pass now; `--dry-run` SHALL print the tag name, commit, batches
and notes it would create and change nothing.

#### Scenario: Dry run
- **WHEN** the owner runs `claude-pipeline tag --dry-run`
- **THEN** it prints "would tag v2026.11.24 on <sha>" with the notes, and no tag exists afterwards

### Requirement: Settled status contexts
pipeline SHALL read a batch-settled commit status from the context `explorer/batch-settled` and from any
context `explorer/batch-settled/<lane>` where `<lane>` matches `^[a-z][a-z0-9-]{0,39}$`. The description
SHALL start `B-<n> settled`; state `success` means settled and checked. On one commit only the latest
status of each context counts.

#### Scenario: Two lanes on one commit
- **WHEN** a commit has a success `B-4 settled…` under `explorer/batch-settled/billing` and a success `B-5 settled…` under `explorer/batch-settled/accounts-contacts`
- **THEN** pipeline reads both batches, B-4 with lane billing and B-5 with lane accounts-contacts

#### Scenario: A newer failure in the same context
- **WHEN** the latest `explorer/batch-settled/billing` status on a commit is a failure and an older one is a success
- **THEN** that commit counts as not settled for billing

### Requirement: One batch under several contexts
When one batch id appears under several settled contexts on one commit, pipeline SHALL count it as settled
there only if at least one context's latest status is a success and none is a failure. Its lane SHALL be
that of a successful lane context (the first in sorted order), or none when only the legacy context succeeded.

#### Scenario: A failure wins
- **WHEN** B-4 has a failure under `explorer/batch-settled` and a success under `explorer/batch-settled/billing` on one commit
- **THEN** B-4 is not settled on that commit

#### Scenario: Legacy and lane both succeed
- **WHEN** B-4 has a success under both `explorer/batch-settled` and `explorer/batch-settled/billing`
- **THEN** B-4 is settled there with lane billing

### Requirement: Release PR names its batch
The release PR body SHALL carry the line `Batch: B-<n>` copied from the release tracker's description
when the tracker has one. pipeline SHALL read a release's batch only from that line.

#### Scenario: Tracker with a batch
- **WHEN** the tracker of R-6 starts with `Batch: B-6`
- **THEN** the release PR body has the line `Batch: B-6` after its `Tracker:` line

### Requirement: Tags across lanes
pipeline SHALL tag the newest commit that carries a successful settled status and at which every batch
release merged at or before it, inside the scanned range, has a successful settled status for its own
batch id on a first-parent commit from its merge up to that commit. Lanes are not compared.

#### Scenario: One lane is not done
- **WHEN** B-5 is settled on `abc123` but R-6 (batch B-6), merged before `abc123`, has no success for B-6
- **THEN** `abc123` is not tagged

#### Scenario: One batch released twice
- **WHEN** two merged release PRs both name B-5 and a success for B-5 sits at or after the later merge
- **THEN** both are covered by it

#### Scenario: Every merged release is covered
- **WHEN** `def456`, after both merges, has a success for B-5 and for B-6
- **THEN** pipeline tags `def456` and the notes begin `B-5 (accounts-contacts), B-6 (billing) settled`

#### Scenario: An older commit qualifies
- **WHEN** the newest settled commit is blocked by R-6 but an older settled commit predates R-6's merge and is covered
- **THEN** the older commit is tagged

### Requirement: What never blocks a tag
A merged release PR without a `Batch:` line, a release merged before the scanned range, and any merge that
is not a release PR (a DM ticket, a hotfix) SHALL NOT block a tag.

#### Scenario: A release from before this rule
- **WHEN** R-2's PR body has no `Batch:` line and a later commit has a success for B-9
- **THEN** that commit is tagged

### Requirement: Blocked tags are explained
When every settled commit is blocked, `claude-pipeline tag --dry-run` SHALL print one line per release
blocking the newest one:
`blocked by R-<n> (B-<n>, PR #<number>, merged <sha9>): no successful explorer/batch-settled status for B-<n> since its merge`.
A real pass SHALL log the lines and post nothing to Slack. When an older commit is tagged they are only logged.

#### Scenario: Dry run while billing is unverified
- **WHEN** R-6 blocks the tag and the owner runs `claude-pipeline tag --dry-run`
- **THEN** the output names R-6, B-6, its PR number and merge commit, and the exit code is 0
