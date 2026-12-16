import pytest

from covershift import db, seed


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / "agency.db"
    conn = db.connect(path)
    seed.seed(conn)
    conn.close()
    return path


@pytest.fixture
def conn(db_path):
    c = db.connect(db_path)
    yield c
    c.close()


def open_shift(conn, start="2027-01-16T14:00:00", end="2027-01-16T18:00:00", client_id=2):
    cur = conn.execute(
        "INSERT INTO shifts (client_id, caregiver_id, start, \"end\", status) VALUES (?, NULL, ?, ?, 'open')",
        (client_id, start, end),
    )
    return cur.lastrowid
