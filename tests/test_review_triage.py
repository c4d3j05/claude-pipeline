"""Review triage in the daemon (OpenSpec change review-triage): classification on every block, the
`triage:` comment, the guarded automatic requeue, the claim path and the Slack post.

The `pipeline` fixture runs the real `run_pipeline` against a fake `claude` and a real git repo."""

from __future__ import annotations

import json

import pytest

from dispatcher import slackthread, triage
from dispatcher.notify import Slack

from .test_gaps import (  # the pipeline/repo fixtures come via conftest
    _calls,
    _dispatcher,
    _read_calls,
)
from .test_nodes import FakeVK, _claim, _node, _t

TOUCHED = "<p>do it</p><p>Touches: b.txt, src/</p>"
PLANNER = ("<p>do it</p><p>Source: https://x.slack.com/archives/D1/p1699999999000100 · investigation "
           "ab12 · ticket a</p><p>Touches: b.txt</p>")


def _verdict(*files, note="bad"):
    return json.dumps({"verdict": "block", "findings": [
        {"severity": "high", "file": f, "line": 1, "note": note} for f in files]})


class _BoardVK:
    """A board that holds task 1 in the given bucket (what the daemon re-reads before its move)."""

    def __init__(self, bucket="Blocked"):
        self.bucket, self.reads = bucket, 0

    def board(self, *_):
        self.reads += 1
        return [{"title": "Ready", "tasks": []}, {"title": self.bucket, "tasks": [{"id": 1}]}]


def _arm(d, ev, monkeypatch, verdict, bucket="Blocked", retries=0):
    """Final review block on the first review; the moves, comments and Slack posts are logged in order."""
    monkeypatch.setenv("FAKE_TEXT", verdict)
    object.__setattr__(d.cfg, "max_review_retries", retries)
    ev["log"] = []
    move, comment = d.move, d.comment
    d.move = lambda tid, key: (ev["log"].append(("move", key)), move(tid, key))
    d.comment = lambda tid, text: (ev["log"].append(("comment", text)), comment(tid, text))
    d.slack.task_blocked_review = lambda tid, **kw: (ev["log"].append(("slack", kw["step"])),
                                                    ev["slack"].append(kw))
    d.vk = _BoardVK(bucket)


def _comments(ev, prefix):
    return [c for c in ev["comments"] if c.startswith(prefix)]


# --- classification and comments on a block -----------------------------------------------------
def test_worker_fault_is_requeued_once_and_the_post_follows_the_move(pipeline, monkeypatch):
    d, ev = pipeline
    _arm(d, ev, monkeypatch, _verdict("b/b.txt"))
    d.run_pipeline({"id": 1, "title": "x", "description": TOUCHED}, "task-1-x")
    row = d.ledger.get(1)
    assert row["state"] == "blocked" and row["triage"] == "worker-fault"
    assert d.ledger.findings(1) == [{"severity": "high", "file": "b.txt", "line": 1, "note": "bad"}]
    assert ev["moved"] == ["blocked", "ready"]
    assert (row["auto_requeues"], row["auto_requeued"], row["requeue_pending"]) == (1, 1, 0)
    kinds = [k for k, _ in ev["log"]]
    gate = next(i for i, (k, t) in enumerate(ev["log"]) if k == "comment" and t.startswith("gate: review blocking"))
    tri = next(i for i, (k, t) in enumerate(ev["log"]) if k == "comment" and t.startswith("triage:"))
    blocked = next(i for i, (k, t) in enumerate(ev["log"]) if k == "comment" and t.startswith("blocked:"))
    requeue = next(i for i, (k, t) in enumerate(ev["log"]) if k == "comment" and t.startswith("requeue:"))
    assert gate < tri < blocked < kinds.index("slack") and requeue < kinds.index("slack")
    assert ev["log"].index(("move", "ready")) < kinds.index("slack") < len(ev["log"])
    assert _comments(ev, "requeue:") == ["requeue: automatic 1/1"]
    assert "triage: worker-fault\nattempt-cost: 1.00 lifetime: 1.00 auto-requeues: 0/1\n- [high] b.txt:1 — bad" \
        in ev["comments"]
    post = ev["slack"][0]
    assert post["cls"] == "worker-fault" and post["step"] == \
        "retrying automatically (1/1) with the findings in the brief."
    assert post["findings"] == ["- [high] b.txt:1 — bad"] and post["cap"] == 20.0
    assert "all 1 finding is inside" in post["reason"]
    assert any(c.startswith("blocked: gate: review blocking (worker-fault)") for c in ev["comments"])


