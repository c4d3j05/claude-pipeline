# Design

## 1. `dispatcher/nodes.py` (new)

```python
DISPATCHED = "dispatched:"; OWNER = "release-owner:"
def node_of(comment_body: str) -> str | None        # the node=<name> field of a comment, None if absent
def earliest(comments: list[dict], prefix: str) -> dict | None   # lowest id among comments with the prefix
def win(comments, prefix, node) -> bool            # earliest(...) exists and its node_of == node
def claim_line(node, slug, pid) -> str             # f"dispatched: node={node} session=pending pid={pid} workspace={slug}"
def owner_line(node) -> str                        # f"release-owner: node={node}"
```
Comments are HTML (`<p>…</p>`); strip tags before matching, like `Vikunja.has_comment_prefix`.

## 2. Config (`config.py`)

`pipeline_node: str` from `PIPELINE_NODE`, default `socket.gethostname()`; `pipeline_role: str` from
`PIPELINE_ROLE`, default `coordinator`, only `coordinator|worker` (else `ConfigError`). Neither is hot.
`dashboard_nodes: tuple[tuple[str, str], ...]` from `DASHBOARD_NODES` (`name=url,name=url`), default empty.
Dashboard settings allow-list: not added (role changes need a restart and a judgement call).

## 3. Daemon (`daemon.py`)

- `tick`: when `cfg.pipeline_role == "worker"`, skip `_safe_release_pass` and `_maybe_tag`; keep
  `process_closed_prs` and `watch_open_prs` (they only touch the node's own tickets). Log the role once at start.
- `ready_tasks`: for a worker, `continue` when `releases.target_of(desc)` is None (no `Release:` line); the
  description is fetched as `_planned` does. For every node, when the ticket has a target: `owner =
  self._release_owner(target.release, board)`; another node → log once per ticket and `continue`.
- `claim_and_dispatch`: the comment becomes `nodes.claim_line(...)`. After posting: `cs = self.vk.comments(tid)`;
  if not `nodes.win(cs, DISPATCHED, node)`: delete own comment (find it by body), remove the ledger row
  (`ledger.delete(tid)` or equivalent existing helper), log `task %s claimed by %s first`, return without
  dispatching. Do not move the bucket back (the winner holds it).
- `_release_owner(release, board)`: tracker via `releases.trackers(board)`; no tracker → return own node (log once).
  `cs = vk.comments(tracker id)`; `e = nodes.earliest(cs, OWNER)`; if e → `nodes.node_of(e)`. Else post
  `owner_line`, re-read, if `win` → pause 1 s and re-read; still winning → own node, else delete own comment and
  return the earliest owner. No owner comment visible after our post → `""` (unknown; nothing claimed, not
  cached). No tracker: a worker returns `""` (skips the release), the coordinator builds it; both log once per
  release per process.
- The session comment at daemon.py:816 also carries `node=`.

## 4. CLI (`__main__.py`)

`claude-pipeline release-owner R-n [--set NODE | --clear]`: prints the current owner comment; `--clear` deletes
every `release-owner:` comment on the tracker; `--set` clears then posts `owner_line(NODE)`.
`claude-pipeline release-claim <task-id> [--clear]` lists (comment id, node, pid, workspace) or deletes
(`nodes.clear_claims`) the `dispatched:` comments of a ticket: the fix for a workspace on a dead node.
`claude-pipeline status --json` (existing) and `/api/pipeline.json` include `node` and `role`.

## 5. Dashboard (`web/sources.py`, `web/views.py`, `templates/pipeline.html`)

`read_pipeline` adds `node`, `role`. New reader `nodes`: for each `(name, url)` in `cfg.dashboard_nodes`,
GET `url/api/pipeline.json` (timeout 5 s, `requests`); result `{name: {ok, error, data}}`. The Pipeline tab
lists remote nodes' tasks under the local ones with a Node column, shows `spend today` per node and the
total, and a muted "node X unreachable: <error>" row when a node fails. Hidden when `DASHBOARD_NODES` is empty.

## 6. Install

`scripts/install.sh` and `.env.example`: `PIPELINE_ROLE`, `PIPELINE_NODE`, `DASHBOARD_NODES` documented; the
worker runs the nightly too (it only touches the node's own ledger and workspaces); its Slack summary is
prefixed `node <name>: ` when the role is worker or `DASHBOARD_NODES` is set. `ReleaseGit.sync` retries the
push up to 3 times when it fails because the release branch moved. README section "Several nodes".

## 7. Tests (`tests/test_nodes.py`)

- `nodes` helpers: node_of (HTML, missing), earliest by id, win/lose, line formats.
- `claim` race: FakeVikunja whose `comments()` returns another node's earlier `dispatched:` comment → own comment
  deleted, no dispatch, ledger row gone, bucket not moved back; and the winning case dispatches as today.
- `release owner`: tracker with another node's owner → ticket skipped; no owner → posted and won; lost race →
  own comment deleted and ticket skipped; no tracker → own node.
- `worker role`: tick runs no release/tag pass; a ticket without `Release:` is not claimed by a worker but is by
  a coordinator.
- `config`: defaults, invalid role, `DASHBOARD_NODES` parsing.
- `dashboard`: `nodes` reader merges a reachable and an unreachable node; template shows the Node column.
