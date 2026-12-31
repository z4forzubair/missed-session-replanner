# Missed-session replanner

An athlete misses a workout, and this small Python workflow replans the rest of the week without cramming. One LLM agent proposes a new week, a safety gate written in plain code checks every rule, and a second LLM agent explains the change to the athlete using only a diff computed by code. If the first agent cannot produce a safe week in 3 attempts, code falls back to dropping the missed session. If that is not safe either, nothing is published and the run is marked `needs_human`. Every step is saved to a trace file.

## Pipeline

```
scenario JSON
     |
     v
replanner agent (LLM, structured JSON) <------ exact violations
     |                                               |
     v                                               |
safety gate (code only) ---- fail, max 3 attempts ---+
     |                  \
     | pass              +-- 3 fails --> fallback: drop the missed session --> gate
     |                                                       | pass        | fail
     v                                                       |             v
diff (code only) <-------------------------------------------+     needs_human,
     |                                                             nothing published
     v
coach agent (LLM, sees only the diff)
     |
     v
note check (code only): numbers, days, max 80 words -- one retry, then a template note
     |
     v
publish: published/<id>.json + published/<id>.ics

every step --> runs/<id>.json
```

## How to run

Needs Python 3.12 and an Anthropic API key.

```bash
python3.12 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env    # then paste your key after ANTHROPIC_API_KEY=
.venv/bin/streamlit run app.py
```

The app opens with saved runs and makes no API call until you click **Run live** (3 per session).

From the command line:

```bash
.venv/bin/python pipeline.py a_missed_long_run
.venv/bin/python pipeline.py all --runs 3
```

The model is `claude-haiku-5-5` if the key can call it, otherwise the newest Haiku in the API's model list.

## Files

- `gate.py`: the rules and the injury table
- `pipeline.py`: agents, repair loop, fallback, note check, calendar
- `llm.py`: API client, model lookup, timeouts, token counts
- `app.py`: Streamlit viewer
- `scenarios/`, `runs/`, `published/`: inputs, traces, results
- `FAILURES.md`: what went wrong in real runs and what was changed

## Known limits

- **Not medical advice.** The injury table covers 4 keywords (Achilles, calf, knee, shoulder) and is a simple guess, not clinical guidance. Any other injury note ends in `needs_human`.
- The gate looks at one week. It does not see last Sunday or next Monday, so hard sessions can touch across weeks.
- A day that is empty because its session was missed counts as the rest day.
- Two easy sessions on the same day are allowed. Two hard ones are not.
- The note check covers numbers, days and length. It cannot catch a right number used in the wrong place, or a made-up friendly remark.
- The fallback only drops the missed session. If the rest of the week breaks a rule, a person has to decide.
- Calendar events are all-day, because sessions have no start time.
