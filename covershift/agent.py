"""The callout agent: a LangGraph state machine that can wait hours for SMS replies.

    rank -> send_wave -> wait -> handle --> wait          (more replies expected)
                            ^       |-----> send_wave     (wave exhausted or timed out)
                            |       |-----> escalate      (deadline hit or nobody left)
                            |       '-----> END           (someone booked)

`wait` calls interrupt(), so the graph pauses with its state saved by the
checkpointer. Every SMS reply or clock tick resumes it with Command(resume=event).
A restart of the server loses nothing: the next event resumes from the checkpoint.
Side effects (texts, bookings) live in nodes that finish before the next pause,
so resuming never sends the same text twice.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from . import db, ranking
from .parser import parse
from .sms import Channel

WAVE_SIZE = 5
WAVE_MINUTES = 10
POOL_SIZE = 15


class CalloutState(TypedDict, total=False):
    callout_id: int
    shift_id: int
    cancelled_by: int | None
    now: str
    deadline: str
    wave_deadline: str
    ranked: list[dict]
    next_idx: int
    wave: int
    contacted: dict[str, dict]
    partials: list[dict]
    conditionals: list[dict]
    event: dict
    next_step: str
    outcome: str
    booked: int | None
    summary: str


@dataclass(frozen=True)
class Policy:
    """How aggressively to text. Tuned with evals/simulate.py rather than guessed."""
    wave_size: int = WAVE_SIZE
    wave_minutes: int = WAVE_MINUTES
    pool_size: int = POOL_SIZE


@dataclass
class Deps:
    db_path: str
    channel: Channel
    policy: Policy = Policy()


def _hours(dt: datetime) -> float:
    return dt.hour + dt.minute / 60


def _fmt(h: float) -> str:
    hour, minute = int(h), int(round((h % 1) * 60))
    suffix = "am" if hour < 12 else "pm"
    return f"{(hour - 1) % 12 + 1}{f':{minute:02d}' if minute else ''}{suffix}"


def _shift_info(conn, shift_id: int) -> dict:
    row = conn.execute(
        'SELECT s.start, s."end", c.name, c.area, c.needs FROM shifts s JOIN clients c ON c.id = s.client_id WHERE s.id = ?',
        (shift_id,),
    ).fetchone()
    start, end = datetime.fromisoformat(row["start"]), datetime.fromisoformat(row["end"])
    return {"start": start, "end": end, "client": row["name"], "area": row["area"], "needs": json.loads(row["needs"]),
            "window": (_hours(start), _hours(end) if end.date() == start.date() else 24.0)}


def build(deps: Deps, checkpointer) -> Any:
    def conn():
        return db.connect(deps.db_path)

    def say(c, state, cid: int, phone: str, body: str) -> None:
        deps.channel.send(phone, body)
        db.log_message(c, state["callout_id"], cid, "out", body, datetime.fromisoformat(state["now"]))

    def rank_node(state: CalloutState) -> dict:
        c = conn()
        cancelled_by = state.get("cancelled_by")
        exclude = {cancelled_by} if cancelled_by is not None else set()
        pool = ranking.rank(c, state["shift_id"], exclude=exclude, k=deps.policy.pool_size)
        ranked = [{"id": x.caregiver_id, "name": x.name, "phone": x.phone, "score": x.score, "reasons": x.reasons} for x in pool]
        c.close()
        return {"ranked": ranked, "next_idx": 0, "wave": 0, "contacted": {}, "partials": [], "conditionals": [],
                "next_step": "send_wave" if ranked else "escalate"}

    def send_wave_node(state: CalloutState) -> dict:
        c = conn()
        info = _shift_info(c, state["shift_id"])
        batch = state["ranked"][state["next_idx"]: state["next_idx"] + deps.policy.wave_size]
        contacted = dict(state["contacted"])
        when = f"{info['start']:%a %b} {info['start'].day}"
        for cand in batch:
            first = cand["name"].split()[0]
            body = (f"Hi {first}, an open shift: {info['client']} in {info['area']}, {when}, "
                    f"{_fmt(info['window'][0])} to {_fmt(info['window'][1])}. Can you take it? Reply YES or NO, "
                    f"or tell me the hours you can do.")
            c.execute("INSERT INTO outreach VALUES (?, ?) ON CONFLICT DO NOTHING", (state["callout_id"], cand["id"]))
            say(c, state, cand["id"], cand["phone"], body)
            contacted[str(cand["id"])] = {"name": cand["name"], "phone": cand["phone"], "status": "pending", "wave": state["wave"] + 1}
        c.close()
        now = datetime.fromisoformat(state["now"])
        return {"contacted": contacted, "next_idx": state["next_idx"] + len(batch), "wave": state["wave"] + 1,
                "wave_deadline": (now + timedelta(minutes=deps.policy.wave_minutes)).isoformat()}

    def wait_node(state: CalloutState) -> dict:
        event = interrupt({"callout_id": state["callout_id"], "waiting_on": [
            k for k, v in state["contacted"].items() if v["status"] == "pending"]})
        return {"event": event, "now": event["now"]}

    def handle_node(state: CalloutState) -> dict:
        event, now = state["event"], datetime.fromisoformat(state["now"])
        contacted = {k: dict(v) for k, v in state["contacted"].items()}
        partials, conditionals = list(state["partials"]), list(state["conditionals"])
        remaining = state["next_idx"] < len(state["ranked"])
        update: dict = {}
        c = conn()

        if event["type"] == "opt_out":
            person = contacted.get(str(event["caregiver_id"]))
            if person is not None:
                person["status"] = "opted_out"  # counts as a no; they are never texted again
            open_people = [v for v in contacted.values() if v["status"] in ("pending", "asked")]
            update["next_step"] = "wait" if open_people else ("send_wave" if remaining else "escalate")
        elif event["type"] == "reply":
            cid = str(event["caregiver_id"])
            person = contacted.get(cid)
            if person is None:
                c.close()
                return {"next_step": "wait"}
            info = _shift_info(c, state["shift_id"])
            reply = parse(event["text"], info["window"])
            db.log_message(c, state["callout_id"], int(cid), "in", event["text"], now, reply.intent)
            first = person["name"].split()[0]

            if reply.intent == "accept":
                result = db.claim_shift(c, state["shift_id"], int(cid))
                if result == "booked":
                    person["status"] = "booked"
                    say(c, state, int(cid), person["phone"],
                        f"You're booked, {first}. {info['client']}, {info['area']}, {_fmt(info['window'][0])} to "
                        f"{_fmt(info['window'][1])}. Thank you! Reply UNDO if that was a mistake.")
                    for other_id, other in contacted.items():
                        if other_id != cid and other["status"] in ("pending", "partial", "conditional", "asked"):
                            other["status"] = "released"
                            say(c, state, int(other_id), other["phone"], "Update: this shift is now covered. Thanks for being on call!")
                    update.update(outcome="filled", booked=int(cid), next_step="done")
                elif result == "conflict":
                    person["status"] = "declined"
                    say(c, state, int(cid), person["phone"], f"Thanks {first}, but you're already booked at that time, so I can't double book you.")
                else:
                    person["status"] = "late"
                    say(c, state, int(cid), person["phone"], f"Thanks {first}! Someone just took it a moment ago. I'll keep you in mind.")
            elif reply.intent == "decline":
                person["status"] = "declined"
                say(c, state, int(cid), person["phone"], f"No problem, {first}. Thanks for letting me know.")
            elif reply.intent == "partial":
                person["status"] = "partial"
                assert reply.window is not None  # the parser always sets a window for a partial reply
                lo, hi = reply.window
                partials = [p for p in partials if p["id"] != int(cid)] + [{"id": int(cid), "name": person["name"], "start": lo, "end": hi}]
                say(c, state, int(cid), person["phone"],
                    f"Got it, {_fmt(lo)} to {_fmt(hi)}. I'm checking if I can split the shift and will confirm before you go.")
            elif reply.intent == "conditional":
                person["status"] = "conditional"
                conditionals = [x for x in conditionals if x["id"] != int(cid)] + [{"id": int(cid), "name": person["name"], "condition": reply.condition}]
                say(c, state, int(cid), person["phone"], f"Thanks {first}, noted ({reply.condition}). A coordinator will confirm with you shortly.")
            elif reply.intent == "question":
                person["status"] = "asked"
                needs = ", ".join(info["needs"]) or "companionship and daily living help"
                hours = (info["end"] - info["start"]).total_seconds() / 3600
                say(c, state, int(cid), person["phone"],
                    f"{info['client']} in {info['area']}, {info['start']:%a} {_fmt(info['window'][0])} to {_fmt(info['window'][1])} "
                    f"({hours:g} hours). Care needs: {needs}. The full address is sent once you're booked. Want it? Reply YES or NO.")
            else:
                say(c, state, int(cid), person["phone"], "Sorry, I didn't catch that. Reply YES to take the shift or NO to pass.")

            if not update:
                open_people = [v for v in contacted.values() if v["status"] in ("pending", "asked")]
                if not open_people:
                    update["next_step"] = "send_wave" if remaining else "escalate"
                else:
                    update["next_step"] = "wait"
        else:  # clock tick
            if now >= datetime.fromisoformat(state["deadline"]):
                update["next_step"] = "escalate"
            elif now >= datetime.fromisoformat(state["wave_deadline"]) and remaining:
                update["next_step"] = "send_wave"
            else:
                update["next_step"] = "wait"
        c.close()
        return {"contacted": contacted, "partials": partials, "conditionals": conditionals, **update}

    def escalate_node(state: CalloutState) -> dict:
        c = conn()
        info = _shift_info(c, state["shift_id"])
        lines = [f"Could not fill {info['client']} {info['start']:%a} {_fmt(info['window'][0])} to {_fmt(info['window'][1])} automatically."]
        offers = [(p["id"], p["start"], p["end"]) for p in state.get("partials", [])]
        plan = ranking.split_cover(info["window"], offers) if offers else None
        if plan:
            names = {p["id"]: p["name"] for p in state["partials"]}
            lines.append("Suggested split: " + ", ".join(f"{names[i]} {_fmt(a)} to {_fmt(b)}" for i, a, b in plan) + ".")
        for x in state.get("conditionals", []):
            lines.append(f"{x['name']} said yes with a condition: {x['condition']}.")
        asked = len(state.get("contacted", {}))
        declined = sum(1 for v in state.get("contacted", {}).values() if v["status"] == "declined")
        lines.append(f"Texted {asked} caregivers, {declined} declined." if asked else "No caregiver met the hard rules (skills, hours, availability).")
        summary = " ".join(lines)
        c.execute("UPDATE shifts SET status = 'escalated' WHERE id = ? AND status = 'open'", (state["shift_id"],))
        db.log_message(c, state["callout_id"], None, "coordinator", summary, datetime.fromisoformat(state["now"]))
        c.close()
        return {"outcome": "escalated", "summary": summary}

    def finish_node(state: CalloutState) -> dict:
        person = state["contacted"][str(state["booked"])]
        wave = person["wave"]
        return {"summary": f"Filled by {person['name']} in wave {wave}, {len(state['contacted'])} caregivers texted."}

    g = StateGraph(CalloutState)
    g.add_node("rank", rank_node)
    g.add_node("send_wave", send_wave_node)
    g.add_node("wait", wait_node)
    g.add_node("handle", handle_node)
    g.add_node("escalate", escalate_node)
    g.add_node("finish", finish_node)
    g.add_edge(START, "rank")
    g.add_conditional_edges("rank", lambda s: s["next_step"], ["send_wave", "escalate"])
    g.add_edge("send_wave", "wait")
    g.add_edge("wait", "handle")
    g.add_conditional_edges("handle", lambda s: {"done": "finish"}.get(s["next_step"], s["next_step"]),
                            ["wait", "send_wave", "escalate", "finish"])
    g.add_edge("escalate", END)
    g.add_edge("finish", END)
    return g.compile(checkpointer=checkpointer)
