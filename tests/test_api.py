import pytest
from fastapi.testclient import TestClient

from covershift import db, sms
from covershift.api import create_app
from covershift.config import ConfigError, Settings
from tests.conftest import PG


def demo_client(tmp_path, **kw):
    if PG:
        db.drop_all(PG)
    return TestClient(create_app(Settings(data_dir=tmp_path, database_url=PG, **kw)))


def afternoon_shift(client):
    return next(s for s in client.get("/api/state").json()["shifts"] if s["status"] == "assigned" and "T14" in s["start"])


def test_cancel_reply_and_clock_through_http(tmp_path):
    client = demo_client(tmp_path)
    target = afternoon_shift(client)

    assert client.post(f"/api/shifts/{target['id']}/cancel", json={}).status_code == 200
    assert client.post(f"/api/shifts/{target['id']}/cancel", json={}).status_code == 409
    assert client.post("/api/shifts/99999/cancel", json={}).status_code == 404

    callout = client.get("/api/state").json()["callouts"][0]
    offered = [m for m in callout["messages"] if m["direction"] == "out"]
    assert len(offered) == 5 and len(callout["candidates"]) >= 5

    assert client.post("/api/sms", json={"phone": offered[0]["phone"], "text": "yes"}).json()["result"] == "routed"
    state = client.get("/api/state").json()
    assert state["callouts"][0]["status"] == "filled"
    assert next(s for s in state["shifts"] if s["id"] == target["id"])["status"] == "filled"

    assert client.post("/api/clock", json={"minutes": 10}).status_code == 200
    assert client.post("/api/sms", json={"phone": "+15550000000", "text": "hi"}).json()["result"] == "unknown_number"


def test_reset_restores_the_seed(tmp_path):
    client = demo_client(tmp_path)
    client.post(f"/api/shifts/{afternoon_shift(client)['id']}/cancel", json={})
    client.post("/api/reset")
    state = client.get("/api/state").json()
    assert state["callouts"] == [] and all(s["status"] == "assigned" for s in state["shifts"])


def test_password_protects_board_and_api_but_not_health(tmp_path):
    client = demo_client(tmp_path, password="correct horse battery")
    assert client.get("/healthz").status_code == 200
    assert client.get("/readyz").status_code == 200
    assert client.get("/").status_code == 401
    assert client.get("/api/state").status_code == 401
    assert client.get("/api/state", auth=("coordinator", "wrong")).status_code == 401
    assert client.get("/api/state", auth=("coordinator", "correct horse battery")).status_code == 200


def test_board_has_security_headers(tmp_path):
    r = demo_client(tmp_path).get("/")
    assert r.headers["content-security-policy"].startswith("default-src 'none'")
    assert r.headers["x-frame-options"] == "DENY" and r.headers["x-request-id"]


def test_twilio_webhook_rejects_forged_requests(tmp_path):
    client = demo_client(tmp_path, twilio_token="secret", public_url="https://covershift.example")
    form = {"From": "+15550100001", "Body": "YES", "MessageSid": "SM1"}
    assert client.post("/sms/twilio", data=form).status_code == 403
    bad = sms.signature("not-the-token", "https://covershift.example/sms/twilio", form)
    assert client.post("/sms/twilio", data=form, headers={"X-Twilio-Signature": bad}).status_code == 403
    good = sms.signature("secret", "https://covershift.example/sms/twilio", form)
    r = client.post("/sms/twilio", data=form, headers={"X-Twilio-Signature": good})
    assert r.status_code == 200 and r.text == "<Response/>"


def test_signature_matches_twilios_published_example():
    params = {"CallSid": "CA1234567890ABCDE", "Caller": "+12349013030", "Digits": "1234",
              "From": "+12349013030", "To": "+18005551212"}
    assert sms.signature("12345", "https://mycompany.com/myapp.php?foo=1&bar=2", params) == "0/KCTR6DLpKmkAf8muzZqo1nDgQ="


def test_demo_only_endpoints_do_not_exist_in_production(tmp_path):
    cfg = Settings(mode="production", data_dir=tmp_path, password="correct horse battery",
                   public_url="https://x.example", twilio_sid="AC1", twilio_token="t", twilio_from="+15550000000")
    from covershift.sms import SimulatorChannel
    client = TestClient(create_app(cfg, channel=SimulatorChannel()))
    auth = ("coordinator", "correct horse battery")
    for path in ("/api/sms", "/api/clock", "/api/reset"):
        assert client.post(path, json={}, auth=auth).status_code == 404
    assert client.get("/docs").status_code == 404
    assert client.get("/api/state", auth=auth).json()["shifts"] == []  # production never seeds fake data


@pytest.mark.parametrize("overrides, missing", [
    ({}, "COVERSHIFT_PASSWORD"),
    ({"password": "short"}, "at least 12"),
])
def test_production_refuses_to_start_half_configured(tmp_path, overrides, missing):
    base = {"public_url": "https://x.example", "twilio_sid": "AC1", "twilio_token": "t", "twilio_from": "+1555"}
    with pytest.raises(ConfigError, match=missing):
        Settings(mode="production", data_dir=tmp_path, **base, **overrides).validate()


def test_board_csp_allows_exactly_its_own_inline_code(tmp_path):
    import base64
    import hashlib
    import re

    r = demo_client(tmp_path).get("/")
    csp = r.headers["content-security-policy"]
    assert "unsafe-inline" not in csp
    for tag in ("script", "style"):
        block = re.search(rf"<{tag}>(.*?)</{tag}>", r.text, re.S).group(1)
        digest = base64.b64encode(hashlib.sha256(block.encode()).digest()).decode()
        assert f"'sha256-{digest}'" in csp
    assert ' style="' not in r.text  # inline style attributes would be blocked


def test_board_answers_head_requests(tmp_path):
    assert demo_client(tmp_path).head("/").status_code == 200  # hosts probe / with HEAD
