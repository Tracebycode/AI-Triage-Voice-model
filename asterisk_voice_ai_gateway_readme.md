# Asterisk Voice AI Gateway

A lightweight, containerized, open-source telephony gateway that connects standard SIP/GSM voice calls to a **real-time, bidirectional local AI voice loop** (**Asterisk PBX → AudioSocket → Faster-Whisper STT → Pluggable LLM → Piper TTS**) and posts structured JSON summaries asynchronously to a remote backend or **n8n** webhook.

Designed to stay **decoupled and edge-resilient**: no heavy UI, database, or large LLM weights are baked into this repository. Teammates can run either a local **Ollama** model or plug in any OpenAI-compatible API key via `.env`.

---

## Architecture Overview

```text
[ Caller (Softphone / Keypad Phone) ]
                 │
                 │ SIP Signaling (UDP 5060) & RTP Audio (UDP 10000–10020)
                 ▼
[ Container: asterisk-pbx (Ubuntu 24.04 + Asterisk 20.6.0) ]
                 │
                 │ AudioSocket TCP (Port 9099) — [0x10, Len_H, Len_L] + 8 kHz 16-bit PCM
                 ▼
[ Container: voice-bridge (Python 3.11) ]
  ├── In-memory polyphase resampling: 8 kHz int16 → 16 kHz float32
  ├── Faster-Whisper STT (base, int8 quantization, CPU)
  ├── Pluggable LLM Router (.env):
  │     ├── LLM_MODE=local → Local Ollama (e.g., qwen2.5:3b)
  │     └── LLM_MODE=api   → OpenAI-compatible API endpoint
  ├── Piper TTS (ONNX neural voice, CPU)
  │     └── Downsamples to 8 kHz PCM & streams 320-byte (20 ms) frames back to Asterisk
  └── Async Background Webhook Worker (non-blocking)
                 │
                 │ HTTP POST (JSON Summary)
                 ▼
[ Remote Host: n8n Webhook / Backend API / Database / Doctor Dashboard ]
```

---

## Repository Structure

```text
asterisk-voice-gateway/
├── asterisk/
│   ├── Dockerfile          # Ubuntu 24.04 + Asterisk 20.6.0 (includes AudioSocket modules)
│   ├── pjsip.conf          # SIP UDP transport (port 5060) + test extension 100
│   └── extensions.conf     # Routes calls on extension 100 → AudioSocket (voice-bridge:9099)
├── voice-bridge/
│   ├── Dockerfile          # Python 3.11-slim + dependencies
│   ├── requirements.txt    # numpy, scipy, faster-whisper, piper-tts, requests, python-dotenv
│   ├── main.py             # AudioSocket TCP server, STT/LLM/TTS loop, async webhook POST
│   └── models/             # Local Piper .onnx voice model (git-ignored)
├── docker-compose.yml      # Runs asterisk-pbx and voice-bridge together
├── .env.example            # Configurable template for teammates
├── .env                    # Your local config (git-ignored)
├── .gitignore              # Excludes .env, model weights, audio dumps, caches
└── SETUP_GUIDE.md          # Detailed step-by-step setup log
```

---

## Prerequisites

- **Docker** & **Docker Compose** (on Windows, use **Docker Desktop** with **WSL2 Ubuntu Integration** enabled)
- *(Optional)* **Ollama** installed on the host machine if using `LLM_MODE=local`
- *(Optional)* A **SIP Softphone** (e.g., **MicroSIP** or **Linphone**) to test calls on extension `100`

---

## Quick Start

### 1. Clone the repository
```bash
git clone https://github.com/<your-username>/asterisk-voice-gateway.git
cd asterisk-voice-gateway
```

### 2. Configure environment variables
```bash
cp .env.example .env
```
Open `.env` and configure:
- **`LLM_MODE`**: `local` (Ollama on host) or `api` (OpenAI-compatible endpoint)
- **`LLM_API_KEY`**: Required only if `LLM_MODE=api`
- **`SUMMARY_WEBHOOK_URL`**: Your remote n8n webhook URL to receive the post-call JSON summary
- **`PIPER_MODEL_PATH`** / **`PIPER_CONFIG_PATH`**: Path inside the container (`/app/models/...`)

### 3. Download a Piper TTS voice model (one-time)
Voice weights are excluded from Git to keep the repo lightweight. Download the default English voice into `voice-bridge/models/`:

```bash
mkdir -p voice-bridge/models
cd voice-bridge/models

curl -L -o en_US-lessac-medium.onnx \
  https://huggingface.co/rhasspy/piper-voices/resolve/main/en/en_US/lessac/medium/en_US-lessac-medium.onnx

curl -L -o en_US-lessac-medium.onnx.json \
  https://huggingface.co/rhasspy/piper-voices/resolve/main/en/en_US/lessac/medium/en_US-lessac-medium.onnx.json

cd ../..
```

*(Teammates can swap in any other Piper `.onnx` voice or regional language model and update `PIPER_MODEL_PATH` / `PIPER_CONFIG_PATH` in `.env`.)*

### 4. Build and start the containers
```bash
docker compose up --build
```

On first startup, **`voice-bridge`** will load Piper TTS and download the **Faster-Whisper `base`** model. Wait until you see:

```text
voice-bridge  | Piper TTS ready (native sample rate: 22050 Hz).
voice-bridge  | Whisper ready.
voice-bridge  | AudioSocket server listening on 0.0.0.0:9099...
asterisk-pbx  | Asterisk Ready.
```

---

## Testing & Verification

### Check loaded PJSIP endpoint inside Asterisk
```bash
docker exec -it asterisk-pbx asterisk -rx "pjsip show endpoints"
```
You should see endpoint **`100`** ready for registration.

### Connect a Softphone (MicroSIP / Linphone)
- **SIP Server / Domain:** `<host-ip>` (port `5060`, UDP)
- **Username:** `100`
- **Password:** `testpassword123` (configured in `asterisk/pjsip.conf`)
- Dial **`100`** to enter the live voice loop.

---

## Post-Call Webhook JSON Contract

When a call finishes (or when `is_emergency` is `true` during a turn), `voice-bridge` sends a non-blocking HTTP `POST` to `SUMMARY_WEBHOOK_URL` (with optional `X-API-Key: <SUMMARY_WEBHOOK_KEY>`):

```json
{
  "urgency_level": "LOW | MODERATE | CRITICAL",
  "is_emergency": false,
  "triage_category": "General",
  "spoken_response": "Short 1–2 sentence reply spoken back via Piper TTS.",
  "clinical_summary": "Concise technical summary for the doctor/n8n workflow.",
  "transcript": "Full transcribed caller speech from Faster-Whisper."
}
```

---

## Configuration Reference (`.env`)

| Variable | Default | Description |
| :--- | :--- | :--- |
| `AUDIOSOCKET_HOST` | `0.0.0.0` | AudioSocket TCP bind address |
| `AUDIOSOCKET_PORT` | `9099` | AudioSocket TCP port (matches `extensions.conf`) |
| `LLM_MODE` | `local` | `local` (Ollama) or `api` (OpenAI-compatible) |
| `OLLAMA_URL` | `http://host.docker.internal:11434/api/chat` | Host Ollama chat endpoint |
| `OLLAMA_MODEL` | `qwen2.5:3b` | Ollama model tag |
| `LLM_API_URL` | `https://api.openai.com/v1/chat/completions` | External LLM API endpoint |
| `LLM_API_KEY` | *(empty)* | API key when `LLM_MODE=api` |
| `LLM_API_MODEL` | `gpt-4o-mini` | Model name when `LLM_MODE=api` |
| `PIPER_MODEL_PATH` | `/app/models/en_US-lessac-medium.onnx` | Mounted Piper `.onnx` model path |
| `PIPER_CONFIG_PATH` | `/app/models/en_US-lessac-medium.onnx.json` | Mounted Piper `.onnx.json` config path |
| `SUMMARY_WEBHOOK_URL` | *(empty)* | Remote n8n / backend webhook URL |
| `SUMMARY_WEBHOOK_KEY` | *(empty)* | Optional `X-API-Key` header for webhook |

---

## Troubleshooting

- **`permission denied while trying to connect to the docker API`** (WSL2):
  ```bash
  sudo usermod -aG docker $USER
  newgrp docker
  ```
- **`ports are not available: UDP 0.0.0.0:5060`**:
  Stop any host Asterisk instance (`sudo systemctl stop asterisk`), then run `docker compose down && docker compose up`.
- **Optional Asterisk module errors on startup** (`dundi`, `unistim`, `cel_radius`, `cdr_pgsql`, etc.):
  Safe to ignore as long as the log ends with **`Asterisk Ready.`**.