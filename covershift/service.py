"""Glue between the outside world (cancellations, SMS webhooks, a clock) and the agent."""
from __future__ import annotations

import sqlite3
import threading
from datetime import datetime, timedelta
from pathlib import Path

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.types import Command

from . import agent, db
from .channel import Channel, SimulatorChannel

CALLOUT_MINUTES = 30  # how long the agent works before a human takes over
LEAD_MINUTES = 60  # a coordinator needs at least this long before the shift starts


class CoverShift:
    def __init__(self, db_path: str | Path, checkpoint_path: str | Path | None = None, channel: Channel | None = None):
        self.db_path = str(db_path)
        self.channel = channel or SimulatorChannel()
        self._cp = cp = sqlite3.connect(str(checkpoint_path or Path(self.db_path).with_suffix(".checkpoints.db")), check_same_thread=False)
        self.graph = agent.build(agent.Deps(self.db_path, self.channel), SqliteSaver(cp))
        # One process handles events for a callout one at a time. Bookings stay safe across
        # processes anyway, because claim_shift is serialised by the database.
        self._lock = threading.Lock()

    def close(self) -> None:
        self._cp.close()

    def _conn(self):
        return db.connect(self.db_path)

    @staticmethod
    def _config(callout_id: int) -> dict:
        return {"configurable": {"thread_id": f"callout-{callout_id}"}}

    def _run(self, callout_id: int, payload) -> dict:
        state = self.graph.invoke(payload, self._config(callout_id))
        if state.get("outcome"):
            c = self._conn()
            c.execute("UPDATE callouts SET status = ?, resolved_at = ?, summary = ? WHERE id = ?",
                      (state["outcome"], state["now"], state.get("summary"), callout_id))
            c.close()
        return state

    def report_callout(self, shift_id: int, now: datetime, reason: str = "") -> int:
        """A caregiver cancelled: free the shift and start an agent for it."""
        with self._lock:
            c = self._conn()
            row = c.execute('SELECT caregiver_id, start FROM shifts WHERE id = ?', (shift_id,)).fetchone()
            c.execute("UPDATE shifts SET caregiver_id = NULL, status = 'open' WHERE id = ?", (shift_id,))
            start = datetime.fromisoformat(row["start"])
            deadline = max(now + timedelta(minutes=10), min(now + timedelta(minutes=CALLOUT_MINUTES), start - timedelta(minutes=LEAD_MINUTES)))
            cur = c.execute(
                "INSERT INTO callouts (shift_id, cancelled_by, reason, status, created_at) VALUES (?, ?, ?, 'active', ?)",
                (shift_id, row["caregiver_id"], reason, now.isoformat()),
            )
            callout_id = cur.lastrowid
            if reason and row["caregiver_id"]:
                db.log_message(c, callout_id, row["caregiver_id"], "in", reason, now, "callout")
            c.close()
            self._run(callout_id, {"callout_id": callout_id, "shift_id": shift_id, "cancelled_by": row["caregiver_id"],
                                   "now": now.isoformat(), "deadline": deadline.isoformat()})
            return callout_id

    def inbound(self, phone: str, text: str, now: datetime) -> str:
        """An SMS arrived. Route it to the newest active callout that texted this person."""
        with self._lock:
            c = self._conn()
            cg = c.execute("SELECT id, name FROM caregivers WHERE phone = ?", (phone,)).fetchone()
            if cg is None:
                c.close()
                return "unknown_number"
            active = c.execute(
                """SELECT o.callout_id FROM outreach o JOIN callouts k ON k.id = o.callout_id
                   WHERE o.caregiver_id = ? AND k.status = 'active' ORDER BY o.callout_id DESC LIMIT 1""",
                (cg["id"],),
            ).fetchone()
            if active is None:
                closed = c.execute(
                    "SELECT MAX(callout_id) AS id FROM outreach WHERE caregiver_id = ?", (cg["id"],)).fetchone()["id"]
                db.log_message(c, closed, cg["id"], "in", text, now)
                if closed is not None:
                    body = "Thanks! That shift has already been handled. I'll text you about the next one."
                    self.channel.send(phone, body)
                    db.log_message(c, closed, cg["id"], "out", body, now)
                c.close()
                return "no_active_callout"
            c.close()
            self._run(active["callout_id"], Command(resume={"type": "reply", "caregiver_id": cg["id"], "text": text, "now": now.isoformat()}))
            return "routed"

    def tick(self, now: datetime) -> None:
        """Advance every active callout's clock: start the next wave or hand over to a human."""
        with self._lock:
            c = self._conn()
            ids = [r["id"] for r in c.execute("SELECT id FROM callouts WHERE status = 'active'")]
            c.close()
            for callout_id in ids:
                self._run(callout_id, Command(resume={"type": "tick", "now": now.isoformat()}))

    def snapshot(self, callout_id: int) -> dict:
        return self.graph.get_state(self._config(callout_id)).values
