"""Pipeline paths with a stubbed LLM: repair, fallback, needs_human, note checks, calendar. No API calls."""
import copy
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import gate  # noqa: E402
import llm  # noqa: E402
import pipeline as p  # noqa: E402

META = {"model": "stub", "ms": 1, "tokens": {"input": 1, "output": 1}}


@pytest.fixture(autouse=True)
def tmp_output(tmp_path, monkeypatch):
    monkeypatch.setattr(p, "RUNS", tmp_path / "runs")
    monkeypatch.setattr(p, "PUBLISHED", tmp_path / "published")


def stub(monkeypatch, plans, notes=("All set.",)):
    plans, notes, prompts = list(plans), list(notes), []

    def fake(system, user, schema=None, **kw):
        prompts.append(user)
        out = (plans if schema else notes).pop(0)
        if isinstance(out, Exception):
            raise out
        return copy.deepcopy(out), META
    monkeypatch.setattr(llm, "call", fake)
    return prompts


def answer(sc, drop):
    week = [s for s in sc["plan"] if s["id"] not in drop]
    return {"week": week, "moves": [{"session_id": s["id"], "action": "drop" if s["id"] in drop else "keep", "reason": "t"} for s in sc["plan"]]}


SC = p.load_scenarios()
A, B, C = SC["a_missed_long_run"], SC["b_sore_achilles"], SC["c_two_missed_high_load"]


def test_repair_sends_exact_violations_back(monkeypatch):
    prompts = stub(monkeypatch, [answer(A, []), answer(A, ["long-run"])])
    d = p.run(A)
    first = next(s for s in d["steps"] if s["step"] == "gate")["violations"]
    assert first and all(v["message"] in prompts[1] for v in first)
    assert (d["result"]["status"], d["result"]["attempts"], d["result"]["plan_source"]) == ("published", 2, "replanner")


def test_three_bad_answers_use_the_fallback(monkeypatch):
    stub(monkeypatch, [answer(A, [])] * 3)
    r = p.run(A)["result"]
    assert (r["status"], r["plan_source"]) == ("published", "fallback") and "long-run" not in {s["id"] for s in r["week"]}


def test_unsafe_fallback_publishes_nothing(monkeypatch):
    stub(monkeypatch, [answer(B, [])] * 3)  # B keeps a banned tempo run, so the fallback fails too
    r = p.run(B)["result"]
    assert r["status"] == "needs_human" and "week" not in r and not p.PUBLISHED.exists()


def test_timeouts_never_crash_the_run(monkeypatch):
    stub(monkeypatch, [llm.LLMError("timeout", "slow", META)] * 3, [llm.LLMError("timeout", "slow", META)] * 2)
    d = p.run(C)
    assert (d["result"]["plan_source"], d["result"]["note_source"]) == ("fallback", "template")
    assert "llm_timeout" in {v["rule"] for s in d["steps"] for v in s["violations"]}


def test_coach_sees_only_the_diff(monkeypatch):
    plan = answer(A, ["long-run"])
    plan["moves"][0]["reason"] = "SECRET-REASONING"
    prompts = stub(monkeypatch, [plan])
    p.run(A)
    assert "SECRET-REASONING" not in prompts[-1]


DIFF = p.compute_diff(A, answer(A, ["long-run"])["week"])


@pytest.mark.parametrize("note,rule", [("Long run from Thursday is dropped, 120 minutes less.", None), ("See you on Saturday.", "note_day"),
                                       ("Run 95 minutes.", "note_number"), ("Run ninety minutes.", "note_number"),
                                       ("Rest tomorrow.", "note_day"), ("It is back in next week's plan.", "note_day"), ("word " * 81, "note_too_long")])
def test_note_check(note, rule):
    assert [v["rule"] for v in p.check_note(note, DIFF)] == ([rule] if rule else [])


def test_bad_notes_fall_back_to_a_valid_template(monkeypatch):
    stub(monkeypatch, [answer(A, ["long-run"])], ["Run 95 minutes."] * 2)
    r = p.run(A)["result"]
    assert r["note_source"] == "template" and p.check_note(r["note"], r["diff"]) == []


def test_template_is_valid_when_everything_changes():
    for sc in SC.values():
        diff = p.compute_diff(sc, [])
        assert p.check_note(p.template_note(diff), diff) == []


def test_ics_has_only_upcoming_sessions_on_the_right_dates():
    ics = p.build_ics(A, answer(A, ["long-run"])["week"], "x")
    assert ics.count("BEGIN:VEVENT") == 2 and "DTSTART;VALUE=DATE:20270102" in ics and "\r\n" in ics


def test_drop_reason_is_true_not_assumed():
    """C: the swim still fits on Fri, the bike intervals fit nowhere. The reasons must say so."""
    why = {c["session"]: c["why"][-1] for c in p.compute_diff(C, answer(C, C["missed"])["week"])["changes"]}
    assert why == {"endurance swim": "left out to avoid cramming the week",
                   "bike intervals": "no open day fits it within the load and recovery limits"}


def test_timeout_on_the_first_call_does_not_claim_a_rejected_answer(monkeypatch):
    prompts = stub(monkeypatch, [llm.LLMError("timeout", "slow", META), answer(A, ["long-run"])])
    assert p.run(A)["result"]["attempts"] == 2 and "rejected" not in prompts[1]
