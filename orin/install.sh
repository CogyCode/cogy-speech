#!/usr/bin/env bash
# Installs Cogy Speech on an NVIDIA Jetson Orin (JetPack 6 or 7): whisper.cpp
# speech to text on the GPU, Piper and Kokoro text to speech, and an
# OpenAI-compatible API on this machine's private network address, started at
# boot and restarted on a crash. Names, ports, models and voices:
# config/settings.env.
#
# Run join-network.sh first: this machine must be on Cogy Server's private
# network. Safe to re-run; each step is skipped when already done.
#   1. Checks: Jetson, CUDA toolkit, private network
#   2. A previous CogySpeech install (cogyspeech-* units) is replaced
#   3. System packages, and swap for the CUDA build
#   4. Service user and directories
#   5. whisper.cpp at a pinned commit, built for CUDA
#   6. Python environment (requirements.txt), and onnxruntime-gpu for Kokoro
#   7. Models and voices (pinned, SHA-256 checked)
#   8. Firewall: the API port is reachable only from ALLOW_FROM
#   9. The service code and its settings (CONFIG_DIR/speech.env)
#  10. systemd units: power mode, speech to text and text to speech on
#      127.0.0.1, the API on the private address; start at boot, restart on
#      failure
#  11. Self-test: /health, a known clip transcribed, speech from every voice
#
# Usage: ./install.sh
set -euo pipefail
# Under pipefail, a pipeline whose reader exits early (grep -q, head, awk
# exit) fails intermittently when the writer gets SIGPIPE. Readers here
# consume their whole input: grep >/dev/null, sed -n 1p, awk with a flag.

REPO_DIR=$(cd "$(dirname "$0")" && pwd)
. "$REPO_DIR/lib/common.sh"
[ -n "${ALLOW_FROM// /}" ] || fail "ALLOW_FROM is empty: set it in config/settings.env, then re-run."

[ "$(uname -s)" = Linux ] && [ "$(uname -m)" = aarch64 ] && [ -f /etc/nv_tegra_release ] ||
    fail "This build runs on an NVIDIA Jetson (no /etc/nv_tegra_release here)"

# Joining the private network is a separate step (join-network.sh).
if [ -z "$(private_ip)" ]; then
    fail "This machine is not on Cogy Server's private network. Run join-network.sh first:
    ./join-network.sh --login-server http://<server-ip>:8780"
fi

require_root "$@"

mkdir -p "$LOG_DIR"
exec > >(tee "$LOG_DIR/install.log") 2>&1

UNITS="$POWER_SERVICE_NAME $STT_SERVICE_NAME $TTS_SERVICE_NAME $SERVICE_NAME"
WHISPER_DIR="$INSTALL_DIR/whisper.cpp"
read -r -a PIPER_ARR <<<"$PIPER_VOICES"
[ "${#PIPER_ARR[@]}" -gt 0 ] || fail 'PIPER_VOICES is empty: at least one Piper voice is needed'

trap 'printf "\n\033[31mINSTALL FAILED (line %s). Log: %s\033[0m\n" "$LINENO" "$LOG_DIR/install.log" >&2' ERR

# --- 1. Checks ----------------------------------------------------------------------
step 'Checks'
info "L4T: $(sed -n 1p /etc/nv_tegra_release)"
[ -x "$NVCC" ] || fail "No CUDA compiler at $NVCC: install the JetPack CUDA toolkit (sudo apt install nvidia-jetpack)"
info "CUDA: $("$NVCC" --version | sed -n 's/.*release \([0-9.]*\).*/\1/p')"
PRIVATE_IP=$(private_ip)
info "Private address: $PRIVATE_IP"
# A model machine key joins as a tagged node; an owner's account does not.
if tailscale status --self --json 2>/dev/null | grep '"Tags"' >/dev/null; then
    info 'Joined as a tagged machine'
else
    warn 'this machine has no tags: it may have joined with a user account, not a model machine key'
fi

