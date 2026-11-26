#!/usr/bin/env python3
"""Checks that the installed Cogy Speech meets its requirements.

    sudo python3 scripts/verify.py [--test-restart] [--skip-suite]
    sudo python3 scripts/verify.py --self-test      (install.sh's self-test)

- Services: running, start at boot, restart on failure, start in the right
  order (the API after speech to text, text to speech, the firewall rules and
  Tailscale)
- Network: the API listens on the private address only; speech to text and
  text to speech on 127.0.0.1 only
- Firewall: the nftables table admits the API port from ALLOW_FROM only, and
  the local ports from this machine only
- API: /health; a known clip (tests/data/jfk.wav) transcribes to the expected
  text; every voice speaks
- API suite: runs tests/ (pytest, in the installed Python environment)
  against the service: formats, round trip, refusals and upload limits.
  --skip-suite leaves it out.
- Crash recovery (--test-restart): kills the API, speech to text and text to
  speech, and waits for systemd to bring them back

Needs root (for the firewall and process checks). Output also goes to
/var/log/cogy-speech/verify.log. Uses only the standard library.
"""

import argparse
import ipaddress
import json
import os
import re
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
BUILD = os.path.dirname(HERE)
JFK = os.path.join(BUILD, "tests", "data", "jfk.wav")
JFK_TEXT = "and so my fellow americans ask not what your country can do for you ask what you can do for your country"
# Seconds the API checks wait for /health: the voices may still be loading.
HEALTH_WAIT = 300


def load_settings(path=os.path.join(BUILD, "config", "settings.env")):
    """KEY=value lines of settings.env (quotes stripped, comments ignored)."""
    settings = {}
    pattern = re.compile(r"""^([A-Z_][A-Z0-9_]*)=(?:'([^']*)'|"([^"]*)"|(\S*))""")
    with open(path, encoding="utf-8") as f:
        for line in f:
            m = pattern.match(line.strip())
            if m:
                settings[m.group(1)] = next(g for g in m.groups()[1:] if g is not None)
    return settings


S = load_settings()
UNITS = [S["POWER_SERVICE_NAME"], S["STT_SERVICE_NAME"], S["TTS_SERVICE_NAME"], S["SERVICE_NAME"], S["FIREWALL_SERVICE_NAME"]]
LONG_RUNNING = [S["STT_SERVICE_NAME"], S["TTS_SERVICE_NAME"], S["SERVICE_NAME"]]


def run(*cmd):
    """A command's stdout, or "" when it fails or is missing."""
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=60).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def private_ip():
    """This machine's address on Cogy Server's private network, or None when
    not joined."""
    network = ipaddress.ip_network(S["PRIVATE_RANGE"])
    for word in run("tailscale", "ip", "-4").split():
        try:
            if ipaddress.ip_address(word) in network:
                return word
        except ValueError:
            continue
    return None


def http(method, url, body=None, headers=None, timeout=300):
    """(status, headers, raw body) for a request; never raises for HTTP errors."""
    req = urllib.request.Request(url, data=body, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.headers, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.headers, e.read()
    except OSError as e:
        return 0, {}, str(e).encode()


def as_json(raw):
    try:
        return json.loads(raw.decode("utf-8"))
    except ValueError:
        return {}


def normalise(text):
    return " ".join(re.sub(r"[^a-z0-9' ]+", " ", text.lower()).split())


def transcribe(base, path):
    boundary = uuid.uuid4().hex
    with open(path, "rb") as f:
        audio = f.read()
    body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"model\"\r\n\r\nwhisper-1\r\n"
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{os.path.basename(path)}\"\r\n"
            f"Content-Type: audio/wav\r\n\r\n").encode() + audio + f"\r\n--{boundary}--\r\n".encode()
    return http("POST", f"{base}/v1/audio/transcriptions", body,
                {"Content-Type": f"multipart/form-data; boundary={boundary}"})


class Checker:
    """Prints and logs check results, and counts the failures."""

    def __init__(self, log_path=None):
        self.failures = 0
        self.log = open(log_path, "w", encoding="utf-8") if log_path else None

    def out(self, line):
        print(line, flush=True)
        if self.log:
            self.log.write(line + "\n")
            self.log.flush()

    def check(self, name, ok, detail=""):
        self.out(f"{'PASS' if ok else 'FAIL'}  {name}  {detail}".rstrip())
        if not ok:
            self.failures += 1
        return ok


def wait_healthy(base, wait=HEALTH_WAIT):
    deadline = time.monotonic() + wait
    status, body = 0, {}
    while time.monotonic() < deadline:
        status, _, raw = http("GET", f"{base}/health", timeout=10)
        body = as_json(raw)
        if status == 200:
            break
        time.sleep(3)
    return status, body


def check_api(c, base):
    """The checks install.sh runs as its self-test."""
    status, health = wait_healthy(base)
    c.check("GET /health", status == 200, str(health.get("status") or health))

    status, _, raw = transcribe(base, JFK)
    text = as_json(raw).get("text", "")
    c.check("POST /v1/audio/transcriptions: known clip", status == 200 and normalise(text) == JFK_TEXT,
            f"'{text.strip()}'" if status == 200 else f"HTTP {status}: {raw[:200]!r}")

    status, _, raw = http("GET", f"{base}/v1/models")
    voices = as_json(raw).get("voices", [])
    c.check("GET /v1/models lists voices", status == 200 and bool(voices), " ".join(voices))
    for voice in voices:
        body = json.dumps({"model": "tts-1", "input": "Hello from Cogy Speech.", "voice": voice}).encode()
        status, headers, raw = http("POST", f"{base}/v1/audio/speech", body, {"Content-Type": "application/json"})
        ok = status == 200 and raw[:4] == b"RIFF" and len(raw) > 16000
        c.check(f"POST /v1/audio/speech: {voice}", ok,
                f"{len(raw)} bytes, {headers.get('X-Processing-Seconds')} s" if status == 200 else f"HTTP {status}: {raw[:200]!r}")


