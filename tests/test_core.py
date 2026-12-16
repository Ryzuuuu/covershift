"""Ranking, split shifts, reply parsing and race-safe booking."""
import json
import threading

import pytest

from covershift import db, ranking
from covershift.parser import parse
from covershift.ranking import split_cover
from tests.conftest import open_shift

# ---- ranking

def test_ranking_respects_hard_rules(conn):
    shift = open_shift(conn, client_id=3)
    client = conn.execute("SELECT * FROM clients WHERE id = 3").fetchone()
    needs, blocked = set(json.loads(client["needs"])), set(json.loads(client["blocked"]))
    ranked = ranking.rank(conn, shift, k=30)
    assert ranked, "seed data should leave someone free"
    for cand in ranked:
        cg = conn.execute("SELECT skills FROM caregivers WHERE id = ?", (cand.caregiver_id,)).fetchone()
        assert needs <= set(json.loads(cg["skills"]))
        assert cand.caregiver_id not in blocked
        clash = conn.execute(
            """SELECT 1 FROM shifts WHERE caregiver_id = ? AND status IN ('assigned','filled')
               AND start < '2027-01-16T18:00:00' AND "end" > '2027-01-16T14:00:00'""",
            (cand.caregiver_id,),
        ).fetchone()
        assert clash is None


def test_ranking_is_sorted_and_explained(conn):
    shift = open_shift(conn)
    ranked = ranking.rank(conn, shift, k=10)
    scores = [c.score for c in ranked]
    assert scores == sorted(scores, reverse=True)
    assert len(ranked) <= 10
    assert all(any("km away" in r for r in c.reasons) for c in ranked)


def test_exclude_skips_people_already_asked(conn):
    shift = open_shift(conn)
    first = ranking.rank(conn, shift, k=5)
    again = ranking.rank(conn, shift, exclude={c.caregiver_id for c in first}, k=5)
    assert not {c.caregiver_id for c in first} & {c.caregiver_id for c in again}


def test_preferred_caregiver_gets_a_boost(conn):
    client = conn.execute("SELECT preferred FROM clients WHERE id = 2").fetchone()
    preferred = set(json.loads(client["preferred"]))
    shift = open_shift(conn, start="2027-01-18T02:00:00", end="2027-01-18T03:00:00")
    ranked = ranking.rank(conn, shift, k=30)
    boosted = [c for c in ranked if c.caregiver_id in preferred]
    for c in boosted:
        assert "client's preferred caregiver" in c.reasons


# ---- cover

def test_two_halves_cover_the_shift():
    assert split_cover((14, 18), [(1, 14, 16), (2, 16, 18)]) == [(1, 14, 16), (2, 16, 18)]


def test_picks_the_fewest_people():
    plan = split_cover((14, 18), [(1, 14, 15), (2, 14, 17), (3, 15, 16), (4, 16, 18)])
    assert [p[0] for p in plan] == [2, 4]


def test_gap_means_no_plan():
    assert split_cover((14, 18), [(1, 14, 15), (2, 16, 18)]) is None


# ---- parser

@pytest.mark.parametrize("text,intent", [
    ("yes", "accept"), ("Si puedo", "accept"), ("no sorry", "decline"), ("Can't tomorrow", "decline"),
    ("yes but I need a ride", "conditional"), ("Where is it?", "question"), ("maybe", "unclear"),
    ("Can't make it, maybe next time", "decline"), ("no problem, I'll take it", "accept"),
])
def test_intents(text, intent):
    assert parse(text).intent == intent


def test_afternoon_times_without_am_pm_mean_pm():
    assert parse("I can do 3 to 6", shift=(14, 18)).window == (15, 18)


def test_window_is_clipped_to_the_shift():
    assert parse("can do 1 to 4", shift=(14, 18)).window == (14, 16)


def test_window_outside_the_shift_is_a_decline():
    assert parse("only after 7pm", shift=(14, 18)).intent == "decline"


def test_offer_covering_the_whole_shift_is_not_partial():
    assert parse("I can do 2 to 6", shift=(14, 18)).intent != "partial"


# ---- booking

def test_first_yes_wins_and_late_yes_is_told_it_is_taken(conn):
    shift = open_shift(conn)
    free = [r["id"] for r in conn.execute("SELECT id FROM caregivers ORDER BY id")]
    results = [db.claim_shift(conn, shift, cg) for cg in free[:2]]
    assert results.count("booked") == 1
    assert set(results) <= {"booked", "taken", "conflict"}


def test_twenty_simultaneous_yes_replies_book_exactly_one(db_path):
    setup = db.connect(db_path)
    shift = open_shift(setup, start="2027-01-18T02:00:00", end="2027-01-18T03:00:00")  # nobody is busy at 2am
    setup.close()
    barrier = threading.Barrier(20)
    results: list[str] = []
    lock = threading.Lock()

    def reply_yes(caregiver_id: int) -> None:
        conn = db.connect(db_path)
        barrier.wait()
        outcome = db.claim_shift(conn, shift, caregiver_id)
        with lock:
            results.append(outcome)
        conn.close()

    threads = [threading.Thread(target=reply_yes, args=(cg,)) for cg in range(1, 21)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert results.count("booked") == 1
    assert results.count("taken") == 19
    check = db.connect(db_path)
    row = check.execute("SELECT status, caregiver_id FROM shifts WHERE id = ?", (shift,)).fetchone()
    assert row["status"] == "filled" and row["caregiver_id"] is not None


def test_caregiver_cannot_be_double_booked_across_shifts(conn):
    busy = conn.execute(
        "SELECT caregiver_id, start, \"end\" FROM shifts WHERE status = 'assigned' LIMIT 1"
    ).fetchone()
    clash = open_shift(conn, start=busy["start"], end=busy["end"])
    assert db.claim_shift(conn, clash, busy["caregiver_id"]) == "conflict"
    assert conn.execute("SELECT status FROM shifts WHERE id = ?", (clash,)).fetchone()["status"] == "open"
