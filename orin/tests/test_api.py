import io
import json
import re
import subprocess
import wave

import numpy as np
import pytest

JFK_TEXT = "and so my fellow americans ask not what your country can do for you ask what you can do for your country"
SENTENCE = "Good morning. Cogy Speech is running on the Jetson, and this sentence should come back as clear British English."


def normalise(text: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9' ]+", " ", text.lower()).split())


from speech import config

# The same full ffmpeg the service uses (the Jetson system ffmpeg has no MP3).
FFMPEG = config.load().ffmpeg_path


def ffmpeg_convert(src, dst, *args):
    subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-i", str(src), *args, str(dst)], check=True)


def input_format(data: bytes) -> str:
    """Container ffmpeg detects for the data, e.g. 'mp3' or 'wav'."""
    out = subprocess.run([FFMPEG, "-hide_banner", "-i", "pipe:0"], input=data, capture_output=True)
    m = re.search(r"Input #0, ([^,]+),", out.stderr.decode(errors="replace"))
    return m.group(1) if m else ""


def decode_pcm(data: bytes) -> np.ndarray:
    out = subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-i", "pipe:0", "-f", "s16le", "-ac", "1",
                          "-ar", "16000", "pipe:1"], input=data, capture_output=True, check=True)
    return np.frombuffer(out.stdout, dtype="<i2").astype(np.float32) / 32768


def assert_playable_speech(data: bytes, min_seconds: float = 1.0):
    """Decodes cleanly, long enough, and not silence."""
    pcm = decode_pcm(data)
    assert len(pcm) / 16000 >= min_seconds, "audio is too short"
    rms = float(np.sqrt(np.mean(pcm ** 2)))
    assert rms > 0.01, f"audio is near silent (rms={rms:.4f})"


# --- discovery ----------------------------------------------------------------

def test_health(client):
    r = client.get("/health")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "ok"
    assert body["stt"]["ok"] and body["tts"]["ok"]
    assert body["memory"]["total_mb"] > 0


def test_models_lists_stt_and_voices(client, cfg):
    body = client.get("/v1/models").json()
    ids = {m["id"]: m for m in body["data"]}
    assert cfg.whisper_model_name in ids and ids[cfg.whisper_model_name]["type"] == "stt"
    assert body["voices"] == cfg.voices
    assert body["default_voice"] == cfg.tts_default_voice
    listed = [v["id"] for m in body["data"] if m["type"] == "tts" for v in m["voices"]]
    assert sorted(listed) == sorted(cfg.voices)
    assert all(v["loaded"] for m in body["data"] if m["type"] == "tts" for v in m["voices"])


# --- speech to text -------------------------------------------------------------

def test_known_wav_transcribes_to_expected_text(client, jfk_wav):
    with jfk_wav.open("rb") as fh:
        r = client.post("/v1/audio/transcriptions", files={"file": ("jfk.wav", fh, "audio/wav")}, data={"model": "whisper-1"})
    assert r.status_code == 200, r.text
    assert normalise(r.json()["text"]) == JFK_TEXT


@pytest.mark.parametrize("ext,args", [
    ("mp3", ["-c:a", "libmp3lame", "-b:a", "64k"]),
    ("ogg", ["-c:a", "libopus", "-b:a", "32k"]),
    ("webm", ["-c:a", "libopus", "-b:a", "32k"]),
])
def test_compressed_formats_transcribe(client, jfk_wav, tmp_path, ext, args):
    path = tmp_path / f"jfk.{ext}"
    ffmpeg_convert(jfk_wav, path, *args)
    with path.open("rb") as fh:
        r = client.post("/v1/audio/transcriptions", files={"file": (path.name, fh)}, data={"model": "whisper-1"})
    assert r.status_code == 200, r.text
    assert normalise(r.json()["text"]) == JFK_TEXT


def test_text_response_format(client, jfk_wav):
    with jfk_wav.open("rb") as fh:
        r = client.post("/v1/audio/transcriptions", files={"file": ("jfk.wav", fh)},
                        data={"model": "whisper-1", "response_format": "text"})
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/plain")
    assert normalise(r.text) == JFK_TEXT


def test_non_audio_upload_is_refused(client):
    r = client.post("/v1/audio/transcriptions", files={"file": ("notes.txt", b"this is not audio")}, data={"model": "whisper-1"})
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "invalid_file"


def test_missing_file_is_refused(client):
    r = client.post("/v1/audio/transcriptions", data={"model": "whisper-1"})
    assert r.status_code == 422


# --- text to speech ---------------------------------------------------------------

