import json

from covershift import ranking
from tests.conftest import open_shift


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
