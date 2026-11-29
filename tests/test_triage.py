"""Review triage (OpenSpec change review-triage): classification, identical findings, the
`triage:` comment and the next-step wording. Pure logic, no network."""

from __future__ import annotations

import pytest

from dispatcher import prompt, triage
from dispatcher.nodes import PIPELINE_PREFIXES, is_pipeline_comment

SERVICE = "backend/app/compliance/services/run_instantiation_service.py"
TESTS = "backend/app/compliance/tests/"
VIEW = "backend/app/compliance/api/views.py"
TOUCHES = [SERVICE, TESTS]


def _f(file, note="Identical buggy get_or_create", severity="important", line=256):
    return {"severity": severity, "file": file, "line": line, "note": note}


# --- classification -------------------------------------------------------------------------------
def test_finding_outside_touches_is_a_ticket_fault():
    t = triage.classify([_f(VIEW)], TOUCHES)
    assert t.cls == "ticket-fault" and [f["file"] for f in t.outside] == [VIEW] and t.inside == []
    assert "1 of 1 finding is outside" in t.reason()


def test_all_findings_inside_touches_is_a_worker_fault():
    t = triage.classify([_f(SERVICE), _f(TESTS + "test_runs.py")], TOUCHES)
    assert t.cls == "worker-fault" and len(t.inside) == 2 and t.outside == []
    assert "all 2 findings are inside" in t.reason()


def test_mixed_findings_are_a_ticket_fault():
    t = triage.classify([_f(SERVICE), _f(VIEW)], TOUCHES)
    assert t.cls == "ticket-fault" and len(t.inside) == 1 and len(t.outside) == 1
    assert "1 of 2 findings is outside" in t.reason()


def test_diff_header_prefix_and_absolute_paths_count_as_inside():
    assert triage.classify([_f("b/" + SERVICE)], TOUCHES).cls == "worker-fault"
    assert triage.classify([_f("a/" + SERVICE)], TOUCHES).cls == "worker-fault"
    assert triage.classify([_f("./" + SERVICE)], TOUCHES).cls == "worker-fault"
    assert triage.classify([_f("/" + SERVICE)], TOUCHES).cls == "worker-fault"
    t = triage.classify([_f("/w/.ntree/task-1/" + SERVICE)], TOUCHES, worktree="/w/.ntree/task-1")
    assert t.cls == "worker-fault" and t.inside[0]["file"] == SERVICE
    assert triage.normalise_path("b/x.py") == "x.py" and triage.normalise_path("b/") == "b/"
    assert triage.normalise_path("abc/x.py") == "abc/x.py"           # only the exact `a/` `b/` prefixes
    assert triage.normalise_path(None) == "" and triage.normalise_path("  ") == ""


def test_finding_under_a_directory_entry_is_inside():
    t = triage.classify([_f(TESTS + "test_runs.py")], TOUCHES)
    assert t.cls == "worker-fault"
    assert triage.inside("backend/app/compliance/tests_other.py", TOUCHES) is False


def test_hot_path_in_another_app_is_outside():
    t = triage.classify([_f("backend/app/y/migrations/0007.py")], ["backend/app/x/migrations/0001.py"])
    assert t.cls == "ticket-fault"


def test_no_touches_line_is_unclassified():
    t = triage.classify([_f(VIEW)], [])
    assert t.cls == "unclassified" and t.outside and "no Touches line" in t.reason()
    assert triage.classify([_f(VIEW)], None).cls == "unclassified"


@pytest.mark.parametrize("files", [["-"], [""], ["general"], ["multiple"], ["-", "general"],
                                   ["not a path"], [None]])
def test_marker_only_findings_are_a_reviewer_fault(files):
    t = triage.classify([_f(f, note="reviewer returned no valid JSON verdict") for f in files], TOUCHES)
    assert t.cls == "reviewer-fault" and len(t.markers) == len(files) and t.real == []
    assert "no finding names a repository path" in t.reason()
    assert "no valid JSON verdict" in t.reason()


def test_empty_findings_are_a_reviewer_fault():
    t = triage.classify([], TOUCHES)
    assert t.cls == "reviewer-fault" and t.markers == [] and "no findings" in t.reason()
    assert triage.classify(None, []).cls == "reviewer-fault"


