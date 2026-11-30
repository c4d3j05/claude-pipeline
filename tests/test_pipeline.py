"""Unit tests for the dispatcher's pure logic (no network, no subprocess)."""

from __future__ import annotations

import tempfile
from pathlib import Path

from dispatcher import config as cfgmod
from dispatcher import dashboard, prompt, stream
from dispatcher.cleanup import task_id_from_branch
from dispatcher.db import Ledger


# --- slug / prompt ------------------------------------------------------
def test_slugify_and_task_slug():
    assert prompt.slugify("Add Email/Password Login!") == "add-emailpassword-login"
    assert prompt.task_slug(123, "Session persistence / auto-login") == "task-123-session-persistence-auto-login"
    assert prompt.task_slug(9, "") == "task-9-task"


def test_acceptance_criteria_extraction():
    desc = (
        "<h3>Purpose</h3><p>Do a thing.</p>"
        "<h3>Definition of Done</h3><ul>"
        "<li>Valid login returns 200</li>"
        "<li>Wrong password returns 401</li></ul>"
    )
    crit = prompt.acceptance_criteria(desc)
    assert "Valid login returns 200" in crit
    assert "Wrong password returns 401" in crit


PLANNER_DESC = (
    "### Purpose\nFeature: why it exists\n\n### Contract\n1. open the screen\n\n"
    "### Dependencies\nnone\n\n### Reference\n- app/x.py\n\n"
    "### Definition of Done\n- [ ] saving works\n- [ ] A test asserts the behaviour.\n\n"
    "Source: https://x.slack.com/archives/D1/p10 · investigation ab12 · ticket a"
)


def test_criteria_from_a_planner_description_exclude_the_source_line():
    assert prompt.acceptance_criteria(PLANNER_DESC) == [
        "saving works", "A test asserts the behaviour."]


def test_markdown_section_after_definition_of_done_is_not_a_criterion():
    desc = "### Definition of Done\n- [ ] one\n- [ ] two\n\n### Reference\n- app/x.py\n- app/y.py"
    assert prompt.acceptance_criteria(desc) == ["one", "two"]


def test_html_section_after_definition_of_done_is_not_a_criterion():
    desc = ("<h3>Definition of Done</h3><ul><li>one</li><li>two</li></ul>"
            "<h3>Reference</h3><ul><li>app/x.py</li></ul>")
    assert prompt.acceptance_criteria(desc) == ["one", "two"]


def test_older_colon_headings_still_end_the_section():
    desc = "Definition of Done\n- one\n- two\nNotes:\n- not a criterion"
    assert prompt.acceptance_criteria(desc) == ["one", "two"]


def test_a_description_with_the_checklist_last_and_no_trailing_text_is_unchanged():
    desc = "<h3>Purpose</h3><p>x</p><h3>Acceptance criteria</h3><ul><li>a</li><li>b</li></ul>"
    assert prompt.acceptance_criteria(desc) == ["a", "b"]


def test_a_criterion_that_mentions_the_heading_words_is_kept():
    desc = "### Definition of Done\n- the definition of done is shown on the card\n- second"
    assert prompt.acceptance_criteria(desc) == ["the definition of done is shown on the card", "second"]


def test_no_definition_of_done_gives_no_criteria():
    assert prompt.acceptance_criteria("### Purpose\nsomething\n\nSource: https://x") == []


def test_worker_prompt_contains_rules():
    p = prompt.worker_prompt(7, "Do X", "<p>details</p>", "task-7-do-x")
    assert "Do NOT push" in p
    assert "BLOCKED:" in p
    assert "task-7-do-x" in p
    assert "NTREE_WORKSPACE" in p


# --- stream parsing -----------------------------------------------------
def test_stream_parse_result_and_session():
    lines = [
        '{"type":"system","subtype":"init","session_id":"abc-123"}',
        '{"type":"assistant","message":{"content":[{"type":"text","text":"working"},{"type":"tool_use","name":"Edit"}]}}',
        '{"type":"assistant","message":{"content":[{"type":"text","text":"BLOCKED: missing API key"}]}}',
        '{"type":"result","total_cost_usd":0.42,"duration_ms":1000,"num_turns":5,"is_error":false,"result":"done summary"}',
    ]
    r = stream.parse_lines(lines)
    assert r.session_id == "abc-123"
    assert r.tool_uses == 1
    assert r.cost_usd == 0.42
    assert r.num_turns == 5
    assert stream.blocked_reason(r) == "missing API key"