def test_ticket_fault_never_requeues_and_names_the_outside_file(pipeline, monkeypatch):
    d, ev = pipeline
    _arm(d, ev, monkeypatch, _verdict("b.txt", "backend/app/compliance/api/views.py"))
    d.run_pipeline({"id": 1, "title": "x", "description": TOUCHED}, "task-1-x")
    row = d.ledger.get(1)
    assert row["triage"] == "ticket-fault" and ev["moved"] == ["blocked"] and row["auto_requeues"] == 0
    assert d.vk.reads == 0                                   # no board read: nothing to decide
    post = ev["slack"][0]
    assert "1 of 2 findings is outside" in post["reason"]
    assert post["step"].startswith("no planner ticket: amend the description")
    assert _comments(ev, "triage: ticket-fault")


def test_planner_ticket_gets_the_amendment_wording(pipeline, monkeypatch):
    d, ev = pipeline
    _arm(d, ev, monkeypatch, _verdict("other.py"))
    d.slack.bot_token, d.slack._thread_for = "xoxb-t", lambda tid: ("D1", "1.2")
    d.run_pipeline({"id": 1, "title": "x", "description": PLANNER}, "task-1-x")
    assert "planner will post a proposed amendment in this thread" in ev["slack"][0]["step"]
    assert "✅" in ev["slack"][0]["step"]


def test_a_thread_without_the_planner_marker_is_a_hand_written_ticket(pipeline, monkeypatch):
    d, ev = pipeline
    _arm(d, ev, monkeypatch, _verdict("other.py"))
    d.slack.bot_token, d.slack._thread_for = "xoxb-t", lambda tid: ("D1", "1.2")
    desc = "<p>do it</p><p>Source: https://x.slack.com/archives/D1/p1699999999000100</p><p>Touches: b.txt</p>"
    d.run_pipeline({"id": 1, "title": "x", "description": desc}, "task-1-x")
    assert ev["slack"][0]["step"].startswith("no planner ticket")
    assert slackthread.has_planner_marker(PLANNER) and not slackthread.has_planner_marker(desc)
    assert not slackthread.has_planner_marker("investigation x · ticket y without a Source line")


def test_no_touches_line_is_unclassified_and_not_requeued(pipeline, monkeypatch):
    d, ev = pipeline
    _arm(d, ev, monkeypatch, _verdict("b.txt"))
    d.run_pipeline({"id": 1, "title": "x", "description": "<p>do it</p>"}, "task-1-x")
    assert d.ledger.get(1)["triage"] == "unclassified" and ev["moved"] == ["blocked"]
    assert "no Touches line" in ev["slack"][0]["step"]


def test_cap_and_block_together_still_write_the_findings(pipeline, monkeypatch):
    d, ev = pipeline
    _arm(d, ev, monkeypatch, _verdict("b.txt"))
    object.__setattr__(d.cfg, "task_cap_usd", 0.9)        # worker 0.5 + review 0.5 reaches it
    d.run_pipeline({"id": 1, "title": "x", "description": TOUCHED}, "task-1-x")
    row = d.ledger.get(1)
    assert row["state"] == "blocked" and row["triage"] == "worker-fault" and d.ledger.findings(1)
    assert _comments(ev, "gate: review blocking") and _comments(ev, "triage: worker-fault")
    assert any(c.startswith("blocked: cap: task cost") for c in ev["comments"])
    assert ev["moved"] == ["blocked"] and row["auto_requeues"] == 0
    assert ev["slack"] and isinstance(ev["slack"][0], tuple)   # the generic blocked post, reason = cap


