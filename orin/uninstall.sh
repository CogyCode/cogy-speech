#!/usr/bin/env bash
# Removes Cogy Speech, as installed by install.sh.
#
# Always removes the systemd units (the API, speech to text, text to speech,
# the power mode and the firewall rules) and the ufw rules install.sh added.
# Files (whisper.cpp, the Python environment, the models, settings, logs) and
# the service user are kept unless --remove-files is given, so a re-install
# does not build whisper.cpp or download the models again.
# Left in place: the machine's membership of Cogy Server's private network
# (run "sudo tailscale logout" to leave it), system packages, the swapfile
# and the power mode last set.
#
# Usage: ./uninstall.sh [--remove-files]
set -euo pipefail

REPO_DIR=$(cd "$(dirname "$0")" && pwd)
. "$REPO_DIR/lib/common.sh"

REMOVE_FILES=0
case "${1:-}" in
    '') ;;
    --remove-files) REMOVE_FILES=1 ;;
    -h|--help) sed -n '2,13p' "$0"; exit 0 ;;
    *) fail "Unknown option: $1 (see --help)" ;;
esac
require_root "$@"

for unit in "$SERVICE_NAME" "$TTS_SERVICE_NAME" "$STT_SERVICE_NAME" "$POWER_SERVICE_NAME" "$FIREWALL_SERVICE_NAME"; do
    if [ -f "$SYSTEMD_DIR/$unit.service" ]; then
        echo "Removing unit $unit"
        systemctl disable --now "$unit" >/dev/null 2>&1 || true
        rm -f "$SYSTEMD_DIR/$unit.service"
    fi
done
systemctl daemon-reload
nft delete table inet "$NFT_TABLE" 2>/dev/null || true

if command -v ufw >/dev/null 2>&1; then
    # Delete by number, highest first so the remaining numbers stay valid,
    # every rule commented with $NAME.
    for n in $(ufw status numbered 2>/dev/null | grep -F "# $NAME" | sed -E 's/^\[ *([0-9]+)\].*/\1/' | sort -rn); do
        echo "Removing ufw rule $n"
        ufw --force delete "$n" >/dev/null
    done
fi

if [ "$REMOVE_FILES" -eq 1 ]; then
    for dir in "$INSTALL_DIR" "$CONFIG_DIR" "$LOG_DIR"; do
        if [ -d "$dir" ]; then
            echo "Deleting $dir"
            rm -rf --one-file-system "$dir"
        fi
    done
    if id "$SERVICE_USER" >/dev/null 2>&1; then
        echo "Removing user $SERVICE_USER"
        userdel "$SERVICE_USER"
    fi
fi

printf '\033[32m%s uninstalled.\033[0m\n' "$NAME"
