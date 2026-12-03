#!/usr/bin/env bash
# Install/upgrade portable EventEdge systemd units. Idempotent.
# Usage: sudo REPO_ROOT=/opt/eventedge RUN_USER=eventedge ./install.sh
set -euo pipefail

UNIT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_ROOT="${REPO_ROOT:-/opt/eventedge}"
RUN_USER="${RUN_USER:-${SUDO_USER:-$(id -un)}}"
SYSTEMD_DIR="${SYSTEMD_DIR:-/etc/systemd/system}"

escape_sed() {
    printf '%s' "$1" | sed -e 's/[\/&|]/\\&/g'
}

ESC_REPO_ROOT="$(escape_sed "$REPO_ROOT")"
ESC_RUN_USER="$(escape_sed "$RUN_USER")"

# Disable and remove retired EventEdge systemd units on upgrade.
RETIRED_UNITS=(
    trade-preflight.timer
    trade-preflight.service
    trade-rerun.path
    trade-rerun.service
)
for unit in "${RETIRED_UNITS[@]}"; do
    systemctl disable --now "$unit" 2>/dev/null || true
    rm -f "$SYSTEMD_DIR/$unit"
done

# Render and install active portable units.
for unit in trade.service trade.timer; do
    sed \
        -e "s|@REPO_ROOT@|${ESC_REPO_ROOT}|g" \
        -e "s|@RUN_USER@|${ESC_RUN_USER}|g" \
        "$UNIT_DIR/$unit" > "$SYSTEMD_DIR/$unit"
done

systemctl daemon-reload
systemctl enable --now trade.timer

echo "--- installed (REPO_ROOT=$REPO_ROOT RUN_USER=$RUN_USER):"
systemctl list-timers trade.timer --no-pager
