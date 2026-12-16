from fastapi.testclient import TestClient

from covershift.api import create_app


def test_cancel_reply_and_clock_through_http(tmp_path):
    client = TestClient(create_app(tmp_path))
    shifts = client.get("/api/state").json()["shifts"]
    target = next(s for s in shifts if s["status"] == "assigned" and "T14" in s["start"])

    r = client.post(f"/api/shifts/{target['id']}/cancel", json={})
    assert r.status_code == 200
    assert client.post(f"/api/shifts/{target['id']}/cancel", json={}).status_code == 409

    callout = client.get("/api/state").json()["callouts"][0]
    offered = [m for m in callout["messages"] if m["direction"] == "out"]
    assert len(offered) == 5 and len(callout["candidates"]) >= 5

    assert client.post("/api/sms", json={"phone": offered[0]["phone"], "text": "yes"}).json()["result"] == "routed"
    state = client.get("/api/state").json()
    assert state["callouts"][0]["status"] == "filled"
    assert next(s for s in state["shifts"] if s["id"] == target["id"])["status"] == "filled"

    assert client.post("/api/clock", json={"minutes": 10}).status_code == 200
    assert client.post("/api/sms", json={"phone": "+15550000000", "text": "hi"}).json()["result"] == "unknown_number"


def test_twilio_webhook_returns_twiml(tmp_path):
    client = TestClient(create_app(tmp_path))
    r = client.post("/sms/twilio", data={"From": "+15550100001", "Body": "yes"})
    assert r.status_code == 200 and r.text == "<Response/>"


def test_reset_restores_the_seed(tmp_path):
    client = TestClient(create_app(tmp_path))
    target = next(s for s in client.get("/api/state").json()["shifts"] if s["status"] == "assigned")
    client.post(f"/api/shifts/{target['id']}/cancel", json={})
    client.post("/api/reset")
    state = client.get("/api/state").json()
    assert state["callouts"] == [] and all(s["status"] == "assigned" for s in state["shifts"])
