"""Unit tests for the Cogy Speech API, against simulated backends.

whisper-server and the TTS service are replaced by an httpx mock transport,
and ffmpeg by a stub, so these run on any machine with the packages in
requirements.txt, with no GPU, models or ffmpeg:

    cd orin
    python -m unittest discover -s speech -t .
"""

import json
import os
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

SETTINGS = """
COGY_BIND_HOST=100.101.102.103
COGY_PORT=8820
COGY_ALLOWED_IPS="100.64.0.0/10"
COGY_PREFIX=/opt/cogy-speech
COGY_MAX_UPLOAD_MB=1
COGY_MAX_INPUT_CHARS=50
COGY_FFMPEG=ffmpeg
WHISPER_PORT=8821
WHISPER_MODEL=/opt/cogy-speech/models/whisper/ggml-test.bin
WHISPER_MODEL_NAME=whisper-test
WHISPER_LANGUAGE=en
TTS_PORT=8822
PIPER_VOICES="en_GB-jenny_dioco-medium en_GB-alan-medium"
TTS_DEFAULT_VOICE=en_GB-jenny_dioco-medium
KOKORO_ENABLED=1
KOKORO_VOICES="bf_emma bm_george"
"""

# Only this file's settings: no COGY_*, WHISPER_*, ... from the environment.
for key in [k for k in os.environ if k.startswith(("COGY_", "WHISPER_", "TTS_", "PIPER_", "KOKORO_"))]:
    del os.environ[key]
_settings = tempfile.NamedTemporaryFile("w", suffix=".env", delete=False)
_settings.write(SETTINGS)
_settings.close()
os.environ["COGY_CONFIG"] = _settings.name

import httpx  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from speech import api, config  # noqa: E402

WAV = b"RIFF....WAVEfmt fake audio"
ALLOWED = ("100.101.102.104", 40000)
OUTSIDE = ("192.168.1.20", 40000)


class Backends:
    """Simulated whisper-server and TTS service, with switches for failures."""

    def __init__(self):
        self.stt_down = False
        self.stt_status = 200
        self.tts_status = 200
        self.tts_healthy = True
        self.stt_reply = {"text": "  And so my fellow Americans.  "}
        self.stt_requests = []
        self.tts_requests = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        cfg = api.cfg
        url = str(request.url)
        if url.startswith(cfg.whisper_url):
            if self.stt_down:
                raise httpx.ConnectError("connection refused", request=request)
            if request.url.path == "/health":
                return httpx.Response(200, json={"status": "ok"})
            self.stt_requests.append(request.read())
            if self.stt_status != 200:
                return httpx.Response(self.stt_status, text="model failed")
            fmt = b'name="response_format"\r\n\r\n'
            body = self.stt_requests[-1]
            response_format = body.split(fmt, 1)[1].split(b"\r\n", 1)[0].decode() if fmt in body else "json"
            if response_format in ("srt", "vtt", "text"):
                return httpx.Response(200, text="1\n00:00:00,000 --> 00:00:02,000\nAnd so\n")
            return httpx.Response(200, json=self.stt_reply)
        if url.startswith(cfg.tts_url):
            if request.url.path == "/health":
                return httpx.Response(200 if self.tts_healthy else 503, json={"status": "ok"})
            if request.url.path == "/voices":
                return httpx.Response(200, json={"voices": [{"id": v} for v in cfg.voices]})
            self.tts_requests.append(json.loads(request.read()))
            if self.tts_status != 200:
                return httpx.Response(self.tts_status, text="voice failed")
            return httpx.Response(200, content=WAV, headers={"content-type": "audio/wav"})
        return httpx.Response(404)


async def fake_ffmpeg(args, stdin=None):
    """Decoding writes a WAV to the last argument, unless the input is not
    audio; encoding returns a marker."""
    if stdin is not None:
        return b"ENCODED:" + stdin[:4]
    src = args[args.index("-i") + 1]
    with open(src, "rb") as f:
        if f.read(8) == b"NOTAUDIO":
            raise RuntimeError("Invalid data found when processing input")
    with open(args[-1], "wb") as f:
        f.write(WAV)
    return b""


