#!/usr/bin/env bash
# Deploy the current committed HEAD directly to production using .env credentials.
# Wraps deploy/push-release.sh (HMAC-signed upload to https://aiko.infinitcode.ir/__deploy).
# No SSH required.
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_FILE="${AIKO_ENV_FILE:-$ROOT_DIR/.env}"

if [[ -f "$ENV_FILE" ]]; then
  set -a
  # shellcheck disable=SC1090
  source "$ENV_FILE"
  set +a
fi

: "${DEPLOY_SECRET:?Set DEPLOY_SECRET in .env (value from /etc/aiko-panel/deploy.env on the server)}"
export DEPLOY_SECRET
export DEPLOY_URL="${DEPLOY_URL:-https://aiko.infinitcode.ir/__deploy}"

cd "$ROOT_DIR"
exec bash deploy/push-release.sh
