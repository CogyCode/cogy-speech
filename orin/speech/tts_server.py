"""Local TTS service: keeps Piper (and optionally Kokoro) voices loaded.

Listens on 127.0.0.1 only; the public API in api.py is its only client.

  GET  /voices                      -> {"default": id, "voices": [{id, engine}, ...]}
  POST /synthesize {voice, input, speed} -> audio/wav (16-bit mono)
  GET  /health                      -> {"status": "ok", ...}
"""

from __future__ import annotations

import io
import logging
import threading
import time
import wave

import numpy as np
from fastapi import FastAPI, HTTPException
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import Response
from pydantic import BaseModel, Field

from . import config

log = logging.getLogger("cogy-speech.tts")

cfg = config.load()
app = FastAPI(title="Cogy Speech TTS (local)")


class Engine:
    name = ""

    def synthesize(self, text: str, speed: float) -> bytes:
        raise NotImplementedError


class PiperEngine(Engine):
    name = "piper"

    def __init__(self, voice_id: str):
        from piper import PiperVoice

        model = cfg.models_dir / "piper" / f"{voice_id}.onnx"
        self.voice = PiperVoice.load(model)
        self.lock = threading.Lock()

    def synthesize(self, text: str, speed: float) -> bytes:
        from piper import SynthesisConfig

        buf = io.BytesIO()
        with self.lock, wave.open(buf, "wb") as wav:
            self.voice.synthesize_wav(text, wav, syn_config=SynthesisConfig(length_scale=1.0 / speed))
        return buf.getvalue()


class KokoroEngine(Engine):
    """One Kokoro model shared by all its voices."""

    name = "kokoro"
    _model = None
    _lock = threading.Lock()

    def __init__(self, voice: str):
        if KokoroEngine._model is None:
            import onnxruntime as ort
            from kokoro_onnx import Kokoro

            opts = ort.SessionOptions()
            opts.intra_op_num_threads = cfg.tts_threads
            providers = ["CPUExecutionProvider"]
            if cfg.kokoro_device == "cuda":
                if "CUDAExecutionProvider" in ort.get_available_providers():
                    providers.insert(0, "CUDAExecutionProvider")
                else:
                    log.warning("KOKORO_DEVICE=cuda but this onnxruntime has no CUDA provider; using CPU")
            session = ort.InferenceSession(
                str(cfg.models_dir / "kokoro" / "kokoro-v1.0.onnx"), sess_options=opts, providers=providers
            )
            log.warning("kokoro running on %s", session.get_providers()[0])
            KokoroEngine._model = Kokoro.from_session(session, str(cfg.models_dir / "kokoro" / "voices-v1.0.bin"))
        if voice not in KokoroEngine._model.get_voices():
            raise RuntimeError(f"unknown Kokoro voice {voice}")
        self.voice = voice

    def synthesize(self, text: str, speed: float) -> bytes:
        with KokoroEngine._lock:
            samples, rate = KokoroEngine._model.create(text, voice=self.voice, speed=speed, lang=cfg.kokoro_lang)
        pcm = (np.clip(samples, -1.0, 1.0) * 32767).astype("<i2").tobytes()
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(rate)
            wav.writeframes(pcm)
        return buf.getvalue()


engines: dict[str, Engine] = {}


@app.on_event("startup")
def load_voices() -> None:
    for voice_id in cfg.piper_voices:
        t = time.monotonic()
        engines[voice_id] = PiperEngine(voice_id)
        log.warning("loaded piper voice %s in %.1fs", voice_id, time.monotonic() - t)
    if cfg.kokoro_enabled:
        for voice in cfg.kokoro_voices:
            t = time.monotonic()
            engines[f"kokoro-{voice}"] = KokoroEngine(voice)
            log.warning("loaded kokoro voice %s in %.1fs", voice, time.monotonic() - t)
    # Warm up so the first real request is not slow.
    for engine in engines.values():
        engine.synthesize("Ready.", 1.0)


class SynthesisRequest(BaseModel):
    voice: str
    input: str = Field(min_length=1)
    speed: float = Field(default=1.0, ge=0.25, le=4.0)


@app.get("/voices")
def voices() -> dict:
    return {
        "default": cfg.tts_default_voice,
        "voices": [{"id": v, "engine": engines[v].name} for v in cfg.voices if v in engines],
    }


@app.post("/synthesize")
async def synthesize(req: SynthesisRequest) -> Response:
    engine = engines.get(req.voice)
    if engine is None:
        raise HTTPException(404, f"unknown voice {req.voice!r}")
    t = time.monotonic()
    audio = await run_in_threadpool(engine.synthesize, req.input, req.speed)
    elapsed = time.monotonic() - t
    return Response(audio, media_type="audio/wav", headers={"X-Synthesis-Seconds": f"{elapsed:.3f}"})


@app.get("/health")
def health() -> dict:
    return {"status": "ok" if engines else "loading", "voices": len(engines)}
