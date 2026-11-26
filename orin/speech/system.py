"""Jetson memory, GPU, power and clock readings for /health."""

from __future__ import annotations

import glob
import subprocess
from pathlib import Path


def _read(path: str) -> str | None:
    try:
        return Path(path).read_text().strip()
    except OSError:
        return None


def memory() -> dict:
    info: dict[str, int] = {}
    for line in (_read("/proc/meminfo") or "").splitlines():
        key, _, rest = line.partition(":")
        parts = rest.split()
        if parts:
            info[key] = int(parts[0])  # kB
    mb = lambda k: round(info.get(k, 0) / 1024)  # noqa: E731
    return {
        "total_mb": mb("MemTotal"),
        "available_mb": mb("MemAvailable"),
        "used_mb": mb("MemTotal") - mb("MemAvailable"),
        "swap_total_mb": mb("SwapTotal"),
        "swap_used_mb": mb("SwapTotal") - mb("SwapFree"),
    }


def gpu() -> dict:
    """Orin's GPU shares system memory, so only load and clock are reported."""
    out: dict = {}
    for load in glob.glob("/sys/devices/platform/*/*.gpu/load") + glob.glob("/sys/devices/platform/*.gpu/load"):
        value = _read(load)
        if value is not None:
            out["load_percent"] = round(int(value) / 10, 1)
            break
    for freq in glob.glob("/sys/devices/platform/*/*.gpu/devfreq/*/cur_freq"):
        value = _read(freq)
        if value is not None:
            out["freq_mhz"] = round(int(value) / 1_000_000)
            break
    return out


def power() -> dict:
    """Instantaneous rail power from the INA3221 monitor, in milliwatts."""
    rails: dict[str, int] = {}
    for hwmon in glob.glob("/sys/class/hwmon/hwmon*"):
        if _read(f"{hwmon}/name") != "ina3221":
            continue
        for label_file in sorted(glob.glob(f"{hwmon}/in*_label")):
            idx = label_file.split("/in")[-1].split("_")[0]
            label = _read(label_file)
            volts = _read(f"{hwmon}/in{idx}_input")
            amps = _read(f"{hwmon}/curr{idx}_input")
            if label and volts and amps and not label.startswith("sum"):
                rails[label] = round(int(volts) * int(amps) / 1000)
    return {"rails_mw": rails, "total_mw": rails.get("VDD_IN")}


def power_mode() -> str | None:
    try:
        out = subprocess.run(["nvpmodel", "-q"], capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    for line in out.splitlines():
        if "Power Mode" in line:
            return line.split(":", 1)[1].strip()
    return None


def snapshot() -> dict:
    return {"memory": memory(), "gpu": gpu(), "power": power(), "power_mode": power_mode()}