def test_stream_permission_denials():
    lines = [
        '{"type":"user","message":{"content":[{"type":"tool_result","is_error":true,"content":"permission denied for Bash(git push)"}]}}',
    ]
    r = stream.parse_lines(lines)
    assert len(r.permission_denials) == 1


# --- cleanup branch parsing --------------------------------------------
def test_task_id_from_branch():
    assert task_id_from_branch("task-123-foo-bar") == 123
    assert task_id_from_branch("feature/x") is None


# --- ledger cost + state ------------------------------------------------
def test_ledger_cost_and_state():
    with tempfile.TemporaryDirectory() as d:
        led = Ledger(Path(d) / "t.db")
        led.upsert_claim(1, "task-1-x", "task-1-x")
        assert led.active_count() == 1
        led.add_cost(1, 1.25)
        led.add_cost(1, 0.75)
        assert led.get(1)["cost_usd"] == 2.0
        assert led.today_cost() == 2.0
        assert not led.cap_already_notified()
        led.mark_cap_notified()
        assert led.cap_already_notified()
        led.update(1, state="done")
        assert led.active_count() == 0
        led.close()


# --- control: pause + cancel -------------------------------------------
def test_ledger_pause_and_cancel():
    with tempfile.TemporaryDirectory() as d:
        led = Ledger(Path(d) / "t.db")
        assert led.is_paused() is False
        led.set_paused(True)
        assert led.is_paused() is True
        led.upsert_claim(7, "task-7-x", "task-7-x")
        led.update(7, state="working")
        assert led.cancel_requested(7) is False
        led.request_cancel(7)
        assert led.cancel_requested(7) is True
        assert [r["task_id"] for r in led.pending_cancels()] == [7]
        led.delete_task(7)
        assert led.get(7) is None
        led.close()


# --- config hot-reload + .env editing ----------------------------------
def test_config_file_wins_and_set_values():
    with tempfile.TemporaryDirectory() as d:
        envf = Path(d) / ".env"
        envf.write_text("MAX_WORKERS=2\nDAILY_CAP_USD=25\nVIKUNJA_PROJECT_ID=49\n")
        cfg = cfgmod.load(str(envf))
        assert cfg.max_workers == 2 and cfg.daily_cap_usd == 25.0 and cfg.project_id == 49
        # Editing the file changes what the next load() sees (hot-reload path).
        cfgmod.set_values(str(envf), {"MAX_WORKERS": "5"})
        assert cfgmod.load(str(envf)).max_workers == 5
        # set_values preserves the other keys.
        assert cfgmod.load(str(envf)).project_id == 49


def test_hot_reload_takes_only_hot_keys():
    with tempfile.TemporaryDirectory() as d:
        envf = Path(d) / ".env"
        envf.write_text("MAX_WORKERS=2\nVIKUNJA_PROJECT_ID=49\nTARGET_REPO_PATH=/a\n")
        cfg = cfgmod.load(str(envf))
        cfgmod.set_values(
            str(envf), {"MAX_WORKERS": "6", "VIKUNJA_PROJECT_ID": "50", "TARGET_REPO_PATH": "/b"}
        )
        new = cfgmod.hot_reload(cfg, str(envf))
        assert new.max_workers == 6
        assert new.project_id == 49 and new.repo_path == Path("/a")


# --- dashboard status gathering ----------------------------------------
def test_gather_status_and_snapshot():
    with tempfile.TemporaryDirectory() as d:
        envf = Path(d) / ".env"
        envf.write_text("MAX_WORKERS=2\nDAILY_CAP_USD=25\n")
        cfg = cfgmod.load(str(envf))
        led = Ledger(Path(d) / "t.db")
        led.upsert_claim(650, "task-650-x", "task-650-x")
        led.update(650, state="working")
        led.add_cost(650, 0.5)
        st = dashboard.gather_status(cfg, led, logs_root=Path(d))
        assert st["active"] == 1 and st["max_workers"] == 2
        assert st["tasks"][0]["task_id"] == 650
        text = dashboard.snapshot_text(cfg, led, logs_root=Path(d))
        assert "650" in text and "working" in text
        led.close()


