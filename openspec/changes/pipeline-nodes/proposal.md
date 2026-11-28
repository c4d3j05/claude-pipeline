# Proposal: several pipeline VMs (nodes) build from one Vikunja queue

Status: READY TO BUILD. Owner decisions 2026-11-28: one coordinator plus worker nodes; a release is
built by one node; per-node daily caps; the second node is a Debian VM on the same LAN.

## Background (from the code and repowise)

Vikunja is already the queue: a claim is a bucket move to In Progress plus a `dispatched:` comment
(`daemon.py` `claim_and_dispatch`), and `ready_tasks` skips a ticket that has such a comment even when its
own ledger has no row (daemon.py:315). So two dispatchers sharing a project mostly do not double-claim, but:
- two dispatchers polling in the same minute can both claim the same ticket (no atomic claim);
- `Touches:` holds (`_files_held`) and `blocked` ordering are checked against the local ledger only, so
  tickets of one release built on two nodes would not be held against each other;
- `release_pass`, the tag pass and the nightly job must run on exactly one machine (merges, tags);
- the daily cap and the dashboard read the local ledger.
repowise: `daemon.py` is the worst-health file (1/10, `run_pipeline` CCN 48, churn hotspot, 5 dependents);
`config.py` 7/10 and 18 dependents; `releases.py` 9.7; `web/sources.py` 9.2. New logic therefore goes in a
new module `dispatcher/nodes.py`; `daemon.py` gets call sites only.

## What changes

1. **Node identity and role.** `PIPELINE_NODE` (default: the hostname) and `PIPELINE_ROLE`
   (`coordinator`, the default, or `worker`). A worker claims and builds tickets and watches its own PRs;
   it runs no release pass, tag pass or nightly, and claims no ticket without a `Release:` line (hotfix and
   DM tickets stay on the coordinator, so they remain serialised).
2. **Atomic claim.** The `dispatched:` comment carries `node=<node>`. After posting it the claimant re-reads
   the comments; the earliest `dispatched:` comment (lowest id) wins; a loser deletes its own comment and
   leaves the ticket to the winner.
3. **A release is built by one node.** Before claiming a ticket of release R-n, a node reads R-n's tracker
   comments: `release-owner: node=<node>`. Another node's name → skip the ticket. None → post its own, re-read,
   earliest wins. Owner-visible on the tracker; `claude-pipeline release-owner R-n [--set <node>|--clear]`
   repairs it when a node is gone.
4. **Dashboard.** `DASHBOARD_NODES=name=http://host:8090,...` on the coordinator: its Pipeline tab adds each
   node's tasks and today's spend from that node's `/api/pipeline.json`, with a Node column and the total.
   `/api/pipeline.json` gains `node`.

## Out of scope

Shared daily cap, cross-node `Touches:` holds (unnecessary once a release lives on one node), pinning by
lane, planner or explorer changes (the Vikunja contract is unchanged: one new comment prefix on trackers and
one new field in the `dispatched:` comment, both pipeline-internal).

## Impact (repowise get_risk)

pipeline only: `dispatcher/nodes.py` (new), `daemon.py` (tick, ready_tasks, claim_and_dispatch, the
session comment at :816), `config.py`, `web/sources.py`, `web/views.py`, `web/templates/pipeline.html`,
`__main__.py`, `.env.example`, `README.md`, `scripts/install.sh` (role placeholder). No planner or explorer
change. Operator: install the pipeline on the second VM (kauby clone, ntree, Postgres, Redis, `~/.worker.env`),
`PIPELINE_ROLE=worker`, do not enable the nightly timer there.
