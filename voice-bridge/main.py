import os
import json
import socket
import struct
import threading
import time
import requests
import numpy as np
from scipy.signal import resample_poly
from faster_whisper import WhisperModel
from dotenv import load_dotenv
from piper.voice import PiperVoice

load_dotenv()

PIPER_MODEL_PATH = os.getenv("PIPER_MODEL_PATH", "/app/models/en_US-lessac-medium.onnx")
PIPER_CONFIG_PATH = os.getenv("PIPER_CONFIG_PATH", "/app/models/en_US-lessac-medium.onnx.json")

print("Loading Piper TTS voice model...")
piper_voice = PiperVoice.load(PIPER_MODEL_PATH, config_path=PIPER_CONFIG_PATH)
print(f"Piper TTS ready (native sample rate: {piper_voice.config.sample_rate} Hz).")

HOST = os.getenv("AUDIOSOCKET_HOST", "0.0.0.0")
PORT = int(os.getenv("AUDIOSOCKET_PORT", "9099"))

LLM_MODE = os.getenv("LLM_MODE", "local")
OLLAMA_URL = os.getenv("OLLAMA_URL", "http://host.docker.internal:11434/api/chat")
OLLAMA_MODEL = os.getenv("OLLAMA_MODEL", "qwen2.5:3b")

API_BASE_URL = os.getenv("LLM_API_URL", "https://api.openai.com/v1/chat/completions")
API_KEY = os.getenv("LLM_API_KEY", "")
API_MODEL = os.getenv("LLM_API_MODEL", "gpt-4o-mini")

SUMMARY_WEBHOOK_URL = os.getenv("SUMMARY_WEBHOOK_URL", "")
SUMMARY_WEBHOOK_KEY = os.getenv("SUMMARY_WEBHOOK_KEY", "")

SYSTEM_PROMPT = (
    "You are a concise voice triage assistant. Always respond with valid JSON containing: "
    '{"urgency_level": "LOW|MODERATE|CRITICAL", "is_emergency": false, '
    '"triage_category": "General", "spoken_response": "1-2 short sentences", '
    '"clinical_summary": "short technical summary"}.'
)

print("Loading Faster-Whisper (base, int8, CPU)...")
whisper_model = WhisperModel("base", device="cpu", compute_type="int8")
print("Whisper ready.")


def pcm_8k_to_16k_float32(raw_pcm: bytes) -> np.ndarray:
    audio_i16 = np.frombuffer(raw_pcm, dtype=np.int16)
    audio_f32 = audio_i16.astype(np.float32) / 32768.0
    return resample_poly(audio_f32, up=2, down=1).astype(np.float32)


