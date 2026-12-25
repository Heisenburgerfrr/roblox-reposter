#!/usr/bin/env bash
set -euo pipefail

# One-command auto-updater for roblox-reposter on Azure VM (memoxz)
# Usage: ./update.sh [branch]

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BRANCH="${1:-main}"
VENV_PY="${APP_DIR}/venv/bin/python3"
VENV_PIP="${APP_DIR}/venv/bin/pip"
# Restart worker BEFORE bot so triggering /update from Telegram doesn't kill
# update.sh mid-run before the worker is restarted.
SERVICES=("roblox-worker.service" "roblox-bot.service")

cd "$APP_DIR"

echo "==> [1/6] Checking current version..."
PREV_COMMIT="$(git rev-parse HEAD)"
REQ_BEFORE="$(sha256sum requirements.txt 2>/dev/null | awk '{print $1}' || echo 'none')"

echo "==> [2/6] Pulling latest from origin/${BRANCH}..."
git fetch origin "$BRANCH"
NEXT_COMMIT="$(git rev-parse "origin/${BRANCH}")"

if [[ "$PREV_COMMIT" == "$NEXT_COMMIT" ]]; then
  echo "Already up to date (${PREV_COMMIT:0:7}). Nothing to do."
  exit 0
fi

rollback() {
  echo "!! Update failed — rolling back to ${PREV_COMMIT:0:7}..."
  git reset --hard "$PREV_COMMIT"
  for svc in "${SERVICES[@]}"; do
    if systemctl list-unit-files "$svc" &>/dev/null; then
      sudo systemctl restart "$svc" || true
    fi
  done
  exit 1
}

git reset --hard "origin/${BRANCH}"
chmod +x "${APP_DIR}/update.sh"

echo "==> [3/6] Checking Python dependencies & yt-dlp..."
REQ_AFTER="$(sha256sum requirements.txt 2>/dev/null | awk '{print $1}' || echo 'none')"
if [[ "$REQ_BEFORE" != "$REQ_AFTER" ]] && [[ -f requirements.txt ]]; then
  echo "requirements.txt changed — installing updated packages..."
  "$VENV_PIP" install --no-cache-dir -r requirements.txt || rollback
else
  echo "requirements.txt unchanged — skipping full pip install."
fi
# Always keep yt-dlp current for TikTok / IG / YT extractor fixes
"$VENV_PIP" install --no-cache-dir -q -U yt-dlp || true

echo "==> [4/6] Running Python syntax check..."
"$VENV_PY" -m compileall -q . || rollback

echo "==> [5/6] Syncing systemd units & restarting services..."
UNIT_CHANGED=0
if [[ -d "${APP_DIR}/systemd" ]]; then
  for unit_file in "${APP_DIR}"/systemd/*.service; do
    [[ -f "$unit_file" ]] || continue
    target="/etc/systemd/system/$(basename "$unit_file")"
    if ! cmp -s "$unit_file" "$target" 2>/dev/null; then
      sudo cp "$unit_file" "$target"
      UNIT_CHANGED=1
    fi
  done
  if [[ "$UNIT_CHANGED" -eq 1 ]]; then
    sudo systemctl daemon-reload
  fi
fi

for svc in "${SERVICES[@]}"; do
  if systemctl list-unit-files "$svc" &>/dev/null; then
    sudo systemctl restart "$svc" || rollback
  else
    echo "Warning: ${svc} is not installed yet — skipping restart."
  fi
done

echo "==> [6/6] Verifying service health..."
sleep 3
for svc in "${SERVICES[@]}"; do
  if systemctl list-unit-files "$svc" &>/dev/null; then
    if ! systemctl is-active --quiet "$svc"; then
      echo "ERROR: ${svc} failed to stay active!"
      sudo journalctl -u "$svc" -n 20 --no-pager || true
      rollback
    fi
    echo "OK: ${svc} is active."
  fi
done

echo "Done! Updated ${PREV_COMMIT:0:7} -> ${NEXT_COMMIT:0:7}."
