"""One passing and one failing case per gate rule, plus the loopholes worth pinning down."""
import copy
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import gate  # noqa: E402


def S(id, day, minutes=60, rpe=5, hard=False, sport="bike", type="easy"):
    return dict(id=id, day=day, sport=sport, type=type, minutes=minutes, rpe=rpe, hard=hard)


@pytest.fixture
def sc():
    return dict(today="Wed", missed=["missed"], unavailable_days=["Fri"], injury_notes="", last_4_weeks_load=[2000] * 4,
                plan=[S("done", "Mon"), S("missed", "Tue", rpe=8, hard=True, sport="run", type="intervals"),
                      S("mid", "Wed"), S("key", "Sat", rpe=7, hard=True), S("last", "Sun")])


def week(sc, drop=("missed",), **changes):
    out = [copy.deepcopy(s) for s in sc["plan"] if s["id"] not in drop]
    for s in out:
        s.update(changes.get(s["id"], {}))
    return out


def moves(sc, wk):
    return [dict(session_id=i, action=a, reason="t") for i, acts in gate.actual_actions(sc, wk).items() for a in acts]


def rules(sc, wk, mv=None):
    return {v["rule"] for v in gate.check(sc, wk, moves(sc, wk) if mv is None else mv)}


def test_valid_week_has_no_violations(sc):
    assert gate.check(sc, week(sc), moves(sc, week(sc))) == []


def test_past_pass(sc):
    assert gate.check_past(sc, week(sc), []) == []


@pytest.mark.parametrize("change", [{"done": {"minutes": 30}}, {"done": {"day": "Thu"}}, {"key": {"day": "Tue"}}])
def test_past_fail(sc, change):
    assert "past_unchanged" in rules(sc, week(sc, **change))


def test_past_fail_missed_session_left_in_place(sc):
    assert "past_unchanged" in rules(sc, week(sc, drop=()))


def test_unavailable_pass(sc):
    assert gate.check_unavailable(sc, week(sc, mid={"day": "Thu"}), []) == []


def test_unavailable_fail(sc):
    v = gate.check_unavailable(sc, week(sc, mid={"day": "Fri"}), [])
    assert (v[0]["rule"], v[0]["day"], v[0]["numbers"]) == ("unavailable_day", "Fri", {"minutes": 60})


def test_back_to_back_pass(sc):
    assert gate.check_back_to_back(sc, week(sc, drop=(), missed={"day": "Thu"}), []) == []


@pytest.mark.parametrize("day,gap", [("Sun", 1), ("Sat", 0)])
def test_back_to_back_fail(sc, day, gap):
    v = gate.check_back_to_back(sc, week(sc, drop=(), missed={"day": day}), [])
    assert v[0]["rule"] == "hard_back_to_back" and v[0]["numbers"] == {"gap_days": gap}


def test_rest_day_pass(sc):
    assert gate.check_rest_day(sc, week(sc), []) == []


def test_rest_day_fail(sc):
    v = gate.check_rest_day(sc, [S(d, d) for d in gate.DAYS], [])
    assert v[0]["rule"] == "rest_day" and v[0]["numbers"]["rest_days"] == 0


def test_hard_count_pass(sc):
    assert gate.check_hard_count(sc, week(sc), []) == []


def test_hard_count_fail(sc):
    v = gate.check_hard_count(sc, week(sc, drop=(), mid={"hard": True}), [])
    assert v[0]["numbers"] == {"hard": 3, "max": 2}


def test_load_pass(sc):
    assert gate.check_load(sc, week(sc), []) == []


def test_load_over_plan_fail(sc):
    v = gate.check_load(sc, week(sc, drop=(), last={"minutes": 61}), [])
    assert [x["rule"] for x in v] == ["load_over_plan"] and v[0]["numbers"] == {"load": 1805, "max": 1800}


def test_load_over_average_fail(sc):
    sc["last_4_weeks_load"] = [1000] * 4
    v = gate.check_load(sc, week(sc), [])
    assert [x["rule"] for x in v] == ["load_over_average"] and v[0]["numbers"] == {"load": 1320, "max": 1100.0}


def test_injury_pass(sc):
    sc["injury_notes"] = "sore Achilles"
    assert gate.check_injury(sc, week(sc), []) == []


def test_injury_fail(sc):
    sc["injury_notes"] = "sore Achilles"
    v = gate.check_injury(sc, week(sc, drop=(), missed={"day": "Thu"}), [])
    assert (v[0]["rule"], v[0]["day"]) == ("injury_banned", "Thu")


def test_injury_without_a_rule_is_never_waved_through(sc):
    sc["injury_notes"] = "odd pain in the hip"
    assert "injury_banned" in rules(sc, week(sc))


def test_accounted_pass(sc):
    wk = week(sc, drop=(), missed={"day": "Thu", "minutes": 40})
    assert gate.check_accounted(sc, wk, moves(sc, wk)) == []


def test_accounted_fail_invented(sc):
    assert "accounted" in rules(sc, week(sc) + [S("new", "Thu")])


def test_accounted_fail_silent_drop(sc):
    wk = week(sc)
    assert "accounted" in rules(sc, wk, [m for m in moves(sc, wk) if m["session_id"] != "missed"])


@pytest.mark.parametrize("change", [{"hard": False}, {"rpe": 3}, {"type": "easy"}, {"minutes": 90}])
def test_accounted_fail_disguised_session(sc, change):
    assert "accounted" in rules(sc, week(sc, drop=(), missed={"day": "Thu", **change}))


@pytest.mark.parametrize("path", sorted((ROOT / "scenarios").glob("*.json")), ids=lambda p: p.stem)
def test_scenarios_are_well_formed(path):
    s = json.loads(path.read_text())
    [gate.Session(**x) for x in s["plan"]]
    assert set(s["missed"]) <= {x["id"] for x in s["plan"]}
    assert gate.check_back_to_back(s, s["plan"], []) == [] and gate.check_rest_day(s, s["plan"], []) == []