# --- reviewer faults -----------------------------------------------------------------------------
def test_no_verdict_with_commits_is_a_reviewer_fault_resumable_at_the_gates(pipeline, tmp_path, monkeypatch):
    d, ev = pipeline
    calls = _calls(tmp_path, monkeypatch)
    _arm(d, ev, monkeypatch, "looks fine to me", retries=1)
    d.run_pipeline({"id": 1, "title": "x", "description": TOUCHED}, "task-1-x")
    row = d.ledger.get(1)
    assert row["state"] == "blocked" and row["triage"] == "reviewer-fault" and row["resumable"] == 2
    prompts = [c["prompt"] for c in _read_calls(calls)]
    assert not any("Address every finding" in p for p in prompts)      # the worker was not re-run
    assert ev["moved"] == ["blocked"] and not _comments(ev, "requeue:")
    assert "only the gates re-run" in ev["slack"][0]["step"]
    assert d.ledger.findings(1)[0]["file"] == "-"
    assert "- [medium] -:0 — reviewer returned no valid JSON verdict" in _comments(ev, "triage:")[0]


def test_empty_findings_are_a_reviewer_fault_without_requeue(pipeline, monkeypatch):
    d, ev = pipeline
    _arm(d, ev, monkeypatch, _verdict())
    d.run_pipeline({"id": 1, "title": "x", "description": TOUCHED}, "task-1-x")
    row = d.ledger.get(1)
    assert row["triage"] == "reviewer-fault" and ev["moved"] == ["blocked"] and row["auto_requeues"] == 0
    assert "no finding names a repository path (no findings)" in ev["slack"][0]["reason"]


def test_empty_diff_is_a_restart_not_a_resume(tmp_path, repo, monkeypatch):
    d = _dispatcher(tmp_path, TARGET_REPO_PATH=str(repo))
    d.ledger.upsert_claim(1, "task-1-x", "task-1-x")
    posts = []
    d.move, d.comment = lambda *a: None, lambda *a: None
    d.slack.task_blocked_review = lambda tid, **kw: posts.append(kw)
    review = {"verdict": "block", "findings": [{"severity": "high", "file": "-", "line": 0,
                                                "note": "empty diff against base — nothing was changed"}]}
    tri = d._triage(1, review, TOUCHED, repo)
    d._block_review(1, review, tri, [], TOUCHED, repo, "main")
    assert d.ledger.get(1)["resumable"] == 0 and "nothing to resume" in posts[0]["step"]


# --- the guards ----------------------------------------------------------------------------------
def test_same_findings_stop_the_requeue_also_after_a_human_retry(pipeline, monkeypatch):
    d, ev = pipeline
    _arm(d, ev, monkeypatch, _verdict("b/b.txt", note="BAD at line 1"))
    d.ledger.set_findings(1, [{"severity": "low", "file": "b.txt", "line": 99, "note": "bad at line 99"}],
                          "worker-fault")
    assert d.ledger.consume_auto_marker(1) is False         # what a human r (or drag) does at claim
    d.run_pipeline({"id": 1, "title": "x", "description": TOUCHED}, "task-1-x")
    row = d.ledger.get(1)
    assert ev["moved"] == ["blocked"] and row["auto_requeues"] == 0 and not _comments(ev, "requeue:")
    assert ev["slack"][0]["step"].startswith("no automatic retry: same findings as the last attempt")
    assert "Ready" in ev["slack"][0]["step"]


def test_the_counter_stops_a_second_automatic_retry(pipeline, monkeypatch):
    d, ev = pipeline
    _arm(d, ev, monkeypatch, _verdict("b.txt"))
    d.ledger.update(1, auto_requeues=1)
    d.run_pipeline({"id": 1, "title": "x", "description": TOUCHED}, "task-1-x")
    assert ev["moved"] == ["blocked"] and "automatic retries used up (1/1)" in ev["slack"][0]["step"]
    assert "auto-requeues: 1/1" in _comments(ev, "triage:")[0]


