"""HTTP API, Twilio webhook and the coordinator board.

Demo:        uvicorn covershift.api:app            (seeded agency, simulated clock and phones)
Production:  COVERSHIFT_MODE=production ... uvicorn covershift.api:app --workers 1
See covershift/config.py for every setting. Run a single worker: callouts are
advanced by one in-process clock and one lock per process.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import logging
import re
import secrets
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, closing
from datetime import datetime, timedelta
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel, Field

from . import config, db, seed, sms
from .config import Settings, log
from .service import CoverShift, ShiftNotCancellable

BOARD = (Path(__file__).parent / "board.html").read_text(encoding="utf-8")


def _sha256(text: str) -> str:
    return "'sha256-" + base64.b64encode(hashlib.sha256(text.encode()).digest()).decode() + "'"


# The board is one file with inline CSS and JS. Instead of loosening the policy with
# 'unsafe-inline', allow exactly those two blocks by hash, computed once at startup.
BOARD_CSP = "; ".join([
    "default-src 'none'", "connect-src 'self'", "base-uri 'none'", "form-action 'self'", "frame-ancestors 'none'",
    "script-src " + " ".join(_sha256(x) for x in re.findall(r"<script>(.*?)</script>", BOARD, re.S)),
    "style-src " + " ".join(_sha256(x) for x in re.findall(r"<style>(.*?)</style>", BOARD, re.S)),
])
logger = logging.getLogger("covershift.api")


class CancelIn(BaseModel):
    reason: str = Field(default="", max_length=300)


class SmsIn(BaseModel):
    phone: str = Field(max_length=20)
    text: str = Field(min_length=1, max_length=480)


class ClockIn(BaseModel):
    minutes: int = Field(ge=1, le=240)


def create_app(settings: Settings | None = None, channel: sms.Channel | None = None) -> FastAPI:
    cfg = settings or Settings.from_env()
    config.setup_logging(cfg.log_level)
    data = cfg.data_dir
    data.mkdir(parents=True, exist_ok=True)
    # Postgres (e.g. Neon) when DATABASE_URL is set, so data survives restarts; SQLite files otherwise.
    agency_db: str | Path = cfg.database_url or data / "agency.db"
    checkpoints = data / "checkpoints.db"

    def make_channel() -> sms.Channel:
        if channel is not None:
            return channel
        if cfg.twilio_sid and cfg.twilio_token and cfg.twilio_from:
            return sms.TwilioChannel(cfg.twilio_sid, cfg.twilio_token, cfg.twilio_from)
        return sms.SimulatorChannel()

    def start_service(fresh: bool) -> CoverShift:
        if fresh and db.is_postgres(agency_db):
            db.drop_all(str(agency_db))
        elif fresh:
            for f in data.glob("*.db*"):
                f.unlink()
        with closing(db.connect(agency_db)) as c:
            if cfg.demo and db.is_empty(c):
                seed.seed(c)
        return CoverShift(agency_db, checkpoints, make_channel(), cfg.agency)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        ticker = asyncio.create_task(run_clock()) if not cfg.demo else None
        log(logger, logging.INFO, "started", mode=cfg.mode)
        yield
        if ticker:
            ticker.cancel()
        app.state.svc.close()

    app = FastAPI(title="CoverShift", version="1.1", lifespan=lifespan,
                  docs_url="/docs" if cfg.demo else None, redoc_url=None, openapi_url="/openapi.json" if cfg.demo else None)
    app.state.svc = start_service(fresh=False)

    def saved_clock() -> datetime:
        """With a persistent database, carry the demo clock on from the last saved event after a restart."""
        with closing(db.connect(agency_db)) as c:
            last = c.execute("SELECT MAX(at) AS at FROM messages").fetchone()["at"]
        return max(seed.DEMO_NOW, datetime.fromisoformat(last)) if last else seed.DEMO_NOW

    app.state.clock = saved_clock()

    def now() -> datetime:
        return app.state.clock if cfg.demo else cfg.local_now()

    async def run_clock() -> None:
        """Production: check wave timeouts and deadlines on a fixed beat."""
        while True:
            await asyncio.sleep(cfg.tick_seconds)
            try:
                await run_in_threadpool(app.state.svc.tick, now())
            except Exception:
                logger.exception("tick failed")

    basic = HTTPBasic(auto_error=False)

    def coordinator(creds: HTTPBasicCredentials | None = Depends(basic)) -> None:
        if cfg.password is None:
            return
        if creds is None or not secrets.compare_digest(creds.password.encode(), cfg.password.encode()):
            raise HTTPException(401, "coordinator login required", headers={"WWW-Authenticate": 'Basic realm="CoverShift"'})

    @app.middleware("http")
    async def request_context(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        rid = request.headers.get("x-request-id") or uuid.uuid4().hex[:12]
        config.request_id.set(rid)
        started = time.perf_counter()
        response = await call_next(request)
        response.headers["X-Request-ID"] = rid
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        if request.url.path == "/":
            response.headers["Content-Security-Policy"] = BOARD_CSP
        if request.url.path not in ("/healthz", "/readyz"):
            log(logger, logging.INFO, "request", method=request.method, path=request.url.path,
                status=response.status_code, ms=round((time.perf_counter() - started) * 1000, 1))
        return response

    @app.get("/healthz", include_in_schema=False)
    def healthz() -> dict:
        return {"ok": True}

    @app.get("/readyz", include_in_schema=False)
    def readyz() -> dict:
        with closing(db.connect(agency_db)) as c:
            c.execute("SELECT 1 FROM shifts LIMIT 1").fetchall()
        return {"ok": True}

    @app.api_route("/", methods=["GET", "HEAD"], include_in_schema=False, dependencies=[Depends(coordinator)])
    def index() -> HTMLResponse:
        return HTMLResponse(BOARD)

    @app.get("/api/state", dependencies=[Depends(coordinator)])
    def state() -> dict:
        """Upcoming shifts through the end of tomorrow, plus active and recent callouts."""
        t = now()
        until = datetime.combine(t.date() + timedelta(days=2), datetime.min.time())
        with closing(db.connect(agency_db)) as c:
            shifts = [dict(r) for r in c.execute(
                """SELECT s.id, s.start, s."end", s.status, cl.name AS client, cl.area, cg.name AS caregiver,
                          (SELECT MAX(id) FROM callouts k WHERE k.shift_id = s.id) AS callout_id
                   FROM shifts s JOIN clients cl ON cl.id = s.client_id LEFT JOIN caregivers cg ON cg.id = s.caregiver_id
                   WHERE s.start >= ? AND s.start < ? ORDER BY s.start, cl.name""", (t.isoformat(), until.isoformat()))]
            callouts = [dict(r) for r in c.execute(
                """SELECT k.id, k.shift_id, k.status, k.summary, k.created_at, k.resolved_at, cl.name AS client, cl.area, s.start, s."end"
                   FROM callouts k JOIN shifts s ON s.id = k.shift_id JOIN clients cl ON cl.id = s.client_id
                   WHERE k.status = 'active' OR k.created_at >= ? ORDER BY k.id DESC LIMIT 50""",
                ((t - timedelta(days=1)).isoformat(),))]
            ids = [k["id"] for k in callouts] or [0]
            marks = ",".join("?" * len(ids))
            messages = [dict(r) for r in c.execute(
                f"""SELECT m.id, m.callout_id, m.direction, m.body, m.intent, m.at, cg.name, cg.phone
                    FROM messages m LEFT JOIN caregivers cg ON cg.id = m.caregiver_id
                    WHERE m.callout_id IN ({marks}) ORDER BY m.id""", ids)]
        for k in callouts:
            k["messages"] = [m for m in messages if m["callout_id"] == k["id"]]
            snap = app.state.svc.snapshot(k["id"])
            contacted = snap.get("contacted", {})
            k["deadline"], k["wave"] = snap.get("deadline"), snap.get("wave", 0)
            k["candidates"] = [{"name": x["name"], "phone": x["phone"], "reasons": x["reasons"],
                                "status": contacted.get(str(x["id"]), {}).get("status", "queued"),
                                "wave": contacted.get(str(x["id"]), {}).get("wave")}
                               for x in snap.get("ranked", [])]
        return {"now": t.isoformat(), "demo": cfg.demo, "shifts": shifts, "callouts": callouts}

    @app.post("/api/shifts/{shift_id}/cancel", dependencies=[Depends(coordinator)])
    def cancel(shift_id: int, body: CancelIn) -> dict:
        with closing(db.connect(agency_db)) as c:
            if c.execute("SELECT 1 FROM shifts WHERE id = ?", (shift_id,)).fetchone() is None:
                raise HTTPException(404, "shift not found")
        try:
            return {"callout_id": app.state.svc.report_callout(shift_id, now(), body.reason)}
        except ShiftNotCancellable as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.post("/sms/twilio", include_in_schema=False)
    async def twilio(request: Request) -> Response:
        form = {k: str(v) for k, v in (await request.form()).items()}
        if cfg.twilio_token:
            url = f"{cfg.public_url}{request.url.path}" if cfg.public_url else str(request.url)
            if not sms.is_valid(cfg.twilio_token, url, form, request.headers.get("X-Twilio-Signature")):
                log(logger, logging.WARNING, "rejected unsigned twilio webhook")
                raise HTTPException(403, "invalid signature")
        if not form.get("From") or "Body" not in form:
            raise HTTPException(422, "From and Body are required")
        result = await run_in_threadpool(app.state.svc.inbound, form["From"], form["Body"][:480], now(), form.get("MessageSid"))
        log(logger, logging.INFO, "sms handled", result=result)
        return Response("<Response/>", media_type="application/xml")

    if cfg.demo:
        @app.post("/api/sms", dependencies=[Depends(coordinator)])
        def demo_sms(body: SmsIn) -> dict:
            app.state.clock += timedelta(seconds=30)
            return {"result": app.state.svc.inbound(body.phone, body.text, now())}

        @app.post("/api/clock", dependencies=[Depends(coordinator)])
        def clock(body: ClockIn) -> dict:
            app.state.clock += timedelta(minutes=body.minutes)
            app.state.svc.tick(now())
            return {"now": now().isoformat()}

        @app.post("/api/reset", dependencies=[Depends(coordinator)])
        def reset() -> dict:
            app.state.svc.close()
            app.state.svc = start_service(fresh=True)
            app.state.clock = seed.DEMO_NOW
            return {"ok": True}

    return app


def __getattr__(name: str) -> FastAPI:
    """`uvicorn covershift.api:app` builds the app on first access, so importing this module has no side effects."""
    if name == "app":
        globals()["app"] = application = create_app()
        return application
    raise AttributeError(name)
