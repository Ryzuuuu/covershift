from datetime import timedelta

from covershift import db
from covershift.seed import DEMO_NOW
from covershift.service import CoverShift

SHIFT_DAY = "2027-01-16"


def _assigned_shift(conn):
    return conn.execute(
        "SELECT id, caregiver_id FROM shifts WHERE status = 'assigned' AND start LIKE ? ORDER BY start DESC LIMIT 1",
        (SHIFT_DAY + "T14%",),
    ).fetchone()


def _outbound(conn, callout_id):
    return conn.execute(
        "SELECT caregiver_id, body FROM messages WHERE callout_id = ? AND direction = 'out' ORDER BY id", (callout_id,)
    ).fetchall()


def _phone(conn, cid):
    return conn.execute("SELECT phone FROM caregivers WHERE id = ?", (cid,)).fetchone()["phone"]


def _service(db_path, tmp_path):
    return CoverShift(db_path, tmp_path / "cp.db")


def test_first_wave_texts_five_people_and_a_yes_books_the_shift(db_path, tmp_path, conn):
    svc = _service(db_path, tmp_path)
    shift = _assigned_shift(conn)
    callout = svc.report_callout(shift["id"], DEMO_NOW, "sorry can't make it tmrw, kid is sick")
    offers = _outbound(conn, callout)
    assert len(offers) == 5
    assert shift["caregiver_id"] not in {o["caregiver_id"] for o in offers}

    winner = offers[2]["caregiver_id"]
    svc.inbound(_phone(conn, winner), "yes I can take it", DEMO_NOW + timedelta(minutes=2))

    row = conn.execute("SELECT status, caregiver_id FROM shifts WHERE id = ?", (shift["id"],)).fetchone()
    assert (row["status"], row["caregiver_id"]) == ("filled", winner)
    assert conn.execute("SELECT status FROM callouts WHERE id = ?", (callout,)).fetchone()["status"] == "filled"
    released = [m for m in _outbound(conn, callout) if "now covered" in m["body"]]
    assert len(released) == 4  # everyone else still waiting is told


def test_late_yes_after_booking_gets_a_polite_no(db_path, tmp_path, conn):
    svc = _service(db_path, tmp_path)
    callout = svc.report_callout(_assigned_shift(conn)["id"], DEMO_NOW)
    a, b = [o["caregiver_id"] for o in _outbound(conn, callout)[:2]]
    svc.inbound(_phone(conn, a), "yes", DEMO_NOW + timedelta(minutes=1))
    assert svc.inbound(_phone(conn, b), "yes!", DEMO_NOW + timedelta(minutes=2)) == "no_active_callout"
    last = _outbound(conn, callout)[-1]
    assert last["caregiver_id"] == b and "already been handled" in last["body"]


def test_all_decline_moves_to_the_next_wave(db_path, tmp_path, conn):
    svc = _service(db_path, tmp_path)
    callout = svc.report_callout(_assigned_shift(conn)["id"], DEMO_NOW)
    first_wave = [o["caregiver_id"] for o in _outbound(conn, callout)]
    for cid in first_wave:
        svc.inbound(_phone(conn, cid), "no sorry", DEMO_NOW + timedelta(minutes=3))
    offers = [m for m in _outbound(conn, callout) if "Can you take it?" in m["body"]]
    assert len(offers) > 5
    assert not set(first_wave) & {m["caregiver_id"] for m in offers[5:]}


def test_silence_triggers_next_wave_then_a_human(db_path, tmp_path, conn):
    svc = _service(db_path, tmp_path)
    callout = svc.report_callout(_assigned_shift(conn)["id"], DEMO_NOW)
    svc.tick(DEMO_NOW + timedelta(minutes=11))
    offers = [m for m in _outbound(conn, callout) if "Can you take it?" in m["body"]]
    pool = len(svc.snapshot(callout)["ranked"])
    assert pool > 5, "seed should give this shift more than one wave of candidates"
    assert len(offers) == min(10, pool)
    svc.tick(DEMO_NOW + timedelta(minutes=31))
    k = conn.execute("SELECT status, summary FROM callouts WHERE id = ?", (callout,)).fetchone()
    assert k["status"] == "escalated" and "Could not fill" in k["summary"]


def test_partial_offers_are_stitched_into_a_suggested_split(db_path, tmp_path, conn):
    svc = _service(db_path, tmp_path)
    callout = svc.report_callout(_assigned_shift(conn)["id"], DEMO_NOW)
    ids = [o["caregiver_id"] for o in _outbound(conn, callout)]
    svc.inbound(_phone(conn, ids[0]), "only until 4", DEMO_NOW + timedelta(minutes=1))
    svc.inbound(_phone(conn, ids[1]), "I can do 4 to 6", DEMO_NOW + timedelta(minutes=2))
    svc.tick(DEMO_NOW + timedelta(minutes=31))
    summary = conn.execute("SELECT summary FROM callouts WHERE id = ?", (callout,)).fetchone()["summary"]
    assert "Suggested split" in summary and "2pm to 4pm" in summary and "4pm to 6pm" in summary


def test_state_survives_a_restart(db_path, tmp_path, conn):
    first = _service(db_path, tmp_path)
    callout = first.report_callout(_assigned_shift(conn)["id"], DEMO_NOW)
    winner = _outbound(conn, callout)[0]["caregiver_id"]
    del first  # the server goes down while the agent is waiting
    second = _service(db_path, tmp_path)
    second.inbound(_phone(conn, winner), "yes", DEMO_NOW + timedelta(minutes=5))
    assert conn.execute("SELECT caregiver_id FROM shifts WHERE id = (SELECT shift_id FROM callouts WHERE id = ?)",
                        (callout,)).fetchone()["caregiver_id"] == winner