def test_lifetime_cap_stops_the_requeue_and_is_named(pipeline, monkeypatch):
    d, ev = pipeline
    _arm(d, ev, monkeypatch, _verdict("b.txt"))
    d.ledger.update(1, lifetime_cost=11.0)                  # $12 after this $1 attempt
    object.__setattr__(d.cfg, "task_lifetime_cap_usd", 12.5)
    d.run_pipeline({"id": 1, "title": "x", "description": TOUCHED}, "task-1-x")
    step = ev["slack"][0]["step"]
    assert ev["moved"] == ["blocked"] and step.startswith("no automatic retry: lifetime cap")
    assert "$12.00" in step and "$12.50" in step and ev["slack"][0]["lifetime"] == 12.0


def test_paused_dispatching_and_the_daily_cap_stop_the_requeue(pipeline, monkeypatch):
    d, ev = pipeline
    _arm(d, ev, monkeypatch, _verdict("b.txt"))
    d.ledger.set_paused(True)
    d.run_pipeline({"id": 1, "title": "x", "description": TOUCHED}, "task-1-x")
    assert ev["moved"] == ["blocked"] and "dispatching is paused" in ev["slack"][0]["step"]
    d.ledger.set_paused(False)
    object.__setattr__(d.cfg, "daily_cap_usd", 0.5)
    assert d._requeue_guard(1, [{"file": "x.py", "note": "n"}], [], 1.0, 1.0) == "the daily cap is reached"


# --- the move: atomic and restart-safe -----------------------------------------------------------
def test_owner_r_in_the_window_skips_the_move(pipeline, monkeypatch):
    d, ev = pipeline
    _arm(d, ev, monkeypatch, _verdict("b.txt"), bucket="Ready")    # already moved by the owner
    d.run_pipeline({"id": 1, "title": "x", "description": TOUCHED}, "task-1-x")
    row = d.ledger.get(1)
    assert ev["moved"] == ["blocked"] and not _comments(ev, "requeue:")
    assert (row["auto_requeued"], row["requeue_pending"]) == (0, 0)   # not our move: the claim resets
    assert "moved by hand" in ev["slack"][0]["step"]
    assert d.ledger.consume_auto_marker(1) is False and d.ledger.get(1)["auto_requeues"] == 0


def test_an_unreadable_board_skips_the_move(pipeline, monkeypatch):
    d, ev = pipeline
    _arm(d, ev, monkeypatch, _verdict("b.txt"))
    d.vk.board = lambda *a: (_ for _ in ()).throw(RuntimeError("503"))
    d.run_pipeline({"id": 1, "title": "x", "description": TOUCHED}, "task-1-x")
    assert ev["moved"] == ["blocked"] and "board could not be read" in ev["slack"][0]["step"]
    assert d.ledger.get(1)["requeue_pending"] == 0


def test_restart_finishes_a_pending_requeue_once(tmp_path, monkeypatch):
    d = _dispatcher(tmp_path)
    moved, comments, said = [], [], []
    d.move = lambda tid, key: moved.append((tid, key))
    d.comment = lambda tid, text: comments.append(text)
    d._say = lambda tid, text, **k: said.append(text)
    d.vk = _BoardVK("Blocked")
    d.ledger.upsert_claim(1, "s", "s")
    d.ledger.update(1, state="blocked")
    d.ledger.begin_auto_requeue(1)                           # died here, before the move
    d.reap_orphans()
    assert moved == [(1, "ready")] and comments == ["requeue: automatic 1/1"]
    row = d.ledger.get(1)
    assert (row["requeue_pending"], row["auto_requeued"], row["auto_requeues"]) == (0, 1, 1)
    assert said and "1/1" in said[0]
    d.reap_orphans()                                         # nothing pending any more
    assert moved == [(1, "ready")] and len(comments) == 1


