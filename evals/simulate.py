"""Simulate callouts to choose how aggressively to text.

    python -m evals.simulate                 # 200 callouts per policy
    python -m evals.simulate --trials 50

Runs the real agent (ranking, waves, parser, booking) against simulated caregivers
on the seeded agency, at 10pm on a Friday. Every policy sees the same callouts and
the same caregivers behaving the same way (common random numbers), so differences
come from the policy, not from luck.

Caregiver model, stated so it can be argued with:
  * replies at all with probability = their reliability score (0.55 to 0.98)
  * if they reply, says yes with probability P_YES (late on a Friday, most say no)
  * reply delay is exponential with mean MEAN_DELAY minutes after their text
These numbers are assumptions, not data. With real logs you would fit them per
caregiver and per hour of the week, and rerun this.
"""
from __future__ import annotations

import argparse
import random
import shutil
import statistics
import tempfile
from contextlib import closing
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path

from covershift import db, seed
from covershift.agent import Policy
from covershift.service import CoverShift

P_YES = 0.3
MEAN_DELAY = 6.0
HORIZON = 45  # minutes simulated per callout
STEP = 1  # clock tick, minutes

POLICIES = {
    "one at a time": Policy(wave_size=1, wave_minutes=10),
    "waves of 3": Policy(wave_size=3, wave_minutes=10),
    "waves of 5 (shipped)": Policy(wave_size=5, wave_minutes=10),
    "text everyone eligible at once": Policy(wave_size=15, wave_minutes=10),
}


@dataclass
class Outcome:
    filled: bool = False
    minutes: float | None = None
    texted: int = 0
    turned_away: int = 0  # said yes but someone else already had it
    trial: int = 0
    extra: dict = field(default_factory=dict)


def behaviour(trial: int, caregiver_id: int, reliability: float) -> tuple[bool, float, bool]:
    rnd = random.Random(trial * 1000 + caregiver_id)
    responds = rnd.random() < reliability
    delay = min(rnd.expovariate(1 / MEAN_DELAY), 60.0)
    says_yes = rnd.random() < P_YES
    return responds, delay, says_yes


def run_one(template: Path, work: Path, policy: Policy, trial: int, shift_id: int) -> Outcome:
    for f in work.glob("*"):
        f.unlink()
    agency = work / "agency.db"
    shutil.copy(template, agency)
    svc = CoverShift(agency, work / "cp.db", policy=policy)
    now = seed.DEMO_NOW
    out = Outcome(trial=trial)
    try:
        callout = svc.report_callout(shift_id, now)
        with closing(db.connect(agency)) as c:
            cgs = {r["id"]: (r["phone"], r["reliability"]) for r in c.execute("SELECT id, phone, reliability FROM caregivers")}
            scheduled: set[int] = set()
            pending: list[tuple[float, int, str]] = []  # (minute, caregiver, text)
            for minute in range(0, HORIZON + 1, STEP):
                t = now + timedelta(minutes=minute)
                for row in c.execute(
                        "SELECT caregiver_id, at FROM messages WHERE callout_id = ? AND direction = 'out' AND body LIKE '%Can you take it?%'",
                        (callout,)):
                    cid = row["caregiver_id"]
                    if cid in scheduled:
                        continue
                    scheduled.add(cid)
                    responds, delay, yes = behaviour(trial, cid, cgs[cid][1])
                    if responds:
                        sent = (db_time(row["at"]) - now).total_seconds() / 60
                        pending.append((sent + delay, cid, "yes I can take it" if yes else "no sorry"))
                pending.sort()
                while pending and pending[0][0] <= minute:
                    at, cid, text = pending.pop(0)
                    result = svc.inbound(cgs[cid][0], text, now + timedelta(minutes=at))
                    if text.startswith("yes") and result == "no_active_callout":
                        out.turned_away += 1
                svc.tick(t)
                k = c.execute("SELECT status, resolved_at FROM callouts WHERE id = ?", (callout,)).fetchone()
                if k["status"] != "active" and not pending:
                    break
            k = c.execute("SELECT status, resolved_at FROM callouts WHERE id = ?", (callout,)).fetchone()
            out.filled = k["status"] == "filled"
            if out.filled:
                out.minutes = (db_time(k["resolved_at"]) - now).total_seconds() / 60
            out.texted = len(scheduled)
            out.extra["eligible"] = len(svc.snapshot(callout).get("ranked", []))
    finally:
        svc.close()
    return out


def db_time(iso: str):
    from datetime import datetime
    return datetime.fromisoformat(iso)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--trials", type=int, default=200)
    args = ap.parse_args()

    tmp = Path(tempfile.mkdtemp(prefix="covershift-sim-"))
    template = tmp / "template.db"
    with closing(db.connect(template)) as c:
        seed.seed(c)
        c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        candidates = [r["id"] for r in c.execute(
            "SELECT id FROM shifts WHERE status = 'assigned' AND start >= ? AND start < ?",
            ((seed.DEMO_NOW + timedelta(hours=10)).isoformat(), (seed.DEMO_NOW + timedelta(hours=50)).isoformat()))]
    picks = [random.Random(trial).choice(candidates) for trial in range(args.trials)]

    print(f"{args.trials} simulated 10pm callouts per policy, {len(candidates)} different weekend shifts")
    print(f"assumptions: reply chance = reliability, yes chance {P_YES:.0%}, mean reply delay {MEAN_DELAY:g} min, 30 min deadline\n")
    print("| Policy | Filled | Median minutes to fill | Slowest 10% | Texts per callout | Yes replies turned away |")
    print("|---|---|---|---|---|---|")
    for name, policy in POLICIES.items():
        work = tmp / name.replace(" ", "_").replace("(", "").replace(")", "")
        work.mkdir()
        results = [run_one(template, work, policy, trial, shift) for trial, shift in enumerate(picks)]
        filled = [r for r in results if r.filled]
        times = sorted(r.minutes for r in filled if r.minutes is not None)
        p90 = times[int(0.9 * (len(times) - 1))] if times else float("nan")
        print(f"| {name} | {len(filled) / len(results):.0%} | {statistics.median(times):.1f} | {p90:.1f} | "
              f"{statistics.mean(r.texted for r in results):.1f} | {sum(r.turned_away for r in results) / len(results):.2f} per callout |")
        last = results
    print(f"\nOn average {statistics.mean(r.extra['eligible'] for r in last):.1f} of 30 caregivers pass the hard rules for a shift.")
    shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
