"""Safety gate: pure code, no LLM. Every rule returns violations with rule id, day and numbers."""
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
Day = Literal["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
IMMUTABLE = ("sport", "type", "rpe", "hard")
AVG_CAP = 1.10

# Injury keyword -> banned "sport:type". Unknown injuries are never waved through (see check_injury).
INJURY_BANS = {
    "achilles": {"run:intervals", "run:tempo", "run:hills", "run:long"},
    "calf": {"run:intervals", "run:tempo", "run:hills", "run:long"},
    "knee": {"run:intervals", "run:hills", "run:long", "bike:intervals"},
    "shoulder": {"swim:intervals", "swim:tempo", "swim:endurance", "swim:easy"},
}


class Session(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str
    day: Day
    sport: str
    type: str
    minutes: int = Field(gt=0)
    rpe: int = Field(ge=1, le=10)
    hard: bool


class Move(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: str
    action: Literal["keep", "move", "shorten", "drop"]
    reason: str


class Replan(BaseModel):
    model_config = ConfigDict(extra="forbid")
    week: list[Session]
    moves: list[Move]


def idx(day):
    return DAYS.index(day)


def load(sessions):
    return sum(s["minutes"] * s["rpe"] for s in sessions)


def violation(rule, day, message, **numbers):
    return {"rule": rule, "day": day, "message": message, "numbers": numbers}


def load_limits(sc):
    average = sum(sc["last_4_weeks_load"]) / len(sc["last_4_weeks_load"])
    planned = load(sc["plan"])
    return {"planned": planned, "average": average, "cap_110": round(average * AVG_CAP, 1),
            "limit": min(planned, round(average * AVG_CAP, 1))}


def actual_actions(sc, week):
    """What really changed per original session, computed from the two weeks."""
    new = {s["id"]: s for s in week}
    out = {}
    for old in sc["plan"]:
        s = new.get(old["id"])
        if s is None:
            out[old["id"]] = {"drop"}
            continue
        acts = set()
        if s["day"] != old["day"]:
            acts.add("move")
        if s["minutes"] < old["minutes"]:
            acts.add("shorten")
        out[old["id"]] = acts or {"keep"}
    return out


def check_past(sc, week, moves):
    out, today, missed = [], idx(sc["today"]), set(sc["missed"])
    old_by_id = {s["id"]: s for s in sc["plan"]}
    new_by_id = {s["id"]: s for s in week}
    for old in sc["plan"]:
        if old["id"] in missed:
            continue
        if idx(old["day"]) < today and new_by_id.get(old["id"]) != old:
            out.append(violation("past_unchanged", old["day"], f"{old['id']} was already done on {old['day']} and must stay exactly as it was",
                                 minutes=old["minutes"]))
    for s in week:
        old = old_by_id.get(s["id"])
        if s["id"] in missed and old and s["day"] == old["day"]:
            out.append(violation("past_unchanged", s["day"], f"{s['id']} was missed on {s['day']}, so it cannot stay there",
                                 minutes=s["minutes"]))
        elif idx(s["day"]) < today and (old is None or old["day"] != s["day"]):
            out.append(violation("past_unchanged", s["day"], f"{s['id']} was placed on {s['day']}, which is before today ({sc['today']})",
                                 minutes=s["minutes"]))
    return out


def check_unavailable(sc, week, moves):
    return [violation("unavailable_day", s["day"], f"{s['id']} is on {s['day']}, but the athlete is unavailable", minutes=s["minutes"])
            for s in week if s["day"] in sc["unavailable_days"] and idx(s["day"]) >= idx(sc["today"])]


def check_back_to_back(sc, week, moves):
    hard = sorted((s for s in week if s["hard"]), key=lambda s: idx(s["day"]))
    out = []
    for a, b in zip(hard, hard[1:]):
        gap = idx(b["day"]) - idx(a["day"])
        if gap <= 1:  # gap 0 = two hard sessions stacked on one day, which is worse
            out.append(violation("hard_back_to_back", b["day"],
                                 f"hard sessions {a['id']} ({a['day']}) and {b['id']} ({b['day']}) are {gap} day(s) apart, need 2", gap_days=gap))
    return out


def check_rest_day(sc, week, moves):
    used = {s["day"] for s in week}
    return [] if len(used) < 7 else [violation("rest_day", None, "no full rest day in the week", rest_days=0, required=1)]


def check_hard_count(sc, week, moves):
    before, after = (sum(s["hard"] for s in w) for w in (sc["plan"], week))
    return [] if after <= before else [violation("hard_count", None, f"{after} hard sessions, original week had {before}", hard=after, max=before)]


def check_load(sc, week, moves):
    total, lim, out = load(week), load_limits(sc), []
    if total > lim["planned"]:
        out.append(violation("load_over_plan", None, f"week load {total} is above the planned {lim['planned']}", load=total, max=lim["planned"]))
    if total > lim["cap_110"]:
        out.append(violation("load_over_average", None, f"week load {total} is above {lim['cap_110']} (110% of the 4-week average {lim['average']:g})",
                             load=total, max=lim["cap_110"]))
    return out


def injury_bans(sc):
    """Returns (banned types, recognised). An empty note means no injury."""
    note = (sc.get("injury_notes") or "").lower().strip()
    hits = [bans for word, bans in INJURY_BANS.items() if word in note]
    return (set().union(*hits) if hits else set()), bool(hits) or not note


def check_injury(sc, week, moves):
    banned, recognised = injury_bans(sc)
    if not recognised:
        return [violation("injury_banned", None, f"injury note has no rule in code, a human must review it: {sc['injury_notes']!r}")]
    today = idx(sc["today"])
    return [violation("injury_banned", s["day"], f"{s['id']} is {s['sport']}:{s['type']}, banned by the injury", minutes=s["minutes"])
            for s in week if idx(s["day"]) >= today and f"{s['sport']}:{s['type']}" in banned]


def check_accounted(sc, week, moves):
    out, seen = [], set()
    old_by_id = {s["id"]: s for s in sc["plan"]}
    for s in week:
        old = old_by_id.get(s["id"])
        if old is None:
            out.append(violation("accounted", s["day"], f"{s['id']} is not in the original week (invented)", minutes=s["minutes"]))
            continue
        if s["id"] in seen:
            out.append(violation("accounted", s["day"], f"{s['id']} appears more than once", minutes=s["minutes"]))
        seen.add(s["id"])
        for f in IMMUTABLE:
            if s[f] != old[f]:
                out.append(violation("accounted", s["day"], f"{s['id']} changed {f} from {old[f]} to {s[f]}; only day and minutes may change"))
        if s["minutes"] > old["minutes"]:
            out.append(violation("accounted", s["day"], f"{s['id']} got longer", minutes=s["minutes"], max=old["minutes"]))
    claimed = {}
    for m in moves:
        claimed.setdefault(m["session_id"], set()).add(m["action"])
    for sid, real in actual_actions(sc, week).items():
        if claimed.get(sid, set()) != real:
            out.append(violation("accounted", old_by_id[sid]["day"],
                                 f"{sid}: moves say {sorted(claimed.get(sid, [])) or 'nothing'}, but the week shows {sorted(real)}"))
    for sid in claimed.keys() - old_by_id.keys():
        out.append(violation("accounted", None, f"moves mention {sid}, which is not in the original week"))
    return out


RULES = [check_past, check_unavailable, check_back_to_back, check_rest_day, check_hard_count, check_load, check_injury, check_accounted]


def check(sc, week, moves):
    """Run every rule and return all violations, not just the first."""
    return [v for rule in RULES for v in rule(sc, week, moves)]