def test_restart_with_the_card_already_moved_only_clears_the_flag(tmp_path):
    d = _dispatcher(tmp_path)
    moved = []
    d.move = lambda tid, key: moved.append((tid, key))
    d.comment = lambda *a: None
    d.vk = _BoardVK("Ready")
    d.ledger.upsert_claim(1, "s", "s")
    d.ledger.update(1, state="blocked")
    d.ledger.begin_auto_requeue(1)
    d.reap_orphans()
    row = d.ledger.get(1)
    # a human moved it in the window: not our move, so the marker goes and the next claim resets
    assert moved == [] and row["requeue_pending"] == 0 and row["auto_requeued"] == 0


def test_restart_with_an_unreadable_board_keeps_the_pending_requeue(tmp_path):
    d = _dispatcher(tmp_path)
    moved = []
    d.move = lambda tid, key: moved.append((tid, key))
    d.comment = lambda *a: None

    class _Down:
        def board(self, *_):
            raise RuntimeError("503")
    d.vk = _Down()
    d.ledger.upsert_claim(1, "s", "s")
    d.ledger.update(1, state="blocked")
    d.ledger.begin_auto_requeue(1)
    d.reap_orphans()
    row = d.ledger.get(1)
    assert moved == [] and row["requeue_pending"] == 1 and row["auto_requeued"] == 1


def test_restart_leaves_a_claimed_row_alone(tmp_path):
    d = _dispatcher(tmp_path)
    moved = []
    d.move = lambda tid, key: moved.append((tid, key))
    d.comment = lambda *a: None
    d.vk = _BoardVK("Blocked")
    d.ledger.upsert_claim(1, "s", "s")
    d.ledger.begin_auto_requeue(1)             # moved and claimed, then crashed before the flag cleared
    d.ledger.update(1, state="working")
    d.reap_orphans()
    # reaped as an orphan (one move to Blocked), never re-queued by the pending pass
    assert moved == [(1, "blocked")] and d.ledger.get(1)["requeue_pending"] == 0


# --- the claim path ------------------------------------------------------------------------------
def _blocked_card(vk, tid=7, requeues="0/1"):
    vk.seed(tid, 3, "dispatched: node=vm1 session=x pid=1 workspace=w")
    vk.seed(tid, 4, "gate: review blocking\n- [high] b.txt:1 — bad")
    vk.seed(tid, 5, f"triage: worker-fault\nattempt-cost: 1.00 lifetime: 1.00 auto-requeues: {requeues}\n"
                    "- [high] b.txt:1 — bad &lt;x&gt;")
    vk.seed(tid, 6, "blocked: gate: review blocking (worker-fault)")
    vk.seed(tid, 7, "requeue: automatic 1/1")
    vk.seed(tid, 8, "a human's remark")


def test_reclaim_posts_the_new_claim_before_deleting_the_old_comments(tmp_path):
    vk = FakeVK([_t(7)])
    _blocked_card(vk)
    order = []
    comment, delete = vk.comment, vk.delete_comment
    vk.comment = lambda tid, text: (order.append(("post", text)), comment(tid, text))
    vk.delete_comment = lambda tid, cid: (order.append(("delete", cid)), delete(tid, cid))
    d = _node(tmp_path, vk)
    d.ledger.upsert_claim(7, "task-7-t", "task-7-t")
    d.ledger.set_findings(7, [{"file": "b.txt", "line": 1, "note": "bad"}], "worker-fault")
    d.ledger.update(7, state="blocked")
    assert len(_claim(d, vk.ready[0])) == 1
    assert order[0][0] == "post" and order[0][1].startswith("<p>dispatched: node=vm1")
    assert [cid for k, cid in order[1:]] == [3, 4, 5, 6, 7]  # every pipeline comment below the claim
    left = [c["comment"] for c in vk.comments(7)]
    assert len(left) == 2 and "a human's remark" in left[0] and "node=vm1" in left[1]


