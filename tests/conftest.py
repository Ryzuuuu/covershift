import os

import pytest

from covershift import db, seed

# Set TEST_DATABASE_URL=postgresql://... to run the whole suite against Postgres instead of SQLite.
PG = os.environ.get("TEST_DATABASE_URL")


@pytest.fixture
def db_path(tmp_path):
    if PG:
        db.drop_all(PG)
    path = PG or tmp_path / "agency.db"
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
        "INSERT INTO shifts (client_id, caregiver_id, start, \"end\", status) VALUES (?, NULL, ?, ?, 'open') RETURNING id",
        (client_id, start, end),
    )
    return cur.fetchone()["id"]
