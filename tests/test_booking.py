import threading

from covershift import db
from tests.conftest import open_shift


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
