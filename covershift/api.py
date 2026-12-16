"""HTTP API, a Twilio webhook and the demo UI.

Run:  uvicorn covershift.api:app --reload   then open http://127.0.0.1:8000
The demo runs on a simulated clock that starts at Friday 10pm, so you can
skip ahead ten minutes at a time instead of waiting for real timeouts.
"""
from __future__ import annotations

import os
from datetime import datetime, timedelta
from pathlib import Path

from fastapi import FastAPI, Form, HTTPException
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field

from . import db, seed
from .channel import from_env
from .service import CoverShift

STATIC = Path(__file__).parent / "static"
DEMO_DAY = "2027-01-16"


class CancelIn(BaseModel):
    reason: str = Field(default="Sorry, can't make it tomorrow. My kid is sick.", max_length=300)


class SmsIn(BaseModel):
    phone: str = Field(max_length=20)
    text: str = Field(min_length=1, max_length=480)


class ClockIn(BaseModel):
    minutes: int = Field(ge=1, le=240)


def create_app(data_dir: str | Path | None = None) -> FastAPI:
    data = Path(data_dir or os.environ.get("COVERSHIFT_DATA", "data"))
    data.mkdir(parents=True, exist_ok=True)
    app = FastAPI(title="CoverShift", version="1.0")

    def boot() -> None:
        if getattr(app.state, "svc", None) is not None:
            app.state.svc.close()
        for f in data.glob("*.db*"):
            f.unlink()
        conn = db.connect(data / "agency.db")
        seed.seed(conn)
        conn.close()
        app.state.svc = CoverShift(data / "agency.db", data / "checkpoints.db", from_env())
        app.state.now = seed.DEMO_NOW

    if not (data / "agency.db").exists():
        boot()
    else:
        app.state.svc = CoverShift(data / "agency.db", data / "checkpoints.db", from_env())
        app.state.now = seed.DEMO_NOW

    def conn():
        return db.connect(data / "agency.db")

    @app.get("/", include_in_schema=False)
    def index():
        return FileResponse(STATIC / "index.html")

    @app.get("/api/state")
    def state():
        c = conn()
        shifts = [dict(r) for r in c.execute(
            """SELECT s.id, s.start, s."end", s.status, cl.name AS client, cl.area, cg.name AS caregiver,
                      (SELECT MAX(id) FROM callouts k WHERE k.shift_id = s.id) AS callout_id
               FROM shifts s JOIN clients cl ON cl.id = s.client_id LEFT JOIN caregivers cg ON cg.id = s.caregiver_id
               WHERE s.start LIKE ? ORDER BY s.start, cl.name""", (DEMO_DAY + "%",))]
        callouts = [dict(r) for r in c.execute(
            """SELECT k.*, cl.name AS client, s.start FROM callouts k JOIN shifts s ON s.id = k.shift_id
               JOIN clients cl ON cl.id = s.client_id ORDER BY k.id DESC""")]
        messages = [dict(r) for r in c.execute(
            """SELECT m.*, cg.name, cg.phone FROM messages m LEFT JOIN caregivers cg ON cg.id = m.caregiver_id ORDER BY m.id""")]
        c.close()
        for k in callouts:
            k["messages"] = [m for m in messages if m["callout_id"] == k["id"]]
            snap = app.state.svc.snapshot(k["id"])
            k["candidates"] = [{**x, "status": snap.get("contacted", {}).get(str(x["id"]), {}).get("status", "queued")}
                               for x in snap.get("ranked", [])]
        return {"now": app.state.now.isoformat(), "shifts": shifts, "callouts": callouts}

    @app.post("/api/shifts/{shift_id}/cancel")
    def cancel(shift_id: int, body: CancelIn):
        c = conn()
        row = c.execute("SELECT status FROM shifts WHERE id = ?", (shift_id,)).fetchone()
        c.close()
        if row is None:
            raise HTTPException(404, "shift not found")
        if row["status"] != "assigned":
            raise HTTPException(409, "only an assigned shift can be cancelled")
        return {"callout_id": app.state.svc.report_callout(shift_id, app.state.now, body.reason)}

    @app.post("/api/sms")
    def sms(body: SmsIn):
        app.state.now += timedelta(seconds=30)
        return {"result": app.state.svc.inbound(body.phone, body.text.strip(), app.state.now)}

    @app.post("/sms/twilio", include_in_schema=False)
    def twilio(From: str = Form(...), Body: str = Form(...)):
        app.state.svc.inbound(From, Body.strip(), datetime.now())
        return Response("<Response/>", media_type="application/xml")

    @app.post("/api/clock")
    def clock(body: ClockIn):
        app.state.now += timedelta(minutes=body.minutes)
        app.state.svc.tick(app.state.now)
        return {"now": app.state.now.isoformat()}

    @app.post("/api/reset")
    def reset():
        boot()
        return {"ok": True}

    return app


app = create_app()
