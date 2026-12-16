# CoverShift

**An agent that fills a home care shift when a caregiver cancels.**

It is 10pm on a Friday. A caregiver texts that she can't make tomorrow's 2pm visit with Mr. Alvarez. Someone at the agency now has to work through a phone list in the dark, and if nobody is found, an older client goes without care and the agency loses the visit.

CoverShift does that phone list for the agency. It ranks who can replace her, texts the best five, reads their replies, books the first real yes, and hands the case to a human coordinator with a ready plan when it can't finish on its own.

![CoverShift demo: the agent board on the left, a caregiver's phone on the right](docs/demo.jpg)

I built this to understand the shift coverage problem that home care agencies face. Every person, client and phone number in it is invented.

## What it does

1. **Ranks replacements.** Hard rules come first: the caregiver must have the skills the client needs, must not be busy then, must not be blocked by the client, and must not be pushed into overtime. A weighted score then ranks the rest by distance, how often they accept offers, hours already booked this week, whether the client prefers them, and language. Every pick comes with plain reasons, such as "0.6 km away, answers 91% of offers, 8h booked this week, trained in diabetes".
2. **Texts in waves.** It texts the top five. If everyone declines, or ten minutes pass in silence, it texts the next five.
3. **Reads messy replies.** "yes", "Si puedo", "only until 4", "yes but I need a ride", "where is it?" and "let me check" each get the right response. Questions are answered from the shift details, partial offers are recorded with their hours, and conditions go to a human.
4. **Books exactly one person.** The first valid yes wins inside a database transaction. Everyone else still waiting is told the shift is covered, and a late yes gets a polite note.
5. **Respects the phone line.** STOP opts a caregiver out for good (and counts as a no), START opts back in, HELP explains the keywords, and UNDO takes back a yes sent by mistake within 15 minutes, which reopens the shift and starts a fresh search without them.
6. **Hands over to a human with a plan.** After 30 minutes, or sooner if nobody is left to ask, a coordinator gets a summary. If two partial offers fit together, the summary suggests the split, for example "Luis Reyes 2pm to 4pm, Fatima Ali 4pm to 6pm".

## Results

| Check | Result |
|---|---|
| 20 caregivers reply YES at the same instant | exactly 1 booked, 19 told it's taken (`tests/test_booking.py`) |
| Server restarts while the agent waits for replies | the next reply resumes the same callout from its checkpoint (`tests/test_agent.py`) |
| Reply reading, dev set (99 replies, used while writing rules) | 100% intent accuracy, 0 false yes |
| Reply reading, **holdout set (50 unseen replies)** | **90% intent accuracy, 1 false yes**, 6 of 6 partial time windows exact |
| Forged Twilio webhook (wrong or missing signature) | rejected with 403, checked against Twilio's published example |
| Twilio retries the same webhook | handled once, deduplicated by `MessageSid` |
| SMS provider down | 3 retries with backoff, then the callout goes to a human instead of going silent |
| Test suite | 47 tests, plus ruff and mypy, all in CI along with a build and start of the Docker image |

The holdout number is the honest one. Its five misses are listed by `python -m evals.run_eval`, including the one that matters most: "ok wait" was read as a yes. A false yes sends the wrong person, or nobody, to a vulnerable client, so every booking text ends with "Reply UNDO if that was a mistake", and [docs/DESIGN.md](docs/DESIGN.md) explains how I'd close that gap next.

## Run the demo

```bash
python -m venv .venv
.venv/Scripts/activate        # Windows. On macOS or Linux: source .venv/bin/activate
pip install -r requirements-dev.txt
uvicorn covershift.api:app
```

Open http://127.0.0.1:8000, click **Callout** on any afternoon visit, and reply as the caregivers on the phone at the right. **+10 min** moves the demo clock forward so you can watch timeouts and the coordinator handover without waiting.

```bash
pytest && ruff check . && mypy     # tests, lint, types
python -m evals.run_eval          # reply reading accuracy, dev and holdout
```

## Run in production

Production mode uses the real clock, sends real SMS through Twilio, never seeds fake data, and turns off the demo endpoints and the API docs. It refuses to start if anything below is missing.

```bash
docker build -t covershift .
docker run -d -p 8000:8000 -v covershift-data:/data \
  -e COVERSHIFT_MODE=production \
  -e COVERSHIFT_PASSWORD='a long coordinator password' \
  -e COVERSHIFT_PUBLIC_URL=https://covershift.example.com \
  -e COVERSHIFT_TIMEZONE=America/Chicago \
  -e TWILIO_ACCOUNT_SID=AC... -e TWILIO_AUTH_TOKEN=... -e TWILIO_FROM=+1... \
  covershift
```

Then point the Twilio number's incoming message webhook at `https://covershift.example.com/sms/twilio`. Every setting is listed in [covershift/settings.py](covershift/settings.py).

| Concern | How it is handled |
|---|---|
| Who can see the board | HTTP Basic login on the board and every `/api` route. `/healthz` and `/readyz` stay open for the load balancer |
| Fake texts | Twilio signature check on the webhook, constant time compare |
| Webhook retries | `MessageSid` stored once, repeats ignored |
| Carrier rules | STOP, START and HELP handled. Opted out caregivers are never ranked or texted |
| Crashes and restarts | callout state is checkpointed after every step, so nothing is lost |
| Agent errors | the callout is marked for a human with a note, never left hanging |
| Logs | one JSON line per event with a request id, no message bodies or phone numbers |
| Browser | strict content security policy, no third party scripts or fonts, frame blocking |
| Container | two stage image, non-root user, health check, data on a volume |
| Scale | one worker per agency database. SQLite in WAL mode serialises bookings. Moving to Postgres means swapping `claim_shift` to `SELECT ... FOR UPDATE` and the checkpointer to `PostgresSaver` |

## How it works

```
cancel ──> rank ──> send_wave ──> wait ──> handle ──┬──> wait        more replies expected
                        ^                           ├──> send_wave   wave exhausted or timed out
                        └───────────────────────────┤
                                                    ├──> escalate    deadline hit or nobody left
                                                    └──> finish      someone booked
```

The agent is a [LangGraph](https://github.com/langchain-ai/langgraph) state machine. The `wait` node calls `interrupt()`, so a callout can sit for an hour waiting for texts without holding a thread. Each SMS or clock tick resumes it with `Command(resume=event)`, and a SQLite checkpointer saves its state after every step.

| File | Job |
|---|---|
| `covershift/ranking.py` | hard filters, weighted score, `heapq.nlargest` for the top k |
| `covershift/parser.py` | rule based reply understanding, time window extraction |
| `covershift/db.py` | schema and `claim_shift`, the race safe booking |
| `covershift/cover.py` | greedy interval cover that stitches partial offers |
| `covershift/agent.py` | the LangGraph callout agent |
| `covershift/service.py` | routes cancellations, SMS and clock ticks to the right callout |
| `covershift/api.py` | FastAPI app, login, Twilio webhook, health checks, production clock |
| `covershift/settings.py` | every setting, validated at startup |
| `covershift/twilio_sig.py` | webhook signature check |
| `covershift/channel.py` | Twilio sender with retries, and the demo simulator |
| `evals/` | 149 labelled replies and the scoring script |

Design decisions, trade-offs and what I'd build next are in [docs/DESIGN.md](docs/DESIGN.md).
