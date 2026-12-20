"""Edge cases: webhook signatures, stream tokens, transfer loops, phone checks, how calls end."""

import pytest
from pipecat.frames.frames import CancelFrame, EndFrame
from starlette.websockets import WebSocketDisconnect

from app.agent.tools import CallState, _phone_problem, clean_phone
from app.config import get_settings
from app.telephony import plivo
from tests.test_api import STORE


def _sign(url: str, params: dict, nonce: str = "12345") -> dict:
    from plivo.utils.signature_v3 import construct_post_url, get_signature_v3

    base = construct_post_url(url, dict(params)).decode()
    sig = get_signature_v3(b"plivo-test-token", base, nonce.encode()).decode()
    return {"X-Plivo-Signature-V3": sig, "X-Plivo-Signature-V3-Nonce": nonce}


@pytest.fixture()
def verify_on(monkeypatch):
    monkeypatch.setattr(get_settings(), "verify_plivo_signature", True)


def test_unsigned_webhook_rejected(client, verify_on):
    r = client.post("/plivo/answer", data={"To": "910000000000", "From": "1"})
    assert r.status_code == 403


def test_signed_webhook_accepted(client, verify_on):
    params = {"To": "910000000000", "From": "919800000000", "CallUUID": "abc"}
    r = client.post("/plivo/answer", data=params, headers=_sign("https://example.ngrok.app/plivo/answer", params))
    assert r.status_code == 200 and "not in service" in r.text


def test_tampered_webhook_rejected(client, verify_on):
    params = {"To": "910000000000", "From": "919800000000"}
    headers = _sign("https://example.ngrok.app/plivo/answer", params)
    r = client.post("/plivo/answer", data={**params, "From": "910000000001"}, headers=headers)
    assert r.status_code == 403


def test_stream_needs_token(client):
    with pytest.raises(WebSocketDisconnect) as e:
        with client.websocket_connect("/ws/plivo/some-tenant/919800000000") as ws:
            ws.receive_text()
    assert e.value.code == 4401
    assert plivo.valid_stream_token("t1", "919800000000", plivo.stream_token("t1", "919800000000"))
    assert not plivo.valid_stream_token("t1", "919800000001", plivo.stream_token("t1", "919800000000"))


def test_answer_url_carries_token(client):
    tid = client.post("/api/tenants", json=STORE).json()["id"]
    client.patch(f"/api/tenants/{tid}", json={"status": "live"})
    r = client.post("/plivo/answer", data={"To": "918035551234", "From": "919800000000"})
    assert f"token={plivo.stream_token(tid, '919800000000')}" in r.text


def test_caller_rate_limit(client, monkeypatch):
    import asyncio

    from app.db import sessionmaker
    from app.models import CallLog

    monkeypatch.setattr(get_settings(), "max_calls_per_caller_per_hour", 2)
    tid = client.post("/api/tenants", json=STORE).json()["id"]
    client.patch(f"/api/tenants/{tid}", json={"status": "live"})
    call = {"To": "918035551234", "From": "919800000000"}
    assert "<Stream" in client.post("/plivo/answer", data=call).text

    async def two_recent_calls():
        async with sessionmaker()() as s:
            s.add_all([CallLog(tenant_id=tid, call_uuid=f"c{i}", from_number="919800000000") for i in range(2)])
            await s.commit()

    asyncio.run(two_recent_calls())
    r = client.post("/plivo/answer", data=call)
    assert "<Stream" not in r.text and "cannot take more calls" in r.text


def test_transfer_loop_blocked(client):
    bad = {**STORE, "transfer_number": "+91 80 3555 1234", "enabled_tools": ["transfer_to_human"]}
    assert client.post("/api/tenants", json=bad).status_code == 422
    tid = client.post("/api/tenants", json=STORE).json()["id"]
    assert client.patch(f"/api/tenants/{tid}", json={"transfer_number": "08035551234"}).status_code == 422
    assert client.patch(f"/api/tenants/{tid}", json={"transfer_number": "+919800000000"}).status_code == 200


def test_dial_has_no_answer_fallback(client):
    xml = plivo.dial_xml("919800000000", "t1")
    assert 'action="https://example.ngrok.app/plivo/dial-status/t1"' in xml and 'timeout="25"' in xml


def test_unanswered_transfer_saves_callback(client):
    tid = client.post("/api/tenants", json=STORE).json()["id"]
    r = client.post(f"/plivo/dial-status/{tid}", data={"DialStatus": "no-answer", "From": "919800000000"})
    assert "<Speak" in r.text
    msgs = client.get(f"/api/tenants/{tid}/messages").json()
    assert msgs and msgs[0]["callback_number"] == "919800000000"


def test_weak_admin_key_refuses_to_start(monkeypatch):
    from fastapi.testclient import TestClient

    from app.main import app

    monkeypatch.setattr(get_settings(), "admin_api_key", "change-me")
    with pytest.raises(RuntimeError):
        with TestClient(app):
            pass


@pytest.mark.parametrize("raw,expect", [
    ("+91 98450 12345", "9845012345"), ("09845012345", "9845012345"), ("nau", ""), ("98450-12345", "9845012345"),
])
def test_clean_phone(raw, expect):
    assert clean_phone(raw) == expect


def test_phone_problem():
    assert _phone_problem("98450", "")[1]  # too short -> ask again
    assert _phone_problem(None, "")[1]  # hidden caller id, nothing given
    assert _phone_problem(None, "919800000000") == ("919800000000", None)  # fall back to caller id
    assert _phone_problem("9845012345", "") == ("9845012345", None)


def _state(**kw) -> CallState:
    from tests.test_engines import tenant

    st = CallState(tenant=tenant(), call_uuid="call-1", from_number="919800000000")
    for k, v in kw.items():
        setattr(st, k, v)
    return st


async def _end(st: CallState, frame, monkeypatch) -> list[str]:
    calls = []

    async def fake_hangup(self):
        calls.append("hangup")

    monkeypatch.setattr(plivo.ReceptionistPlivoSerializer, "_hang_up_call", fake_hangup)
    ser = plivo.ReceptionistPlivoSerializer(stream_id="s", call_id="call-1", auth_id="a", auth_token="b", state=st)
    await ser.serialize(frame)
    await ser.serialize(EndFrame())  # a second End/Cancel must not act again
    return calls


async def test_transferred_call_is_not_hung_up(monkeypatch):
    assert await _end(_state(status="transferred"), CancelFrame(), monkeypatch) == []


async def test_fallback_message_is_not_hung_up(monkeypatch):
    assert await _end(_state(fallback_played=True), CancelFrame(), monkeypatch) == []


async def test_normal_end_hangs_up_once(monkeypatch):
    assert await _end(_state(), EndFrame(), monkeypatch) == ["hangup"]


def test_prompt_has_edge_case_rules():
    from app.agent.prompt import build_system_prompt
    from tests.test_engines import tenant

    p = build_system_prompt(tenant())
    for phrase in ("AI assistant", "Caller silent", "Time almost up", "digit by digit", "Never promise"):
        assert phrase in p
