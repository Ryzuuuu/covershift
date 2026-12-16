"""Deterministic fake agency: 30 caregivers, 10 clients, one week of shifts in Austin, TX.

Everything here is invented. No real people or health data.
"""
from __future__ import annotations

import json
import random
from datetime import datetime, timedelta

from . import db

# The demo starts on a Friday night, the moment most callouts happen.
DEMO_NOW = datetime(2027, 1, 15, 22, 0)
WEEK_START = datetime(2027, 1, 11)

FIRST = ["Ana", "Rahel", "David", "Leann", "Aundrea", "Melody", "Joseph", "Maria", "Keisha", "Tran",
         "Luis", "Grace", "Omar", "Priya", "Sofia", "Marcus", "Elena", "Tasha", "Hector", "Jin",
         "Nadia", "Carlos", "Brenda", "Ike", "Rosa", "Dmitri", "Fatima", "Kevin", "Lupe", "Amara"]
LAST = ["Garcia", "M.", "K.", "C.", "B.", "G.", "Okafor", "Lopez", "Brown", "Nguyen", "Reyes", "Kim",
        "Haddad", "Shah", "Morales", "Hill", "Petrova", "James", "Ruiz", "Park", "Aziz", "Vega", "Cole",
        "Obi", "Diaz", "Ivanov", "Ali", "Wright", "Torres", "Mensah"]
SKILLS = ["dementia", "hoyer_lift", "diabetes", "hospice", "pediatric", "wound_care"]
AREAS = [("North Loop", 30.318, -97.721), ("Mueller", 30.297, -97.705), ("Zilker", 30.262, -97.773),
         ("East Cesar Chavez", 30.258, -97.727), ("Hyde Park", 30.305, -97.730), ("Round Rock", 30.508, -97.679),
         ("Pflugerville", 30.439, -97.620), ("Westlake", 30.297, -97.802), ("South Congress", 30.246, -97.751),
         ("Cedar Park", 30.505, -97.820)]
CLIENTS = ["Mr. Alvarez", "Mrs. Chen", "Mr. Robinson", "Mrs. Patel", "Mr. Walsh",
           "Mrs. Dubois", "Mr. Herrera", "Mrs. Thompson", "Mr. Nakamura", "Mrs. Okoye"]


def seed(conn) -> None:
    rnd = random.Random(7)
    db.init(conn)
    conn.execute("BEGIN")
    for i in range(30):
        base = AREAS[i % len(AREAS)]
        skills = rnd.sample(SKILLS, rnd.randint(1, 3))
        langs = ["en"] + (["es"] if rnd.random() < 0.35 else [])
        conn.execute(
            "INSERT INTO caregivers (id, name, phone, lat, lon, skills, languages, reliability, max_weekly_hours) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (i + 1, f"{FIRST[i]} {LAST[i]}", f"+1555010{i + 1:04d}",
             base[1] + rnd.uniform(-0.03, 0.03), base[2] + rnd.uniform(-0.03, 0.03),
             json.dumps(skills), json.dumps(langs), round(rnd.uniform(0.55, 0.98), 2), 40),
        )
    for j, name in enumerate(CLIENTS):
        area = AREAS[j]
        needs = rnd.sample(SKILLS, rnd.choice([0, 1, 1, 2]))
        language = "es" if j in (0, 6) else "en"
        preferred = rnd.sample(range(1, 31), 2)
        blocked = [b for b in rnd.sample(range(1, 31), 1) if b not in preferred]
        conn.execute(
            "INSERT INTO clients VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (j + 1, name, area[0], area[1], area[2], json.dumps(needs), language,
             json.dumps(preferred), json.dumps(blocked)),
        )
    # A week of 4 hour visits. Assign each to a random caregiver with no overlap,
    # which spreads weekly hours from roughly 8 to 40.
    booked: dict[int, list[tuple[datetime, datetime]]] = {i: [] for i in range(1, 31)}
    for day in range(7):
        for client in range(1, 11):
            for start_hour in (8, 14):
                if rnd.random() < 0.35:
                    continue
                start = WEEK_START + timedelta(days=day, hours=start_hour)
                end = start + timedelta(hours=4)
                for _ in range(40):
                    cg = rnd.randint(1, 30)
                    if all(e <= start or s >= end for s, e in booked[cg]) and len(booked[cg]) < 10:
                        booked[cg].append((start, end))
                        break
                else:
                    continue
                conn.execute(
                    "INSERT INTO shifts (client_id, caregiver_id, start, \"end\", status) VALUES (?, ?, ?, ?, 'assigned')",
                    (client, cg, start.isoformat(), end.isoformat()),
                )
    conn.execute("COMMIT")
