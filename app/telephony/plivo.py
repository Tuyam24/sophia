"""Plivo helpers: answer XML, signed stream URLs, webhook verification, transfer and fallbacks."""

import hashlib
import hmac
from xml.sax.saxutils import escape, quoteattr

import httpx
from fastapi import HTTPException, Request
from loguru import logger
from pipecat.frames.frames import CancelFrame, EndFrame, Frame
from pipecat.serializers.plivo import PlivoFrameSerializer

from app.config import get_settings

PLIVO_API = "https://api.plivo.com/v1/Account"

# Spoken by Plivo itself (not our AI), so they still work when the AI services are down.
SORRY_TECHNICAL = {
    "english": "Sorry, we are having a technical problem. We have noted your number and the store will call you back.",
    "hindi": "Maaf kijiye, abhi technical samasya hai. Aapka number note kar liya hai, store aapko call karega.",
    "hinglish": "Sorry, abhi technical problem aa rahi hai. Aapka number note kar liya hai, store aapko call back karega.",
}
SORRY_NO_ANSWER = {
    "english": "Sorry, no one could pick up right now. We have noted your number and the store will call you back.",
    "hindi": "Maaf kijiye, abhi koi phone nahi utha paya. Aapka number note kar liya hai, store aapko call karega.",
    "hinglish": "Sorry, abhi koi call pick nahi kar paya. Aapka number note kar liya hai, store aapko call back karega.",
}


def _base(public_base_url: str) -> str:
    return public_base_url.rstrip("/")


def _ws_base(public_base_url: str) -> str:
    return _base(public_base_url).replace("https://", "wss://").replace("http://", "ws://")


# ---------- auth ----------

def stream_token(tenant_id: str, from_number: str) -> str:
    """Signs the stream URL we hand to Plivo, so nobody else can open a (paid) AI call on our websocket."""
    key = get_settings().admin_api_key.encode()
    return hmac.new(key, f"{tenant_id}:{from_number}".encode(), hashlib.sha256).hexdigest()[:32]


def valid_stream_token(tenant_id: str, from_number: str, token: str) -> bool:
    return hmac.compare_digest(stream_token(tenant_id, from_number), token or "")


async def verify_plivo_request(request: Request) -> dict:
    """Return the webhook's params after checking Plivo's X-Plivo-Signature-V3 (when enabled)."""
    if request.method == "POST":
        params = {k: v for k, v in (await request.form()).items()}
    else:
        params = dict(request.query_params)

    s = get_settings()
    if not s.verify_plivo_signature:
        return params
    if not s.plivo_auth_token:
        logger.error("VERIFY_PLIVO_SIGNATURE is on but PLIVO_AUTH_TOKEN is empty; rejecting webhook")
        raise HTTPException(403, "webhook signature cannot be verified")

    from plivo.utils.signature_v3 import validate_v3_signature

    # Plivo signs the public URL it called (ngrok/https), not the internal one uvicorn sees.
    url = _base(s.public_base_url) + request.url.path
    if request.url.query:
        url += "?" + request.url.query
    signature = request.headers.get("X-Plivo-Signature-V3", "")
    nonce = request.headers.get("X-Plivo-Signature-V3-Nonce", "")
    try:
        ok = bool(signature and nonce) and validate_v3_signature(
            request.method, url, nonce, s.plivo_auth_token, signature,
            params=dict(params) if request.method == "POST" else None,
        )
    except Exception as e:
        logger.warning(f"Plivo signature check error: {e}")
        ok = False
    if not ok:
        logger.warning(f"rejected unsigned/invalid Plivo webhook {request.url.path}")
        raise HTTPException(403, "invalid Plivo signature")
    return params


# ---------- XML ----------

def stream_xml(tenant_id: str, from_number: str) -> str:
    """XML returned from the Answer URL. Plivo connects the call audio to our websocket."""
    s = get_settings()
    caller = from_number or "unknown"
    url = f"{_ws_base(s.public_base_url)}/ws/plivo/{tenant_id}/{caller}?token={stream_token(tenant_id, caller)}"
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        "<Response>"
        f'<Stream bidirectional="true" keepCallAlive="true" contentType="audio/x-mulaw;rate=8000">'
        f"{escape(url)}</Stream>"
        "</Response>"
    )


def message_xml(text: str) -> str:
    """Speak a message with Plivo's own voice, then hang up."""
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<Response><Speak voice="WOMAN" language="en-IN">{escape(text)}</Speak><Hangup/></Response>'
    )


def dial_xml(number: str, tenant_id: str) -> str:
    """Ring the store's staff. If nobody answers, Plivo asks /plivo/dial-status what to do next."""
    s = get_settings()
    action = f"{_base(s.public_base_url)}/plivo/dial-status/{tenant_id}"
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<Response><Dial timeout="{s.transfer_ring_seconds}" action={quoteattr(action)} method="POST" redirect="true">'
        f"<Number>{escape(number)}</Number></Dial></Response>"
    )


# ---------- live call control ----------

async def redirect_call(call_uuid: str, url: str) -> bool:
    """Point the live call (A leg) at new XML. This ends the audio stream to our bot."""
    s = get_settings()
    if not (s.plivo_auth_id and s.plivo_auth_token and call_uuid):
        logger.warning("Plivo credentials or call id missing; cannot redirect call")
        return False
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.post(
                f"{PLIVO_API}/{s.plivo_auth_id}/Call/{call_uuid}/",
                auth=(s.plivo_auth_id, s.plivo_auth_token),
                json={"legs": "aleg", "aleg_url": url, "aleg_method": "POST"},
            )
        if r.status_code >= 300:
            logger.error(f"Plivo redirect failed {r.status_code}: {r.text}")
            return False
        return True
    except httpx.HTTPError as e:
        logger.error(f"Plivo redirect error: {e}")
        return False


async def transfer_call(call_uuid: str, tenant_id: str) -> bool:
    # The dial endpoint looks up the store's own transfer number, so it can never dial arbitrary numbers.
    return await redirect_call(call_uuid, f"{_base(get_settings().public_base_url)}/plivo/dial/{tenant_id}")


async def play_fallback(call_uuid: str, tenant_id: str) -> bool:
    return await redirect_call(call_uuid, f"{_base(get_settings().public_base_url)}/plivo/fallback/{tenant_id}")


class ReceptionistPlivoSerializer(PlivoFrameSerializer):
    """Plivo serializer that knows how the call ended.

    Pipecat's version hangs up on every End/Cancel frame. That would also hang up a call we just
    transferred to staff, or one that is playing our "technical problem" message.
    """

    def __init__(self, *args, state, **kwargs):
        super().__init__(*args, **kwargs)
        self._state = state
        self._handled_end = False

    async def serialize(self, frame: Frame):
        if isinstance(frame, (EndFrame, CancelFrame)):
            if self._handled_end:
                return None
            self._handled_end = True
            self._hangup_attempted = True  # keep Pipecat's own auto hang-up out of it
            if self._state.status == "transferred" or self._state.fallback_played:
                return None  # the call now belongs to the staff leg / the fallback message
            await self._hang_up_call()
            return None
        return await super().serialize(frame)