TICKET_DESC = (
    "### Purpose\nFeature: contact role\n\n"
    "### Definition of Done\n"
    "- [ ] Edit contact and the New Account contact panel have a free-text Role field\n"
    "- [x] A test asserts the behaviour and passes under the repo's test command.\n"
    "- [ ] No new lint errors; no changes to existing migrations; nothing pushed.\n\n"
    "Release: R-4 · branch release/r-4\n"
    "Source: https://ignify-io.slack.com/archives/C0CKZ58NUAJ/p1795872799361749 · investigation fb728c1e"
    " · ticket contact-signer · explorer 22521c2854df\n"
    "Touches: frontend/src/views/AccountDetailView.vue, backend/app/clients/api/views.py"
)


def test_trailer_lines_after_the_definition_of_done_are_not_criteria():
    crit = prompt.acceptance_criteria(TICKET_DESC)
    assert len(crit) == 3
    assert not any(c.startswith(("Release", "Source", "Touches")) or "release/r-4" in c for c in crit)
    # the same trailer in any order, and as HTML paragraphs
    shuffled = TICKET_DESC.replace("Release: R-4 · branch release/r-4\n", "").replace(
        "Touches:", "Release: R-4 · branch release/r-4\nTouches:")
    assert prompt.acceptance_criteria(shuffled) == crit
    html_desc = ("<h3>Definition of Done</h3><ul><li>one</li></ul>"
                 "<p>Release: R-4 · branch release/r-4</p><p>Touches: a.py</p>")
    assert prompt.acceptance_criteria(html_desc) == ["one"]


VERIFICATION_SECTION = (
    "### Verification\n"
    "- Steps:\n"
    "  1. Log in as OWNER\n"
    "  2. Open a company account with fiscal year-end January 31 > New engagement\n"
    "- Expected: A T2 obligation covers the corporation's fiscal period (2026-02-01 to 2027-01-31)\n"
    "- Data state: Occurrences created before the fix keep the work-window period. Verify on a record"
    " created after the fix is deployed; never judge rows that existed before it.\n"
    "- Previous attempt: task #859 merged in R-4 at af29cd3 did not hold on UAT.\n\n"
)


def test_a_verification_section_before_the_definition_of_done_is_not_a_criterion():
    # planner change verification-section: the section sits between the ticket's own sections and the
    # Definition of Done. The worker and reviewer see it in the stripped description; the criteria are
    # the Definition of Done items only.
    desc = TICKET_DESC.replace("### Definition of Done\n", VERIFICATION_SECTION + "### Definition of Done\n")
    assert prompt.acceptance_criteria(desc) == prompt.acceptance_criteria(TICKET_DESC)
    wp = prompt.worker_prompt(1, "t", desc, "task-1-t")
    assert "never judge rows that existed before it" in wp
    assert "Previous attempt: task #859" in wp
    assert "- [ ] Expected:" not in wp and "- [ ] Steps:" not in wp
    # the same section as planner's HTML
    html_desc = ("<h3>Verification</h3><ul><li>Steps:<ol><li>Log in</li></ol></li><li>Expected: ok</li>"
                 "<li>Data state: fresh rows only</li></ul>"
                 "<h3>Definition of Done</h3><ul><li>one</li></ul><p>Touches: a.py</p>")
    assert prompt.acceptance_criteria(html_desc) == ["one"]


