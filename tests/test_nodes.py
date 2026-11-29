"""Several pipeline nodes on one Vikunja queue (openspec change pipeline-nodes)."""

from __future__ import annotations

import pytest

from dispatcher import config as cfgmod
from dispatcher import nodes

from .test_gaps import _cfg


@pytest.fixture(autouse=True)
def _no_pause(monkeypatch):
    monkeypatch.setattr(nodes, "_pause", lambda s: None)


def _c(cid, text, html=True):
    return {"id": cid, "comment": f"<p>{text}</p>" if html else text}


# --- helpers -----------------------------------------------------------------------------------
def test_node_of_reads_the_field_from_html_or_plain_text():
    assert nodes.node_of("<p>dispatched: node=vm2 session=pending pid=1</p>") == "vm2"
    assert nodes.node_of("release-owner: node=a-b.c") == "a-b.c"
    assert nodes.node_of(_c(1, "release-owner: node=vm1")) == "vm1"
    assert nodes.node_of("<p>dispatched: session=pending pid=1</p>") is None
    assert nodes.node_of("") is None


def test_earliest_is_the_lowest_id_with_the_prefix():
    cs = [_c(9, "dispatched: node=b"), _c(4, "just a note"), _c(5, "dispatched: node=a"),
          _c(7, "release-owner: node=c")]
    assert nodes.earliest(cs, nodes.DISPATCHED)["id"] == 5
    assert nodes.earliest(cs, nodes.OWNER)["id"] == 7
    assert nodes.earliest([_c(1, "hello")], nodes.DISPATCHED) is None


def test_win_and_lose():
    cs = [_c(8, "dispatched: node=b"), _c(3, "dispatched: node=a")]
    assert nodes.win(cs, nodes.DISPATCHED, "a")
    assert not nodes.win(cs, nodes.DISPATCHED, "b")
    assert not nodes.win([], nodes.DISPATCHED, "a")


def test_a_namesake_is_told_apart_by_its_pid():
    cs = [_c(3, "dispatched: node=a session=pending pid=11 workspace=x"),
          _c(8, "dispatched: node=a session=pending pid=22 workspace=x")]
    assert nodes.win(cs, nodes.DISPATCHED, "a", pid=11) and not nodes.win(cs, nodes.DISPATCHED, "a", pid=22)
    assert nodes.win(cs, nodes.DISPATCHED, "a")                      # node-only, as for release-owner
    assert [c["id"] for c in nodes.mine(cs, "a", 22)] == [8]
    assert nodes.only_ours(cs[1:], "a", 22) and not nodes.only_ours(cs, "a", 22)
    assert not nodes.only_ours([_c(1, "release-owner: node=a")], "a", 22)


def test_line_formats():
    assert nodes.claim_line("vm1", "task-7-x", 42) == (
        "dispatched: node=vm1 session=pending pid=42 workspace=task-7-x")
    assert nodes.owner_line("vm1") == "release-owner: node=vm1"


# --- config ------------------------------------------------------------------------------------
def test_config_defaults(tmp_path, monkeypatch):
    monkeypatch.setattr(cfgmod.socket, "gethostname", lambda: "box")
    cfg = _cfg(tmp_path)
    assert (cfg.pipeline_node, cfg.pipeline_role, cfg.dashboard_nodes) == ("box", "coordinator", ())


def test_config_node_role_and_dashboard_nodes(tmp_path):
    cfg = _cfg(tmp_path, PIPELINE_NODE="vm2", PIPELINE_ROLE="Worker",
               DASHBOARD_NODES="vm2=http://10.0.0.2:8090/, vm3 = http://h:1 ,bad,=x")
    assert cfg.pipeline_node == "vm2" and cfg.pipeline_role == "worker"
    assert cfg.dashboard_nodes == (("vm2", "http://10.0.0.2:8090"), ("vm3", "http://h:1"))


def test_config_rejects_an_unknown_role(tmp_path):
    with pytest.raises(cfgmod.ConfigError):
        _cfg(tmp_path, PIPELINE_ROLE="boss")