# --- 2. A previous CogySpeech install ---------------------------------------------------
# Earlier versions installed cogyspeech-* units in /opt/cogyspeech. Their
# models are moved here so they are not downloaded again; whisper.cpp is
# rebuilt, because its build holds absolute paths.
if ls "$SYSTEMD_DIR"/cogyspeech-*.service >/dev/null 2>&1 || [ -d /opt/cogyspeech ]; then
    step 'Replacing the previous CogySpeech install'
    for unit in cogyspeech-api cogyspeech-tts cogyspeech-whisper cogyspeech-power; do
        if [ -f "$SYSTEMD_DIR/$unit.service" ]; then
            systemctl disable --now "$unit" >/dev/null 2>&1 || true
            rm -f "$SYSTEMD_DIR/$unit.service"
            info "Removed unit $unit"
        fi
    done
    systemctl daemon-reload
    if command -v ufw >/dev/null 2>&1; then
        for n in $(ufw status numbered 2>/dev/null | grep -F 'cogyspeech' | sed -E 's/^\[ *([0-9]+)\].*/\1/' | sort -rn); do
            ufw --force delete "$n" >/dev/null
        done
    fi
    if [ -d /opt/cogyspeech/models ] && [ ! -d "$MODELS_DIR" ]; then
        mkdir -p "$INSTALL_DIR"
        mv /opt/cogyspeech/models "$MODELS_DIR"
        info "Moved the models to $MODELS_DIR"
    fi
    rm -rf --one-file-system /opt/cogyspeech /etc/cogyspeech
    if id cogyspeech >/dev/null 2>&1; then userdel cogyspeech 2>/dev/null || true; fi
    info 'Done'
fi

# Stop the services before replacing their files.
for unit in $SERVICE_NAME $TTS_SERVICE_NAME $STT_SERVICE_NAME; do
    if systemctl is-active "$unit" >/dev/null 2>&1; then
        info "Stopping $unit"
        systemctl stop "$unit"
    fi
done

# --- 3. System packages and swap ----------------------------------------------------------
step 'System packages'
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq build-essential cmake git curl ca-certificates nftables \
    python3 python3-venv python3-dev libsndfile1 >/dev/null
python3 -c 'import sys; sys.exit(sys.version_info < (3, 10))' || fail "Python 3.10 or later needed: $(python3 --version)"
info "$(python3 --version), $(cmake --version | sed -n 1p), $(nft --version)"

step 'Swap'
swap_mb=$(( $(awk '/^SwapTotal/ { print $2 }' /proc/meminfo) / 1024 ))
if [ "$swap_mb" -lt $(( SWAP_GB * 1024 - 500 )) ]; then
    info "Only $swap_mb MB of swap; adding a $SWAP_GB GB swapfile at $SWAP_FILE (the CUDA build needs it)"
    if [ ! -f "$SWAP_FILE" ]; then
        fallocate -l "${SWAP_GB}G" "$SWAP_FILE"
        chmod 600 "$SWAP_FILE"
        mkswap "$SWAP_FILE" >/dev/null
    fi
    swapon "$SWAP_FILE" 2>/dev/null || true
    grep "^$SWAP_FILE " /etc/fstab >/dev/null || echo "$SWAP_FILE none swap sw 0 0" >>/etc/fstab
else
    info "$swap_mb MB of swap"
fi

# --- 4. Service user and directories -------------------------------------------------------
step "Service user $SERVICE_USER"
if id "$SERVICE_USER" >/dev/null 2>&1; then
    info 'Already exists'
else
    useradd --system --user-group --home-dir "$INSTALL_DIR" --no-create-home \
        --shell /usr/sbin/nologin --comment "$NAME" "$SERVICE_USER"
    info 'Created'
fi
usermod -a -G video,render "$SERVICE_USER"
install -d -m 0755 -o root -g root "$INSTALL_DIR" "$MODELS_DIR"
install -d -m 0750 -o root -g "$SERVICE_USER" "$CONFIG_DIR"
install -d -m 0750 -o "$SERVICE_USER" -g "$SERVICE_USER" "$LOG_DIR"

