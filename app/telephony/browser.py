"""Browser test calls: the /test page streams mic audio over a websocket instead of a phone line.

Wire format (kept tiny so the page needs no SDK):
  browser -> server : binary, raw PCM16 mono at 16 kHz
  server -> browser : binary, raw PCM16 mono at 24 kHz
                      text JSON {"type": "clear"} when the caller interrupts (drop queued audio)
                      text JSON {"type": "end"} when the receptionist hangs up
                      text JSON {"type": "error", "message": ...} when an AI service failed
"""

import json

from pipecat.frames.frames import (
    AudioRawFrame,
    CancelFrame,
    EndFrame,
    Frame,
    InputAudioRawFrame,
    InterruptionFrame,
)
from pipecat.serializers.base_serializer import FrameSerializer

BROWSER_IN_RATE = 16000
BROWSER_OUT_RATE = 24000


class BrowserAudioSerializer(FrameSerializer):
    def __init__(self):
        super().__init__(
            FrameSerializer.InputParams(audio_in_sample_rate=BROWSER_IN_RATE, audio_out_sample_rate=BROWSER_OUT_RATE)
        )

    async def serialize(self, frame: Frame) -> str | bytes | None:
        if isinstance(frame, InterruptionFrame):
            await self._reset_audio_out()
            return json.dumps({"type": "clear"})
        if isinstance(frame, (EndFrame, CancelFrame)):
            return json.dumps({"type": "end"})
        if isinstance(frame, AudioRawFrame):
            return await self._resample_audio_out(frame) or None
        return None

    async def deserialize(self, data: str | bytes) -> Frame | None:
        if not isinstance(data, (bytes, bytearray)) or not data:
            return None
        audio = await self._resample_audio_in(bytes(data))
        if not audio:
            return None
        return InputAudioRawFrame(audio=audio, num_channels=1, sample_rate=self._sample_rate)