def test_criteria_carry_no_checkbox_prefix_into_the_pr_and_worker_prompts():
    from types import SimpleNamespace

    from dispatcher import pr as prmod
    cfg = SimpleNamespace(vikunja_url="https://v/api/v1")
    assert prompt.acceptance_criteria(TICKET_DESC)[:2] == [
        "Edit contact and the New Account contact panel have a free-text Role field",
        "A test asserts the behaviour and passes under the repo's test command."]
    wp = prompt.worker_prompt(1, "t", TICKET_DESC, "task-1-t")
    assert "- [ ] Edit contact" in wp and "[ ] [ ]" not in wp and "[ ] [x]" not in wp
    body = prmod.build_body(cfg=cfg, task_id=1, task_title="t", description_html=TICKET_DESC,
                            worker_summary="s", review={"verdict": "pass"}, session_id="x", cost_usd=1.0)
    assert "- [x] Edit contact" in body and "[x] [ ]" not in body
    body = prmod.build_body(cfg=cfg, task_id=1, task_title="t", description_html=TICKET_DESC,
                            worker_summary="s", review={"verdict": "block"}, session_id="x", cost_usd=1.0)
    assert "- [ ] Edit contact" in body and "[ ] [ ]" not in body


# --- ledger: review triage columns (OpenSpec review-triage) ---------------
def test_triage_columns_survive_a_requeue_and_are_cleared_on_done():
    with tempfile.TemporaryDirectory() as d:
        led = Ledger(Path(d) / "t.db")
        led.upsert_claim(1, "s", "s")
        led.set_findings(1, [{"severity": "high", "file": "a.py", "line": 3, "note": "n"}], "worker-fault")
        assert led.findings(1) == [{"severity": "high", "file": "a.py", "line": 3, "note": "n"}]
        assert led.begin_auto_requeue(1) == 1
        row = led.get(1)
        assert (row["requeue_pending"], row["auto_requeues"], row["auto_requeued"]) == (1, 1, 1)
        assert [r["task_id"] for r in led.pending_requeues()] == [1]
        led.end_auto_requeue(1)
        assert led.get(1)["requeue_pending"] == 0 and led.pending_requeues() == []
        led.upsert_claim(1, "s", "s")                       # a new attempt keeps all of them
        row = led.get(1)
        assert row["triage"] == "worker-fault" and led.findings(1) and row["auto_requeues"] == 1
        assert row["auto_requeued"] == 1
        led.clear_triage(1)
        row = led.get(1)
        assert row["findings"] is None and row["triage"] is None and row["auto_requeues"] == 0
        led.update(1, findings="not json")
        assert led.findings(1) == []
        led.close()


def test_consume_auto_marker_tells_the_pipelines_move_from_a_humans():
    with tempfile.TemporaryDirectory() as d:
        led = Ledger(Path(d) / "t.db")
        led.upsert_claim(1, "s", "s")
        led.begin_auto_requeue(1)
        led.end_auto_requeue(1)
        assert led.consume_auto_marker(1) is True           # our own move: the counter stays
        assert led.get(1)["auto_requeues"] == 1 and led.get(1)["auto_requeued"] == 0
        assert led.consume_auto_marker(1) is False          # anyone else's move: it restarts
        assert led.get(1)["auto_requeues"] == 0
        led.begin_auto_requeue(1)
        led.end_auto_requeue(1, moved=False)                # skipped move: not ours either
        assert led.get(1)["auto_requeued"] == 0 and led.get(1)["requeue_pending"] == 0
        led.seed_triage(1, [{"file": "b.py"}], "ticket-fault", 2)
        assert led.get(1)["auto_requeues"] == 2 and led.get(1)["triage"] == "ticket-fault"
        led.close()


def test_triage_settings_load_with_defaults_and_hot_reload():
    with tempfile.TemporaryDirectory() as d:
        envf = Path(d) / ".env"
        envf.write_text("MAX_WORKERS=2\n")
        cfg = cfgmod.load(str(envf))
        assert (cfg.max_auto_requeues, cfg.task_lifetime_cap_usd, cfg.triage_slack_findings) == (1, 20.0, 8)
        cfgmod.set_values(str(envf), {"MAX_AUTO_REQUEUES": "3", "TASK_LIFETIME_CAP_USD": "35.5",
                                      "TRIAGE_SLACK_FINDINGS": "2"})
        new = cfgmod.hot_reload(cfg, str(envf))
        assert new.max_auto_requeues == 3 and new.task_lifetime_cap_usd == 35.5
        assert new.triage_slack_findings == 8                 # .env only, not hot
        assert cfgmod.load(str(envf)).triage_slack_findings == 2
