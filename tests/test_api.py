STORE = {
    "name": "Sharma Electronics",
    "business_type": "electronics store",
    "address": "MG Road, Bengaluru",
    "hours": {"mon-sat": "10:00-21:00", "sun": "closed"},
    "language": "hinglish",
    "engine": "realtime",
    "voice_provider": "openai",
    "voice_id": "marin",
    "phone_number": "+91 80 3555 1234",
}


def test_auth_required(client):
    r = client.get("/api/tenants", headers={"x-api-key": "wrong"})
    assert r.status_code == 401


def test_onboarding_flow(client):
    r = client.post("/api/tenants", json=STORE)
    assert r.status_code == 201, r.text
    t = r.json()
    assert t["phone_numbers"] == ["+918035551234"]
    tid = t["id"]

    r = client.post(f"/api/tenants/{tid}/knowledge", json=[{"question": "Do you repair phones?", "answer": "Yes, same day."}])
    assert r.status_code == 201

    # Upgrade to premium voice: switching engine requires a compatible provider
    r = client.patch(f"/api/tenants/{tid}", json={"engine": "cascaded"})
    assert r.status_code == 422
    r = client.patch(f"/api/tenants/{tid}", json={"engine": "cascaded", "voice_provider": "sarvam", "voice_id": "priya"})
    assert r.status_code == 200 and r.json()["voice_provider"] == "sarvam"

    # Not live yet -> polite message
    r = client.post("/plivo/answer", data={"To": "918035551234", "From": "919800000000", "CallUUID": "abc"})
    assert "<Speak" in r.text

    assert client.patch(f"/api/tenants/{tid}", json={"status": "live"}).status_code == 200
    r = client.post("/plivo/answer", data={"To": "918035551234", "From": "919800000000", "CallUUID": "abc"})
    assert "<Stream" in r.text and f"wss://example.ngrok.app/ws/plivo/{tid}/919800000000" in r.text


def test_voice_validation(client):
    bad = {**STORE, "engine": "realtime", "voice_provider": "sarvam", "voice_id": "priya", "phone_number": None}
    assert client.post("/api/tenants", json=bad).status_code == 422
    bad = {**STORE, "engine": "cascaded", "voice_provider": "elevenlabs", "voice_id": "custom", "phone_number": None}
    assert client.post("/api/tenants", json=bad).status_code == 422
    ok = {**STORE, "engine": "cascaded", "voice_provider": "elevenlabs", "voice_id": "21m00Tcm4TlvDq8ikWAM", "phone_number": None}
    assert client.post("/api/tenants", json=ok).status_code == 201


def test_duplicate_number(client):
    assert client.post("/api/tenants", json=STORE).status_code == 201
    assert client.post("/api/tenants", json={**STORE, "name": "Other"}).status_code == 409


def test_unknown_number(client):
    r = client.post("/plivo/answer", data={"To": "910000000000", "From": "1"})
    assert "not in service" in r.text


def test_voices(client):
    r = client.get("/api/voices", params={"tier": "premium"})
    assert all(v["tier"] == "premium" for v in r.json())


def test_browser_test_page(client):
    r = client.get("/test")
    assert r.status_code == 200 and "Start call" in r.text


def test_browser_ws_rejects_wrong_key(client):
    import pytest
    from starlette.websockets import WebSocketDisconnect

    with pytest.raises(WebSocketDisconnect) as e:
        with client.websocket_connect("/ws/test/whatever?key=wrong") as ws:
            ws.receive_bytes()
    assert e.value.code == 4401
