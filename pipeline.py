"""Trigger -> replanner -> gate -> repair / fallback -> coach -> publish. Every step lands in runs/<id>.json."""
import argparse
import json
import re
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import gate
import llm

ROOT = Path(__file__).resolve().parent
RUNS, PUBLISHED, SCENARIOS = ROOT / "runs", ROOT / "published", ROOT / "scenarios"
MAX_ATTEMPTS, MAX_WORDS = 3, 80

REPLANNER_SYSTEM = """You replan the rest of an endurance training week after the athlete missed one or more sessions.
Protect the athlete: never cram. Dropping the missed session is a valid answer, and often the best one.

Return JSON with two lists.
"week": every session in the new week. Copy past sessions exactly as they were. Leave out dropped sessions.
"moves": what happened to every original session, using these actions:
- keep: same day and same minutes
- move: the day changed
- shorten: the minutes went down
- drop: it is not in the new week
Give one entry per change. A session that is both moved and shortened gets two entries. A kept session gets one keep entry.
Each reason is one short sentence.

Hard rules, checked by code:
1. Days before today cannot change, and nothing can be placed on them. A missed session cannot stay on the day it was missed.
2. Nothing on unavailable days.
3. Hard sessions (hard=true) need at least one day between them: never on the same day, never on back-to-back days. Past hard sessions count.
4. At least one day in the week has no session at all.
5. No more hard sessions than the original week.
6. Week load = sum of minutes * rpe over the whole new week, past sessions included. It must not be above max_week_load.
7. No session whose "sport:type" is in banned_by_injury from today onwards. Drop it.
8. Only day and minutes may change, and minutes may only go down. Never change id, sport, type, rpe or hard. Never add a session."""

COACH_SYSTEM = f"""You are an endurance coach writing a short note to your athlete about changes to their week.
You get a JSON diff of the changes. It is the only thing you know.
Rules, checked by code:
- At most {MAX_WORDS} words, plain text, no headings or lists.
- Say what changed and why, using the "why" values. Be warm and direct.
- Only use numbers and days that appear in the diff. Name days as in the diff. Do not write tomorrow, yesterday or weekend.
- Do not calculate new numbers. Do not give medical advice or add workouts.
- Sessions that are not in the diff still go ahead as planned. Never tell the athlete to rest, recover or take it easy.
- Only talk about this week. Never promise that a dropped session comes back later."""

DAY_RE = re.compile(r"\b(?i:(mon|tues|wednes|thurs|fri|satur|sun)days?)\b|\b(Mon|Tues?|Wed|Thu(?:rs?)?|Fri|Sat|Sun)\b")
RELATIVE_RE = re.compile(r"\b(tomorrow|yesterday|tonight|weekend|midweek|(?:next|following|coming) (?:week|month|block|training block))\b", re.I)
NUM_RE = re.compile(r"\d+(?:\.\d+)?")
WORD_NUMS = {w: str(n) for n, w in enumerate("two three four five six seven eight nine ten eleven twelve".split(), 2)}
WORD_NUMS |= {w: str(n) for n, w in zip(range(20, 100, 10), "twenty thirty forty fifty sixty seventy eighty ninety".split())} | {"fifteen": "15"}


def label(s):
    return s["id"].replace("-", " ")


def build_prompt(sc, previous=None, violations=None):
    today = gate.idx(sc["today"])
    facts = {
        "today": sc["today"], "past_days": gate.DAYS[:today],
        "open_days": [d for d in gate.DAYS[today:] if d not in sc["unavailable_days"]],
        "unavailable_days": sc["unavailable_days"], "missed": sc["missed"], "injury_notes": sc["injury_notes"],
        "banned_by_injury": sorted(gate.injury_bans(sc)[0]), "last_4_weeks_load": sc["last_4_weeks_load"],
        "max_week_load": gate.load_limits(sc)["limit"], "original_week": sc["plan"],
    }
    text = json.dumps(facts, indent=1)
    if violations:
        text += ("\n\nYour previous answer was rejected. Fix every violation and return the full new week again."
                 f"\nPrevious answer:\n{json.dumps(previous)}\nViolations:\n{json.dumps(violations, indent=1)}")
    return text


def fits_somewhere(sc, week, session):
    """Could this dropped session go back in at full length on any open day? Keeps the stated reason true."""
    rules = (gate.check_unavailable, gate.check_back_to_back, gate.check_rest_day, gate.check_hard_count, gate.check_load, gate.check_injury)
    trials = [week + [{**session, "day": d}] for d in gate.DAYS[gate.idx(sc["today"]):]]
    return any(not any(rule(sc, t, []) for rule in rules) for t in trials)