def test_another_node_seeds_findings_and_counter_from_the_triage_comment(tmp_path):
    vk = FakeVK([_t(7)])
    _blocked_card(vk, requeues="1/1")
    vk.store[7] = [c for c in vk.store[7] if c["id"] != 3]    # node A's claim is gone (release-claim --clear)
    d = _node(tmp_path, vk)                                   # node B: no ledger row at all
    assert len(_claim(d, vk.ready[0])) == 1
    row = d.ledger.get(7)
    # the triage comment says 1/1 and the `requeue: automatic 1/1` line agrees: counter 1
    assert row["triage"] == "worker-fault" and row["auto_requeues"] == 1 and row["auto_requeued"] == 0
    assert d.ledger.findings(7) == [{"severity": "high", "file": "b.txt", "line": 1, "note": "bad <x>"}]
    assert [c["id"] for c in vk.comments(7)] == [8, 101]      # the triage comment was read, then deleted
    # a further worker fault on node B does not requeue: the counter came with the card
    assert d._requeue_guard(7, [{"file": "b.txt", "note": "other"}], [], 1.0, 1.0) == \
        "automatic retries used up (1/1)"


def test_own_requeue_keeps_the_counter_and_any_other_move_resets_it(tmp_path):
    vk = FakeVK([_t(7)])
    d = _node(tmp_path, vk)
    d.ledger.upsert_claim(7, "task-7-t", "task-7-t")
    d.ledger.set_findings(7, [{"file": "b.txt", "note": "bad"}], "worker-fault")
    d.ledger.update(7, state="blocked")
    d.ledger.begin_auto_requeue(7)
    d.ledger.end_auto_requeue(7)                              # the pipeline's own move to Ready
    assert len(_claim(d, vk.ready[0])) == 1
    row = d.ledger.get(7)
    assert row["auto_requeues"] == 1 and row["auto_requeued"] == 0 and row["state"] == "claimed"
    assert d.ledger.findings(7)                               # still known to the new attempt
    # the planner's ✅ move (or a drag, or r): no marker
    d.ledger.update(7, state="blocked")
    vk.ready = [_t(7)]
    assert len(_claim(d, vk.ready[0])) == 1
    assert d.ledger.get(7)["auto_requeues"] == 0


def test_the_next_attempt_gets_the_findings_in_its_brief(pipeline, tmp_path, monkeypatch):
    d, _ev = pipeline
    calls = _calls(tmp_path, monkeypatch)
    d.ledger.set_findings(1, [{"severity": "important", "file": "backend/app/compliance/api/views.py",
                               "line": 256, "note": "Identical buggy get_or_create"}], "ticket-fault")
    amended = "<p>do it</p><p>Touches: b.txt, backend/app/compliance/api/views.py</p>"
    d.run_pipeline({"id": 1, "title": "x", "description": amended}, "task-1-x")
    brief = _read_calls(calls)[0]["prompt"]
    assert "## Previous attempt" in brief and "views.py:256 — Identical buggy get_or_create" in brief
    assert "Touches: b.txt, backend/app/compliance/api/views.py" in brief
    assert d.ledger.get(1)["state"] == "pr_open"


# --- the Slack post ------------------------------------------------------------------------------
class _Http:
    def __init__(self):
        self.texts = []

    def __call__(self, url, **kw):
        self.texts.append(kw["json"]["text"])
        return type("R", (), {"json": lambda s: {"ok": True}})()