def test_speech_returns_playable_wav(client):
    r = client.post("/v1/audio/speech", json={"model": "tts-1", "input": SENTENCE, "voice": "alloy"})
    assert r.status_code == 200, r.text
    assert r.headers["content-type"] == "audio/wav"
    with wave.open(io.BytesIO(r.content)) as w:
        assert w.getnchannels() == 1 and w.getsampwidth() == 2
        assert w.getnframes() / w.getframerate() > 3
    assert_playable_speech(r.content, 3)


def test_speech_mp3(client):
    r = client.post("/v1/audio/speech", json={"model": "tts-1", "input": SENTENCE, "voice": "", "response_format": "mp3"})
    assert r.status_code == 200, r.text
    assert r.headers["content-type"] == "audio/mpeg"
    assert input_format(r.content) == "mp3"
    assert_playable_speech(r.content, 3)


def test_every_voice_speaks(client, cfg):
    for voice in cfg.voices:
        r = client.post("/v1/audio/speech", json={"model": "tts-1", "input": "Hello from Cogy Speech.", "voice": voice})
        assert r.status_code == 200, f"{voice}: {r.text}"
        assert r.headers["x-voice"] == voice
        assert_playable_speech(r.content, 0.5)


def test_speech_round_trip(client):
    """What the default voice says, whisper should hear."""
    r = client.post("/v1/audio/speech", json={"model": "tts-1", "input": SENTENCE})
    assert r.status_code == 200
    t = client.post("/v1/audio/transcriptions", files={"file": ("tts.wav", r.content)}, data={"model": "whisper-1"})
    heard = set(normalise(t.json()["text"]).split())
    said = set(normalise(SENTENCE).split())
    assert len(heard & said) / len(said) > 0.8, t.json()["text"]


def test_unknown_voice_is_refused(client):
    r = client.post("/v1/audio/speech", json={"model": "tts-1", "input": "hi", "voice": "no-such-voice"})
    assert r.status_code == 400
    assert r.json()["error"]["param"] == "voice"


def test_empty_input_is_refused(client):
    r = client.post("/v1/audio/speech", json={"model": "tts-1", "input": "   "})
    assert r.status_code == 400


# --- upload limits -------------------------------------------------------------------

def oversized(cfg) -> bytes:
    return b"\0" * (cfg.max_upload_bytes + 1024 * 1024 + 1)


def assert_too_large(r):
    assert r.status_code == 413, r.text[:200]
    assert r.json()["error"]["code"] == "request_too_large"


def test_oversized_transcription_upload_is_refused(client, cfg):
    r = client.post("/v1/audio/transcriptions", files={"file": ("big.wav", oversized(cfg), "audio/wav")}, data={"model": "whisper-1"})
    assert_too_large(r)


def test_file_just_over_limit_is_refused(client, cfg):
    """Over 25 MB of file, but within the multipart allowance: caught after upload."""
    r = client.post("/v1/audio/transcriptions",
                    files={"file": ("big.wav", b"\0" * (cfg.max_upload_bytes + 1), "audio/wav")}, data={"model": "whisper-1"})
    assert_too_large(r)


def test_oversized_chunked_upload_is_refused(client, cfg):
    """No Content-Length: a valid multipart stream that just keeps going."""
    boundary = "cogyspeechboundary"
    chunk = b"\0" * (1024 * 1024)

    def body():
        yield (f"--{boundary}\r\nContent-Disposition: form-data; name=\"model\"\r\n\r\nwhisper-1\r\n"
               f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"big.wav\"\r\n"
               f"Content-Type: audio/wav\r\n\r\n").encode()
        for _ in range(cfg.max_upload_mb + 3):
            yield chunk
        yield f"\r\n--{boundary}--\r\n".encode()

    r = client.post("/v1/audio/transcriptions", content=body(),
                    headers={"content-type": f"multipart/form-data; boundary={boundary}"})
    assert_too_large(r)


def test_oversized_speech_request_is_refused(client, cfg):
    payload = json.dumps({"model": "tts-1", "voice": "", "input": "a" * (cfg.max_upload_bytes + 2 * 1024 * 1024)})
    r = client.post("/v1/audio/speech", content=payload, headers={"content-type": "application/json"})
    assert_too_large(r)


def test_long_speech_input_is_refused(client, cfg):
    r = client.post("/v1/audio/speech", json={"model": "tts-1", "input": "word " * cfg.max_input_chars})
    assert r.status_code == 400
    assert r.json()["error"]["param"] == "input"


def test_service_still_healthy_after_refusals(client):
    assert client.get("/health").json()["status"] == "ok"
