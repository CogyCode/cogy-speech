![Cogy Speech: speech to text and text to speech for Cogy AI agents](assets/banners/cogy-speech-banner-1920x1080.jpg)

# Cogy Speech

Cogy Speech turns speech into text and text into speech for the Cogy system.
It serves an OpenAI-compatible API, so any OpenAI client can use it:

- **Speech to text:** a caller sends audio and gets back the text.
- **Text to speech:** a caller sends text and gets back audio, in one of
  several voices.

Cogy Speech runs on its own machine on Cogy Server's private network and uses
local models. Audio and text never leave the network. Its installer puts
everything it needs on the machine: the speech to text server, the voices,
the models, Python, the services and the firewall rules.

Cogy Speech is part of the Cogy system:

- [Cogy Code](https://github.com/CogyCode/cogy-code): secure, self-hosted
  software development with Cogy AI agents.
- [Cogy Server](https://github.com/CogyCode/cogy-server): identity, access and
  governance for Cogy AI agents. It runs the private network, and its model
  server uses Cogy Speech.

## Before you install

**Install Cogy Server first.** Cogy Speech does not work on its own: Cogy
Server runs the private network that Cogy Speech joins, and gives out the join
key.

Then join Cogy Speech's machine to Cogy Server's private network, and install
Cogy Speech with the build's installer.

## Join the private network

The machine must be on Cogy Server's private network (Tailscale, with Cogy
Server as the coordination server) before Cogy Speech is installed. Skip this
if the machine is already on it.

1. In Cogy Server, open **Machines › Add a machine to the network** and create
   a **model machine** join key. Never join with the owner's account.
2. On the machine, run the build's join script from the build directory:

   | Build | Command |
   |---|---|
   | [orin/](orin/) (Bash) | `./join-network.sh --login-server http://<server-ip>:8780` |

   Give Cogy Server's IP address, not a `.local` name: the Tailscale service
   may not resolve mDNS names.

The script installs Tailscale if it is missing, from a signed source, and
joins the network so that the connection survives reboots. It does nothing if
the machine is already joined. It asks for the join key, passes it to
Tailscale through a file, and never writes it to a log or the process list.

Then install Cogy Speech: see the build's README, from **Step 2: Install Cogy
Speech**.

## How it works

```
Caller on Cogy Server's private network
    │  POST /v1/audio/transcriptions  {file}
    │  POST /v1/audio/speech          {input, voice}
    ▼
API (private address, port 8820)
    │  checks the caller and the upload size, converts the audio
    ├──────────────────────────────┐
    ▼                              ▼
Speech to text (local only)    Text to speech (local only)
    │                              │
    ▼                              ▼
Whisper on the GPU             Piper on the CPU, Kokoro on the GPU
```

- **Private:** the API listens only on the machine's private network address,
  and the firewall admits only machines on the private network.
- **Compatible:** the API follows OpenAI's audio endpoints, so existing
  clients work by changing the base URL.
- **Standalone:** nothing else runs on the machine, so the models stay loaded.
- **Unattended:** the services start at boot and restart after a failure.

## Devices

Cogy Speech is not made for one machine. Each build targets a kind of
hardware; the Orin build targets NVIDIA's Jetson Orin modules. The machine
below is the one it has been tested on. It runs the models on the device
itself, with no cloud service.

### NVIDIA Jetson Orin Nano Super

The [Jetson Orin Nano Super](https://developer.nvidia.com/embedded/jetson-orin-nano-developer-kit)
is a small, low-power AI computer for robotics and edge AI:

| | Jetson Orin Nano Super, 8 GB |
|---|---|
| CPU | 6-core Arm Cortex-A78AE, up to 1.7 GHz |
| GPU | 1024-core NVIDIA Ampere, with 32 Tensor Cores |
| AI performance | 67 TOPS (INT8, sparse), NVIDIA's figure |
| Memory | 8 GB LPDDR5, shared by the CPU and GPU |
| Storage | microSD, and an M.2 slot for an NVMe SSD |
| Power | 7–25 W |
| OS | JetPack 7 (L4T R39.2, Ubuntu 24.04), CUDA 13.2 |

**Use in Cogy Speech.** The [orin/](orin/) build runs Whisper large-v3-turbo
(q5_0) on the GPU through whisper.cpp, Piper's British English voices on the
CPU, and Kokoro-82M on the GPU through onnxruntime. Measured in MAXN SUPER
mode, the build:

- is a small, dedicated speech server that can sit on the network next to
  Cogy Server;
- transcribes a 10 s clip in 0.85 s and a 60 s clip in 3.1 s;
- speaks a 200-character sentence (12–14 s of audio) in about 1 s, with
  either engine;
- uses about 5 GB of its 8 GB of memory with every model loaded;
- draws about 7 W idle and up to about 20 W while working.

## Builds

Each build directory is self-contained, with its own installer, configuration,
service code, tests and documentation, so each can be versioned and deployed
independently.

| Build | Platform | Speech to text | Text to speech |
|---|---|---|---|
| [orin/](orin/) | NVIDIA Jetson Orin, CUDA, Ubuntu | whisper.cpp, Whisper large-v3-turbo (q5_0) | Piper (CPU), Kokoro-82M (GPU) |

See the build's README for requirements, installation, the API reference and
operations.

## Conventions

Every build follows these rules:

- **Scripted:** installation, configuration, testing and benchmarking are all
  scripts in the build directory. Nothing is set up by hand.
- **Portable:** no addresses or machine-specific values are committed. A
  machine's own address is discovered at install time. Cogy Server's address
  and join keys are given on the command line.
- **Pinned:** source code is fixed to a commit, models and voices to a
  revision and checked against their SHA-256 hashes, and Python packages to a
  version.
- **Re-runnable:** installers can be run again safely, and uninstallers remove
  everything they added.

## Contributing

Contributions are welcome. Read [CONTRIBUTING.md](CONTRIBUTING.md) first: it
covers the rules every change follows, the tests to run and how to open a
pull request. Large AI-generated pull requests will be rejected.

## License

Copyright (C) 2026 CogniTech Systems LTD.

Cogy Speech is licensed under the MIT License. See [LICENSE](LICENSE).
