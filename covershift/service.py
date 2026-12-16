"""Glue between the outside world (cancellations, SMS webhooks, a clock) and the agent."""
from __future__ import annotations

import logging
import sqlite3
import threading
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.types import Command

from . import agent, db
from .config import log
from .sms import Channel, SimulatorChannel

CALLOUT_MINUTES = 30  # how long the agent works before a human takes over
LEAD_MINUTES = 60  # a coordinator needs at least this long before the shift starts
UNDO_MINUTES = 15  # a caregiver can take back an accidental YES for this long

# Carrier and Twilio keywords. Twilio itself also blocks texts to anyone who sent an opt-out word.
OPT_OUT = {"STOP", "STOPALL", "UNSUBSCRIBE", "CANCEL", "END", "QUIT", "REVOKE", "OPTOUT"}
OPT_IN = {"START", "UNSTOP"}
HELP = {"HELP", "INFO"}
UNDO = {"UNDO"}

logger = logging.getLogger("covershift.service")


class ShiftNotCancellable(Exception):
    pass


class CoverShift:
    def __init__(self, db_path: str | Path, checkpoint_path: str | Path | None = None,
                 channel: Channel | None = None, agency_name: str = "CoverShift", policy: agent.Policy | None = None):
        self.db_path = str(db_path)
        self.channel = channel or SimulatorChannel()
        self.agency_name = agency_name
        with closing(self._conn()) as c:
            db.init(c)
        self._cp: sqlite3.Connection | None = None
        if db.is_postgres(self.db_path):
            # The agent's saved state lives in the same Postgres database, so a restart loses nothing.
            from langgraph.checkpoint.postgres import PostgresSaver
            from psycopg.rows import dict_row

            pg_saver = PostgresSaver(db.pool(self.db_path, row_factory=dict_row))
            pg_saver.setup()  # creates the checkpoint tables on first run
            saver: BaseCheckpointSaver = pg_saver
        else:
            cp_path = checkpoint_path or Path(self.db_path).with_suffix(".checkpoints.db")
            self._cp = sqlite3.connect(str(cp_path), check_same_thread=False)
            saver = SqliteSaver(self._cp)
        self.graph = agent.build(agent.Deps(self.db_path, self.channel, policy or agent.Policy()), saver)
        # One process handles events one at a time. Re-entrant, because UNDO starts a new callout
        # from inside an inbound message. Bookings stay safe across processes anyway, because
        # claim_shift is serialised by the database.
        self._lock = threading.RLock()

    def close(self) -> None:
        if self._cp is not None:
            self._cp.close()

    def _conn(self) -> sqlite3.Connection:
        return db.connect(self.db_path)

    @staticmethod
    def _config(callout_id: int) -> dict:
        return {"configurable": {"thread_id": f"callout-{callout_id}"}}

    def _run(self, callout_id: int, payload: Any, now: datetime) -> None:
        """Advance one callout. If the agent fails, a human gets the case instead of it going silent."""
        try:
            state = self.graph.invoke(payload, self._config(callout_id))
        except Exception:
            logger.exception("agent failed", extra={"fields": {"callout_id": callout_id}})
            summary = "The agent hit an error on this callout. Please fill it by hand."
            with closing(self._conn()) as c:
                c.execute("UPDATE callouts SET status = 'escalated', resolved_at = ?, summary = ? WHERE id = ? AND status = 'active'",
                          (now.isoformat(), summary, callout_id))
                c.execute("UPDATE shifts SET status = 'escalated' WHERE id = (SELECT shift_id FROM callouts WHERE id = ?) AND status = 'open'",
                          (callout_id,))
                db.log_message(c, callout_id, None, "coordinator", summary, now)
            return
        if state.get("outcome"):
            with closing(self._conn()) as c:
                c.execute("UPDATE callouts SET status = ?, resolved_at = ?, summary = ? WHERE id = ?",
                          (state["outcome"], state["now"], state.get("summary"), callout_id))
            log(logger, logging.INFO, "callout resolved", callout_id=callout_id, outcome=state["outcome"])

    def report_callout(self, shift_id: int, now: datetime, reason: str = "", reason_is_text: bool = True) -> int:
        """A caregiver cancelled: free the shift and start an agent for it.

        reason_is_text: the reason is the caregiver's own message, so it belongs in their thread.
        """
        with self._lock:
            with closing(self._conn()) as c:
                row = c.execute("SELECT caregiver_id, start, status FROM shifts WHERE id = ?", (shift_id,)).fetchone()
                if row is None or row["status"] not in ("assigned", "filled"):
                    raise ShiftNotCancellable("only an assigned or filled shift can be cancelled")
                start = datetime.fromisoformat(row["start"])
                if start <= now:
                    raise ShiftNotCancellable("this shift has already started")
                c.execute("UPDATE shifts SET caregiver_id = NULL, status = 'open' WHERE id = ?", (shift_id,))
                deadline = max(now + timedelta(minutes=10),
                               min(now + timedelta(minutes=CALLOUT_MINUTES), start - timedelta(minutes=LEAD_MINUTES)))
                cur = c.execute(
                    "INSERT INTO callouts (shift_id, cancelled_by, reason, status, created_at) VALUES (?, ?, ?, 'active', ?) RETURNING id",
                    (shift_id, row["caregiver_id"], reason, now.isoformat()),
                )
                callout_id = int(cur.fetchone()["id"])
                if reason and reason_is_text and row["caregiver_id"]:
                    db.log_message(c, callout_id, row["caregiver_id"], "in", reason, now, "callout")
            log(logger, logging.INFO, "callout started", callout_id=callout_id, shift_id=shift_id)
            self._run(callout_id, {"callout_id": callout_id, "shift_id": shift_id, "cancelled_by": row["caregiver_id"],
                                   "now": now.isoformat(), "deadline": deadline.isoformat()}, now)
            return callout_id

    def _say(self, c: sqlite3.Connection, callout_id: int | None, caregiver_id: int, phone: str, body: str, now: datetime) -> None:
        self.channel.send(phone, body)
        db.log_message(c, callout_id, caregiver_id, "out", body, now)

    def inbound(self, phone: str, text: str, now: datetime, sid: str | None = None) -> str:
        """An SMS arrived. Handle keywords, else route it to the newest active callout that texted this person."""
        phone, text = db.normalize_phone(phone), text.strip()
        keyword = " ".join(text.upper().split()).strip(".!")
        with self._lock:
            with closing(self._conn()) as c:
                if sid and not db.first_time_seen(c, sid, now):
                    return "duplicate"
                cg = c.execute("SELECT id, name, opted_out FROM caregivers WHERE phone = ?", (phone,)).fetchone()
                if cg is None:
                    log(logger, logging.WARNING, "sms from unknown number")
                    return "unknown_number"
                active = c.execute(
                    """SELECT o.callout_id FROM outreach o JOIN callouts k ON k.id = o.callout_id
                       WHERE o.caregiver_id = ? AND k.status = 'active' ORDER BY o.callout_id DESC LIMIT 1""",
                    (cg["id"],),
                ).fetchone()
                active_id = active["callout_id"] if active else None

                if keyword in OPT_OUT:
                    c.execute("UPDATE caregivers SET opted_out = 1 WHERE id = ?", (cg["id"],))
                    db.log_message(c, active_id, cg["id"], "in", text, now, "opt_out")
                    if active_id is None:
                        return "opted_out"
                    event = {"type": "opt_out", "caregiver_id": cg["id"], "now": now.isoformat()}
                elif keyword in OPT_IN:
                    c.execute("UPDATE caregivers SET opted_out = 0 WHERE id = ?", (cg["id"],))
                    db.log_message(c, None, cg["id"], "in", text, now, "opt_in")
                    self._say(c, None, cg["id"], phone, f"You'll get shift offers from {self.agency_name} again. Reply STOP to opt out.", now)
                    return "opted_in"
                elif cg["opted_out"]:
                    db.log_message(c, None, cg["id"], "in", text, now)
                    return "opted_out"
                elif keyword in HELP:
                    db.log_message(c, None, cg["id"], "in", text, now, "help")
                    self._say(c, None, cg["id"], phone, f"{self.agency_name} shift offers. Reply YES or NO to an offer, "
                              "UNDO to take back a yes, STOP to opt out. Call the office for anything else.", now)
                    return "help"
                elif keyword in UNDO:
                    return self._undo(c, cg, phone, text, now)
                elif active_id is None:
                    return self._no_active(c, cg, phone, text, now)
                else:
                    event = {"type": "reply", "caregiver_id": cg["id"], "text": text, "now": now.isoformat()}
            self._run(active_id, Command(resume=event), now)
            return "opted_out" if event["type"] == "opt_out" else "routed"

    def _no_active(self, c: sqlite3.Connection, cg: sqlite3.Row, phone: str, text: str, now: datetime) -> str:
        last = c.execute("SELECT MAX(callout_id) AS id FROM outreach WHERE caregiver_id = ?", (cg["id"],)).fetchone()["id"]
        db.log_message(c, last, cg["id"], "in", text, now)
        if last is not None:
            self._say(c, last, cg["id"], phone, "Thanks! That shift has already been handled. I'll text you about the next one.", now)
        return "no_active_callout"

    def _undo(self, c: sqlite3.Connection, cg: sqlite3.Row, phone: str, text: str, now: datetime) -> str:
        """Take back a YES sent by mistake: reopen the shift and start a fresh search for it."""
        booked = c.execute(
            """SELECT k.id AS callout_id, k.shift_id FROM callouts k JOIN shifts s ON s.id = k.shift_id
               WHERE k.status = 'filled' AND s.status = 'filled' AND s.caregiver_id = ? AND k.resolved_at >= ? AND s.start > ?
               ORDER BY k.resolved_at DESC LIMIT 1""",
            (cg["id"], (now - timedelta(minutes=UNDO_MINUTES)).isoformat(), now.isoformat()),
        ).fetchone()
        db.log_message(c, booked["callout_id"] if booked else None, cg["id"], "in", text, now, "undo")
        if booked is None:
            self._say(c, None, cg["id"], phone, "There's no recent booking to undo. Please call the office if you can't make a shift.", now)
            return "nothing_to_undo"
        self._say(c, booked["callout_id"], cg["id"], phone, "Done, you're off that shift. I'll find someone else.", now)
        c.execute("UPDATE callouts SET status = 'undone', summary = summary || ' Undone by the caregiver.' WHERE id = ?",
                  (booked["callout_id"],))
        self.report_callout(booked["shift_id"], now, f"{cg['name']} replied UNDO", reason_is_text=False)
        return "undone"

    def tick(self, now: datetime) -> None:
        """Advance every active callout's clock: start the next wave or hand over to a human."""
        with self._lock:
            with closing(self._conn()) as c:
                ids = [r["id"] for r in c.execute("SELECT id FROM callouts WHERE status = 'active'")]
            for callout_id in ids:
                self._run(callout_id, Command(resume={"type": "tick", "now": now.isoformat()}), now)

    def snapshot(self, callout_id: int) -> dict:
        return dict(self.graph.get_state(self._config(callout_id)).values)
