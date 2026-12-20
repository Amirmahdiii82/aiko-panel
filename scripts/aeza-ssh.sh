#!/usr/bin/env bash
# Safe SSH wrapper for the Aeza server running aiko-panel.
# Reads AEZA_SSH_HOST, AEZA_SSH_PORT, AEZA_SSH_USER, AEZA_SSH_KEY from .env
#
# Usage:
#   bash scripts/aeza-ssh.sh status          # systemd service status + healthz
#   bash scripts/aeza-ssh.sh logs [N]        # last N lines of aiko-panel logs (default 100)
#   bash scripts/aeza-ssh.sh restart         # restart aiko-panel service
#   bash scripts/aeza-ssh.sh backup          # trigger immediate DB backup on server
#   bash scripts/aeza-ssh.sh cmd "<command>" # run an arbitrary command on the server
#   bash scripts/aeza-ssh.sh shell           # open interactive SSH shell
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_FILE="${AIKO_ENV_FILE:-$ROOT_DIR/.env}"

if [[ -f "$ENV_FILE" ]]; then
  set -a
  # shellcheck disable=SC1090
  source "$ENV_FILE"
  set +a
fi

: "${AEZA_SSH_HOST:?Set AEZA_SSH_HOST in .env}"
AEZA_SSH_PORT="${AEZA_SSH_PORT:-22}"
AEZA_SSH_USER="${AEZA_SSH_USER:-root}"
AEZA_SSH_KEY="${AEZA_SSH_KEY:-$HOME/.ssh/id_ed25519}"
AEZA_SSH_KEY="${AEZA_SSH_KEY/#\~/$HOME}"

SSH_OPTS=(
  -p "$AEZA_SSH_PORT"
  -o BatchMode=yes
  -o ConnectTimeout=15
  -o ServerAliveInterval=30
)
if [[ -f "$AEZA_SSH_KEY" ]]; then
  SSH_OPTS+=(-i "$AEZA_SSH_KEY" -o IdentitiesOnly=yes)
fi

TARGET="${AEZA_SSH_USER}@${AEZA_SSH_HOST}"
ACTION="${1:-status}"
shift || true

case "$ACTION" in
  status)
    ssh "${SSH_OPTS[@]}" "$TARGET" 'systemctl is-active aiko-panel aiko-panel-deploy caddy; curl -fsS http://127.0.0.1:8020/healthz; echo; cat /opt/aiko-panel/.deployed 2>/dev/null || true'
    ;;
  logs)
    LINES="${1:-100}"
    ssh "${SSH_OPTS[@]}" "$TARGET" "journalctl -u aiko-panel -n ${LINES} --no-pager"
    ;;
  restart)
    ssh "${SSH_OPTS[@]}" "$TARGET" 'sudo systemctl restart aiko-panel && sleep 2 && curl -fsS http://127.0.0.1:8020/healthz && echo'
    ;;
  backup)
    ssh "${SSH_OPTS[@]}" "$TARGET" 'cd /opt/aiko-panel && sudo -u aiko .venv/bin/python -m app backup'
    ;;
  cmd)
    [[ $# -gt 0 ]] || { echo "Usage: $0 cmd \"<remote command>\""; exit 1; }
    ssh "${SSH_OPTS[@]}" "$TARGET" "$*"
    ;;
  shell)
    exec ssh -p "$AEZA_SSH_PORT" ${AEZA_SSH_KEY:+-i "$AEZA_SSH_KEY"} "$TARGET"
    ;;
  *)
    echo "Unknown action: $ACTION"
    echo "Valid actions: status | logs [N] | restart | backup | cmd \"...\" | shell"
    exit 1
    ;;
esac