def compute_diff(sc, week):
    """The only thing the coach sees. Built from the two weeks, never from the replanner's words."""
    new, banned, changes = {s["id"]: s for s in week}, gate.injury_bans(sc)[0], []
    for old in sc["plan"]:
        s = new.get(old["id"])
        acts = sorted(gate.actual_actions(sc, week)[old["id"]])
        if acts == ["keep"]:
            continue
        why = []
        if old["id"] in sc["missed"]:
            why.append(f"missed on {old['day']}")
        elif old["day"] in sc["unavailable_days"]:
            why.append(f"not available on {old['day']}")
        if f"{old['sport']}:{old['type']}" in banned:
            why.append("not suitable with the current injury")
        if s is None and why == [f"missed on {old['day']}"]:
            why.append("left out to avoid cramming the week" if fits_somewhere(sc, week, old)
                       else "no open day fits it within the load and recovery limits")
        if not why:
            why.append("makes room for the other changes")
        c = {"session": label(old), "actions": acts, "from_day": old["day"], "minutes_before": old["minutes"], "why": why}
        if s:
            c |= {"to_day": s["day"], "minutes_after": s["minutes"]}
        changes.append(c)
    return {"today": sc["today"], "changes": changes, "week_load_before": gate.load(sc["plan"]), "week_load_after": gate.load(week)}


def _days(text):
    return {(a or b)[:3].capitalize() for a, b in DAY_RE.findall(text)}


def _numbers(text):
    text = re.sub(r"(?<=\d),(?=\d{3})", "", text)
    found = {n.rstrip("0").rstrip(".") if "." in n else n for n in NUM_RE.findall(text)}
    return found | {WORD_NUMS[w] for w in re.findall(r"[a-z]+", text.lower()) if w in WORD_NUMS}


def check_note(note, diff):
    facts, out = json.dumps(diff), []
    words = len(note.split())
    if words > MAX_WORDS:
        out.append({"rule": "note_too_long", "message": f"{words} words, max {MAX_WORDS}"})
    out += [{"rule": "note_number", "message": f"number {n} is not in the diff"} for n in sorted(_numbers(note) - _numbers(facts))]
    out += [{"rule": "note_day", "message": f"day {d} is not in the diff"} for d in sorted(_days(note) - _days(facts))]
    out += [{"rule": "note_day", "message": f"'{w}' is not a day from the diff"} for w in sorted({m.lower() for m in RELATIVE_RE.findall(note)})]
    return out


def template_note(diff):
    parts = ["Your week has changed." if diff["changes"] else "Your week stays as planned."]
    for c in diff["changes"]:
        bits = []
        if "drop" in c["actions"]:
            bits.append("dropped")
        if "move" in c["actions"]:
            bits.append(f"moved from {c['from_day']} to {c['to_day']}")
        if "shorten" in c["actions"]:
            bits.append(f"cut from {c['minutes_before']} to {c['minutes_after']} min")
        parts.append(f"{c['session'].capitalize()}: {' and '.join(bits)} ({c['why'][0]}).")
    closing, note = "Please check the plan for details.", parts[0]
    for p in parts[1:]:
        if len(f"{note} {p} {closing}".split()) > MAX_WORDS:
            break
        note += " " + p
    return f"{note} {closing}"


def build_ics(sc, week, run_id):
    def esc(t):
        return t.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,")
    monday, stamp = date.fromisoformat(sc["week_start"]), datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//missed-session-replanner//EN", "CALSCALE:GREGORIAN"]
    for s in week:
        if gate.idx(s["day"]) < gate.idx(sc["today"]):
            continue
        d = monday + timedelta(days=gate.idx(s["day"]))
        lines += ["BEGIN:VEVENT", f"UID:{s['id']}-{run_id}@replanner", f"DTSTAMP:{stamp}", f"DTSTART;VALUE=DATE:{d:%Y%m%d}",
                  f"DTEND;VALUE=DATE:{d + timedelta(days=1):%Y%m%d}", f"SUMMARY:{esc(label(s).capitalize())} - {s['minutes']} min",
                  f"DESCRIPTION:{esc(s['sport'] + ', ' + s['type'] + ', RPE ' + str(s['rpe']) + (', hard' if s['hard'] else ''))}", "END:VEVENT"]
    return "\r\n".join(lines + ["END:VCALENDAR", ""])


class Trace:
    def __init__(self, sc):
        self.id = f"{sc['id']}-{datetime.now():%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:4]}"
        self.data = {"id": self.id, "scenario": sc, "started": datetime.now(timezone.utc).isoformat(timespec="seconds"), "steps": [], "result": None}
        self.add("trigger", output={"missed": sc["missed"], "today": sc["today"], "limits": gate.load_limits(sc)})

    def add(self, step, attempt=1, input=None, output=None, violations=(), ms=0, tokens=None, **extra):
        self.data["steps"].append({"step": step, "attempt": attempt, "input": input, "output": output, "violations": list(violations),
                                   "ms": ms, "tokens": tokens or {"input": 0, "output": 0}, **extra})
        self.save()

    def save(self):
        RUNS.mkdir(exist_ok=True)
        (RUNS / f"{self.id}.json").write_text(json.dumps(self.data, indent=1))


