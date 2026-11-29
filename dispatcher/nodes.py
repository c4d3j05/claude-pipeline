"""Several pipeline nodes sharing one Vikunja queue: the comment protocol they agree on.

A claim is a `dispatched:` comment on the ticket; a release's owner is a `release-owner:` comment
on its tracker. Both carry `node=<name>`. When two nodes post at once, the lowest comment id wins.
Pure functions over Vikunja comment dicts (`{"id", "comment"}`); no network here.
"""

from __future__ import annotations

import contextlib
import re
import time

from .prompt import _strip_html

DISPATCHED = "dispatched:"
OWNER = "release-owner:"
# Every comment the pipeline writes on a ticket. A re-claim (the dashboard's r, or the claim path
# of a blocked row) deletes them so the card starts clean; readers match after stripping HTML.
PIPELINE_PREFIXES = (DISPATCHED, "gate:", "triage:", "blocked:", "requeue:", "waiting:", "pr:",
                     "cap:", "closed without merge")

_NODE = re.compile(r"\bnode=(\S+)")
_PID = re.compile(r"\bpid=(\d+)")
_WORKSPACE = re.compile(r"\bworkspace=(\S+)")


def _text(comment: dict | str) -> str:
    body = comment if isinstance(comment, str) else (comment.get("comment") or "")
    return _strip_html(body).strip()


def node_of(comment_body: dict | str) -> str | None:
    """The `node=<name>` field of a comment (HTML allowed); None if absent."""
    m = _NODE.search(_text(comment_body))
    return m.group(1) if m else None


def pid_of(comment_body: dict | str) -> int | None:
    """The `pid=<n>` field of a comment; None if absent."""
    m = _PID.search(_text(comment_body))
    return int(m.group(1)) if m else None


def workspace_of(comment_body: dict | str) -> str | None:
    """The `workspace=<slug>` field of a comment; None if absent."""
    m = _WORKSPACE.search(_text(comment_body))
    return m.group(1) if m else None


def is_pipeline_comment(comment: dict | str) -> bool:
    """Does this comment start with one of the pipeline's own prefixes?"""
    text = _text(comment).lower()
    return any(text.startswith(p) for p in PIPELINE_PREFIXES)


def mine(comments: list[dict], node: str, pid: int | None = None) -> list[dict]:
    """Comments posted by `node`; with `pid`, by that process of it. Two machines that share a
    name (two clones both called `debian`) are told apart only by the pid, so the claim race
    always passes one."""
    return [c for c in comments if node_of(c) == node and (pid is None or pid_of(c) == pid)]


def with_prefix(comments: list[dict], prefix: str) -> list[dict]:
    return [c for c in comments if _text(c).lower().startswith(prefix.lower())]


def earliest(comments: list[dict], prefix: str) -> dict | None:
    """The comment with the lowest id among those starting with `prefix`."""
    found = with_prefix(comments, prefix)
    return min(found, key=lambda c: c.get("id", 0)) if found else None


def win(comments: list[dict], prefix: str, node: str, pid: int | None = None) -> bool:
    """True when the earliest `prefix` comment names `node` (and, when given, `pid`)."""
    first = earliest(comments, prefix)
    return first is not None and node_of(first) == node and (pid is None or pid_of(first) == pid)


def claim_line(node: str, slug: str, pid: int) -> str:
    return f"{DISPATCHED} node={node} session=pending pid={pid} workspace={slug}"


def owner_line(node: str) -> str:
    return f"{OWNER} node={node}"


def named(comments: list[dict]) -> list[dict]:
    """Comments that carry a `node=` field. A `dispatched:` comment from before nodes existed has
    none; it must not decide a race against a node that names itself."""
    return [c for c in comments if node_of(c)]


def _pause(seconds: float) -> None:
    time.sleep(seconds)


WON, LOST, UNKNOWN = "won", "lost", "unknown"


def withdraw(vk, task_id: int, node: str, pid: int | None = None) -> None:
    """Delete our own newest `dispatched:` comment, if it is there. Never raises."""
    with contextlib.suppress(Exception):     # best effort; a stray comment is repaired by hand
        ours = mine(with_prefix(named(vk.comments(task_id)), DISPATCHED), node, pid)
        if ours:
            vk.delete_comment(task_id, max(ours, key=lambda c: c.get("id", 0))["id"])


def only_ours(comments: list[dict], node: str, pid: int) -> bool:
    """Every `dispatched:` comment is this process's own: a claim whose read-back was stale
    (UNKNOWN) and is visible now. The ticket is still ours to take; nobody else claimed it."""
    found = with_prefix(comments, DISPATCHED)
    return bool(found) and len(mine(found, node, pid)) == len(found)


def resolve_claim(vk, task_id: int, node: str, sleep=None, pid: int | None = None) -> str:
    """After posting our `dispatched:` comment: WON if ours is the lowest id, LOST if another
    node's is (our comment is withdrawn), UNKNOWN if no named claim is visible at all (a stale
    read: the comment is left in place; `only_ours` lets the next poll finish the claim). The
    win is confirmed by a second read after a pause: an id can be allocated before it is
    visible. Raises what Vikunja raises."""
    cs = named(vk.comments(task_id))
    if not with_prefix(cs, DISPATCHED):
        return UNKNOWN
    if not win(cs, DISPATCHED, node, pid):
        withdraw(vk, task_id, node, pid)
        return LOST
    (sleep or _pause)(1)
    if not win(named(vk.comments(task_id)), DISPATCHED, node, pid):
        withdraw(vk, task_id, node, pid)
        return LOST
    return WON


def release_owner(vk, tracker_id: int, node: str, sleep=None) -> str:
    """The node that builds this release. Records `node` on the tracker when nobody has yet.
    A win is confirmed by a second read after a pause; "" (unknown) when our own comment is not
    visible on that read, so the caller claims nothing of the release this tick."""
    cs = named(vk.comments(tracker_id))
    first = earliest(cs, OWNER)
    if first is not None:
        return node_of(first) or node
    vk.comment(tracker_id, owner_line(node))
    cs = named(vk.comments(tracker_id))
    if not with_prefix(cs, OWNER):
        return ""                      # stale read: our comment is not visible yet
    if win(cs, OWNER, node):
        (sleep or _pause)(1)
        cs = named(vk.comments(tracker_id))
        if win(cs, OWNER, node):
            return node
        if not with_prefix(cs, OWNER):
            return ""
    ours = [c for c in with_prefix(cs, OWNER) if node_of(c) == node]
    if ours:
        vk.delete_comment(tracker_id, max(ours, key=lambda c: c["id"])["id"])
    first = earliest([c for c in cs if c not in ours], OWNER)
    return (node_of(first) if first else None) or node


def clear_claims(vk, task_id: int) -> int:
    """Delete every `dispatched:` comment on the ticket; returns how many."""
    found = with_prefix(vk.comments(task_id), DISPATCHED)
    for c in found:
        vk.delete_comment(task_id, c["id"])
    return len(found)


def clear_owner(vk, tracker_id: int) -> int:
    """Delete every `release-owner:` comment on the tracker; returns how many."""
    found = with_prefix(vk.comments(tracker_id), OWNER)
    for c in found:
        vk.delete_comment(tracker_id, c["id"])
    return len(found)


def set_owner(vk, tracker_id: int, node: str) -> None:
    """Make `node` the owner: clear any existing owner comment, then post its own."""
    clear_owner(vk, tracker_id)
    vk.comment(tracker_id, owner_line(node))


def describe_owner(vk, tracker_id: int) -> str:
    first = earliest(vk.comments(tracker_id), OWNER)
    return _text(first) if first else ""