def test_markers_next_to_real_findings_do_not_change_the_class():
    t = triage.classify([_f("-", note="diff truncated"), _f(SERVICE)], TOUCHES)
    assert t.cls == "worker-fault" and len(t.markers) == 1 and len(t.inside) == 1


def test_severity_and_note_are_ignored():
    for sev in ("critical", "low", "", None, "style"):
        assert triage.classify([_f(SERVICE, severity=sev, note="anything at all")], TOUCHES).cls == "worker-fault"
        assert triage.classify([_f(VIEW, severity=sev, note="")], TOUCHES).cls == "ticket-fault"


def test_is_path_heuristics():
    assert triage.is_path("a.py") and triage.is_path("dir/file") and triage.is_path("b/x/y.vue")
    assert not triage.is_path("-") and not triage.is_path("") and not triage.is_path("README")
    assert not triage.is_path("the view") and not triage.is_path(None) and not triage.is_path("N/A")
    assert triage.is_path("Makefile") and triage.is_path("Dockerfile") and triage.is_path("LICENSE")


def test_marker_only_block_is_the_reviewers_fault_only_for_its_own_markers():
    own = [_f("-", note="reviewer returned no valid JSON verdict")]
    assert triage.classify(own, ["a.py"]).cls == triage.REVIEWER_FAULT
    assert triage.classify([], ["a.py"]).cls == triage.REVIEWER_FAULT
    prose = [_f("-", note="AC 2 (export button) not implemented")]
    assert triage.classify(prose, ["a.py"]).cls == triage.UNCLASSIFIED     # the worker must see it
    mixed = [_f("-", note="empty diff against base"), _f("-", note="no tests added")]
    assert triage.classify(mixed, ["a.py"]).cls == triage.UNCLASSIFIED


def test_requeue_count_is_parsed_from_the_comment():
    assert triage.parse_requeue_count("<p>requeue: automatic 1/1</p>") == 1
    assert triage.parse_requeue_count("requeue: automatic 2/3") == 2
    assert triage.parse_requeue_count("blocked: gate") is None


def test_empty_diff_marker_is_recognised():
    assert triage.is_empty_diff([_f("-", note="empty diff against base — nothing was changed")])
    assert not triage.is_empty_diff([_f("-", note="reviewer returned no valid JSON verdict")])
    assert not triage.is_empty_diff([])


# --- identical findings ---------------------------------------------------------------------------
def test_same_findings_ignores_line_numbers_case_and_whitespace():
    a = [_f(VIEW, "Identical  buggy get_or_create at line 256", line=256)]
    b = [_f(VIEW, "identical buggy get_or_create at line 301", line=301)]
    assert triage.same_findings(a, b)
    c = [_f("b/" + VIEW, "IDENTICAL buggy get_or_create at LINE 12", line=12)]
    assert triage.same_findings(a, c)                      # a/ b/ prefixes do not matter either
    assert triage.same_findings([_f(VIEW, "see views.py:12")], [_f(VIEW, "see views.py:99")])


def test_a_superset_or_a_different_note_is_not_the_same():
    a = [_f(VIEW)]
    assert not triage.same_findings(a, a + [_f(SERVICE, "other")])
    assert not triage.same_findings(a, [_f(VIEW, "another problem")])
    assert not triage.same_findings(a, [_f(SERVICE)])
    assert not triage.same_findings(a, [])
    assert triage.same_findings([], []) and triage.same_findings(None, [])
    assert triage.same_findings(a + a, a + a) and not triage.same_findings(a + a, a)   # a multiset


# --- the triage: comment --------------------------------------------------------------------------
def test_comment_text_matches_the_integration_spec():
    text = triage.comment_text("ticket-fault", 3.8, 3.8, 0, 1, [_f(VIEW, "Identical buggy get_or_create")])
    assert text == ("triage: ticket-fault\n"
                    "attempt-cost: 3.80 lifetime: 3.80 auto-requeues: 0/1\n"
                    f"- [important] {VIEW}:256 — Identical buggy get_or_create")
    assert is_pipeline_comment(f"<p>{text}</p>") and "triage:" in PIPELINE_PREFIXES
    for p in ("requeue:", "waiting:", "closed without merge", "gate:", "blocked:", "pr:", "cap:"):
        assert p in PIPELINE_PREFIXES


