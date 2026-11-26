"""Public, OpenAI-compatible speech API.

  POST /v1/audio/transcriptions   multipart "file", "model" -> {"text": ...}
  POST /v1/audio/speech           {"model","input","voice"} -> audio (wav default)
  GET  /v1/models                 STT model and TTS voices
  GET  /health                    backend state, memory, GPU, power

It is the only Cogy Speech process on the network; whisper-server and the TTS
service listen on 127.0.0.1 and are reached from here.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import shutil
import tempfile
import time
from pathlib import Path
from typing import Optional

import httpx
from fastapi import FastAPI, File, Form, Request, UploadFile
from fastapi.responses import JSONResponse, PlainTextResponse, Response
from pydantic import BaseModel, Field
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import __version__, config, system

log = logging.getLogger("cogy-speech.api")

cfg = config.load()

# OpenAI voice names map to the default voice so stock clients just work.
OPENAI_VOICES = {"alloy", "ash", "ballad", "coral", "echo", "fable", "nova", "onyx", "sage", "shimmer", "verse"}
STT_ALIASES = {"whisper-1", "gpt-4o-transcribe", "gpt-4o-mini-transcribe"}

AUDIO_FORMATS = {
    # format: (ffmpeg args, media type)
    "wav": (None, "audio/wav"),
    "mp3": (["-f", "mp3", "-c:a", "libmp3lame", "-b:a", "128k"], "audio/mpeg"),
    "flac": (["-f", "flac"], "audio/flac"),
    "opus": (["-f", "ogg", "-c:a", "libopus", "-b:a", "48k"], "audio/ogg"),
    "aac": (["-f", "adts", "-c:a", "aac", "-b:a", "128k"], "audio/aac"),
    "pcm": (["-f", "s16le", "-c:a", "pcm_s16le"], "audio/pcm"),
}

# Multipart framing and form fields on top of the file itself.
FORM_OVERHEAD = 1024 * 1024
# Oversized bodies up to this size are read and discarded so the client gets
# a clean 413 instead of a reset connection; beyond it the socket is dropped.
DRAIN_LIMIT = 256 * 1024 * 1024


def error(status: int, message: str, code: str, param: str | None = None) -> JSONResponse:
    body = {"error": {"message": message, "type": "invalid_request_error", "param": param, "code": code}}
    return JSONResponse(body, status_code=status)


class APIError(Exception):
    def __init__(self, status: int, message: str, code: str, param: str | None = None):
        self.status, self.message, self.code, self.param = status, message, code, param


def too_large() -> APIError:
    return APIError(413, f"Request is larger than the {cfg.max_upload_mb} MB limit.", "request_too_large")


class BodyLimitMiddleware:
    """Refuses request bodies over the upload limit before they are buffered."""

    def __init__(self, app, limit: int):
        self.app, self.limit = app, limit

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] not in ("POST", "PUT", "PATCH"):
            return await self.app(scope, receive, send)

        headers = dict(scope["headers"])
        declared = headers.get(b"content-length")
        if declared is not None and declared.isdigit() and int(declared) > self.limit:
            if int(declared) <= DRAIN_LIMIT:
                await self._drain(receive)
            return await self._reject(scope, receive, send)

        received = 0
        exceeded = False
        body_done = False

        async def limited_receive():
            nonlocal received, exceeded, body_done
            message = await receive()
            if message["type"] == "http.request":
                body_done = not message.get("more_body", False)
                received += len(message.get("body", b""))
                if received > self.limit:
                    exceeded = True
                    raise _BodyTooLarge()
            return message

        async def guarded_send(message):
            # Once the limit is hit, whatever the app answers (FastAPI turns
            # the read error into a 400) is replaced by our 413.
            if not exceeded:
                await send(message)

        try:
            await self.app(scope, limited_receive, guarded_send)
        except Exception:
            if not exceeded:
                raise
        if exceeded:
            # Calling receive() after the last body chunk would wait for a
            # disconnect, so only drain what is still to come.
            if not body_done and received <= DRAIN_LIMIT:
                await self._drain(receive)
            await self._reject(scope, receive, send)

    async def _drain(self, receive):
        total = 0
        while total <= DRAIN_LIMIT:
            message = await receive()
            if message["type"] != "http.request":
                return
            total += len(message.get("body", b""))
            if not message.get("more_body"):
                return

    async def _reject(self, scope, receive, send):
        e = too_large()
        await error(e.status, e.message, e.code)(scope, receive, send)


class _BodyTooLarge(Exception):
    pass


class AllowListMiddleware:
    """Only COGY_ALLOWED_IPS (and this machine itself) may use the API. Each
    entry is an address or a network: 100.64.0.0/10 is all of Cogy Server's
    private network.

    The firewall (firewall.nft) restricts the port to the same list; the
    check is repeated here so the API never relies on it alone.
    """

    def __init__(self, app, allowed: set[str]):
        self.app = app
        self.allowed = [ipaddress.ip_network(entry, strict=False) for entry in allowed]

    def permits(self, client: str) -> bool:
        try:
            address = ipaddress.ip_address(client)
        except ValueError:
            return False
        return any(address in network for network in self.allowed)

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and self.allowed:
            client = (scope.get("client") or ("", 0))[0]
            if not self.permits(client):
                log.warning("refused %s %s from %s", scope["method"], scope["path"], client)
                return await error(403, "This address may not use Cogy Speech.", "forbidden")(scope, receive, send)
        return await self.app(scope, receive, send)


app = FastAPI(title="Cogy Speech", version=__version__)
app.add_middleware(BodyLimitMiddleware, limit=cfg.max_upload_bytes + FORM_OVERHEAD)
# Added last so it runs first: refuse unknown callers before reading anything.
app.add_middleware(AllowListMiddleware,
                   allowed=set(cfg.allowed_ips) | {cfg.bind_host, "127.0.0.1"} if cfg.allowed_ips else set())

client: httpx.AsyncClient


@app.on_event("startup")
async def startup() -> None:
    global client
    client = httpx.AsyncClient(timeout=httpx.Timeout(600.0, connect=5.0))


@app.on_event("shutdown")
async def shutdown() -> None:
    await client.aclose()


@app.exception_handler(APIError)
async def api_error_handler(_: Request, e: APIError) -> JSONResponse:
    return error(e.status, e.message, e.code, e.param)


@app.exception_handler(StarletteHTTPException)
async def http_error_handler(_: Request, e: StarletteHTTPException) -> JSONResponse:
    return error(e.status_code, str(e.detail), "error")


async def ffmpeg(args: list[str], stdin: bytes | None = None) -> bytes:
    proc = await asyncio.create_subprocess_exec(
        cfg.ffmpeg_path, "-hide_banner", "-loglevel", "error", "-nostdin", *args,
        stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    out, err = await proc.communicate(stdin)
    if proc.returncode != 0:
        raise RuntimeError(err.decode(errors="replace").strip()[-500:])
    return out


# --- speech to text -----------------------------------------------------------

@app.post("/v1/audio/transcriptions")
async def transcriptions(
    file: UploadFile = File(...),
    model: str = Form("whisper-1"),
    language: Optional[str] = Form(None),
    prompt: Optional[str] = Form(None),
    response_format: str = Form("json"),
    temperature: float = Form(0.0),
):
    if response_format not in ("json", "text", "verbose_json", "srt", "vtt"):
        raise APIError(400, f"Unsupported response_format {response_format!r}.", "invalid_value", "response_format")

    with tempfile.TemporaryDirectory(prefix="cogy-speech-") as tmp:
        src = Path(tmp) / "upload"
        with src.open("wb") as out:
            await asyncio.to_thread(shutil.copyfileobj, file.file, out)
        size = src.stat().st_size
        if size > cfg.max_upload_bytes:
            raise too_large()
        if size == 0:
            raise APIError(400, "The uploaded file is empty.", "invalid_file", "file")

        wav = Path(tmp) / "audio.wav"
        try:
            await ffmpeg(["-i", str(src), "-vn", "-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le", "-f", "wav", str(wav)])
        except RuntimeError as e:
            log.warning("ffmpeg could not decode %r: %s", file.filename, e)
            raise APIError(400, "Could not decode the audio file (supported: wav, mp3, ogg, webm, flac, m4a, ...).",
                           "invalid_file", "file") from None

        whisper_format = "verbose_json" if response_format == "verbose_json" else (
            response_format if response_format in ("srt", "vtt", "text") else "json")
        data = {"response_format": whisper_format, "temperature": str(temperature)}
        data["language"] = language or cfg.whisper_language
        if prompt:
            data["prompt"] = prompt

        t = time.monotonic()
        try:
            with wav.open("rb") as fh:
                r = await client.post(f"{cfg.whisper_url}/inference", files={"file": ("audio.wav", fh, "audio/wav")}, data=data)
        except httpx.HTTPError as e:
            raise APIError(503, f"Speech to text backend unavailable: {e}", "backend_unavailable") from None
        elapsed = time.monotonic() - t
        if r.status_code != 200:
            raise APIError(502, f"Speech to text failed: {r.text[:300]}", "backend_error")

    headers = {"X-Processing-Seconds": f"{elapsed:.3f}"}
    if response_format in ("srt", "vtt"):
        return PlainTextResponse(r.text, headers=headers)
    try:
        result = r.json()
    except json.JSONDecodeError:
        result = {"text": r.text}
    text = (result.get("text") or "").strip()
    if response_format == "text":
        return PlainTextResponse(text + "\n", headers=headers)
    if response_format == "verbose_json":
        result["text"] = text
        return JSONResponse(result, headers=headers)
    return JSONResponse({"text": text}, headers=headers)


# --- text to speech -----------------------------------------------------------

class SpeechRequest(BaseModel):
    model: str = "tts-1"
    input: str
    voice: str = ""
    response_format: str = "wav"
    speed: float = Field(default=1.0, ge=0.25, le=4.0)


def resolve_voice(model: str, voice: str) -> str:
    voices = cfg.voices
    if voice in voices:
        return voice
    if f"kokoro-{voice}" in voices and (model == "kokoro" or voice not in cfg.piper_voices):
        return f"kokoro-{voice}"
    if not voice or voice.lower() in OPENAI_VOICES:
        if model == "kokoro" and cfg.kokoro_enabled and cfg.kokoro_voices:
            return f"kokoro-{cfg.kokoro_voices[0]}"
        return cfg.tts_default_voice
    raise APIError(400, f"Unknown voice {voice!r}. Available: {', '.join(voices)}.", "invalid_value", "voice")


@app.post("/v1/audio/speech")
async def speech(req: SpeechRequest):
    text = req.input.strip()
    if not text:
        raise APIError(400, "input is empty.", "invalid_value", "input")
    if len(text) > cfg.max_input_chars:
        raise APIError(400, f"input is longer than {cfg.max_input_chars} characters.", "invalid_value", "input")
    fmt = req.response_format.lower()
    if fmt not in AUDIO_FORMATS:
        raise APIError(400, f"Unsupported response_format {fmt!r}. Use one of: {', '.join(AUDIO_FORMATS)}.",
                       "invalid_value", "response_format")
    voice = resolve_voice(req.model, req.voice)

    t = time.monotonic()
    try:
        r = await client.post(f"{cfg.tts_url}/synthesize", json={"voice": voice, "input": text, "speed": req.speed})
    except httpx.HTTPError as e:
        raise APIError(503, f"Text to speech backend unavailable: {e}", "backend_unavailable") from None
    if r.status_code != 200:
        raise APIError(502, f"Text to speech failed: {r.text[:300]}", "backend_error")
    audio = r.content

    args, media_type = AUDIO_FORMATS[fmt]
    if args:
        try:
            audio = await ffmpeg(["-f", "wav", "-i", "pipe:0", *args, "pipe:1"], stdin=audio)
        except RuntimeError as e:
            raise APIError(500, f"Audio encoding failed: {e}", "encoding_error") from None
    elapsed = time.monotonic() - t
    return Response(audio, media_type=media_type, headers={"X-Voice": voice, "X-Processing-Seconds": f"{elapsed:.3f}"})


# --- discovery and health -----------------------------------------------------

async def tts_voices() -> list[dict]:
    try:
        r = await client.get(f"{cfg.tts_url}/voices", timeout=5)
        return r.json()["voices"]
    except (httpx.HTTPError, KeyError, ValueError):
        return []


@app.get("/v1/models")
async def models():
    loaded = {v["id"] for v in await tts_voices()}
    created = int(time.time())
    data = [{
        "id": cfg.whisper_model_name, "object": "model", "created": created, "owned_by": "cogy-speech",
        "type": "stt", "aliases": sorted(STT_ALIASES),
    }]
    engines: dict[str, list[dict]] = {}
    for v in cfg.voices:
        engine = "kokoro" if v.startswith("kokoro-") else "piper"
        engines.setdefault(engine, []).append({"id": v, "default": v == cfg.tts_default_voice, "loaded": v in loaded})
    for engine, voices in engines.items():
        data.append({"id": engine, "object": "model", "created": created, "owned_by": "cogy-speech",
                     "type": "tts", "voices": voices})
    return {"object": "list", "data": data, "voices": cfg.voices, "default_voice": cfg.tts_default_voice}


async def backend_ok(url: str) -> bool:
    try:
        r = await client.get(url, timeout=3)
        return r.status_code == 200
    except httpx.HTTPError:
        return False


@app.get("/health")
async def health():
    stt, tts = await asyncio.gather(backend_ok(f"{cfg.whisper_url}/health"), backend_ok(f"{cfg.tts_url}/health"))
    ok = stt and tts
    body = {
        "status": "ok" if ok else "degraded",
        "version": __version__,
        "stt": {"ok": stt, "model": cfg.whisper_model_name},
        "tts": {"ok": tts, "voices": cfg.voices, "default_voice": cfg.tts_default_voice},
        **await asyncio.to_thread(system.snapshot),
    }
    return JSONResponse(body, status_code=200 if ok else 503)
