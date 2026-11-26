"""Configuration.

Every machine-specific value lives in the env file the install script writes
(default /etc/cogy-speech/speech.env). systemd loads it with
EnvironmentFile=; when the code runs outside systemd (tests, benchmarks) the
file is parsed directly. Real environment variables always win.
"""

from __future__ import annotations

import os
import shlex
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

DEFAULT_CONFIG_PATH = "/etc/cogy-speech/speech.env"


def _read_env_file(path: str) -> dict[str, str]:
    values: dict[str, str] = {}
    p = Path(path)
    if not p.is_file():
        return values
    for line in p.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, raw = line.partition("=")
        parts = shlex.split(raw, comments=False, posix=True)
        values[key.strip()] = parts[0] if parts else ""
    return values


def _split(value: str) -> list[str]:
    return [v for v in value.replace(",", " ").split() if v]


@dataclass(frozen=True)
class Config:
    bind_host: str
    port: int
    allowed_ips: list[str]
    prefix: str
    max_upload_mb: int
    max_input_chars: int

    whisper_host: str
    whisper_port: int
    whisper_model_path: str
    whisper_model_name: str
    whisper_language: str

    tts_host: str
    tts_port: int
    piper_voices: list[str]
    tts_default_voice: str
    kokoro_enabled: bool
    kokoro_voices: list[str]
    kokoro_lang: str
    kokoro_device: str
    tts_threads: int
    ffmpeg_path: str

    @property
    def max_upload_bytes(self) -> int:
        return self.max_upload_mb * 1024 * 1024

    @property
    def whisper_url(self) -> str:
        return f"http://{self.whisper_host}:{self.whisper_port}"

    @property
    def tts_url(self) -> str:
        return f"http://{self.tts_host}:{self.tts_port}"

    @property
    def api_url(self) -> str:
        return f"http://{self.bind_host}:{self.port}"

    @property
    def models_dir(self) -> Path:
        return Path(self.prefix) / "models"

    @property
    def voices(self) -> list[str]:
        """All TTS voice ids, default first."""
        ids = list(self.piper_voices)
        if self.kokoro_enabled:
            ids += [f"kokoro-{v}" for v in self.kokoro_voices]
        if self.tts_default_voice in ids:
            ids.remove(self.tts_default_voice)
            ids.insert(0, self.tts_default_voice)
        return ids


def _bundled_ffmpeg() -> str:
    """The static ffmpeg shipped with imageio-ffmpeg.

    NVIDIA's Jetson ffmpeg package has no MP3 or AAC support, so Cogy Speech
    uses its own full build rather than the system one.
    """
    try:
        import imageio_ffmpeg

        return imageio_ffmpeg.get_ffmpeg_exe()
    except (ImportError, RuntimeError):
        return "ffmpeg"


def _required(env: dict[str, str], key: str) -> str:
    value = env.get(key, "")
    if not value:
        raise RuntimeError(f"{key} is not set; run install.sh, or set it in the settings file")
    return value


@lru_cache(maxsize=1)
def load() -> Config:
    path = os.environ.get("COGY_CONFIG", DEFAULT_CONFIG_PATH)
    env = _read_env_file(path)
    env.update({k: v for k, v in os.environ.items() if k.startswith(("COGY_", "WHISPER_", "TTS_", "PIPER_", "KOKORO_"))})

    piper_voices = _split(env.get("PIPER_VOICES", ""))
    return Config(
        bind_host=_required(env, "COGY_BIND_HOST"),
        port=int(_required(env, "COGY_PORT")),
        allowed_ips=_split(env.get("COGY_ALLOWED_IPS", "")),
        prefix=_required(env, "COGY_PREFIX"),
        max_upload_mb=int(env.get("COGY_MAX_UPLOAD_MB", "25")),
        max_input_chars=int(env.get("COGY_MAX_INPUT_CHARS", "4096")),
        whisper_host=env.get("WHISPER_HOST", "127.0.0.1"),
        whisper_port=int(_required(env, "WHISPER_PORT")),
        whisper_model_path=_required(env, "WHISPER_MODEL"),
        whisper_model_name=_required(env, "WHISPER_MODEL_NAME"),
        whisper_language=env.get("WHISPER_LANGUAGE", "en"),
        tts_host=env.get("TTS_HOST", "127.0.0.1"),
        tts_port=int(_required(env, "TTS_PORT")),
        piper_voices=piper_voices,
        tts_default_voice=env.get("TTS_DEFAULT_VOICE", piper_voices[0] if piper_voices else ""),
        kokoro_enabled=env.get("KOKORO_ENABLED", "0").lower() in ("1", "yes", "true", "on"),
        kokoro_voices=_split(env.get("KOKORO_VOICES", "")),
        kokoro_lang=env.get("KOKORO_LANG", "en-gb"),
        kokoro_device=env.get("KOKORO_DEVICE", "cpu").lower(),
        tts_threads=int(env.get("TTS_THREADS", "4")),
        ffmpeg_path=env.get("COGY_FFMPEG", "") or _bundled_ffmpeg(),
    )
