# CoverShift design note

## The problem

When a caregiver cancels late, an agency has a short window to find someone who is qualified, free, nearby, not about to hit overtime, and acceptable to the client. Doing this by phone is slow, and the work lands at night. The cost of getting it wrong is not symmetric: a shift left empty is bad, but two caregivers turning up, or the wrong one, is worse.

So the goal is: **fill the shift fast, never double book, and hand over to a human early with useful information when automation runs out.**

## Decisions

### 1. Hard rules before scores
Skills, availability, client blocks and the weekly hours cap are filters, not weights. A great score must never put an untrained caregiver with a client who needs a Hoyer lift. Only people who pass every rule get a score, and the score only decides the order.

The weights (distance 0.30, reliability 0.30, hours 0.15, client preference 0.15, language 0.10) are a starting point I chose by hand. With real data I would fit them on past offers against "accepted and showed up".

### 2. Waves of five, not everyone at once
Texting all 15 candidates at once fills faster but trains caregivers that offers are a race they usually lose, and they stop answering. Texting one at a time is polite but far too slow at 10pm. Five per wave, with a ten minute timeout, is the middle. Both numbers are constants in `agent.py`.

### 3. The database decides who gets the shift
Two replies can arrive in the same millisecond. `claim_shift` runs `BEGIN IMMEDIATE`, re-reads the shift, checks the caregiver has no overlapping booking, and updates only `WHERE status = 'open'`. SQLite serialises writers, so exactly one claim succeeds. The test fires 20 simultaneous yes replies from 20 threads, each with its own connection, and checks that exactly one is booked. On Postgres the same function becomes `SELECT ... FOR UPDATE` on the shift row.

A per process lock also stops one server from resuming the same callout twice at once. With several servers, I'd add a per callout queue, but bookings stay safe either way because the database is the referee.

### 4. A graph that can wait for hours
A callout lives for up to 30 minutes and mostly waits. LangGraph's `interrupt()` pauses the graph and saves its state, so nothing is held in memory between texts, and a server restart loses nothing (tested in `test_state_survives_a_restart`).

Side effects (sending texts, booking) happen in nodes that complete before the next pause. When LangGraph resumes, it re-runs only the interrupted `wait` node, so no text is ever sent twice.

### 5. Rules for reading replies, measured on unseen data
Most replies are short and predictable ("yes", "no sorry", "can do 3 to 6"). Rules handle them instantly, cost nothing, and fail in ways I can read. Times without am or pm are read relative to the shift ("3 to 6" for an afternoon shift means 3pm to 6pm) and clipped to the shift.

I wrote 99 dev replies, tuned the rules on them, then wrote 50 holdout replies in one pass and did not tune on them. Holdout accuracy is 90%. The misses show where rules stop scaling:

| Reply | Truth | Read as |
|---|---|---|
| "ok wait" | unclear | **accept** |
| "I'm off this weekend" | decline | unclear |
| "desde las 3" | partial | unclear |
| "first 2 hours only" | partial | unclear |
| "What does the client need help with?" | question | conditional |

### 6. A wrong yes is the expensive mistake
Reading "unclear" when someone meant "no" costs one follow-up text. Reading "yes" when they meant "wait" sends the wrong person, or nobody, to a client. So the system leans towards asking again, every booking text ends with "Reply UNDO if that was a mistake" (UNDO reopens the shift and searches again without that person), and conditions ("yes but I need a ride") always go to a human rather than being booked.

### 7. UNDO, not CANCEL
My first version told caregivers to reply CANCEL to take back a yes. CANCEL is one of the words US carriers and Twilio treat as an opt-out, so a caregiver who used it would have silently stopped receiving every future offer. The keyword is now UNDO, and STOP, CANCEL, END, QUIT and the rest really do opt the person out: they count as a no on the current callout and are never ranked or texted again until they send START.

### 8. Fail towards a human
Every way the agent can break ends with a coordinator, not silence. If Twilio cannot send after three tries, or any step raises, the callout is marked escalated with "please fill it by hand". A shift nobody is working on is the outcome this whole system exists to prevent.

## What I'd build next

1. **An LLM for the long tail, behind the rules.** Send only replies the rules call unclear to a model with a strict JSON output schema. The model can never book: an LLM "accept" becomes a one word confirmation question. Track the false accept rate on the holdout set before and after.
2. **Close the false yes gap.** Treat a bare "ok" followed by more words ("ok wait", "ok let me see") as unclear, then measure on a new holdout set, because the current one has now been read.
3. **Learn the weights** from historical offers, accepts and no-shows.
4. **Quiet hours and fairness.** Don't text people who are asleep unless the shift is very soon, and spread offers so the same reliable caregivers don't get every 10pm text.
5. **Real integrations.** Read schedules from the agency's records system, and keep EVV (electronic visit verification) in sync when a shift is reassigned.