# --- 5. whisper.cpp --------------------------------------------------------------------------
step "whisper.cpp ${WHISPER_CPP_COMMIT:0:7}, CUDA sm_$CUDA_ARCH"
stamp="$WHISPER_DIR/build/cogy-speech-commit.txt"
if [ -x "$WHISPER_DIR/build/bin/whisper-server" ] && [ "$(cat "$stamp" 2>/dev/null)" = "$WHISPER_CPP_COMMIT" ]; then
    info 'Already built'
else
    [ -d "$WHISPER_DIR/.git" ] || git clone -q "$WHISPER_CPP_REPO" "$WHISPER_DIR"
    git -C "$WHISPER_DIR" -c safe.directory="$WHISPER_DIR" fetch -q origin
    git -C "$WHISPER_DIR" -c safe.directory="$WHISPER_DIR" checkout -q --force "$WHISPER_CPP_COMMIT"
    got=$(git -C "$WHISPER_DIR" -c safe.directory="$WHISPER_DIR" rev-parse HEAD)
    [ "$got" = "$WHISPER_CPP_COMMIT" ] || fail "whisper.cpp is at $got, expected $WHISPER_CPP_COMMIT"
    info "Building with $BUILD_JOBS jobs: about an hour on an Orin Nano. Log: $LOG_DIR/build.log"
    rm -rf "$WHISPER_DIR/build"
    {
        PATH="$(dirname "$NVCC"):$PATH" cmake -S "$WHISPER_DIR" -B "$WHISPER_DIR/build" \
            -DGGML_CUDA=ON -DCMAKE_BUILD_TYPE=Release -DCMAKE_CUDA_ARCHITECTURES="$CUDA_ARCH" \
            -DCMAKE_CUDA_COMPILER="$NVCC"
        cmake --build "$WHISPER_DIR/build" --target whisper-server -- -j"$BUILD_JOBS"
    } >"$LOG_DIR/build.log" 2>&1 || fail "whisper.cpp build failed; see $LOG_DIR/build.log"
    echo "$WHISPER_CPP_COMMIT" >"$stamp"
    info "Built $WHISPER_DIR/build/bin/whisper-server"
fi

# --- 6. Python environment -------------------------------------------------------------------
step "Python environment $VENV_DIR"
[ -x "$VENV_DIR/bin/python" ] || python3 -m venv "$VENV_DIR"
"$VENV_DIR/bin/pip" install -q --upgrade pip
"$VENV_DIR/bin/pip" install -q -r "$REPO_DIR/requirements.txt"
kokoro_device=$KOKORO_DEVICE
if [ "$KOKORO_ENABLED" = 1 ] && [ "$KOKORO_DEVICE" = cuda ]; then
    # Piper and Kokoro depend on the CPU onnxruntime from PyPI; replace it
    # with NVIDIA's Jetson CUDA build. Both wheels own the same module
    # directory, so remove both before installing the GPU one.
    l4t_major=$(sed -n 's/^# R\([0-9]*\).*/\1/p' /etc/nv_tegra_release)
    if [ "${l4t_major:-0}" -ge 38 ]; then index=$ONNXRUNTIME_GPU_INDEX_JP7; else index=$ONNXRUNTIME_GPU_INDEX_JP6; fi
    if "$VENV_DIR/bin/python" -c 'import onnxruntime as o, sys; sys.exit("CUDAExecutionProvider" not in o.get_available_providers())' 2>/dev/null; then
        info 'onnxruntime-gpu already installed'
    else
        info "Installing onnxruntime-gpu from $index"
        wheels=$(mktemp -d)
        if "$VENV_DIR/bin/pip" download -q --no-deps -d "$wheels" --index-url "$index" onnxruntime-gpu; then
            "$VENV_DIR/bin/pip" uninstall -y -q onnxruntime onnxruntime-gpu
            "$VENV_DIR/bin/pip" install -q --no-deps "$wheels"/onnxruntime_gpu-*.whl
        else
            warn 'no onnxruntime-gpu wheel for this JetPack: Kokoro will run on the CPU (slow)'
            kokoro_device=cpu
        fi
        rm -rf "$wheels"
    fi