def pcm_to_8k_int16(raw_pcm: bytes, src_rate: int) -> bytes:
    """Resample Piper output (e.g. 22050 Hz) down to 8 kHz 16-bit mono PCM for Asterisk."""
    if src_rate == 8000:
        return raw_pcm
    audio_i16 = np.frombuffer(raw_pcm, dtype=np.int16)
    audio_f32 = audio_i16.astype(np.float32) / 32768.0
    gcd = int(np.gcd(src_rate, 8000))
    resampled = resample_poly(audio_f32, up=8000 // gcd, down=src_rate // gcd)
    return np.clip(resampled * 32767.0, -32768, 32767).astype(np.int16).tobytes()


def speak_via_audiosocket(conn: socket.socket, text: str):
    """Synthesize text with Piper TTS and stream 320-byte (20 ms) 0x10 frames back to Asterisk."""
    if not text:
        return
    try:
        raw_pcm = b"".join(piper_voice.synthesize_stream_raw(text))
        pcm_8k = pcm_to_8k_int16(raw_pcm, piper_voice.config.sample_rate)

        chunk_size = 320  # 20 ms of 8 kHz 16-bit mono PCM
        for i in range(0, len(pcm_8k), chunk_size):
            chunk = pcm_8k[i : i + chunk_size]
            if len(chunk) < chunk_size:
                chunk += b"\x00" * (chunk_size - len(chunk))
            header = struct.pack("!BH", 0x10, len(chunk))
            conn.sendall(header + chunk)
            time.sleep(0.018)  # Pace near real-time 20 ms frames
        print(f"[TTS] Sent {len(pcm_8k)} bytes (8 kHz PCM) back to Asterisk.")
    except Exception as exc:
        print(f"[TTS Error] {exc}")


def call_llm(transcript: str) -> dict:
    try:
        if LLM_MODE == "api" and API_KEY:
            resp = requests.post(
                API_BASE_URL,
                headers={"Authorization": f"Bearer {API_KEY}", "Content-Type": "application/json"},
                json={
                    "model": API_MODEL,
                    "messages": [
                        {"role": "system", "content": SYSTEM_PROMPT},
                        {"role": "user", "content": transcript},
                    ],
                    "response_format": {"type": "json_object"},
                },
                timeout=15,
            )
            content = resp.json()["choices"][0]["message"]["content"]
        else:
            resp = requests.post(
                OLLAMA_URL,
                json={
                    "model": OLLAMA_MODEL,
                    "messages": [
                        {"role": "system", "content": SYSTEM_PROMPT},
                        {"role": "user", "content": transcript},
                    ],
                    "format": "json",
                    "stream": False,
                },
                timeout=20,
            )
            content = resp.json()["message"]["content"]
        return json.loads(content)
    except Exception as exc:
        print(f"[LLM Error] {exc}")
        return {
            "urgency_level": "MODERATE",
            "is_emergency": False,
            "triage_category": "General",
            "spoken_response": "I heard you, please hold while we log your details.",
            "clinical_summary": f"Fallback summary. Raw transcript: {transcript}",
        }


def post_summary_async(payload: dict):
    if not SUMMARY_WEBHOOK_URL:
        print("[Webhook] SUMMARY_WEBHOOK_URL not set; skipping POST.")
        return

    def _send():
        headers = {"Content-Type": "application/json"}
        if SUMMARY_WEBHOOK_KEY:
            headers["X-API-Key"] = SUMMARY_WEBHOOK_KEY
        try:
            r = requests.post(SUMMARY_WEBHOOK_URL, json=payload, headers=headers, timeout=10)
            print(f"[Webhook] POST {SUMMARY_WEBHOOK_URL} -> {r.status_code}")
        except Exception as exc:
            print(f"[Webhook Error] {exc}")

    threading.Thread(target=_send, daemon=True).start()


def handle_call(conn: socket.socket, addr):
    print(f"Call connected from {addr}")
    audio_buffer = bytearray()
    full_transcript = []

    with conn:
        while True:
            header = conn.recv(3)
            if len(header) < 3:
                break
            msg_type = header[0]
            length = struct.unpack("!H", header[1:3])[0]
            payload = b""
            while len(payload) < length:
                chunk = conn.recv(length - len(payload))
                if not chunk:
                    break
                payload += chunk

            if msg_type == 0x10:
                audio_buffer.extend(payload)
                if len(audio_buffer) >= 48000:
                    audio_16k = pcm_8k_to_16k_float32(bytes(audio_buffer))
                    audio_buffer.clear()
                    segments, _ = whisper_model.transcribe(audio_16k, beam_size=1, vad_filter=True)
                    text = " ".join(s.text.strip() for s in segments).strip()
                    if text:
                        print(f"[STT] {text}")
                        full_transcript.append(text)
                        turn_result = call_llm(text)
                        spoken = turn_result.get("spoken_response", "")
                        if spoken:
                            speak_via_audiosocket(conn, spoken)
                        if turn_result.get("is_emergency"):
                            turn_result["transcript"] = " ".join(full_transcript)
                            post_summary_async(turn_result)
            elif msg_type == 0x00:
                break

    if audio_buffer:
        audio_16k = pcm_8k_to_16k_float32(bytes(audio_buffer))
        segments, _ = whisper_model.transcribe(audio_16k, beam_size=1, vad_filter=True)
        text = " ".join(s.text.strip() for s in segments).strip()
        if text:
            full_transcript.append(text)

    transcript = " ".join(full_transcript).strip()
    if transcript:
        result = call_llm(transcript)
        result["transcript"] = transcript
        print(f"[Final Summary JSON] {json.dumps(result, indent=2)}")
        post_summary_async(result)
    print(f"Call ended from {addr}")


def main():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind((HOST, PORT))
        s.listen(10)
        print(f"AudioSocket server listening on {HOST}:{PORT}...")
        while True:
            conn, addr = s.accept()
            threading.Thread(target=handle_call, args=(conn, addr), daemon=True).start()


if __name__ == "__main__":
    main()