def test_comment_round_trip_with_html_and_multiline_notes():
    findings = [_f(VIEW, "uses <b> & 'quotes'\n  across\tlines", line=12),
                _f("-", "empty diff against base — nothing was changed", severity="high", line=0),
                _f("b/" + SERVICE, "missing line", line=None),
                {"severity": "", "file": None, "line": "x", "note": None}]
    text = triage.comment_text("reviewer-fault", 0.5, 12.25, 1, 2, findings)
    lines = text.splitlines()
    assert lines[2] == f"- [important] {VIEW}:12 — uses &lt;b&gt; &amp; 'quotes' across lines"
    assert lines[3].startswith("- [high] -:0 — empty diff against base")
    assert lines[4] == f"- [important] {SERVICE}:0 — missing line"      # b/ stripped, no line -> 0
    assert lines[5] == "- [?] -:0 — "
    parsed = triage.parse_comment(f"<p>{text}</p>")
    assert parsed is not None and parsed.cls == "reviewer-fault"
    assert (parsed.attempt_cost, parsed.lifetime, parsed.auto_requeues, parsed.max_auto_requeues) == (0.5, 12.25, 1, 2)
    assert parsed.findings[0] == {"severity": "important", "file": VIEW, "line": 12,
                                  "note": "uses <b> & 'quotes' across lines"}
    assert parsed.findings[1]["file"] == "-" and parsed.findings[1]["line"] == 0
    assert parsed.findings[2]["file"] == SERVICE
    assert len(parsed.findings) == 4
    # what Vikunja's editor makes of the newlines
    html = "<p>" + "<br>".join(lines) + "</p>"
    assert triage.parse_comment(html) == parsed


def test_parse_comment_rejects_other_comments_and_tolerates_metadata_lines():
    assert triage.parse_comment("<p>gate: review blocking\n- [x] a.py:1 — n</p>") is None
    assert triage.parse_comment("") is None and triage.parse_comment(None) is None
    assert triage.parse_comment("<p>triage: nonsense</p>") is None
    p = triage.parse_comment("<p>triage: worker-fault\nsome future metadata line\n"
                             "attempt-cost: 1.00 lifetime: 2.00 auto-requeues: 1/1</p>")
    assert p and p.cls == "worker-fault" and p.findings == [] and p.auto_requeues == 1


# --- next step and prompt -------------------------------------------------------------------------
def test_next_step_wording_per_class():
    assert triage.next_step("worker-fault", None, False, k=1, n=1) == \
        "retrying automatically (1/1) with the findings in the brief."
    s = triage.next_step("worker-fault", "same findings as the last attempt", True)
    assert s.startswith("no automatic retry: same findings as the last attempt") and "Ready" in s
    planner = triage.next_step("ticket-fault", None, True)
    assert "planner will post a proposed amendment in this thread" in planner and "✅" in planner
    hand = triage.next_step("ticket-fault", None, False)
    assert "amend the description" in hand and "drag the card to Ready" in hand
    assert "nothing to resume" in triage.next_step("reviewer-fault", "empty diff against base", True)
    assert "only the gates re-run" in triage.next_step("reviewer-fault", "no valid JSON verdict", True)
    assert "no Touches line" in triage.next_step("unclassified", None, True)


def test_worker_prompt_quotes_the_previous_attempts_findings():
    p = prompt.worker_prompt(859, "x", "<p>do it</p><p>Touches: a.py</p>", "task-859-x",
                             previous=[_f(VIEW, "Identical buggy get_or_create")])
    assert "## Previous attempt" in p and f"- [important] {VIEW}:256 — Identical buggy get_or_create" in p
    assert "must not recur" in p
    assert "## Previous attempt" not in prompt.worker_prompt(1, "x", "<p>d</p>", "s")
    assert "## Previous attempt" not in prompt.worker_prompt(1, "x", "<p>d</p>", "s", previous=[])


def test_review_instruction_asks_for_repo_relative_paths():
    assert "without the a/ or b/" in prompt.REVIEW_INSTRUCTION
    assert "a/ or b/" in prompt.review_prompt("spec", "diff")
