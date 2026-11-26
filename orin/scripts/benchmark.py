#!/usr/bin/env python3
"""Cogy Speech benchmark. Run on the board, against the running service:

    sudo /opt/cogy-speech/venv/bin/python scripts/benchmark.py [--runs 3] [--json out.json]

Measures transcription latency and real-time factor for a 10 s and a 60 s
clip, TTS time for a 200-character sentence per voice, per-service memory,
GPU load and board power (VDD_IN) while idle, transcribing and speaking.
"""

from __future__ import annotations

import argparse
import json
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import wave
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from speech import config, system  # noqa: E402
from verify import S  # noqa: E402  (settings.env)

SENTENCE_200 = ("Good afternoon. This is Cogy Speech on the Jetson Orin Nano, reading a two hundred character test "
                "sentence aloud so we can time it. The weather in Manchester is grey, but the tea is hot and ready, pal.")
LONG_TEXT = (
    "Speech recognition on a small board has to balance accuracy, memory and speed. "
    "This recording is about a minute long, and it exists only to measure how quickly the server can turn speech into text. "
    "It talks about ordinary things: the train to Leeds was late again this morning, the kettle in the office is broken, "
    "and someone has left three umbrellas by the door. "
    "The model reads each thirty second window of audio, predicts the words, and moves on to the next window. "
    "Longer clips take longer, but the time per second of audio should stay roughly the same. "
    "If the real time factor is well below one, the server keeps up with people talking to it. "
    "That matters for a voice assistant, where every second of delay feels much longer than it is. "
    "At the end of this passage, the benchmark compares the words it heard with the words that were said, "
    "and reports how long the whole round trip took from upload to answer. "
    "Thank you for listening to this rather dull paragraph about trains, kettles and umbrellas."
)
SERVICES = [S["STT_SERVICE_NAME"], S["TTS_SERVICE_NAME"], S["SERVICE_NAME"]]


class PowerSampler:
    """Samples VDD_IN at ~20 Hz in the background."""

    def __init__(self):
        self.samples: list[int] = []
        self.gpu: list[float] = []
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def _run(self):
        while not self._stop.is_set():
            mw = system.power().get("total_mw")
            if mw:
                self.samples.append(mw)
            load = system.gpu().get("load_percent")
            if load is not None:
                self.gpu.append(load)
            time.sleep(0.05)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._stop.set()
        self._thread.join()

    def summary(self) -> dict:
        if not self.samples:
            return {}
        return {
            "avg_w": round(statistics.mean(self.samples) / 1000, 2),
            "peak_w": round(max(self.samples) / 1000, 2),
            "gpu_load_avg_percent": round(statistics.mean(self.gpu), 1) if self.gpu else None,
            "gpu_load_peak_percent": max(self.gpu) if self.gpu else None,
        }


def duration(path: Path) -> float:
    with wave.open(str(path)) as w:
        return w.getnframes() / w.getframerate()


def make_clips(client: httpx.Client, tmp: Path, ffmpeg: str) -> dict[str, Path]:
    jfk = ROOT / "tests" / "data" / "jfk.wav"
    clip10 = tmp / "clip10.wav"
    subprocess.run([ffmpeg, "-loglevel", "error", "-y", "-i", str(jfk), "-t", "10", str(clip10)], check=True)

    # 60 s of real speech from the TTS, using a different voice from the default when possible.
    voices = client.get("/v1/models").json()["voices"]
    voice = voices[1] if len(voices) > 1 else voices[0]
    r = client.post("/v1/audio/speech", json={"model": "tts-1", "input": LONG_TEXT, "voice": voice})
    r.raise_for_status()
    raw = tmp / "long.wav"
    raw.write_bytes(r.content)
    clip60 = tmp / "clip60.wav"
    # Pad or trim to exactly 60 s, 16 kHz mono.
    subprocess.run([ffmpeg, "-loglevel", "error", "-y", "-i", str(raw), "-af", "apad=whole_dur=60",
                    "-t", "60", "-ar", "16000", "-ac", "1", str(clip60)], check=True)
    return {"10s": clip10, "60s": clip60}


def transcribe(client: httpx.Client, path: Path) -> tuple[float, float, str]:
    data = path.read_bytes()
    t = time.monotonic()
    r = client.post("/v1/audio/transcriptions", files={"file": (path.name, data, "audio/wav")}, data={"model": "whisper-1"})
    wall = time.monotonic() - t
    r.raise_for_status()
    return wall, float(r.headers.get("x-processing-seconds", wall)), r.json()["text"]