def test_node_settings_are_not_hot(tmp_path):
    cfg = _cfg(tmp_path, PIPELINE_NODE="vm1")
    (tmp_path / ".env").write_text((tmp_path / ".env").read_text() + "\nPIPELINE_NODE=other\n")
    assert cfgmod.hot_reload(cfg, str(tmp_path / ".env")).pipeline_node == "vm1"


# --- daemon: claim race, release owner, worker role --------------------------------------------
from .test_gaps import _dispatcher

REL = "<p>Fix it</p><p>Release: R-4 · branch release/r-4</p>"


class FakeVK:
    """In-memory Vikunja: a board, and comments per ticket that other nodes may pre-seed."""

    def __init__(self, ready, tracker=True):
        trk = [{"id": 900, "title": "Release R-4", "description": "Batch: B-1", "done": False,
                "labels": [{"title": "release-tracker"}]}] if tracker else []
        self.ready, self.tracker = ready, trk
        self.store: dict[int, list[dict]] = {}
        self.deleted: list[tuple[int, int]] = []
        self.after_post = {}            # task -> comment another node posts right after ours
        self._next = 100

    def board(self, *_):
        return [{"title": "Ready", "tasks": self.tracker + self.ready}]

    def tasks_in_bucket(self, b):
        return b["tasks"]

    def task_labels(self, t):
        return {x["title"].lower() for x in t.get("labels") or []}

    def has_comment_prefix(self, *_):
        return False

    def task(self, tid):
        return next(t for t in self.ready if t["id"] == tid)

    def comments(self, tid):
        return self.store.setdefault(tid, [])

    def seed(self, tid, cid, text):
        self.comments(tid).append(_c(cid, text))

    def comment(self, tid, text):
        self._next += 1
        store = self.store.setdefault(tid, [])     # the store itself: a test may patch `comments` to read stale
        store.append(_c(self._next, text))
        if tid in self.after_post:
            store.append(self.after_post.pop(tid))

    def delete_comment(self, tid, cid):
        self.deleted.append((tid, cid))
        self.store[tid] = [c for c in self.comments(tid) if c["id"] != cid]


def _t(tid, desc="", title="t"):
    return {"id": tid, "title": title, "description": desc, "done": False, "related_tasks": {},
            "labels": [{"title": "claude"}]}


def _node(tmp_path, vk, **env):
    d = _dispatcher(tmp_path, PIPELINE_NODE="vm1", **env)
    d.vk = vk
    return d


def slack_said(d):
    return d._said


def _claim(d, task, moves=None):
    submitted = []
    d.move = lambda tid, bucket: (moves if moves is not None else []).append((tid, bucket))
    d.pool = type("P", (), {"submit": lambda self, *a, **k: submitted.append(a)})()
    d._said = []
    d._say = lambda tid, text, **k: d._said.append(text)
    d._remember_thread = lambda t: None
    d.claim_and_dispatch(task)
    return submitted


def test_claim_without_a_rival_dispatches_as_today(tmp_path):
    vk = FakeVK([_t(7)])
    d = _node(tmp_path, vk)
    moves = []
    assert len(_claim(d, vk.ready[0], moves)) == 1
    body = vk.comments(7)[0]["comment"]
    assert "dispatched: node=vm1 session=pending pid=" in body
    assert d.ledger.get(7) is not None and moves == [(7, "in_progress")] and not vk.deleted
    assert slack_said(d)


def test_claim_race_lost_withdraws_without_dispatching(tmp_path):
    vk = FakeVK([_t(7)])
    vk.seed(7, 50, "dispatched: node=vm2 session=pending pid=9 workspace=task-7-t")
    d = _node(tmp_path, vk)
    moves = []
    assert _claim(d, vk.ready[0], moves) == []
    assert vk.deleted == [(7, 101)]                      # our own comment, not the winner's
    assert [c["id"] for c in vk.comments(7)] == [50]
    assert d.ledger.get(7) is None
    assert moves == []                                   # the bucket is never touched


def test_claim_race_won_against_a_later_rival(tmp_path):
    vk = FakeVK([_t(7)])
    vk.after_post[7] = _c(500, "dispatched: node=vm2 session=pending pid=9 workspace=x")
    d = _node(tmp_path, vk)
    assert len(_claim(d, vk.ready[0])) == 1
    assert d.ledger.get(7) is not None and not vk.deleted