def run_gate(trace, sc, week, moves, attempt, source):
    t = time.perf_counter()
    found = gate.check(sc, week, moves)
    trace.add("gate", attempt, {"source": source, "week": week, "moves": moves}, "pass" if not found else "fail", found,
              round((time.perf_counter() - t) * 1000))
    return found


def ask(trace, step, attempt, system, prompt, **kw):
    """One LLM call, always traced. Returns (output, violations); output is None when the call failed."""
    sent = {"system": system, "user": prompt}
    try:
        out, meta = llm.call(system, prompt, **kw)
    except llm.LLMError as e:
        problem = [{"rule": f"llm_{e.kind}", "day": None, "message": str(e), "numbers": {}}]
        trace.add(step, attempt, sent, None, problem, **e.meta)
        return None, problem
    trace.add(step, attempt, sent, out, **meta)
    return out, []


def replan(trace, sc):
    previous, violations = None, None
    for attempt in range(1, MAX_ATTEMPTS + 1):
        out, _ = ask(trace, "replanner", attempt, REPLANNER_SYSTEM, build_prompt(sc, previous, violations), schema=gate.Replan)
        if out is None:
            continue  # nothing to repair: ask again with the last real violations, if there are any
        previous, violations = out, run_gate(trace, sc, out["week"], out["moves"], attempt, "replanner")
        if not violations:
            return out["week"], out["moves"], "replanner", attempt
    week = [s for s in sc["plan"] if s["id"] not in sc["missed"]]
    moves = [{"session_id": s["id"], "action": "drop" if s["id"] in sc["missed"] else "keep", "reason": "Safe fallback"} for s in sc["plan"]]
    ok = not run_gate(trace, sc, week, moves, MAX_ATTEMPTS + 1, "fallback")
    return (week, moves, "fallback", MAX_ATTEMPTS) if ok else (None, None, "none", MAX_ATTEMPTS)


def coach(trace, diff):
    prompt = json.dumps(diff, indent=1)
    for attempt in (1, 2):
        note, problems = ask(trace, "coach", attempt, COACH_SYSTEM, prompt, effort="low")
        if note is not None:
            problems = check_note(note, diff)
            trace.add("note_check", attempt, {"note": note}, "pass" if not problems else "fail", problems)
            if not problems:
                return note, "coach"
            prompt = f"{json.dumps(diff, indent=1)}\n\nYour previous note was rejected:\n{note}\nProblems:\n{json.dumps(problems)}\nWrite it again."
    return template_note(diff), "template"


def run(sc):
    trace, started = Trace(sc), time.perf_counter()
    week, moves, source, attempts = replan(trace, sc)
    result = {"id": trace.id, "scenario": sc["id"], "status": "needs_human", "plan_source": source, "attempts": attempts}
    if week is not None:
        week = sorted(week, key=lambda s: gate.idx(s["day"]))
        diff = compute_diff(sc, week)
        note, note_source = coach(trace, diff)
        result |= {"status": "published", "week": week, "moves": moves, "diff": diff, "note": note, "note_source": note_source}
        PUBLISHED.mkdir(exist_ok=True)
        (PUBLISHED / f"{trace.id}.ics").write_text(build_ics(sc, week, trace.id), newline="")
        (PUBLISHED / f"{trace.id}.json").write_text(json.dumps(result, indent=1))
        trace.add("publish", output=[f"published/{trace.id}.json", f"published/{trace.id}.ics"])
    steps = trace.data["steps"]
    result["ms"] = round((time.perf_counter() - started) * 1000)
    result["tokens"] = {k: sum(s["tokens"][k] for s in steps) for k in ("input", "output")}
    trace.data["result"] = result
    trace.save()
    return trace.data


def load_scenarios():
    return {p.stem: json.loads(p.read_text()) for p in sorted(SCENARIOS.glob("*.json"))}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("scenario", nargs="?", default="all", help="scenario id, or 'all'")
    ap.add_argument("--runs", type=int, default=1, help="runs per scenario")
    a = ap.parse_args()
    scs = load_scenarios()
    jobs = [sc for k, sc in scs.items() if a.scenario in ("all", k) for _ in range(a.runs)]
    if not jobs:
        raise SystemExit(f"Unknown scenario. Pick one of: {', '.join(scs)}")
    print("model:", llm.pick_model())
    with ThreadPoolExecutor(max_workers=3) as pool:
        for d in pool.map(run, jobs):
            r = d["result"]
            bad = [f"{s['step']}#{s['attempt']}:{v['rule']}" for s in d["steps"] for v in s["violations"]]
            print(f"{r['id']} {r['status']} plan={r['plan_source']} attempts={r['attempts']} note={r.get('note_source', '-')} "
                  f"{r['ms']}ms in={r['tokens']['input']} out={r['tokens']['output']} violations={bad or 'none'}")


if __name__ == "__main__":
    try:
        main()
    except llm.ConfigError as e:
        raise SystemExit(f"Config problem: {e}")
