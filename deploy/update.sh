#!/usr/bin/env bash
# =============================================================================
# Trading Executioner v4 — Update deployed app
#
# Run this whenever you push new code to the VPS:
#   bash deploy/update.sh
#
# What it does:
#   1. Pulls latest code from git
#   2. Re-installs Python dependencies (if requirements.txt changed)
#   3. Rebuilds the React frontend (if frontend source changed)
#   4. Restarts the systemd service
# =============================================================================

set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

echo "==> Trading Executioner v4 — update"

# -----------------------------------------------------------------------------
# 1. Pull latest code
# -----------------------------------------------------------------------------
if git -C "$APP_DIR" rev-parse --git-dir &>/dev/null 2>&1; then
    echo "==> Pulling latest code..."
    git -C "$APP_DIR" pull
else
    echo "    (Not a git repo — skipping git pull. Copy files manually if needed.)"
fi

# -----------------------------------------------------------------------------
# 2. Python dependencies
# -----------------------------------------------------------------------------
echo "==> Syncing Python dependencies..."
source "$APP_DIR/.venv/bin/activate"
pip install --quiet --upgrade pip
pip install --quiet -r "$APP_DIR/requirements.txt"
echo "    Done."

# -----------------------------------------------------------------------------
# 3. React frontend
# -----------------------------------------------------------------------------
echo "==> Rebuilding React frontend..."
cd "$APP_DIR/frontend"
npm ci --silent
npm run build
cd "$APP_DIR"
echo "    Done."

# -----------------------------------------------------------------------------
# 4. Restart service
# -----------------------------------------------------------------------------
echo "==> Restarting service..."
sudo systemctl restart executioner
sleep 2
sudo systemctl status executioner --no-pager -l

echo ""
echo "==> Update complete. Follow logs: sudo journalctl -fu executioner"