def test_a_dispatched_comment_without_a_node_does_not_beat_a_retry(tmp_path):
    vk = FakeVK([_t(7)])
    vk.seed(7, 1, "dispatched: session=old pid=1 workspace=x")       # from before nodes existed
    d = _node(tmp_path, vk)
    assert len(_claim(d, vk.ready[0])) == 1


def test_release_owner_elsewhere_skips_the_ticket(tmp_path):
    vk = FakeVK([_t(2, REL), _t(3)])
    vk.seed(900, 10, "release-owner: node=vm2")
    d = _node(tmp_path, vk)
    assert [t["id"] for t in d.ready_tasks(limit=9)] == [3]            # the main ticket stays ours
    assert [c["comment"] for c in vk.comments(900)] == ["<p>release-owner: node=vm2</p>"]


def test_no_owner_is_posted_and_won(tmp_path):
    vk = FakeVK([_t(2, REL)])
    d = _node(tmp_path, vk)
    assert [t["id"] for t in d.ready_tasks(limit=9)] == [2]
    assert [c["comment"] for c in vk.comments(900)] == ["<p>release-owner: node=vm1</p>"]
    assert [t["id"] for t in d.ready_tasks(limit=9)] == [2]            # read back, not posted twice
    assert len(vk.comments(900)) == 1


def test_lost_owner_race_deletes_our_comment_and_skips(tmp_path):
    vk = FakeVK([_t(2, REL)])
    vk.after_post[900] = _c(5, "release-owner: node=vm2")           # earlier id than ours
    d = _node(tmp_path, vk)
    assert d.ready_tasks(limit=9) == []
    assert vk.deleted == [(900, 101)]
    assert [c["id"] for c in vk.comments(900)] == [5]


def test_release_without_a_tracker_is_ours(tmp_path):
    vk = FakeVK([_t(2, REL)], tracker=False)
    d = _node(tmp_path, vk)
    assert [t["id"] for t in d.ready_tasks(limit=9)] == [2]


def test_unreadable_owner_claims_nothing(tmp_path):
    vk = FakeVK([_t(2, REL), _t(3)])
    real = vk.comments
    vk.comments = lambda tid: (_ for _ in ()).throw(RuntimeError("down")) if tid == 900 else real(tid)
    d = _node(tmp_path, vk)
    assert [t["id"] for t in d.ready_tasks(limit=9)] == [3]


def test_a_ticket_whose_comments_cannot_be_read_waits_a_poll(tmp_path):
    vk = FakeVK([_t(3)])
    vk.comments = lambda tid: (_ for _ in ()).throw(RuntimeError("down"))
    assert _node(tmp_path, vk).ready_tasks(limit=9) == []


def test_a_worker_claims_only_release_tickets(tmp_path):
    vk = FakeVK([_t(2, REL), _t(3, "<p>hotfix</p>")])
    assert [t["id"] for t in _node(tmp_path, vk, PIPELINE_ROLE="worker").ready_tasks(9)] == [2]
    vk = FakeVK([_t(2, REL), _t(3, "<p>hotfix</p>")])
    assert [t["id"] for t in _node(tmp_path, vk).ready_tasks(9)] == [2, 3]


@pytest.mark.parametrize("role", ["worker", "coordinator"])
def test_a_worker_runs_no_release_or_tag_pass(tmp_path, monkeypatch, role):
    import dispatcher.daemon as dmod

    vk = FakeVK([])
    d = _node(tmp_path, vk, PIPELINE_ROLE=role, RELEASE_TAGS="true")
    ran: list[str] = []
    d.pool = type("P", (), {"submit": lambda self, fn, *a: ran.append(fn.__name__)})()
    d.refresh_board = lambda: None
    d.view_id = 1
    d._reload_config = lambda: None
    d._honor_cancels = lambda: None
    monkeypatch.setattr(dmod, "process_closed_prs", lambda *a: None)
    monkeypatch.setattr(dmod, "watch_open_prs", lambda *a: None)
    d.tick()
    assert ran == ([] if role == "worker" else ["_safe_release_pass", "_safe_tag_pass"])