def test_review_block_post_lists_class_findings_spend_and_next_step():
    http = _Http()
    s = Slack("https://hooks/x", "xoxb-t", thread_for=lambda t: ("D1", "1.2"), http_post=http)
    findings = [f"- [important] backend/app/compliance/api/views.py:{n} — Identical buggy get_or_create"
                for n in range(256, 266)]
    s.task_blocked_review(859, slug="task-859-engagement", cls="ticket-fault",
                          reason="1 of 1 findings is outside the ticket's Touches line",
                          findings=findings, max_lines=8, cost=3.8, lifetime=3.8, cap=20.0,
                          step=triage.next_step("ticket-fault", None, True), link="https://v/tasks/859")
    text = http.texts[0]
    for needle in (":no_entry: Task 859 *blocked by the review gate* (task-859-engagement)",
                   "*Class:* ticket-fault — 1 of 1 findings is outside the ticket's Touches line",
                   "*Findings:*", "views.py:256 — Identical buggy get_or_create", "views.py:263",
                   "… and 2 more on the card",
                   "*Spent:* $3.80 this attempt ($3.80 over the task's life, cap $20.00)",
                   "*Next:* the planner will post a proposed amendment in this thread; ✅ *that* post re-queues the card.",
                   "https://v/tasks/859"):
        assert needle in text, needle
    assert "views.py:264" not in text and text.count("- [important]") == 8
    assert s.has_thread(859)


@pytest.mark.parametrize("step", ["retrying automatically (1/1) with the findings in the brief.",
                                  ("no planner ticket: amend the description (its Touches line) by hand, "
                                   "then drag the card to Ready (or press r in the dashboard).")])
def test_review_block_post_falls_back_to_the_webhook_without_a_thread(monkeypatch, step):
    sent = []
    monkeypatch.setattr("dispatcher.notify.requests.post", lambda url, data=None, **kw: sent.append(data))
    s = Slack("https://hooks/x")
    s.task_blocked_review(1, slug="", cls="worker-fault", reason="r", findings=[], max_lines=8,
                          cost=1.0, lifetime=2.0, cap=20.0, step=step, link="https://v/tasks/1")
    text = json.loads(sent[0])["text"]
    assert len(sent) == 1 and step in text and "*Findings:*" not in text
    assert "Task 1 *blocked by the review gate*\n" in text


# --- dashboard and detail ------------------------------------------------------------------------
def test_phase_and_status_show_the_queued_automatic_retry(tmp_path):
    from dispatcher import dashboard, detail

    from .test_gaps import _cfg

    none = {"worker": None, "reviewer": None, "gate": None}
    assert detail.derive_phase("blocked", none, auto_retry="1/1") == "queued: automatic retry 1/1"
    assert "needs a decision" in detail.derive_phase("blocked", none)
    cfg = _cfg(tmp_path)
    d = _dispatcher(tmp_path)
    d.ledger.upsert_claim(1, "task-1-x", "task-1-x")
    d.ledger.set_findings(1, [{"severity": "important", "file": "backend/app/compliance/api/views.py",
                               "line": 256, "note": "Identical buggy get_or_create"}], "ticket-fault")
    d.ledger.update(1, state="blocked")
    det = detail.task_detail(cfg, d.ledger, 1, tmp_path / "logs", table=[])
    assert det["triage"] == "ticket-fault" and det["auto_requeues"] == 0 and det["max_auto_requeues"] == 1
    text = detail.format_detail(det)
    assert "Triage     ticket-fault · auto-requeues 0/1" in text
    assert "- [important] backend/app/compliance/api/views.py:256 — Identical buggy get_or_create" in text
    assert det["phase"] == "blocked - needs a decision"
    st = dashboard.gather_status(cfg, d.ledger, logs_root=tmp_path)
    assert st["tasks"][0]["triage"] == "ticket-fault" and st["tasks"][0]["phase"] == ""
    d.ledger.begin_auto_requeue(1)
    d.ledger.end_auto_requeue(1)                              # the pipeline's own move to Ready
    det = detail.task_detail(cfg, d.ledger, 1, tmp_path / "logs", table=[])
    assert det["phase"] == "queued: automatic retry 1/1" and "Phase      queued: automatic retry 1/1" \
        in detail.format_detail(det)
    t = dashboard.gather_status(cfg, d.ledger, logs_root=tmp_path)["tasks"][0]
    assert t["phase"] == "queued: automatic retry 1/1" and t["activity"] == t["phase"]
    assert "queued: automatic retry 1/1" in dashboard.snapshot_text(cfg, d.ledger, logs_root=tmp_path)