def check_services(c):
    for unit in UNITS:
        active = run("systemctl", "is-active", unit).strip()
        c.check(f"{unit} running", active == "active", active)
        enabled = run("systemctl", "is-enabled", unit).strip()
        c.check(f"{unit} starts at boot", enabled == "enabled", enabled)
    for unit in LONG_RUNNING:
        restart = run("systemctl", "show", "-p", "Restart", "--value", unit).strip()
        c.check(f"{unit} restarts on failure", restart == "always", f"Restart={restart}")
    after = run("systemctl", "show", "-p", "After", "--value", S["SERVICE_NAME"]).split()
    needed = [S["STT_SERVICE_NAME"] + ".service", S["TTS_SERVICE_NAME"] + ".service",
              "tailscaled.service", S["FIREWALL_SERVICE_NAME"] + ".service"]
    c.check(f"{S['SERVICE_NAME']} starts after {', '.join(needed)}", all(n in after for n in needed))
    ts = run("systemctl", "is-enabled", "tailscaled").strip()
    c.check("Tailscale starts at boot", ts == "enabled", ts)
    mode = run("nvpmodel", "-q")
    c.check("Power mode set", S["POWER_MODE"] in mode or "MAXN" in mode, " ".join(mode.split()[:4]))


def listeners(port):
    """Local addresses listening on TCP port."""
    addrs = set()
    for line in run("ss", "-Hltn", f"sport = :{port}").splitlines():
        parts = line.split()
        if len(parts) >= 4:
            addrs.add(parts[3].rsplit(":", 1)[0].strip("[]"))
    return addrs


def check_network(c, ip):
    addrs = listeners(S["PORT"])
    c.check(f"API listens on {ip}:{S['PORT']} only", addrs == {ip}, " ".join(sorted(addrs)) or "not listening")
    for name, port in (("speech to text", S["STT_PORT"]), ("text to speech", S["TTS_PORT"])):
        addrs = listeners(port)
        c.check(f"{name} listens on 127.0.0.1:{port} only", addrs == {"127.0.0.1"}, " ".join(sorted(addrs)) or "not listening")

    rules = run("nft", "list", "table", "inet", S["NFT_TABLE"])
    allowed = all(a.split("/")[0] in rules for a in S["ALLOW_FROM"].split())
    c.check(f"Firewall admits port {S['PORT']} from {S['ALLOW_FROM']} only",
            allowed and re.search(rf"tcp dport {S['PORT']} .*drop", rules) is not None,
            "" if rules else "table not loaded")
    c.check(f"Firewall drops ports {S['STT_PORT']} and {S['TTS_PORT']} from other machines",
            re.search(rf"tcp dport \{{ {S['STT_PORT']}, {S['TTS_PORT']} \}} .*drop", rules) is not None)


def run_suite(c, base):
    python = os.path.join(S["INSTALL_DIR"], "venv", "bin", "python")
    env = dict(os.environ, COGY_URL=base, COGY_CONFIG=os.path.join(S["CONFIG_DIR"], "speech.env"))
    c.out("INFO  running the API suite (tests/, pytest); this takes a few minutes")
    proc = subprocess.run([python, "-m", "pytest", "-q", "-p", "no:cacheprovider", os.path.join(BUILD, "tests")],
                          cwd=BUILD, env=env, capture_output=True, text=True)
    for line in proc.stdout.strip().splitlines()[-15:]:
        c.out(f"      {line}")
    c.check("API suite (tests/)", proc.returncode == 0, f"exit {proc.returncode}")


def main_pid(unit):
    pid = run("systemctl", "show", "-p", "MainPID", "--value", unit).strip()
    return int(pid) if pid.isdigit() and int(pid) > 0 else None


def check_restart(c, base):
    for unit in LONG_RUNNING:
        pid = main_pid(unit)
        if pid is None:
            c.check(f"{unit} restarts after a crash", False, "no main process")
            continue
        os.kill(pid, signal.SIGKILL)
        deadline = time.monotonic() + 120
        new = None
        while time.monotonic() < deadline:
            time.sleep(2)
            new = main_pid(unit)
            if new and new != pid and run("systemctl", "is-active", unit).strip() == "active":
                break
        c.check(f"{unit} restarts after a crash", bool(new) and new != pid, f"pid {pid} -> {new}")
    status, _ = wait_healthy(base)
    c.check("GET /health after the restarts", status == 200, f"HTTP {status}")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--self-test", action="store_true", help="only the API checks (used by install.sh)")
    ap.add_argument("--test-restart", action="store_true", help="also kill the services and check they come back")
    ap.add_argument("--skip-suite", action="store_true", help="leave out the pytest API suite")
    args = ap.parse_args()

    log_dir = S["LOG_DIR"]
    c = Checker(os.path.join(log_dir, "verify.log") if os.path.isdir(log_dir) and os.access(log_dir, os.W_OK) else None)
    ip = private_ip()
    if not c.check("On Cogy Server's private network", ip is not None, ip or "no address in " + S["PRIVATE_RANGE"]):
        return 1
    base = f"http://{ip}:{S['PORT']}"

    if not args.self_test:
        check_services(c)
        check_network(c, ip)
    check_api(c, base)
    if not args.self_test and not args.skip_suite:
        run_suite(c, base)
    if args.test_restart:
        check_restart(c, base)

    c.out("")
    c.out("All checks passed." if c.failures == 0 else f"{c.failures} check(s) failed.")
    return 0 if c.failures == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
