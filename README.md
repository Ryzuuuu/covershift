# CoverShift

**An agent that fills a home care shift when a caregiver cancels.**

It is 10pm on a Friday. A caregiver texts that she can't make tomorrow's 2pm visit with Mr. Sharma. Someone at the agency now has to work through a phone list in the dark, and if nobody is found, an older client goes without care.

CoverShift works that phone list. It ranks who can replace her, texts the best matches in small waves, reads their replies, books the first real yes, and hands the case to a coordinator with a ready plan when it can't finish on its own.

![The coordinator board mid-callout: two said no, one said "ok wait", two offered part of the shift, and the caregiver's phone on the right](docs/board.png)

**Live demo: https://covershift-ekz1.onrender.com** (free hosting, so the first visit after a quiet spell takes about a minute to wake up). Press **Cancelled** on any visit and answer as the caregivers. Its data lives in Postgres on [Neon](https://neon.tech), so callouts survive restarts.

Every person, client and phone number in it is invented.

## What it does

1. **Ranks replacements.** Hard rules first: the right skills, free at that time, not blocked by the client, not pushed into overtime, not opted out. A weighted score then orders the rest by distance, how often they accept, hours already booked, client preference and language. Every pick comes with plain reasons a coordinator can check.
2. **Texts in waves.** Five at a time. If they all decline, or ten minutes pass in silence, the next five.
3. **Reads messy replies.** "yes", "only until 4", "yes but I need a ride", "where is it?", "ok wait". Questions get answered, partial offers are kept with their hours, conditions go to a person, and stalling is never read as a yes.
4. **Books exactly one person.** The first valid yes wins inside a database transaction. Everyone else is told the shift is covered.
5. **Respects the phone line.** STOP opts out for good, START opts back in, HELP explains, and UNDO takes back a mistaken yes within 15 minutes.
6. **Hands over with a plan.** At the deadline, or sooner if nobody is left, a coordinator gets a summary, including a split shift when partial offers fit together ("Farah Ali 2pm to 4pm, Joseph D'Souza 4pm to 6pm").

## Results

| Check | Result |
|---|---|
| 20 caregivers reply YES at the same instant | exactly 1 booked, 19 told it's taken |
| Server restarts while the agent waits for replies | the next reply resumes the same callout from its checkpoint |
| Reply reading, first holdout (50 unseen replies) | 90%, **1 false yes** ("ok wait") |
| Reply reading, second holdout (50 new replies, committed before the fix) | 92% and **2 false yes** before the fix, **0 false yes** after |
| Forged Twilio webhook | rejected with 403, checked against Twilio's published example signature |
| Tests | 49, run twice in CI: on SQLite and on a real Postgres. Plus ruff, mypy and a Docker build and start |

**How the false yes was fixed honestly.** The first holdout showed "ok wait" read as a yes. Once I had read its misses it was no longer unseen, so I wrote a second set of 50 replies and committed it ([12ba949](https://github.com/Ryzuuuu/covershift/commit/12ba949)) before touching the parser. It caught two more of the same kind, "Ok one sec" and "okay give me 5 min". The fix makes stall words beat "ok", and answers "ok wait, what time?" instead of booking it. The baseline number in that commit is the honest one; the after number is not, because I have now seen that set too.

### Why waves of five: a simulation

`python -m evals.simulate` runs the real agent on 200 simulated 10pm callouts per policy. Every policy sees the same callouts and the same caregivers behaving the same way, so the differences come from the policy, not luck.

| Policy | Filled | Median minutes to fill | Slowest 10% | Texts per callout | Yes replies turned away |
|---|---|---|---|---|---|
| One at a time | 52% | 7.3 | 22.0 | 2.4 | 0.06 |
| Waves of 3 | 66% | 5.7 | 18.3 | 3.9 | 0.27 |
| **Waves of 5 (shipped)** | **68%** | **3.7** | **13.3** | **4.5** | **0.45** |
| Text everyone eligible at once | 68% | 2.1 | 9.9 | 6.2 | 0.76 |

Waves of five fill as many shifts as texting everyone, about 1.6 minutes slower, and turn away about 40% fewer people who said yes. Every turned-away yes teaches a caregiver that offers are a race, which is the behaviour this design protects.

Two things the simulation taught me. One at a time is not just slow, it fills fewer shifts, because the deadline arrives first. And the ceiling is not the texting policy at all: on average only 6 of 30 caregivers pass the hard rules for a weekend shift, so the biggest gain would come from a bigger eligible pool, not cleverer texting.

The caregiver model is an assumption, stated at the top of the file: a reply chance equal to their reliability, a 30% chance of yes late on a Friday, replies about 6 minutes after the text. With real logs I would fit those per caregiver and hour, and rerun it.

## Run it

```bash
python -m venv .venv
.venv/Scripts/activate        # Windows. On macOS or Linux: source .venv/bin/activate
pip install -r requirements-dev.txt
uvicorn covershift.api:app
```

Open http://127.0.0.1:8000, press **Cancelled** on any afternoon visit, and answer as the caregivers on the phone at the right. **+10 min** moves the demo clock so you can watch waves, timeouts and the handover.

```bash
pytest && ruff check . && mypy     # tests, lint, types
python -m evals.run_eval          # reply reading on every labelled set
python -m evals.simulate          # texting policies compared, about 7 minutes
```

## How it works

```
cancel ──> rank ──> send_wave ──> wait ──> handle ──┬──> wait        more replies expected
                        ^                           ├──> send_wave   wave declined or timed out
                        └───────────────────────────┤
                                                    ├──> escalate    deadline hit or nobody left
                                                    └──> finish      someone booked
```

| File | Job |
|---|---|
| `covershift/ranking.py` | hard rules, weighted score, top k with `heapq`, and the greedy interval cover for split shifts |
| `covershift/parser.py` | what a reply means, and the hours in a partial offer |
| `covershift/db.py` | schema, `claim_shift` (the race safe booking), and the few differences between SQLite and Postgres |
| `covershift/agent.py` | the LangGraph callout agent and its texting policy |
| `covershift/service.py` | routes cancellations, texts and clock ticks to the right callout |
| `covershift/api.py` | HTTP API, coordinator login, Twilio webhook, health checks |
| `covershift/sms.py` | Twilio sender with retries, webhook signature check, demo phone |
| `covershift/config.py` | settings from the environment, checked at startup, and JSON logs |
| `covershift/board.html` | the coordinator board, one hand written page with no dependencies |
| `evals/` | 199 labelled replies in three sets, the scorer and the simulator |

## Design decisions

**Hard rules before scores.** Skills, availability, client blocks and the hours cap are filters, not weights. A great score must never send an untrained caregiver to a client who needs a Hoyer lift. The weights (distance 0.30, reliability 0.30, hours 0.15, preference 0.15, language 0.10) are hand picked; with real data I'd fit them on past offers against "accepted and showed up".

**The database decides who gets the shift.** `claim_shift` runs `BEGIN IMMEDIATE`, re-reads the shift, checks for an overlapping booking, and updates only `WHERE status = 'open'`. SQLite lets one writer through at a time, so exactly one claim succeeds. On Postgres, which the live demo uses, it takes `SELECT ... FOR UPDATE` on the shift row instead: only that one shift is locked, so bookings for other shifts don't wait.

**A graph that can wait.** A callout lives up to 30 minutes and mostly waits. The `wait` node calls LangGraph's `interrupt()`, which saves the whole state and frees the thread. Each text or clock tick resumes it with `Command(resume=event)`. On resume LangGraph re-runs the interrupted node from the start, so `wait` does nothing before `interrupt()` and every side effect lives in nodes that finish first. That is why a restart never sends a text twice.

**Rules for replies, measured on unseen data.** Most replies are short and predictable. Rules are instant, free, and fail in ways I can read. They are measured on holdout sets I don't tune on, and each fix gets a new holdout.

**A wrong yes is the expensive mistake.** Reading "no" as unclear costs one extra text. Reading "wait" as yes sends the wrong person, or nobody, to an older client. So the parser leans towards asking again, every booking text offers UNDO, and conditions always go to a person.

**UNDO, not CANCEL.** The first version told caregivers to reply CANCEL to take back a yes. CANCEL is one of the words US carriers and Twilio treat as an opt-out, so a caregiver using it would have silently stopped getting every future offer.

**Fail towards a human.** If Twilio cannot send after three tries, or any step raises, the callout is marked for a coordinator with "please fill it by hand". A shift nobody is working on is the outcome this system exists to prevent.

**A board built to be read at night.** One page, no framework, no outside fonts or scripts. Its inline CSS and JS are allowed by SHA-256 hash in the content security policy, computed when the server starts, so the policy never needs `unsafe-inline`. The board polls only while the tab is visible and skips re-rendering when nothing changed.

## Production

**Storage.** Without settings it uses SQLite files, which is how the tests and local demo run. Set `DATABASE_URL=postgresql://...` and everything, including the agent's saved state, goes to Postgres instead. I use Neon's free plan: unlike Supabase's free plan it never pauses an idle project for good, and unlike Render's free Postgres it does not expire after 30 days.

Production mode uses the real clock, real SMS through Twilio, never seeds data, and turns off the demo endpoints. It refuses to start if any setting is missing; they are all listed in `covershift/config.py`.

```bash
docker build -t covershift .
docker run -d -p 8000:8000 -v covershift-data:/data \
  -e COVERSHIFT_MODE=production \
  -e COVERSHIFT_PASSWORD='a long coordinator password' \
  -e COVERSHIFT_PUBLIC_URL=https://covershift.example.com \
  -e COVERSHIFT_TIMEZONE=Asia/Kolkata \
  -e TWILIO_ACCOUNT_SID=AC... -e TWILIO_AUTH_TOKEN=... -e TWILIO_FROM=+1... \
  covershift
```

| Concern | How it is handled |
|---|---|
| Who sees the board | password on the board and every `/api` route; `/healthz` and `/readyz` stay open for the load balancer |
| Fake or repeated texts | Twilio signature check with a constant time compare; each `MessageSid` handled once |
| Carrier rules | STOP, START and HELP; opted out caregivers are never ranked or texted |
| Crashes and restarts | callout state checkpointed after every step, in Postgres when `DATABASE_URL` is set |
| Logs | one JSON line per event with a request id, no message bodies or phone numbers |
| Container | two stage image, non-root user, health check, data on a volume |
| Scale | Postgres with a connection pool and row locks. The demo runs one worker because its clock lives in the process; more workers need a shared scheduler and a queue per callout |

## What I'd build next

1. **An LLM for the long tail, behind the rules.** Only replies the rules call unclear go to a model with a strict JSON schema. The model can never book: its "accept" becomes a yes or no question. Measure the false yes rate on a fresh holdout before and after.
2. **Fit the simulation to real logs,** then tune wave size per hour of the week instead of one global number.
3. **Grow the eligible pool,** the real ceiling the simulation found, for example by offering travel help to caregivers just outside the distance limit.
4. **Quiet hours and fairness,** so the same reliable people don't get every 10pm text.
5. **Real integrations** with the agency's scheduling system, keeping visit verification (EVV) in sync after a reassignment.