class APITest(unittest.TestCase):
    def setUp(self):
        self.backends = Backends()
        patches = [
            mock.patch.object(api, "ffmpeg", fake_ffmpeg),
            mock.patch.object(api.system, "snapshot", lambda: {"memory": {"total_mb": 7620}}),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.client = self.connect(ALLOWED)

    def connect(self, address):
        client = TestClient(api.app, client=address)
        client.__enter__()
        self.addCleanup(client.__exit__, None, None, None)
        # The app makes its backend client at startup; replace it.
        api.client = httpx.AsyncClient(transport=httpx.MockTransport(self.backends))
        return client

    def transcribe(self, data=WAV, **fields):
        return self.client.post("/v1/audio/transcriptions", files={"file": ("clip.wav", data, "audio/wav")},
                                data={"model": "whisper-1", **fields})

    def speak(self, **body):
        return self.client.post("/v1/audio/speech", json={"model": "tts-1", "input": "Hello.", **body})

    def assertError(self, r, status, code=None, param=None):
        self.assertEqual(r.status_code, status, r.text)
        error = r.json()["error"]
        if code:
            self.assertEqual(error["code"], code)
        if param:
            self.assertEqual(error["param"], param)


class Config(unittest.TestCase):
    def test_voices_default_first_and_kokoro_prefixed(self):
        cfg = config.load()
        self.assertEqual(cfg.voices, ["en_GB-jenny_dioco-medium", "en_GB-alan-medium", "kokoro-bf_emma", "kokoro-bm_george"])
        self.assertEqual(cfg.max_upload_bytes, 1024 * 1024)
        self.assertEqual(cfg.api_url, "http://100.101.102.103:8820")
        self.assertEqual(cfg.allowed_ips, ["100.64.0.0/10"])


class Access(APITest):
    def test_caller_on_the_private_network_is_served(self):
        self.assertEqual(self.client.get("/v1/models").status_code, 200)

    def test_caller_outside_the_allowed_list_is_refused(self):
        r = self.connect(OUTSIDE).get("/v1/models")
        self.assertError(r, 403, "forbidden")

    def test_permits(self):
        middleware = api.AllowListMiddleware(None, {"100.64.0.0/10", "10.0.0.7"})
        self.assertTrue(middleware.permits("100.127.255.254"))
        self.assertTrue(middleware.permits("10.0.0.7"))
        self.assertFalse(middleware.permits("10.0.0.8"))
        self.assertFalse(middleware.permits("not-an-address"))


class Transcriptions(APITest):
    def test_json(self):
        r = self.transcribe()
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json(), {"text": "And so my fellow Americans."})
        sent = self.backends.stt_requests[-1]
        self.assertIn(b'name="language"\r\n\r\nen', sent)
        self.assertIn(b'name="response_format"\r\n\r\njson', sent)

    def test_language_from_the_request(self):
        self.transcribe(language="fr")
        self.assertIn(b'name="language"\r\n\r\nfr', self.backends.stt_requests[-1])

    def test_verbose_json_keeps_whisper_fields(self):
        self.backends.stt_reply = {"text": " Hi ", "segments": [{"id": 0}]}
        r = self.transcribe(response_format="verbose_json")
        self.assertEqual(r.json(), {"text": "Hi", "segments": [{"id": 0}]})

    def test_text_and_subtitles(self):
        r = self.transcribe(response_format="srt")
        self.assertTrue(r.headers["content-type"].startswith("text/plain"))
        self.assertIn("-->", r.text)

    def test_unknown_response_format_is_refused(self):
        self.assertError(self.transcribe(response_format="xml"), 400, "invalid_value", "response_format")

    def test_non_audio_is_refused(self):
        self.assertError(self.transcribe(b"NOTAUDIO this is text"), 400, "invalid_file", "file")

    def test_empty_file_is_refused(self):
        self.assertError(self.transcribe(b""), 400, "invalid_file", "file")

    def test_missing_file_is_refused(self):
        r = self.client.post("/v1/audio/transcriptions", data={"model": "whisper-1"})
        self.assertEqual(r.status_code, 422)

    def test_backend_down(self):
        self.backends.stt_down = True
        self.assertError(self.transcribe(), 503, "backend_unavailable")

    def test_backend_error(self):
        self.backends.stt_status = 500
        self.assertError(self.transcribe(), 502, "backend_error")


