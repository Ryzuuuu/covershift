"""SMS keywords and failure handling: STOP, START, HELP, UNDO, webhook retries, agent errors."""
from datetime import timedelta

import httpx
import pytest

from covershift.channel import SendFailed, TwilioChannel
from covershift.seed import DEMO_NOW
from covershift.service import CoverShift


def _setup(db_path, tmp_path, conn):
    svc = CoverShift(db_path, tmp_path / "cp.db")
    shift = conn.execute(
        "SELECT id FROM shifts WHERE status = 'assigned' AND start LIKE '2027-01-16T14%' ORDER BY start DESC LIMIT 1").fetchone()["id"]
    callout = svc.report_callout(shift, DEMO_NOW)
    offered = conn.execute(
        "SELECT m.caregiver_id, c.phone FROM messages m JOIN caregivers c ON c.id = m.caregiver_id "
        "WHERE m.callout_id = ? AND m.direction = 'out' ORDER BY m.id", (callout,)).fetchall()
    return svc, shift, callout, offered


def _texts_to(conn, caregiver_id):
    return [r["body"] for r in conn.execute(
        "SELECT body FROM messages WHERE caregiver_id = ? AND direction = 'out' ORDER BY id", (caregiver_id,))]


def test_stop_opts_out_counts_as_no_and_is_never_texted_again(db_path, tmp_path, conn):
    svc, _, _, offered = _setup(db_path, tmp_path, conn)
    quitter = offered[0]
    before = len(_texts_to(conn, quitter["caregiver_id"]))
    assert svc.inbound(quitter["phone"], "STOP", DEMO_NOW + timedelta(minutes=1)) == "opted_out"
    svc.inbound(offered[1]["phone"], "yes", DEMO_NOW + timedelta(minutes=2))  # booking releases the others
    assert len(_texts_to(conn, quitter["caregiver_id"])) == before
    assert conn.execute("SELECT opted_out FROM caregivers WHERE id = ?", (quitter["caregiver_id"],)).fetchone()[0] == 1

    assert svc.inbound(quitter["phone"], "start", DEMO_NOW + timedelta(minutes=3)) == "opted_in"
    assert "Reply STOP" in _texts_to(conn, quitter["caregiver_id"])[-1]


def test_help_explains_the_keywords(db_path, tmp_path, conn):
    svc, _, _, offered = _setup(db_path, tmp_path, conn)
    assert svc.inbound(offered[0]["phone"], "help", DEMO_NOW) == "help"
    assert "UNDO" in _texts_to(conn, offered[0]["caregiver_id"])[-1]


def test_undo_reopens_the_shift_and_searches_again_without_that_person(db_path, tmp_path, conn):
    svc, shift, first, offered = _setup(db_path, tmp_path, conn)
    oops = offered[0]
    svc.inbound(oops["phone"], "yes", DEMO_NOW + timedelta(minutes=1))
    assert svc.inbound(oops["phone"], "UNDO", DEMO_NOW + timedelta(minutes=3)) == "undone"

    row = conn.execute("SELECT status, caregiver_id FROM shifts WHERE id = ?", (shift,)).fetchone()
    assert row["status"] == "open" and row["caregiver_id"] is None
    second = conn.execute("SELECT id, cancelled_by FROM callouts WHERE shift_id = ? AND id != ?", (shift, first)).fetchone()
    assert second["cancelled_by"] == oops["caregiver_id"]
    new_offers = {r[0] for r in conn.execute(
        "SELECT caregiver_id FROM messages WHERE callout_id = ? AND direction = 'out'", (second["id"],))}
    assert oops["caregiver_id"] not in new_offers and len(new_offers) == 5
    assert conn.execute("SELECT status FROM callouts WHERE id = ?", (first,)).fetchone()[0] == "undone"
    inbound = [r[0] for r in conn.execute(
        "SELECT body FROM messages WHERE caregiver_id = ? AND direction = 'in'", (oops["caregiver_id"],))]
    assert inbound == ["yes", "UNDO"]  # the system note is not shown as something they texted


def test_undo_window_closes(db_path, tmp_path, conn):
    svc, _, _, offered = _setup(db_path, tmp_path, conn)
    svc.inbound(offered[0]["phone"], "yes", DEMO_NOW + timedelta(minutes=1))
    assert svc.inbound(offered[0]["phone"], "undo", DEMO_NOW + timedelta(minutes=30)) == "nothing_to_undo"


def test_a_retried_webhook_is_handled_once(db_path, tmp_path, conn):
    svc, _, _, offered = _setup(db_path, tmp_path, conn)
    assert svc.inbound(offered[0]["phone"], "no sorry", DEMO_NOW, sid="SM42") == "routed"
    assert svc.inbound(offered[0]["phone"], "no sorry", DEMO_NOW, sid="SM42") == "duplicate"


def test_phone_numbers_are_normalised(db_path, tmp_path, conn):
    svc, _, _, offered = _setup(db_path, tmp_path, conn)
    digits = offered[0]["phone"][2:]
    messy = f"({digits[:3]}) {digits[3:6]}-{digits[6:]}"
    assert svc.inbound(messy, "no", DEMO_NOW) == "routed"


class _Boom:
    def send(self, phone, body):
        raise SendFailed("carrier down")


def test_agent_failure_hands_the_callout_to_a_human(db_path, tmp_path, conn):
    svc = CoverShift(db_path, tmp_path / "cp.db", channel=_Boom())
    shift = conn.execute("SELECT id FROM shifts WHERE status = 'assigned' AND start LIKE '2027-01-16%' LIMIT 1").fetchone()["id"]
    callout = svc.report_callout(shift, DEMO_NOW)
    k = conn.execute("SELECT status, summary FROM callouts WHERE id = ?", (callout,)).fetchone()
    assert k["status"] == "escalated" and "by hand" in k["summary"]
    assert conn.execute("SELECT status FROM shifts WHERE id = ?", (shift,)).fetchone()[0] == "escalated"


def _twilio(handler):
    return TwilioChannel("AC1", "tok", "+15550000000", client=httpx.Client(transport=httpx.MockTransport(handler)), backoff=0)


def test_twilio_channel_retries_server_errors():
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(503) if len(calls) < 3 else httpx.Response(201, json={"sid": "SM1"})

    _twilio(handler).send("+15550100001", "hi")
    assert len(calls) == 3 and b"To=%2B15550100001" in calls[0].content


def test_twilio_channel_does_not_retry_a_bad_request():
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(400, json={"message": "invalid number"})

    with pytest.raises(SendFailed):
        _twilio(handler).send("+1", "hi")
    assert len(calls) == 1