# --- CLI and status ------------------------------------------------------------------------------
def _cli(tmp_path, monkeypatch, vk, *argv):
    import dispatcher.vikunja as vkmod
    from dispatcher import __main__ as cli

    _cfg(tmp_path)
    monkeypatch.setattr(vkmod, "Vikunja", lambda *a, **k: vk)
    vk.kanban_view_id = lambda pid: 1
    return cli.main(["--env", str(tmp_path / ".env"), "release-owner", *argv])


def test_release_owner_cli_shows_sets_and_clears(tmp_path, monkeypatch, capsys):
    vk = FakeVK([])
    assert _cli(tmp_path, monkeypatch, vk, "R-4") == 0
    assert "has no owner yet" in capsys.readouterr().out
    assert _cli(tmp_path, monkeypatch, vk, "r-4", "--set", "vm2") == 0
    assert "release-owner: node=vm2" in capsys.readouterr().out
    assert _cli(tmp_path, monkeypatch, vk, "R-4", "--set", "vm3") == 0       # replaces, never two
    assert [nodes.node_of(c) for c in vk.comments(900)] == ["vm3"]
    assert _cli(tmp_path, monkeypatch, vk, "R-4", "--clear") == 0
    assert vk.comments(900) == [] and "cleared 1" in capsys.readouterr().out


def test_release_owner_cli_reports_a_missing_tracker_and_a_failure(tmp_path, monkeypatch, capsys):
    assert _cli(tmp_path, monkeypatch, FakeVK([], tracker=False), "R-9") == 1
    assert "no tracker for release R-9" in capsys.readouterr().err
    vk = FakeVK([])
    vk.board = lambda *_: (_ for _ in ()).throw(RuntimeError("down"))
    assert _cli(tmp_path, monkeypatch, vk, "R-4") == 1


def test_status_carries_node_and_role(tmp_path):
    from dispatcher.dashboard import gather_status

    d = _dispatcher(tmp_path, PIPELINE_NODE="vm2", PIPELINE_ROLE="worker")
    st = gather_status(d.cfg, d.ledger)
    assert (st["node"], st["role"]) == ("vm2", "worker")


def test_a_cleared_owner_goes_to_the_next_claimant(tmp_path):
    vk = FakeVK([_t(2, REL)])
    vk.seed(900, 10, "release-owner: node=vm2")
    d = _node(tmp_path, vk)
    assert d.ready_tasks(limit=9) == []
    nodes.clear_owner(vk, 900)
    d._owner_cache.clear()
    assert [t["id"] for t in d.ready_tasks(limit=9)] == [2]
    assert nodes.node_of(vk.comments(900)[0]) == "vm1"


# --- dashboard -------------------------------------------------------------------------------------
class _Resp:
    def __init__(self, body, status=200):
        self._body, self.status_code, self.ok = body, status, status < 400

    def json(self):
        return self._body


def _remote(task_id, cost):
    return {"node": "vm2", "role": "worker", "today_cost": cost, "cap": 50.0, "tasks": [
        {"task_id": task_id, "slug": f"task-{task_id}-remote", "state": "working", "cost": 1.0,
         "retries": "0/0", "pr_url": "", "elapsed": "01:00", "cancel": False, "activity": "",
         "started_at": "2026-11-22T14:00:00", "updated_at": "2026-11-22T14:03:00",
         "url": f"https://vk.example/tasks/{task_id}"}]}


def test_nodes_reader_merges_a_reachable_and_an_unreachable_node(tmp_path):
    from dispatcher.web.sources import read_nodes

    cfg = _cfg(tmp_path, DASHBOARD_NODES="vm2=http://h2:8090,vm3=http://h3:8090,vm4=http://h4:8090")

    def get(url, timeout):
        assert timeout == (2, 3)
        if "h2" in url:
            assert url == "http://h2:8090/api/pipeline.json"
            return _Resp({"source": "pipeline", "ok": True, "data": _remote(31, 3.5)})
        if "h3" in url:
            raise ConnectionError("connection refused")
        return _Resp({"ok": False, "error": "locked", "data": None}, 200)

    out = read_nodes(cfg, get=get)
    assert out["vm2"]["ok"] and out["vm2"]["data"]["today_cost"] == 3.5
    assert not out["vm3"]["ok"] and "connection refused" in out["vm3"]["error"]
    assert not out["vm4"]["ok"] and out["vm4"]["error"] == "locked"