class UploadLimits(APITest):
    def test_file_over_the_limit_is_refused(self):
        self.assertError(self.transcribe(b"\0" * (1024 * 1024 + 1)), 413, "request_too_large")

    def test_body_over_the_limit_is_refused(self):
        self.assertError(self.transcribe(b"\0" * (3 * 1024 * 1024)), 413, "request_too_large")

    def test_speech_body_over_the_limit_is_refused(self):
        r = self.client.post("/v1/audio/speech", content=b"x" * (3 * 1024 * 1024),
                             headers={"content-type": "application/json"})
        self.assertError(r, 413, "request_too_large")

    def test_still_serving_after_a_refusal(self):
        self.transcribe(b"\0" * (3 * 1024 * 1024))
        self.assertEqual(self.transcribe().status_code, 200)


class Speech(APITest):
    def test_openai_voice_gives_the_default_voice(self):
        r = self.speak(voice="alloy")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.headers["x-voice"], "en_GB-jenny_dioco-medium")
        self.assertEqual(r.headers["content-type"], "audio/wav")
        self.assertEqual(r.content, WAV)
        self.assertEqual(self.backends.tts_requests[-1], {"voice": "en_GB-jenny_dioco-medium", "input": "Hello.", "speed": 1.0})

    def test_voice_by_id(self):
        self.assertEqual(self.speak(voice="en_GB-alan-medium").headers["x-voice"], "en_GB-alan-medium")
        self.assertEqual(self.speak(voice="kokoro-bm_george").headers["x-voice"], "kokoro-bm_george")

    def test_kokoro_voice_by_bare_name(self):
        self.assertEqual(self.speak(voice="bf_emma").headers["x-voice"], "kokoro-bf_emma")

    def test_kokoro_model_without_a_voice(self):
        self.assertEqual(self.speak(model="kokoro").headers["x-voice"], "kokoro-bf_emma")

    def test_encoded_formats(self):
        r = self.speak(response_format="mp3")
        self.assertEqual(r.headers["content-type"], "audio/mpeg")
        self.assertEqual(r.content, b"ENCODED:RIFF")

    def test_bad_requests_are_refused(self):
        self.assertError(self.speak(voice="no-such-voice"), 400, "invalid_value", "voice")
        self.assertError(self.speak(input="   "), 400, "invalid_value", "input")
        self.assertError(self.speak(input="word " * 20), 400, "invalid_value", "input")
        self.assertError(self.speak(response_format="wma"), 400, "invalid_value", "response_format")

    def test_speed_out_of_range_is_refused(self):
        self.assertEqual(self.speak(speed=9).status_code, 422)

    def test_backend_error(self):
        self.backends.tts_status = 500
        self.assertError(self.speak(), 502, "backend_error")


class Discovery(APITest):
    def test_models(self):
        body = self.client.get("/v1/models").json()
        ids = {m["id"]: m for m in body["data"]}
        self.assertEqual(ids["whisper-test"]["type"], "stt")
        self.assertIn("whisper-1", ids["whisper-test"]["aliases"])
        self.assertEqual([v["id"] for v in ids["piper"]["voices"]], ["en_GB-jenny_dioco-medium", "en_GB-alan-medium"])
        self.assertEqual([v["id"] for v in ids["kokoro"]["voices"]], ["kokoro-bf_emma", "kokoro-bm_george"])
        self.assertTrue(all(v["loaded"] for m in body["data"] if m["type"] == "tts" for v in m["voices"]))
        self.assertEqual(body["default_voice"], "en_GB-jenny_dioco-medium")

    def test_health_ok(self):
        r = self.client.get("/health")
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual(body["status"], "ok")
        self.assertEqual(body["stt"], {"ok": True, "model": "whisper-test"})
        self.assertEqual(body["memory"]["total_mb"], 7620)

    def test_health_degraded(self):
        self.backends.tts_healthy = False
        r = self.client.get("/health")
        self.assertEqual(r.status_code, 503)
        self.assertEqual(r.json()["status"], "degraded")
        self.assertFalse(r.json()["tts"]["ok"])


if __name__ == "__main__":
    unittest.main()
