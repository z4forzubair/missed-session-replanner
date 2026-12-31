# Failures found in real runs

Model: `claude-haiku-5-5`. Three rounds, 3 runs per scenario per round, 27 runs in total.
Rounds 2 and 3 were run after the fixes described below.

| Round | Runs | Published | Plans rejected by the gate | Notes rejected by the note check |
|---|---|---|---|---|
| 1 | 9 | 9 | 0 | 0 |
| 2 | 9 | 9 | 0 | 0 |
| 3 | 9 | 9 | 0 | 2, both fixed on the retry |

The replanner passed the gate on its first attempt in all 27 runs. **The repair loop and the code fallback therefore never ran live.** They are only covered by offline checks with a stubbed model.
There were no timeouts, API errors or schema errors.

Failures 1 to 3 passed every automated check. They were found by reading the output.

## 1. The stated reason for a drop was not true

- **Step:** diff (code), then repeated by the coach
- **Traces:** `runs/c_two_missed_high_load-20261231-155715-3549.json`, `runs/c_two_missed_high_load-20261231-155715-77fd.json`
- **What happened:** the athlete was told that dropping the endurance swim "keeps your week inside its load and recovery limits". The limits did not require it: in `runs/c_two_missed_high_load-20261231-155715-d355.json` the same swim moved to Fri and passed the gate with load 2135 against a limit of 2475. `compute_diff` used that sentence for every dropped missed session without checking it.
- **Change (code, `pipeline.py`):** added `fits_somewhere()`, which puts the dropped session back on each open day and runs the gate rules. The reason is now "no open day fits it within the load and recovery limits" only when that is true, otherwise "left out to avoid cramming the week".
- **After re-running:** in rounds 2 and 3, all 6 scenario C runs gave the bike intervals the first reason. The 4 runs that dropped the swim gave it the second reason. The other 2 moved it to Fri.

## 2. The note told the athlete to rest while sessions were still planned

- **Step:** coach
- **Trace:** `runs/b_sore_achilles-20261231-155715-9901.json` ("Please rest and look after that injury"). Milder in `runs/b_sore_achilles-20261231-155715-c6dc.json` ("Please take it easy and focus on recovery").
- **What happened:** the plan still had 3 upcoming sessions. The coach sees only the diff, so it did not know about them.
- **Change (coach prompt):** added "Sessions that are not in the diff still go ahead as planned. Never tell the athlete to rest, recover or take it easy."
- **After re-running:** 0 of 6 scenario B notes in rounds 2 and 3 say it. All 6 say the remaining sessions go ahead. This is a prompt rule, not a code check.

## 3. The note promised future training that nobody planned

- **Step:** coach
- **Traces:** `runs/a_missed_long_run-20261231-155823-64df.json` ("we'll pick up the long run again in next week's plan"), `runs/a_missed_long_run-20261231-155823-d58e.json`, `runs/a_missed_long_run-20261231-155823-9f3e.json` ("in the next training block")
- **What happened:** nothing in the diff says the long run comes back. The note check only knew day names and words like "tomorrow".
- **Change (code, `RELATIVE_RE` in `pipeline.py`):** also rejects next, following or coming + week, month, block or training block.
- **Change (coach prompt):** added "Only talk about this week. Never promise that a dropped session comes back later."
- **After re-running:** no published note in round 3 mentions a later week. The prompt alone was not enough: see failure 4.

## 4. Two notes were rejected by the code check, and the retry fixed them

- **Step:** coach, attempt 1 in round 3
- **Traces:** `runs/c_two_missed_high_load-20261231-155855-cd48.json` ("let's look at the next week together"), `runs/a_missed_long_run-20261231-155855-c2c5.json` (84 words, the limit is 80)
- **Change:** none. The violations went back to the coach and attempt 2 passed in both runs.

One more live run, started from the app after round 3, had the same length problem: `runs/c_two_missed_high_load-20261231-160022-bab2.json` (83 words, fixed on the retry).

## Still open

- `runs/a_missed_long_run-20261231-155855-a850.json` says "Thanks for telling me how Thursday went". That is made up. It has no wrong number or day, so the check cannot see it.