def _page(cfg, nodes_data):
    from fastapi.testclient import TestClient

    from dispatcher.web.app import create_app
    from dispatcher.web.sources import Sources

    from .test_web import BOARD, EXPLORER, PIPELINE, PLANNER

    pipe = {**PIPELINE, "node": "vm1", "role": "coordinator"}
    readers = {"pipeline": lambda: pipe, "board": lambda: BOARD, "planner": lambda: PLANNER,
               "explorer": lambda: EXPLORER, "nodes": (lambda: nodes_data) if nodes_data else None}
    return TestClient(create_app(cfg, Sources(cfg, readers=readers))).get("/section/pipeline").text


def test_pipeline_tab_shows_nodes_spend_total_and_unreachable_rows(tmp_path):
    cfg = _cfg(tmp_path, DASHBOARD_NODES="vm2=http://h2:8090,vm3=http://h3:8090")
    html = _page(cfg, {"vm2": {"ok": True, "error": "", "data": _remote(31, 3.5)},
                       "vm3": {"ok": False, "error": "connection refused", "data": None}})
    assert "<th>Node</th>" in html and "task-31-remote" in html and "task-7-export" in html
    assert "node vm3 unreachable: connection refused" in html
    assert "$7.50" in html                       # 4.00 here + 3.50 on vm2


def test_pipeline_tab_is_unchanged_without_dashboard_nodes(tmp_path):
    html = _page(_cfg(tmp_path), None)
    assert "<th>Node</th>" not in html and "Total" not in html and "task-7-export" in html


# --- review fixes: claim ordering, confirmation read, re-queue, nodes reader ---------------------------
def test_a_failed_post_leaves_the_ticket_in_ready(tmp_path):
    vk = FakeVK([_t(7)])
    vk.comment = lambda tid, text: (_ for _ in ()).throw(RuntimeError("500"))
    d = _node(tmp_path, vk)
    moves = []
    assert _claim(d, vk.ready[0], moves) == []
    assert moves == [] and d.ledger.get(7) is None and d._said == []


def test_an_empty_reread_is_not_a_loss_and_is_retried(tmp_path):
    vk = FakeVK([_t(7)])
    vk.comments = lambda tid: []                  # stale read: nothing visible
    d = _node(tmp_path, vk)
    moves = []
    assert _claim(d, vk.ready[0], moves) == []
    assert moves == [] and d.ledger.get(7) is None and d._said == []


def test_a_stale_reread_leaves_our_comment_and_the_next_poll_finishes_the_claim(tmp_path):
    import os
    vk = FakeVK([_t(7)])
    real = vk.comments
    stale = {"n": 3}
    vk.comments = lambda tid: [] if stale["n"] and not stale.update(n=stale["n"] - 1) else real(tid)
    d = _node(tmp_path, vk)
    assert _claim(d, vk.ready[0], []) == [] and d.ledger.get(7) is None
    assert len(real(7)) == 1 and vk.deleted == []        # the comment stays; nobody else sees Ready as free
    assert d._claimable(7)                                 # our own stale claim does not hold the ticket back
    moves = []
    assert len(_claim(d, vk.ready[0], moves)) == 1 and moves == [(7, "in_progress")]
    assert len(real(7)) == 1 and nodes.pid_of(real(7)[0]) == os.getpid()      # no second comment


def test_another_runs_claim_holds_the_ticket_but_a_namesake_pid_does_not_count_as_ours(tmp_path):
    vk = FakeVK([_t(7)])
    d = _node(tmp_path, vk)
    vk.seed(7, 5, "<p>dispatched: node=vm2 session=pending pid=1 workspace=x</p>")
    assert not d._claimable(7)
    vk.store[7] = [_c(5, "dispatched: node=vm1 session=pending pid=1 workspace=x")]   # another process named vm1
    assert not d._claimable(7)
    vk.comments = lambda tid: (_ for _ in ()).throw(RuntimeError("503"))
    assert not d._claimable(7)


