"""Who should we text first? Hard rules filter, a weighted score ranks, a heap picks the top k."""
from __future__ import annotations

import heapq
import json
import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta

WEIGHTS = {"distance": 0.30, "reliability": 0.30, "hours": 0.15, "preferred": 0.15, "language": 0.10}
MAX_KM = 40.0


@dataclass(order=True)
class Candidate:
    score: float
    caregiver_id: int = field(compare=False)
    name: str = field(compare=False)
    phone: str = field(compare=False)
    reasons: list[str] = field(default_factory=list, compare=False)


def haversine_km(lat1, lon1, lat2, lon2) -> float:
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def _week_bounds(day: datetime) -> tuple[datetime, datetime]:
    start = datetime(day.year, day.month, day.day) - timedelta(days=day.weekday())
    return start, start + timedelta(days=7)


def rank(conn, shift_id: int, exclude: set[int] | None = None, k: int = 15) -> list[Candidate]:
    """Return up to k caregivers for an open shift, best first, each with human readable reasons."""
    exclude = exclude or set()
    shift = conn.execute(
        'SELECT s.start, s."end", c.* FROM shifts s JOIN clients c ON c.id = s.client_id WHERE s.id = ?',
        (shift_id,),
    ).fetchone()
    start, end = datetime.fromisoformat(shift["start"]), datetime.fromisoformat(shift["end"])
    shift_hours = (end - start).total_seconds() / 3600
    needs = set(json.loads(shift["needs"]))
    preferred, blocked = set(json.loads(shift["preferred"])), set(json.loads(shift["blocked"]))
    wk_start, wk_end = _week_bounds(start)

    busy = {r["caregiver_id"] for r in conn.execute(
        """SELECT DISTINCT caregiver_id FROM shifts WHERE status IN ('assigned', 'filled')
           AND caregiver_id IS NOT NULL AND start < ? AND "end" > ?""",
        (end.isoformat(), start.isoformat()))}
    hours: dict[int, float] = {}
    for r in conn.execute(
            """SELECT caregiver_id, start, "end" FROM shifts WHERE status IN ('assigned', 'filled')
               AND caregiver_id IS NOT NULL AND start >= ? AND start < ?""",
            (wk_start.isoformat(), wk_end.isoformat())):
        span = datetime.fromisoformat(r["end"]) - datetime.fromisoformat(r["start"])
        hours[r["caregiver_id"]] = hours.get(r["caregiver_id"], 0.0) + span.total_seconds() / 3600

    scored: list[Candidate] = []
    for cg in conn.execute("SELECT * FROM caregivers WHERE opted_out = 0"):
        cid = cg["id"]
        if cid in exclude or cid in blocked or cid in busy:
            continue
        if not needs <= set(json.loads(cg["skills"])):
            continue
        week_hours = hours.get(cid, 0.0)
        if week_hours + shift_hours > cg["max_weekly_hours"]:
            continue  # would push them into overtime
        km = haversine_km(cg["lat"], cg["lon"], shift["lat"], shift["lon"])
        if km > MAX_KM:
            continue
        speaks = shift["language"] in json.loads(cg["languages"])
        parts = {
            "distance": 1 - km / MAX_KM,
            "reliability": cg["reliability"],
            "hours": 1 - week_hours / cg["max_weekly_hours"],
            "preferred": 1.0 if cid in preferred else 0.0,
            "language": 1.0 if speaks else 0.0,
        }
        score = round(sum(WEIGHTS[n] * v for n, v in parts.items()), 4)
        reasons = [f"{km:.1f} km away", f"answers {cg['reliability']:.0%} of offers", f"{week_hours:.0f}h booked this week"]
        if cid in preferred:
            reasons.append("client's preferred caregiver")
        if needs:
            reasons.append("trained in " + ", ".join(sorted(needs)))
        if speaks and shift["language"] != "en":
            reasons.append("speaks the client's language")
        scored.append(Candidate(score, cid, cg["name"], cg["phone"], reasons))
    # nlargest keeps a k sized heap: O(n log k) instead of sorting everyone.
    return heapq.nlargest(k, scored)


# When nobody can take the whole shift, can partial offers be stitched together?
def split_cover(shift: tuple[float, float], offers: list[tuple[int, float, float]]) -> list[tuple[int, float, float]] | None:
    """Fewest caregivers whose windows cover the shift end to end, or None.

    Classic greedy interval cover: from the current covered point, take the offer
    that starts at or before it and reaches furthest. O(n log n) for the sort.
    offers are (caregiver_id, start_hour, end_hour).
    """
    start, end = shift
    ordered = sorted(offers, key=lambda o: o[1])
    plan: list[tuple[int, float, float]] = []
    covered, i = start, 0
    while covered < end:
        best = None
        while i < len(ordered) and ordered[i][1] <= covered:
            if best is None or ordered[i][2] > best[2]:
                best = ordered[i]
            i += 1
        if best is None or best[2] <= covered:
            return None
        plan.append((best[0], covered, min(best[2], end)))
        covered = best[2]
    return plan
