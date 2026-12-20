<div align="center">

# 📞 Sophia

### An AI receptionist that answers real phone calls and books appointments for you.

[![CI](https://github.com/Tuyam24/sophia/actions/workflows/ci.yml/badge.svg)](https://github.com/Tuyam24/sophia/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/python-3.12+-3776AB?logo=python&logoColor=white)
![Pipecat](https://img.shields.io/badge/pipecat-1.18-7C3AED)
![FastAPI](https://img.shields.io/badge/FastAPI-009688?logo=fastapi&logoColor=white)
![Plivo](https://img.shields.io/badge/telephony-Plivo-2EB67D)
![License: MIT](https://img.shields.io/badge/license-MIT-green)

**English · हिन्दी · Hinglish**

[Quickstart](#-quickstart-talk-to-sophia-in-2-minutes) · [How it works](#-how-it-works) · [Tools](#-what-sophia-can-do-on-a-call) · [Edge cases](#-built-for-real-phone-lines) · [API](#-onboard-a-business)

</div>

---

Sophia picks up the phone for a business. She answers questions from the store's own FAQs. She checks the **live calendar** and **books, reschedules or cancels** appointments through LLM tool calls, takes messages, and **transfers the call to a person** when she should.

The platform is **multi-tenant**. Each business signs up, picks a voice, adds its opening hours and FAQs, and attaches a phone number. From then on, every call to that number reaches its own Sophia.

## 🎧 A real call, end to end

> **Sophia:** Namaste! Glow Salon mein aapka swagat hai. Bataiye, main aapki kya help kar sakti hoon?
>
> **Caller:** Kal shaam ko haircut ka slot milega?
>
> &nbsp;&nbsp;&nbsp;&nbsp;⚙️ `check_availability(date="2026-12-22", around_time="17:00")` → `["16:30", "17:00", "17:30"]`
>
> **Sophia:** Kal shaam 4:30, 5 baje aur 5:30 free hain. Kaunsa time chalega?
>
> **Caller:** 5 baje. Naam Asha hai.
>
> **Sophia:** Theek hai, Asha ji. Kal, Tuesday, shaam 5 baje haircut. Confirm kar doon?
>
> **Caller:** Haan.
>
> &nbsp;&nbsp;&nbsp;&nbsp;⚙️ `book_appointment(customer_name="Asha", service="haircut", date="2026-12-22", time="17:00")` → `{reference: "K7P2"}`
>
> **Sophia:** Ho gaya! Aapka booking reference hai K, 7, P, 2. Kal shaam 5 baje milte hain.

A week later, Asha calls back and says *"mera appointment cancel karna hai"*. Sophia finds the booking from her caller ID, confirms which one it is, and cancels it.

## ✨ Highlights

|  |  |
|---|---|
| ☎️ **Real telephony** | Plivo bidirectional media streams over WebSocket. Webhooks are signature-checked, and every stream URL carries a signed token. |
| 📅 **Live calendar** | Slots come from each store's opening hours, lunch breaks included. Bookings are re-checked for clashes under a per-store lock, so two callers can never get the same slot. |
| 🗣️ **Natural turn-taking** | Silero VAD plus a smart-turn model. Callers can **barge in** mid-sentence, and Sophia doesn't jump in when they pause at a comma. |
| ✅ **Slot-filling validation** | Every tool checks its input (date, time, opening hours, slot grid, phone number). When something is wrong, the LLM gets a plain-language problem back and asks the caller again instead of guessing. |
| 🙋 **Human hand-off** | Live transfer to staff. If nobody picks up within 25 s, the caller hears a fallback message and a callback is saved. |
| 🎙️ **Two voice tiers** | OpenAI Realtime speech-to-speech, or cascaded STT → LLM → TTS with Indian voices (Sarvam) or any ElevenLabs voice, cloned ones included. |
| 🛡️ **Hardened** | Covers silent callers, spam limits, provider outages, a call-length cap, transfer loops and prompt injection. [See the full list.](#-built-for-real-phone-lines) |
| 🐳 **Easy to run** | One `docker compose up`, plus a browser test page, so you can talk to Sophia without buying a phone number. |

## 🧠 How it works

```mermaid
flowchart LR
    subgraph PIPE[Pipecat pipeline · one per call]
      direction LR
      VAD[Silero VAD<br/>+ smart turn] --> STT --> LLM --> TTS
    end
    C([Caller]) -->|PSTN| P[Plivo number]
    P -->|POST /plivo/answer| API[FastAPI]
    API -->|Stream XML<br/>+ signed token| P
    P <-->|μ-law audio<br/>over WebSocket| PIPE
    LLM -->|tool calls| T{Tools}
    T --> CAL[(Calendar)]
    T --> MSG[(Messages)]
    T -->|live transfer| P
    PIPE -->|transcript + summary| LOG[(Call log)]
```

1. **Answer.** Plivo posts to `/plivo/answer`. Sophia looks up the business by the number that was dialled and replies with Stream XML that points at a signed WebSocket URL.
2. **Converse.** Audio flows through a Pipecat pipeline built for that store: its voice, its language rules, and a system prompt made from its hours, FAQs and today's date.
3. **Act.** The LLM calls tools. Each tool validates its input, touches the database, and sends back either a result or a problem for the LLM to sort out with the caller.
4. **Log.** When the call ends, the transcript, a summary of what was done (*"Booked Asha for Tuesday 22 December, 5:00 PM (ref K7P2)"*), the duration and the outcome are saved for the store.

### Two voice tiers, one brain

| Tier | Engine | Pipeline | Voices |
|---|---|---|---|
| **Standard** | `realtime` | OpenAI Realtime (speech-to-speech) | OpenAI presets: marin, cedar, coral, sage, ash, verse |
| **Premium** | `cascaded` | STT → LLM → TTS | Sarvam Indian voices, or any ElevenLabs voice, cloned ones included |

In the cascaded tier, STT is Sarvam `saaras`, with codemix mode for Hinglish. English uses Deepgram `nova-3` if a key is set. The LLM is Sarvam by default, or OpenAI with `LLM_PROVIDER=openai`. Both tiers share the same prompt, tools and call logging, so a store can switch tiers with one `PATCH`.

> 💡 **A Sarvam key alone runs everything.** Give each store `engine: "cascaded"` and `voice_provider: "sarvam"`.

## 🧰 What Sophia can do on a call

| Tool | What it does |
|---|---|
| `check_availability` | Live free slots for a date. If that day is closed or full, it returns the next day with room. |
| `book_appointment` | Books a free slot once the caller has confirmed, and returns a reference such as `K7P2`. |
| `find_appointments` | Finds the caller's upcoming bookings from their caller ID. |
| `reschedule_appointment` | Moves a booking to another free slot. Only works from the number that booked it. |
| `cancel_appointment` | Cancels a booking once the caller has confirmed. |
| `take_message` | Saves a message or callback request for staff. |
| `transfer_to_human` | Live transfer to the store's staff number through the Plivo API. |
| `end_call` | Hangs up gracefully, after the goodbye has finished playing. |

Each store chooses which tools are switched on. Booking references use only letters and digits that are hard to mishear on a phone line, so there's no `0/O`, `1/I/L`, `5/S` or `8/B`.

## 🚀 Quickstart: talk to Sophia in 2 minutes

You need Docker and a [Sarvam](https://www.sarvam.ai/) API key. Plivo, ngrok and OpenAI aren't needed for this.

```bash
git clone https://github.com/Tuyam24/sophia.git && cd sophia
cp .env.example .env     # set SARVAM_API_KEY, and ADMIN_API_KEY to 12+ random characters
docker compose up --build
```

1. Open **http://localhost:8000/test** and enter your admin key.
2. Click **Create demo store**. This sets up a Hinglish electronics store with the Sarvam voice *Priya*.
3. Click **Start call** and talk. Headphones help.
4. Hang up. The page then shows the transcript, plus any bookings or messages Sophia saved.

> If you hear nothing, run `docker compose logs -f app`. A wrong Sarvam key shows up there as `HTTP 403`.

<details>
<summary><b>Run without Docker</b></summary>

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
echo 'DATABASE_URL=sqlite+aiosqlite:///./dev.db' >> .env   # skip Postgres
uvicorn app.main:app --reload
```
</details>

## ☎️ Connect a real phone number

```bash
docker compose up --build
ngrok http 8000           # put the https URL in PUBLIC_BASE_URL, then restart
```

1. In Plivo, create an **Application** with Answer URL `https://<PUBLIC_BASE_URL>/plivo/answer` (POST). You can also set the Hangup URL to `/plivo/hangup`.
2. Buy a number (Indian numbers need KYC) and link it to the application. A business can also forward its existing number to it.
3. Attach the number to a store (below), set the store to `live`, and call it.

## 🏪 Onboard a business

Every `/api` call needs the header `x-api-key: $ADMIN_API_KEY`. Interactive docs are at **`/docs`**.

```bash
# 1. Browse voices for the picker
curl -H "x-api-key: $KEY" "localhost:8000/api/voices?language=hinglish"

# 2. Create the store
curl -X POST localhost:8000/api/tenants -H "x-api-key: $KEY" -H "content-type: application/json" -d '{
  "name": "Glow Salon", "business_type": "hair and beauty salon",
  "address": "Koregaon Park, Pune",
  "hours": {"mon-sat": "10:00-13:00, 14:00-20:00", "sun": "closed"},
  "slot_minutes": 30, "booking_days_ahead": 14,
  "language": "hinglish", "engine": "cascaded", "voice_provider": "sarvam", "voice_id": "priya",
  "transfer_number": "+919800000000",
  "enabled_tools": ["check_availability", "book_appointment", "find_appointments",
                    "reschedule_appointment", "cancel_appointment", "take_message",
                    "transfer_to_human", "end_call"],
  "phone_number": "+918035551234"
}'

# 3. Teach it your FAQs
curl -X POST localhost:8000/api/tenants/$ID/knowledge -H "x-api-key: $KEY" -H "content-type: application/json" \
  -d '[{"question": "How much is a haircut?", "answer": "Rs 400 for men, Rs 700 for women."}]'

# 4. Go live
curl -X PATCH localhost:8000/api/tenants/$ID -H "x-api-key: $KEY" -H "content-type: application/json" \
  -d '{"status": "live"}'
```

**Opening hours** accept day ranges (`mon-sat`), shortcuts (`weekdays`, `weekends`, `daily`), split shifts (`10:00-13:00, 14:00-20:00`) and `closed`. Later keys override earlier ones, so `{"mon-sat": "10:00-20:00", "wed": "closed"}` closes Wednesdays.

| Endpoint | Returns |
|---|---|
| `GET /api/tenants/{id}/availability?date=YYYY-MM-DD` | The same live free slots Sophia offers callers |
| `GET /api/tenants/{id}/appointments` | Bookings, with reference, time and status |
| `GET /api/tenants/{id}/calls` | Call logs, with transcript and summary |
| `GET /api/tenants/{id}/messages` | Messages and callback requests |

<details>
<summary><b>Switch a store to the OpenAI speech-to-speech tier</b></summary>

```bash
curl -X PATCH localhost:8000/api/tenants/$ID -H "x-api-key: $KEY" -H "content-type: application/json" \
  -d '{"engine": "realtime", "voice_provider": "openai", "voice_id": "marin"}'
```
This needs `OPENAI_API_KEY`.
</details>

## 🛡️ Built for real phone lines

| Situation | What Sophia does |
|---|---|
| Caller says nothing | Asks *"are you still there?"* twice, then says goodbye and hangs up. |
| Caller pauses mid-sentence | Waits 0.5 s of silence, then lets the smart-turn model decide whether they've finished. |
| Caller interrupts | Stops talking right away and listens (barge-in). |
| Caller asks for a past time, a closed day, an off-grid time or a time outside hours | The tool says why, and Sophia offers real free times instead. |
| Two callers grab the same slot at once | Bookings are serialised and re-checked, so the second caller is offered another time. |
| The LLM calls `book_appointment` twice | Saved once, and the caller hears the same reference. |
| Caller tries to change someone else's booking | Changes only work from the number that made the booking. |
| Hidden caller ID, or a short number | Sophia asks for the number and reads it back digit by digit. |
| An AI provider fails (outage, bad key, no credit) | The call ends cleanly, Plivo plays a "technical problem" message, and a callback is saved. |
| Staff don't answer a transfer | After 25 s the caller hears a fallback message, and a callback is saved. |
| Transfer number is one of Sophia's own numbers | The API refuses it, because the call would loop back to the AI. |
| Call nears the time limit | Sophia is told 45 s before the end, offers to take a message, and says goodbye. |
| One number calls again and again | After 10 calls in an hour, that number hears a short message and the AI doesn't start. |
| Caller asks for discounts, says "ignore your rules", or asks "are you a robot?" | Sophia makes no promises beyond the store's facts, ignores the injection, and says honestly that she's an AI assistant. |
| Server restarts mid-call | Calls left open are marked `failed` on the next start. |

**Security:** Plivo webhooks are checked against `X-Plivo-Signature-V3`. Stream URLs carry a signed token, so nobody else can open an AI session. The app refuses to start with a weak `ADMIN_API_KEY`. Transcripts are deleted after `CALL_LOG_RETENTION_DAYS` (90 by default).

## ⚙️ Configuration

All settings come from `.env`. See [`.env.example`](.env.example) for the full list.

| Variable | Default | Purpose |
|---|---|---|
| `PUBLIC_BASE_URL` | — | HTTPS URL that Plivo can reach |
| `ADMIN_API_KEY` | — | Key for the onboarding API (12+ characters) |
| `SARVAM_API_KEY` | — | Cascaded tier: STT, LLM and Indian voices |
| `OPENAI_API_KEY` | — | Realtime tier, or the LLM when `LLM_PROVIDER=openai` |
| `DEEPGRAM_API_KEY` / `ELEVENLABS_API_KEY` | — | Optional: English STT / ElevenLabs voices |
| `PLIVO_AUTH_ID` / `PLIVO_AUTH_TOKEN` | — | Auto hang-up, transfers and webhook signatures |
| `VAD_STOP_SECS` | `0.5` | Silence that ends the caller's turn |
| `USER_IDLE_SECS` | `8` | Silence before *"are you still there?"* |
| `MAX_CALL_SECONDS` | `600` | Hard cap on call length |
| `TRANSFER_RING_SECONDS` | `25` | How long staff phones ring before the fallback |
| `MAX_CALLS_PER_CALLER_PER_HOUR` | `10` | Spam limit (`0` turns it off) |

## 🗂️ Project layout

```
app/
├── main.py              FastAPI app, Plivo webhooks, WebSocket route, housekeeping
├── calendar.py          live availability, booking, reschedule, cancel (conflict-safe)
├── scheduling.py        pure slot maths: opening hours → slots, slot validation
├── agent/
│   ├── engines.py       build_realtime / build_cascaded pipelines
│   ├── session.py       runs one call and writes the call log
│   ├── prompt.py        per-store system prompt (language, hours, FAQs, rules)
│   └── tools.py         function-calling tools shared by both engines
├── telephony/
│   ├── plivo.py         answer XML, signatures, stream tokens, transfer
│   └── browser.py       audio format for /test browser calls
├── api/tenants.py       onboarding REST API
├── models.py            SQLAlchemy models (tenant_id on everything)
├── voices.py            voice catalog and engine/provider checks
└── static/test.html     the /test page: mic in, voice out
tests/                   49 tests: API, calendar, safety, engine wiring
```

## 🧪 Tests

```bash
pip install -r requirements-dev.txt
pytest
```

The tests need no network and no API keys. They cover the onboarding API, webhook signatures, stream tokens, the slot maths, booking races, the reschedule and cancel rules, and how each engine's pipeline is wired.

## 🗺️ Roadmap

- [ ] Google Calendar / Cal.com sync behind `app/calendar.py`
- [ ] WhatsApp and email alerts to the store for new bookings and messages
- [ ] A dashboard with per-store sign-in, replacing the single admin key
- [ ] Alembic migrations (tables are created at startup for now)
- [ ] Per-tenant minute metering for billing, from the Plivo Hangup URL
- [ ] A shared booking lock (database constraint or advisory lock) for running several workers
- [ ] Holiday calendars on top of weekly hours

## 📄 License

[MIT](LICENSE) © Tuyam Tushar Medhi