def test_two_nodes_with_one_name_cannot_both_win(tmp_path):
    vk = FakeVK([_t(7)])
    vk.seed(7, 5, "<p>dispatched: node=vm1 session=pending pid=1 workspace=x</p>")
    d = _node(tmp_path, vk)
    assert _claim(d, vk.ready[0], []) == [] and d.ledger.get(7) is None
    assert [c["id"] for c in vk.comments(7)] == [5]       # ours withdrawn, the namesake's claim kept


def test_a_failed_move_after_a_win_withdraws_the_claim(tmp_path):
    vk = FakeVK([_t(7)])
    d = _node(tmp_path, vk)
    submitted = []
    d.move = lambda tid, bucket: (_ for _ in ()).throw(RuntimeError("409"))
    d.pool = type("P", (), {"submit": lambda self, *a, **k: submitted.append(a)})()
    d._said, d._say, d._remember_thread = [], lambda *a, **k: None, lambda t: None
    d.claim_and_dispatch(vk.ready[0])
    assert submitted == [] and d.ledger.get(7) is None and vk.comments(7) == []


def test_a_win_moves_the_ticket_only_after_the_claim_is_settled(tmp_path):
    vk = FakeVK([_t(7)])
    d = _node(tmp_path, vk)
    order = []
    orig = vk.comments
    vk.comments = lambda tid: order.append("read") or orig(tid)
    assert len(_claim(d, vk.ready[0], order)) == 1
    moved = order.index((7, "in_progress"))
    assert "read" in order[:moved]            # the race was read before the move, not after


def test_a_lower_id_that_appears_on_the_confirming_read_wins(tmp_path):
    vk = FakeVK([_t(7)])
    orig = vk.comments
    reads = []

    def comments(tid):
        reads.append(1)
        if len(reads) == 2:                        # visible only on the second read, lower id
            vk.store.setdefault(tid, []).append(_c(5, "dispatched: node=vm2 session=pending pid=9"))
        return orig(tid)

    vk.comments = comments
    d = _node(tmp_path, vk)
    moves = []
    assert _claim(d, vk.ready[0], moves) == [] and moves == []
    assert vk.deleted and d.ledger.get(7) is None


def test_the_earliest_is_by_id_not_by_list_order():
    cs = [_c(200, "dispatched: node=b"), _c(100, "dispatched: node=a")]
    assert nodes.earliest(cs, nodes.DISPATCHED)["id"] == 100


def test_requeue_after_a_node_rename_skips_the_race(tmp_path):
    vk = FakeVK([_t(7)])
    vk.seed(7, 3, "dispatched: node=old-name session=x pid=1 workspace=w")
    d = _node(tmp_path, vk)
    d.ledger.upsert_claim(7, "task-7-t", "task-7-t")
    d.ledger.update(7, state="blocked")
    moves = []
    assert len(_claim(d, vk.ready[0], moves)) == 1
    assert moves == [(7, "in_progress")]
    # the stale claim is cleaned up, but only after the new one is on the card (review-triage)
    assert vk.deleted == [(7, 3)]
    left = [c["comment"] for c in vk.comments(7)]
    assert len(left) == 1 and "node=vm1" in left[0]


def test_a_dead_node_is_read_in_parallel_and_not_retried_at_once(tmp_path):
    import time as _time

    from dispatcher.web import sources

    sources._node_failures.clear()
    cfg = _cfg(tmp_path, DASHBOARD_NODES="a=http://a:1,b=http://b:1")
    calls = []

    def get(url, timeout):
        calls.append(url)
        if "a:1" in url:
            raise ConnectionError("refused")
        _time.sleep(0.3)
        return _Resp({"ok": True, "data": _remote(1, 1.0)})

    t0 = _time.monotonic()
    out = sources.read_nodes(cfg, get=get)
    assert _time.monotonic() - t0 < 0.55 and not out["a"]["ok"] and out["b"]["ok"]
    sources.read_nodes(cfg, get=get)
    assert sum("a:1" in u for u in calls) == 1                # the failure is cached
    sources._node_failures.clear()