fi
info "$("$VENV_DIR/bin/python" --version); packages from requirements.txt; Kokoro on $kokoro_device"

# --- 7. Models and voices --------------------------------------------------------------------
step 'Models and voices'
get_model "$WHISPER_MODEL_REPO/resolve/$WHISPER_MODEL_REVISION/ggml-$WHISPER_MODEL_ID.bin" "whisper/ggml-$WHISPER_MODEL_ID.bin"
for voice in "${PIPER_ARR[@]}"; do
    # en_GB-jenny_dioco-medium is at en/en_GB/jenny_dioco/medium/
    locale=${voice%%-*}; rest=${voice#*-}; quality=${rest##*-}; speaker=${rest%-*}
    base="$PIPER_VOICES_REPO/resolve/$PIPER_VOICES_REVISION/${locale%%_*}/$locale/$speaker/$quality"
    get_model "$base/$voice.onnx" "piper/$voice.onnx"
    get_model "$base/$voice.onnx.json" "piper/$voice.onnx.json"
done
if [ "$KOKORO_ENABLED" = 1 ]; then
    get_model "$KOKORO_URL/kokoro-v1.0.onnx" kokoro/kokoro-v1.0.onnx
    get_model "$KOKORO_URL/voices-v1.0.bin" kokoro/voices-v1.0.bin
fi
info "On disk: $(du -sh "$MODELS_DIR" | cut -f1)"

# --- 8. Firewall ---------------------------------------------------------------------------
step "Firewall: port $PORT from $ALLOW_FROM only"
NFT=$(command -v nft)
ALLOW_ELEMENTS=$(echo "$ALLOW_FROM" | xargs | sed 's/ /, /g')
render "$REPO_DIR/config/firewall.nft" "$CONFIG_DIR/firewall.nft"
"$NFT" -c -f "$CONFIG_DIR/firewall.nft" ||
    fail "firewall.nft does not load: this kernel may lack nftables support ($CONFIG_DIR/firewall.nft)"
render "$REPO_DIR/config/$FIREWALL_SERVICE_NAME.service" "$SYSTEMD_DIR/$FIREWALL_SERVICE_NAME.service"
systemctl daemon-reload
systemctl enable "$FIREWALL_SERVICE_NAME" >/dev/null 2>&1
systemctl restart "$FIREWALL_SERVICE_NAME"
info "nftables table inet $NFT_TABLE loaded"
# ufw, when active, drops what it does not allow, whatever this table accepts.
if command -v ufw >/dev/null 2>&1 && ufw status | grep '^Status: active' >/dev/null; then
    for src in $ALLOW_FROM; do
        ufw allow proto tcp from "$src" to any port "$PORT" comment "$NAME" >/dev/null
    done
    info "ufw is active: allowed port $PORT from $ALLOW_FROM"
fi

# --- 9. The service and its settings ----------------------------------------------------------
step "$NAME service code"
rm -rf "$INSTALL_DIR/speech"
install -d -m 0755 "$INSTALL_DIR/speech"
# Every module of the service; the unit tests stay in the repository.
for py in "$REPO_DIR"/speech/*.py; do
    case "$(basename "$py")" in test_*) continue ;; esac
    install -m 0644 "$py" "$INSTALL_DIR/speech/"
done
cat >"$ENV_FILE" <<EOF
# $NAME settings, written by install.sh from config/settings.env. Change
# config/settings.env and re-run install.sh rather than editing this file.

# The API: the only $NAME listener on the network.
COGY_BIND_HOST=$PRIVATE_IP
COGY_PORT=$PORT
COGY_ALLOWED_IPS="$ALLOW_FROM"
COGY_PREFIX=$INSTALL_DIR
COGY_MAX_UPLOAD_MB=$MAX_UPLOAD_MB
COGY_MAX_INPUT_CHARS=$MAX_INPUT_CHARS

# Speech to text (whisper-server, 127.0.0.1 only).
WHISPER_HOST=127.0.0.1
WHISPER_PORT=$STT_PORT
WHISPER_MODEL=$MODELS_DIR/whisper/ggml-$WHISPER_MODEL_ID.bin
WHISPER_MODEL_NAME=whisper-$WHISPER_MODEL_ID
WHISPER_LANGUAGE=$WHISPER_LANGUAGE
WHISPER_THREADS=$WHISPER_THREADS

# Text to speech (127.0.0.1 only).
TTS_HOST=127.0.0.1
TTS_PORT=$TTS_PORT
TTS_THREADS=$TTS_THREADS
PIPER_VOICES="$PIPER_VOICES"
TTS_DEFAULT_VOICE=${PIPER_ARR[0]}
KOKORO_ENABLED=$KOKORO_ENABLED
KOKORO_VOICES="$KOKORO_VOICES"
KOKORO_LANG=$KOKORO_LANG
KOKORO_DEVICE=$kokoro_device
EOF
chown root:"$SERVICE_USER" "$ENV_FILE"
chmod 0640 "$ENV_FILE"
# Everything under INSTALL_DIR is owned by root and readable by the services.
chown -R root:root "$INSTALL_DIR"
chmod -R a+rX "$INSTALL_DIR"
info "Installed to $INSTALL_DIR/speech; settings $ENV_FILE"

# --- 10. systemd units -----------------------------------------------------------------------
step "systemd units"
# The power mode's id in this board's nvpmodel.conf.
power_mode=$POWER_MODE
POWER_MODE_ID=$(sed -n "s/.*POWER_MODEL ID=\([0-9]*\) NAME=$power_mode .*/\1/p" /etc/nvpmodel.conf | sed -n 1p)
if [ -z "$POWER_MODE_ID" ]; then
    power_mode=MAXN
    POWER_MODE_ID=$(sed -n "s/.*POWER_MODEL ID=\([0-9]*\) NAME=$power_mode .*/\1/p" /etc/nvpmodel.conf | sed -n 1p)
fi
[ -n "$POWER_MODE_ID" ] || fail "No $POWER_MODE or MAXN mode in /etc/nvpmodel.conf"
POWER_MODE=$power_mode
info "Power mode $POWER_MODE (id $POWER_MODE_ID)"
for unit in $UNITS; do
    render "$REPO_DIR/config/$unit.service" "$SYSTEMD_DIR/$unit.service"
done
systemctl daemon-reload
# shellcheck disable=SC2086
systemctl enable $UNITS >/dev/null 2>&1
systemctl restart "$POWER_SERVICE_NAME"
systemctl restart "$STT_SERVICE_NAME" "$TTS_SERVICE_NAME"
systemctl restart "$SERVICE_NAME"
info "Started, and enabled at boot: $UNITS"

# --- 11. Self-test ----------------------------------------------------------------------------
step 'Self-test'
trap - ERR
"$VENV_DIR/bin/python" "$REPO_DIR/scripts/verify.py" --self-test ||
    fail "Self-test failed; see journalctl -u $SERVICE_NAME -u $STT_SERVICE_NAME -u $TTS_SERVICE_NAME"

base="http://$PRIVATE_IP:$PORT"
printf '\n\033[32m%s is installed.\033[0m\n' "$NAME"
echo "  Speech to text: POST $base/v1/audio/transcriptions"
echo "  Text to speech: POST $base/v1/audio/speech"
echo "  Models:         GET  $base/v1/models"
echo "  Health:         GET  $base/health"
echo "  Model, voices:  whisper-$WHISPER_MODEL_ID; $PIPER_VOICES$([ "$KOKORO_ENABLED" = 1 ] && echo " $KOKORO_VOICES (Kokoro)")"
echo "  Logs:           $LOG_DIR, journalctl -u $SERVICE_NAME -u $STT_SERVICE_NAME -u $TTS_SERVICE_NAME"
