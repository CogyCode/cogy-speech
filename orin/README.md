![Cogy Speech: Jetson Orin build](../assets/banners/cogy-speech-orin-banner-1920x1080.jpg)

# Cogy Speech: Jetson Orin build

This build runs Cogy Speech on an NVIDIA Jetson Orin, tested on the
[Jetson Orin Nano Super](https://developer.nvidia.com/embedded/jetson-orin-nano-developer-kit)
(8 GB). It uses [whisper.cpp](https://github.com/ggml-org/whisper.cpp) on the
GPU through CUDA for speech to text, and
[Piper](https://github.com/OHF-Voice/piper1-gpl) and
[Kokoro-82M](https://huggingface.co/hexgrad/Kokoro-82M) for text to speech,
behind an OpenAI-compatible API.

## Contents

- [Overview](#overview)
- [Requirements](#requirements)
- [Installation](#installation)
- [API reference](#api-reference)
- [Configuration](#configuration)
- [Performance](#performance)
- [Operations](#operations)
- [Testing](#testing)
- [Uninstalling](#uninstalling)
- [Repository layout](#repository-layout)
- [Contributing](#contributing)
- [License](#license)

## Overview

| | |
|---|---|
| Speech to text | whisper.cpp `whisper-server`, built for CUDA `sm_87`, with [`large-v3-turbo-q5_0`](https://huggingface.co/ggerganov/whisper.cpp): about 550 MB |
| Text to speech | Piper on the CPU (`en_GB-jenny_dioco-medium`, the default voice, and `en_GB-alan-medium`), and Kokoro-82M on the GPU through onnxruntime-gpu (`bf_emma`, `bm_george`) |
| API | [speech/api.py](speech/api.py): FastAPI, OpenAI-compatible |
| Device | Orin GPU (Ampere), CUDA from JetPack; Piper on the CPU |
| Endpoint | `http://<private-address>:8820/v1` on Cogy Server's private network |
| Access | Every machine on the private network (`ALLOW_FROM`, by default `100.64.0.0/10`), enforced by nftables and by the API itself |
| Services | `cogy-speech` (the API), `cogy-speech-stt` (whisper-server), `cogy-speech-tts` (the voices), plus `cogy-speech-power` and `cogy-speech-firewall`: all start at boot; the three services restart after any exit |

```
Caller on Cogy Server's private network
    │  POST /v1/audio/transcriptions  {file}
    │  POST /v1/audio/speech          {input, voice}
    ▼
cogy-speech      <private-address>:8820   api.py: limits, ffmpeg conversion
    │
    ├──► cogy-speech-stt   127.0.0.1:8821   whisper-server ──► GPU
    │
    └──► cogy-speech-tts   127.0.0.1:8822   tts_server.py: Piper (CPU), Kokoro (GPU)
```

## Requirements

> **Install [Cogy Server](https://github.com/CogyCode/cogy-server) first.**
> It runs the private network this machine joins and gives out the join key.

| | |
|---|---|
| Board | Jetson Orin Nano Super, 8 GB. Other Orin modules should work. |
| OS | JetPack 6 or 7 with the CUDA toolkit (`/usr/local/cuda/bin/nvcc`, from `nvidia-jetpack`). Tested on L4T R39.2, Ubuntu 24.04, CUDA 13.2, Python 3.12. |
| Memory | About 5 GB in use with everything loaded, from the board's 8 GB. The installer adds an 8 GB swapfile for the CUDA build if there is less swap. |
| Disk | About 4 GB for whisper.cpp, the Python environment and the models |
| Network | Access to Cogy Server's private network, and a model machine join key if the board is not on it yet. Internet access to GitHub, Hugging Face, PyPI and pypi.jetson-ai-lab.io during installation. |
| Rights | root. The scripts re-run themselves with `sudo`. |

## Installation

Copy this directory to the board (for example `git clone`, or `scp -r`) and
run both steps from it. Keep the files' LF line endings: the
[.gitattributes](.gitattributes) keeps them in any checkout.

### Step 1: Join the private network

Skip this step if the board is already on Cogy Server's network.

1. In Cogy Server, open **Machines › Add a machine to the network** and
   create a **model machine** join key. Never join with the owner's account.
2. Run:

   ```bash
   ./join-network.sh --login-server http://<server-ip>:8780
   ```

   It asks for the join key, so the key is not typed on the command line or
   kept in the shell history (`--auth-key <key>` is accepted too). Give
   Cogy Server's IP address, not a `.local` name.

[join-network.sh](join-network.sh) does the following:
- installs Tailscale if it is missing, from Tailscale's apt repository, after
  checking the repository signing key's fingerprint;
- joins the network; `tailscaled` keeps the connection across reboots;
- does nothing if the board is already joined.

The join key goes to Tailscale in a file readable only by root, never on a
command line, and never into the log.

### Step 2: Install Cogy Speech

```bash
./install.sh
```

The installer stops if the board is not on the private network, and warns if
it joined without tags (with a user account, not a model machine key). It is
safe to re-run, for example to upgrade or repair. It performs these steps:

1. **Checks:** a Jetson, the CUDA compiler, and the private address.
2. **A previous CogySpeech install:** if the board has the earlier
   `cogyspeech-*` services in `/opt/cogyspeech`, removes them and their ufw
   rules, and moves their models to `/opt/cogy-speech/models` so they are not
   downloaded again.
3. **Packages and swap:** build tools, CMake, nftables and Python; an 8 GB
   swapfile (`/cogy-speech.swap`) if there is less swap.
4. **Service user:** creates the system user `cogy-speech`, in the `video`
   and `render` groups for the GPU.
5. **whisper.cpp:** fetches the pinned commit and builds `whisper-server` for
   CUDA `sm_87`. This takes about an hour on an Orin Nano; more than 2 jobs
   runs out of memory. Log: `/var/log/cogy-speech/build.log`.
6. **Python environment:** creates `/opt/cogy-speech/venv` from
   [requirements.txt](requirements.txt). For Kokoro on the GPU, replaces the
   CPU onnxruntime with NVIDIA's Jetson build from pypi.jetson-ai-lab.io
   (`sbsa/cu130` on JetPack 7, `jp6/cu126` on JetPack 6). Audio conversion
   uses the full static ffmpeg from `imageio-ffmpeg`, because NVIDIA's Jetson
   ffmpeg package has no MP3 or AAC support.
7. **Models and voices:** downloads them at pinned revisions to
   `/opt/cogy-speech/models`, and checks each against its SHA-256 in
   [config/models.sha256](config/models.sha256).
8. **Firewall:** loads the nftables table `inet cogy_speech`, which allows TCP
   8820 from `ALLOW_FROM` and drops it from every other source, and drops
   ports 8821 and 8822 from other machines. If ufw is active, it also allows
   port 8820 from `ALLOW_FROM` there.
9. **The service:** installs [speech/](speech/) to `/opt/cogy-speech/speech`
   and its settings to `/etc/cogy-speech/speech.env`.
10. **systemd units:**
    - `cogy-speech-power` sets the power mode to MAXN SUPER (or MAXN) and runs
      `jetson_clocks`;
    - `cogy-speech-stt` runs whisper-server on `127.0.0.1`, on the GPU;
    - `cogy-speech-tts` keeps the Piper and Kokoro voices loaded, on
      `127.0.0.1`;
    - `cogy-speech` runs the API on the private address. At boot it waits for
      that address and never binds anywhere else.
11. **Self-test:** runs [scripts/verify.py](scripts/verify.py) `--self-test`,
    which transcribes a known clip and has every voice speak. The installer
    fails if a check fails.

When it finishes, the installer prints the endpoint. The full log is in
`/var/log/cogy-speech/install.log`.

## API reference

Base URL: `http://<private-address>:8820`

| Method | Path | Description |
|---|---|---|
| `POST` | `/v1/audio/transcriptions` | Speech to text |
| `POST` | `/v1/audio/speech` | Text to speech |
| `GET` | `/v1/models` | The speech to text model, and the text to speech engines with their voices |
| `GET` | `/health` | Service state, memory, GPU load and clock, power rails, power mode |

The OpenAI Python client works with it:
`OpenAI(base_url="http://<private-address>:8820/v1", api_key="unused")`.

### `POST /v1/audio/transcriptions`

Multipart form:

| Field | Required | Description |
|---|---|---|
| `file` | Yes | The audio: wav, mp3, ogg, webm, flac, m4a and anything else ffmpeg reads; at most 25 MB |
| `model` | No | Any name; `whisper-1` is fine |
| `language` | No | Language code; `en` by default (`WHISPER_LANGUAGE`) |
| `prompt` | No | Text to guide the transcription |
| `response_format` | No | `json` (default), `text`, `verbose_json`, `srt` or `vtt` |

```bash
curl -s http://<private-address>:8820/v1/audio/transcriptions \
  -F file=@tests/data/jfk.wav -F model=whisper-1
```

Response (`200`): `{"text": "..."}`, or the format asked for. The
`X-Processing-Seconds` header gives the time whisper took.

### `POST /v1/audio/speech`

JSON:

| Field | Required | Description |
|---|---|---|
| `input` | Yes | The text, at most 4,096 characters |
| `voice` | No | A voice id from `/v1/models` |
| `model` | No | `tts-1` by default; `kokoro` picks the first Kokoro voice when no voice is given |
| `response_format` | No | `wav` (default), `mp3`, `flac`, `opus`, `aac` or `pcm` |
| `speed` | No | 0.25 to 4; 1 by default |

```bash
curl -s http://<private-address>:8820/v1/audio/speech -H 'Content-Type: application/json' \
  -d '{"model": "tts-1", "input": "Hello from Cogy Speech.", "voice": "en_GB-jenny_dioco-medium"}' -o hello.wav
curl -s http://<private-address>:8820/v1/audio/speech -H 'Content-Type: application/json' \
  -d '{"model": "kokoro", "input": "Hello from Kokoro.", "voice": "bf_emma", "response_format": "mp3"}' -o hello.mp3
```

Response (`200`): the audio. The `X-Voice` header names the voice used.

**Voices.** Use a voice id from `/v1/models`, for example
`en_GB-jenny_dioco-medium` or `kokoro-bf_emma`. The Kokoro voices also answer
to their bare names (`bf_emma`). An empty voice or an OpenAI voice name
(`alloy`, `nova`, ...) gives the default voice, or the first Kokoro voice when
`model` is `kokoro`.

### Errors

Errors use OpenAI's shape: `{"error": {"message", "type", "param", "code"}}`.

| Status | Code | Meaning |
|---|---|---|
| `400` | `invalid_file`, `invalid_value` | The file is empty or not audio; an unknown voice or format; empty or too-long text |
| `403` | `forbidden` | The caller's address is not in `ALLOW_FROM` |
| `413` | `request_too_large` | The upload or request body is over 25 MB. It is refused before anything is buffered, and the service stays up. |
| `422` | | A required field is missing, or `speed` is out of range |
| `502` | `backend_error` | whisper-server or the voices returned an error |
| `503` | `backend_unavailable` | whisper-server or the voices are not running |

### `GET /health`

Returns `200` with `status` `ok` when speech to text and text to speech are
both up, and `503` with `status` `degraded` otherwise. It also reports the
model and voices, memory, GPU load and clock, the power rails (VDD_IN) and the
power mode.

## Configuration

All settings live in the build directory. Edit them, then re-run `install.sh`.

| File | Contents |
|---|---|
| [config/settings.env](config/settings.env) | Unit names, ports, allowed callers, install directories, upload limits, pinned whisper.cpp commit and model revisions, model and voices, power mode |
| [config/models.sha256](config/models.sha256) | SHA-256 of every model and voice file the installer may download |
| [config/cogy-speech.service](config/cogy-speech.service) | systemd unit for the API |
| [config/cogy-speech-stt.service](config/cogy-speech-stt.service) | systemd unit for whisper-server: its options |
| [config/cogy-speech-tts.service](config/cogy-speech-tts.service) | systemd unit for the voices |
| [config/cogy-speech-power.service](config/cogy-speech-power.service) | systemd unit setting the power mode at boot |
| [config/cogy-speech-firewall.service](config/cogy-speech-firewall.service), [config/firewall.nft](config/firewall.nft) | Firewall rules and the unit that loads them at boot |
| [requirements.txt](requirements.txt) | Python packages, pinned |

The installer writes the services' settings to `/etc/cogy-speech/speech.env`
from `config/settings.env`; re-run it rather than editing that file.

### Allowed callers

`ALLOW_FROM` lists the IPv4 addresses and CIDR ranges that may call the API,
separated by spaces. By default it is the whole private network,
`100.64.0.0/10`, so every machine on Cogy Server's network may use Cogy
Speech. To admit only some machines:

```bash
ALLOW_FROM='<cogy-server-address> <other-address>'
```

Both the firewall and the API enforce the list: the API refuses (`403`) any
other caller that reaches it.

### Models and voices

| Setting | Default | Choices |
|---|---|---|
| `WHISPER_MODEL_ID` | `large-v3-turbo-q5_0` | `large-v3-turbo`, `small`, `small.en`, `base.en`, or any model in whisper.cpp's model repository |
| `WHISPER_LANGUAGE` | `en` | A language code, or `auto` |
| `PIPER_VOICES` | `en_GB-jenny_dioco-medium en_GB-alan-medium` | Any voice in Piper's voice repository; the first is the default voice |
| `KOKORO_ENABLED` | `1` | `0` to leave Kokoro out and save about 2 GB of memory |
| `KOKORO_VOICES` | `bf_emma bm_george` | `bf_isabella`, `bm_lewis` and the other Kokoro voices |
| `KOKORO_DEVICE` | `cuda` | `cpu` (slow) |

The installer downloads only files whose SHA-256 is in
[config/models.sha256](config/models.sha256). To use a model or voice that is
not listed, add its hash there, at the revision pinned in `settings.env`.

### Upgrading whisper.cpp

Set `WHISPER_CPP_COMMIT` to the new commit and re-run `install.sh`. It
rebuilds whisper.cpp only when the commit changes.

## Performance

Measured with [scripts/benchmark.py](scripts/benchmark.py) on a Jetson Orin
Nano Super, 8 GB, in MAXN SUPER mode with `jetson_clocks`:

| | |
|---|---|
| Speech to text, 10 s clip | 0.85 s end to end; real-time factor 0.085 |
| Speech to text, 60 s clip | 3.14 s end to end; real-time factor 0.052 |
| Text to speech, 200 characters | Piper 1.06–1.16 s, Kokoro (GPU) 0.95–1.05 s, for 12–14 s of audio |
| Memory, everything loaded | 5.0 GB of 7.5 GB in use, 2.5 GB free, no swap. The voices take about 2.0 GB (Kokoro's CUDA runtime); whisper-server about 0.3 GB plus its GPU buffers. |
| Power (VDD_IN) | 7.0 W idle; 16–17.6 W while transcribing (GPU about 86 %); 12–19.5 W while speaking |

`large-v3-turbo-q5_0` fits next to both voice engines and transcribes 60 s of
audio in about 3 s, so a smaller model is not needed.

## Operations

### Services

| Unit | Runs | Listens on | Start | On exit |
|---|---|---|---|---|
| `cogy-speech-firewall` | `nft -f /etc/cogy-speech/firewall.nft` | | At boot, before the network | |
| `cogy-speech-power` | `nvpmodel`, `jetson_clocks` | | At boot | |
| `cogy-speech-stt` | `whisper-server` | `127.0.0.1:8821` | At boot, after the power mode | Restart after 3 s |
| `cogy-speech-tts` | `tts_server.py` | `127.0.0.1:8822` | At boot, after the power mode | Restart after 3 s |
| `cogy-speech` | `api.py` | `<private-address>:8820` | At boot, after the others and Tailscale; waits for the private address | Restart after 5 s |

```bash
systemctl status cogy-speech cogy-speech-stt cogy-speech-tts cogy-speech-power cogy-speech-firewall
sudo systemctl restart cogy-speech-stt cogy-speech-tts cogy-speech
curl -s http://$(tailscale ip -4):8820/health | python3 -m json.tool
```

### Logs

| Where | Contents |
|---|---|
| `/var/log/cogy-speech/install.log` | Installer output |
| `/var/log/cogy-speech/build.log` | whisper.cpp build output |
| `/var/log/cogy-speech/join-network.log` | Network join output, with the key removed |
| `/var/log/cogy-speech/verify.log` | Output of the last [verify.py](scripts/verify.py) run |
| `journalctl -u cogy-speech` | The API: startup, refused callers, errors |
| `journalctl -u cogy-speech-stt` | whisper-server: model load (`use gpu = 1` and the CUDA device), requests |
| `journalctl -u cogy-speech-tts` | The voices: load times, and whether Kokoro runs on the GPU |

### Troubleshooting

| Symptom | Check |
|---|---|
| `/health` returns `503` | One of the services is down or still loading voices: `journalctl -u cogy-speech-stt -u cogy-speech-tts -n 50` |
| A caller gets `403` | Its address is not in `ALLOW_FROM`. The API's journal names the refused address. |
| A caller cannot connect | Run `tailscale status`, check that the caller's address is in `ALLOW_FROM`, run `sudo nft list table inet cogy_speech` (the drop counter shows refused connections), and run `scripts/verify.py` |
| Kokoro is slow | `journalctl -u cogy-speech-tts` says whether it runs on CUDA. Without a CUDA onnxruntime wheel for the JetPack, it falls back to the CPU. |
| The whisper.cpp build fails | `/var/log/cogy-speech/build.log`. Out of memory: check the swapfile with `swapon --show`, and keep `BUILD_JOBS=2`. |
| Transcription is slow | Check the power mode with `nvpmodel -q` and that `cogy-speech-power` ran. |
| The installer stops at the firewall | The kernel lacks nftables support: `sudo nft list tables` shows whether it works. |

## Testing

```bash
sudo python3 scripts/verify.py [--test-restart] [--skip-suite]
sudo /opt/cogy-speech/venv/bin/python scripts/benchmark.py [--json bench.json]
python3 -m unittest discover -s speech
```

| Test | Checks |
|---|---|
| [scripts/verify.py](scripts/verify.py) | **Services:** all five running and starting at boot, the three services restarting after any exit, the API starting in the right order, and the power mode. **Network:** listen addresses and firewall rules. **API:** `/health`, a known clip transcribed, and every voice speaking. **API suite:** runs [tests/](tests/) against the service. With `--test-restart`, it also kills the three services and checks that they come back. `--self-test` runs only the API checks; the installer uses it. |
| [tests/](tests/) | pytest suite against the running service: [the JFK clip](tests/data/jfk.wav) transcribes to the expected text as wav, mp3, ogg and webm; every voice returns playable, non-silent wav and mp3; speech transcribes back to its text; `/v1/models` and `/health` report the configured model and voices; uploads over 25 MB are refused with a clean `413` (sized, chunked, and just over the limit) and the service stays healthy; bad input is refused with `400`. Set `COGY_URL=http://host:8820` to test another board. |
| [scripts/benchmark.py](scripts/benchmark.py) | Latency and real-time factor for a 10 s and a 60 s clip, text to speech time per voice for a 200-character sentence, memory per service, GPU load, and board power (VDD_IN) at idle and under load |
| [speech/test_speech.py](speech/test_speech.py) | Unit tests for the API, against simulated whisper-server and voices: access list, formats, refusals, upload limits, voice choice, `/v1/models` and `/health`. They need the packages in [requirements.txt](requirements.txt), but no GPU, models or ffmpeg. |

## Uninstalling

```bash
./uninstall.sh                  # units, firewall rules, ufw rules
./uninstall.sh --remove-files   # also /opt/cogy-speech, /etc/cogy-speech, /var/log/cogy-speech and the user
```

`--remove-files` also deletes the whisper.cpp build, the Python environment
and the models. The board stays on the private network; to leave it, run
`sudo tailscale logout`. System packages, the swapfile and the power mode are
left as they are.

## Repository layout

```
orin/
├── join-network.sh           Step 1: join Cogy Server's private network
├── install.sh                Step 2: install Cogy Speech
├── uninstall.sh              Remove Cogy Speech
├── requirements.txt          Python packages, pinned
├── config/                   Settings, model hashes, systemd units, firewall rules
├── lib/common.sh             Helpers shared by the scripts
├── speech/                   The service and its unit tests
│   ├── api.py                The OpenAI-compatible API: limits, access list, ffmpeg conversion
│   ├── tts_server.py         Keeps the Piper and Kokoro voices loaded
│   ├── config.py             Reads /etc/cogy-speech/speech.env (COGY_CONFIG to override)
│   ├── system.py             Memory, GPU and power readings for /health
│   └── test_speech.py        Unit tests
├── tests/                    pytest suite against the running service, and the JFK clip
└── scripts/                  Checks and benchmark
```

## Contributing

Contributions are welcome. Read [CONTRIBUTING.md](../CONTRIBUTING.md) first: it
covers the rules every change follows, the tests to run and how to open a
pull request. Large AI-generated pull requests will be rejected.

## License

Copyright (C) 2026 CogniTech Systems LTD.

Cogy Speech is licensed under the MIT License. See [LICENSE](../LICENSE).