def test_fleet_dedupes_sorts_and_counts_reachable_nodes():
    from dispatcher.web.sources import Result
    from dispatcher.web.views import fleet

    local = {"node": "vm1", "today_cost": 1.0, "cap": 50.0, "tasks": [
        {"task_id": 1, "updated_at": "2026-01-01T00:00:00"}]}
    res = Result("nodes", data={
        "vm1": {"ok": True, "error": "", "data": {**_remote(9, 5.0), "node": "vm1"}},
        "vm2": {"ok": True, "error": "", "data": {**_remote(2, 2.0),
                "tasks": [{"task_id": 2, "updated_at": "2026-02-01T00:00:00"}]}},
        "vm3": {"ok": False, "error": "refused", "data": None}})
    f = fleet("vm1", local, res)
    assert [t["task_id"] for t in f["tasks"]] == [2, 1]
    assert f["total"] == 3.0 and (f["reached"], f["nodes"]) == (2, 3) and f["warnings"] == []


def test_fleet_warns_when_another_node_uses_this_nodes_name():
    from dispatcher.web.sources import Result
    from dispatcher.web.views import fleet

    local = {"node": "debian", "today_cost": 1.0, "cap": 50.0, "tasks": []}
    res = Result("nodes", data={"vm2": {"ok": True, "error": "", "data": {**_remote(9, 5.0), "node": "debian"}}})
    f = fleet("debian", local, res)
    assert f["warnings"] == ["vm2 also calls itself 'debian': set a distinct PIPELINE_NODE on one of them"]
    assert f["nodes"] == 1


def test_node_names_with_whitespace_are_rejected(tmp_path):
    with pytest.raises(cfgmod.ConfigError):
        _cfg(tmp_path, PIPELINE_NODE="my node")


def test_release_claim_cli_shows_and_clears(tmp_path, monkeypatch, capsys):
    import dispatcher.vikunja as vkmod
    from dispatcher import __main__ as cli

    vk = FakeVK([_t(5)])
    _cfg(tmp_path)
    monkeypatch.setattr(vkmod, "Vikunja", lambda *a, **k: vk)
    run = lambda *a: cli.main(["--env", str(tmp_path / ".env"), "release-claim", *a])
    assert run("5") == 0 and "no claim on task 5" in capsys.readouterr().out
    vk.seed(5, 11, "dispatched: node=vm2 session=pending pid=42 workspace=task-5-x")
    vk.seed(5, 12, "just a note")
    assert run("5") == 0
    assert "comment 11: node=vm2 pid=42 workspace=task-5-x" in capsys.readouterr().out
    assert run("5", "--clear") == 0 and "cleared 1" in capsys.readouterr().out
    assert [c["id"] for c in vk.comments(5)] == [12]
    vk.comments = lambda tid: (_ for _ in ()).throw(RuntimeError("down"))
    assert run("5") == 1


def test_release_owner_confirming_read_loses_to_a_rival(tmp_path):
    vk = FakeVK([])
    reads = []
    real = vk.comments

    def comments(tid):
        reads.append(1)
        if len(reads) == 3:                      # the confirming read: a lower id has appeared
            vk.seed(900, 5, "release-owner: node=vm2")
        return real(tid)

    vk.comments = comments
    assert nodes.release_owner(vk, 900, "vm1", sleep=lambda s: None) == "vm2"
    assert vk.deleted == [(900, 101)]
    assert [nodes.node_of(c) for c in real(900)] == ["vm2"]


def test_release_owner_empty_confirming_read_is_unknown(tmp_path):
    vk = FakeVK([])
    reads = []
    real = vk.comments

    def comments(tid):
        reads.append(1)
        return [] if len(reads) == 3 else real(tid)

    vk.comments = comments
    assert nodes.release_owner(vk, 900, "vm1", sleep=lambda s: None) == ""
    assert vk.deleted == []
