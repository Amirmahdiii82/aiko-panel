#!/usr/bin/env bash
# Verify that .env is configured and all aiko-panel accesses work.
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_FILE="${AIKO_ENV_FILE:-$ROOT_DIR/.env}"

echo "==> Checking aiko-panel access..."

if [[ ! -f "$ENV_FILE" ]]; then
  echo "[FAIL] .env file not found at $ENV_FILE"
  echo "       Copy the .env file provided by the owner into $ROOT_DIR/.env"
  exit 1
fi

set -a
# shellcheck disable=SC1090
source "$ENV_FILE"
set +a
echo "[OK]   Loaded $ENV_FILE"

PANEL_URL="${PANEL_URL:-https://aiko.infinitcode.ir}"
if curl -fsS --max-time 15 "${PANEL_URL%/}/healthz" >/dev/null; then
  echo "[OK]   Panel healthz reachable at ${PANEL_URL%/}/healthz"
else
  echo "[WARN] Panel healthz failed at ${PANEL_URL%/}/healthz"
fi

if [[ -n "${DEPLOY_SECRET:-}" ]]; then
  echo "[OK]   DEPLOY_SECRET is set (direct deploy via scripts/panel-deploy.sh ready)"
else
  echo "[WARN] DEPLOY_SECRET is empty (GitHub Actions #deploy still works if repo secret is set)"
fi

if [[ -n "${AEZA_SSH_HOST:-}" ]]; then
  if bash "$ROOT_DIR/scripts/aeza-ssh.sh" cmd "echo ssh-ok" 2>/dev/null | grep -q "ssh-ok"; then
    echo "[OK]   Aeza SSH connected (${AEZA_SSH_USER:-root}@${AEZA_SSH_HOST}:${AEZA_SSH_PORT:-22})"
  else
    echo "[FAIL] Aeza SSH failed (${AEZA_SSH_USER:-root}@${AEZA_SSH_HOST}:${AEZA_SSH_PORT:-22})"
    echo "       Make sure your public SSH key (~/.ssh/id_ed25519.pub) was added to the server."
  fi
else
  echo "[WARN] AEZA_SSH_HOST is empty in .env"
fi

echo "==> Done."