def service_memory() -> dict:
    out = {}
    for svc in SERVICES:
        res = subprocess.run(["systemctl", "show", "-p", "MemoryCurrent", "-p", "MemoryPeak", "--value", svc],
                             capture_output=True, text=True)
        vals = res.stdout.split()
        to_mb = lambda v: round(int(v) / 1024 / 1024) if v.isdigit() else None  # noqa: E731
        out[svc] = {"current_mb": to_mb(vals[0]) if vals else None, "peak_mb": to_mb(vals[1]) if len(vals) > 1 else None}
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--runs", type=int, default=3)
    ap.add_argument("--json", type=Path)
    ap.add_argument("--url")
    args = ap.parse_args()

    cfg = config.load()
    url = (args.url or cfg.api_url).rstrip("/")
    result: dict = {"endpoint": f"{url}/v1", "stt_model": cfg.whisper_model_name, "voices": cfg.voices}

    with httpx.Client(base_url=url, timeout=600) as client, tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)
        health = client.get("/health").json()
        result["power_mode"] = health.get("power_mode")

        with PowerSampler() as p:
            time.sleep(5)
        result["idle"] = {"power": p.summary(), "memory": system.memory(), "services": service_memory()}

        clips = make_clips(client, tmp, cfg.ffmpeg_path)
        result["stt"] = {}
        for name, path in clips.items():
            secs = duration(path)
            runs = []
            with PowerSampler() as p:
                for _ in range(args.runs + 1):
                    runs.append(transcribe(client, path))
            warm = runs[1:]  # first run is a warm-up
            wall = statistics.median(r[0] for r in warm)
            backend = statistics.median(r[1] for r in warm)
            result["stt"][name] = {
                "audio_seconds": round(secs, 2),
                "latency_s": round(wall, 3),
                "backend_s": round(backend, 3),
                "rtf": round(wall / secs, 4),
                "first_run_latency_s": round(runs[0][0], 3),
                "power": p.summary(),
                "text": warm[-1][2][:120],
            }

        result["tts"] = {}
        for voice in cfg.voices:
            runs = []
            with PowerSampler() as p:
                for _ in range(args.runs + 1):
                    t = time.monotonic()
                    r = client.post("/v1/audio/speech", json={"model": "tts-1", "input": SENTENCE_200, "voice": voice})
                    runs.append(time.monotonic() - t)
                    r.raise_for_status()
            wav = tmp / f"{voice}.wav"
            wav.write_bytes(r.content)
            secs = duration(wav)
            wall = statistics.median(runs[1:])
            result["tts"][voice] = {
                "chars": len(SENTENCE_200),
                "latency_s": round(wall, 3),
                "audio_seconds": round(secs, 2),
                "rtf": round(wall / secs, 4),
                "power": p.summary(),
            }

        result["loaded"] = {"memory": system.memory(), "services": service_memory()}

    if args.json:
        args.json.write_text(json.dumps(result, indent=2))
    print_report(result)
    return 0


def print_report(r: dict) -> None:
    print(f"\nEndpoint:    {r['endpoint']}")
    print(f"Power mode:  {r['power_mode']}")
    print(f"STT model:   {r['stt_model']}")
    print(f"TTS voices:  {', '.join(r['voices'])}\n")
    print("Speech to text (median of warm runs)")
    for name, s in r["stt"].items():
        print(f"  {name:>4}: latency {s['latency_s']:.2f} s   RTF {s['rtf']:.3f}   first run {s['first_run_latency_s']:.2f} s"
              f"   power avg {s['power'].get('avg_w')} W peak {s['power'].get('peak_w')} W"
              f"   GPU avg {s['power'].get('gpu_load_avg_percent')}%")
    print("\nText to speech, 200-character sentence")
    for voice, s in r["tts"].items():
        print(f"  {voice:28} {s['latency_s']:.2f} s for {s['audio_seconds']:.1f} s audio (RTF {s['rtf']:.3f})"
              f"   power avg {s['power'].get('avg_w')} W peak {s['power'].get('peak_w')} W")
    m = r["loaded"]["memory"]
    print(f"\nMemory with everything loaded: {m['used_mb']} / {m['total_mb']} MB used, swap {m['swap_used_mb']} MB")
    for svc, v in r["loaded"]["services"].items():
        print(f"  {svc:22} {v['current_mb']} MB (peak {v['peak_mb']} MB)")
    print(f"\nIdle power: {r['idle']['power'].get('avg_w')} W")


if __name__ == "__main__":
    sys.exit(main())
