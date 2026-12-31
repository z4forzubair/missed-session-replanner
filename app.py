"""Streamlit viewer. Saved runs load with no API call; live runs are capped per session."""
import json

import streamlit as st

import gate
import llm
import pipeline as p

MAX_LIVE = 3
st.set_page_config(page_title="Missed-session replanner", layout="wide")


def saved_runs(scenario_id):
    runs = []
    for f in p.RUNS.glob(f"{scenario_id}-*.json"):
        try:
            d = json.loads(f.read_text())
        except (OSError, json.JSONDecodeError):
            continue  # a run that is still being written, or a damaged file
        if d.get("result"):
            runs.append(d)
    return sorted(runs, key=lambda d: (d["started"], d["id"]), reverse=True)


def week_rows(sc, week, notes):
    rows = []
    for day in gate.DAYS:
        tag = " (today)" if day == sc["today"] else ""
        blocked = day in sc["unavailable_days"]
        sessions = [s for s in week if s["day"] == day]
        if not sessions:
            rows.append({"Day": day + tag, "Session": "Unavailable" if blocked else "Rest", "Min": "", "RPE": "", "Load": "", "Note": ""})
        for s in sessions:
            name = p.label(s).capitalize() + (" (hard)" if s["hard"] else "")
            rows.append({"Day": day + tag, "Session": name, "Min": str(s["minutes"]), "RPE": str(s["rpe"]),
                         "Load": str(s["minutes"] * s["rpe"]), "Note": notes.get(s["id"], "")})
    return rows


def before_notes(sc, result):
    out = {i: "Missed" for i in sc["missed"]}
    for i, acts in (gate.actual_actions(sc, result["week"]) if "week" in result else {}).items():
        if "drop" in acts:
            out[i] = f"{out[i]}, dropped" if i in out else "Dropped"
    return out


def after_notes(sc, result):
    old, out = {s["id"]: s for s in sc["plan"]}, {}
    for s in result["week"]:
        o, bits = old[s["id"]], []
        if s["day"] != o["day"]:
            bits.append(f"moved from {o['day']}")
        if s["minutes"] < o["minutes"]:
            bits.append(f"cut from {o['minutes']} min")
        out[s["id"]] = ", ".join(bits).capitalize()
    return out


st.title("Missed-session replanner")
scenarios = p.load_scenarios()
st.session_state.setdefault("live_used", 0)

sid = st.segmented_control("Scenario", list(scenarios), format_func=lambda k: scenarios[k]["title"], default=next(iter(scenarios)), required=True)
sc = scenarios[sid]
facts = [f"Today is {sc['today']}", "missed: " + ", ".join(i.replace("-", " ") for i in sc["missed"])]
if sc["unavailable_days"]:
    facts.append("unavailable: " + ", ".join(sc["unavailable_days"]))
if sc["injury_notes"]:
    facts.append("injury note: " + sc["injury_notes"])
st.caption(" · ".join(facts))

left = MAX_LIVE - st.session_state.live_used
pick, live = st.columns([3, 1], vertical_alignment="bottom")
with live:
    clicked = st.button(f"Run live ({left} left)", type="primary", disabled=left <= 0, width="stretch",
                        help="Calls the API with the key in .env. Limited to 3 runs per session.")
if left <= 0:
    st.info("You have used all 3 live runs for this session. Saved runs still work.")
if clicked and left > 0:
    st.session_state.live_used += 1
    try:
        with st.spinner("Replanning, checking the rules and writing the note. This takes about 10 seconds."):
            fresh = p.run(sc)
        st.session_state[f"run_{sid}"] = fresh["id"]
        st.rerun()  # refresh the remaining count and select the new run
    except llm.ConfigError as e:
        st.session_state.live_used -= 1  # nothing ran, so it does not count
        st.error(f"The live run could not start. {e}. Saved runs still work.")

runs = saved_runs(sid)
if not runs:
    st.info("No saved runs for this scenario yet. Click Run live to create the first one.")
    st.stop()
by_id = {d["id"]: d for d in runs}
with pick:
    rid = st.selectbox("Saved run", list(by_id), key=f"run_{sid}",
                       format_func=lambda i: f"{by_id[i]['started'][:16].replace('T', ' ')} UTC · {by_id[i]['result']['status'].replace('_', ' ')} · {i[-4:]}")
run = by_id[rid]
sc, result = run["scenario"], run["result"]  # show the scenario as it was when this run happened

if result["status"] == "needs_human":
    st.error("No safe plan was found, so nothing was published. A coach needs to review this week.")
elif result["plan_source"] == "fallback":
    st.warning("The replanner failed 3 times. This is the safe fallback: the missed session is dropped and the rest is kept.")

before, after = st.columns(2)
limit = gate.load_limits(sc)["limit"]
with before:
    st.subheader("Before")
    st.dataframe(week_rows(sc, sc["plan"], before_notes(sc, result)), hide_index=True, width="stretch")
    st.caption(f"Planned load {gate.load(sc['plan'])}")
with after:
    st.subheader("After")
    if "week" in result:
        st.dataframe(week_rows(sc, result["week"], after_notes(sc, result)), hide_index=True, width="stretch")
        st.caption(f"New load {gate.load(result['week'])}, limit {limit:g}")
    else:
        st.write("Nothing published.")

if "week" in result:
    st.subheader("Coach note")
    st.write(result["note"])
    if result["note_source"] == "template":
        st.caption("Written from a template because the coach's note failed its checks twice.")
    st.download_button("Download calendar (.ics)", p.build_ics(sc, result["week"], rid), file_name=f"{rid}.ics", mime="text/calendar")
    st.subheader("What changed and why")
    st.dataframe([{"Session": c["session"].capitalize(), "Change": " and ".join(c["actions"]), "Why": "; ".join(c["why"])} for c in result["diff"]["changes"]],
                 hide_index=True, width="stretch")

st.subheader("Attempts")
for s in run["steps"]:
    if s["step"] in ("trigger", "publish") or (s["output"] is not None and s["step"] in ("replanner", "coach")):
        continue  # successful LLM calls are judged by the check that follows them
    name = {"gate": "Safety gate", "note_check": "Coach note check", "replanner": "Replanner call", "coach": "Coach call"}[s["step"]]
    if s["step"] == "gate" and s["input"]["source"] == "fallback":
        name = "Safety gate on the fallback plan"
    found = s["violations"]
    with st.expander(f"{name}, attempt {s['attempt']}: {'passed' if not found else f'{len(found)} problem(s)'}", expanded=bool(found)):
        if found:
            st.dataframe([{"Rule": v["rule"], "Day": v.get("day") or "", "Problem": v["message"]} for v in found], hide_index=True, width="stretch")
        else:
            st.write("No violations.")
st.caption(f"{result['ms'] / 1000:.1f}s, {result['tokens']['input']} input and {result['tokens']['output']} output tokens. Trace: runs/{rid}.json. Not medical advice.")
