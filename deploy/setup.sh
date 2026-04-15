#!/usr/bin/env bash
# =============================================================================
# Trading Executioner v4 — First-time VPS setup
#
# Run this once on the VPS from the project root:
#   bash deploy/setup.sh
#
# Prerequisites (install manually before running):
#   sudo apt update && sudo apt install -y python3.11 python3.11-venv nodejs npm
# =============================================================================

set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SERVICE_USER="${SERVICE_USER:-$(whoami)}"

echo "==> Trading Executioner v4 — setup"
echo "    App directory:  $APP_DIR"
echo "    Service user:   $SERVICE_USER"
echo ""

# -----------------------------------------------------------------------------
# 1. Python virtual environment
# -----------------------------------------------------------------------------
echo "==> Creating Python virtual environment..."
python3 -m venv "$APP_DIR/.venv"
source "$APP_DIR/.venv/bin/activate"
pip install --quiet --upgrade pip
pip install --quiet -r "$APP_DIR/requirements.txt"
echo "    Done."

# -----------------------------------------------------------------------------
# 2. React frontend
# -----------------------------------------------------------------------------
echo "==> Building React frontend..."
cd "$APP_DIR/frontend"
npm ci --silent
npm run build
cd "$APP_DIR"
echo "    Done — frontend/dist/ ready."

# -----------------------------------------------------------------------------
# 3. .env file
# -----------------------------------------------------------------------------
if [ ! -f "$APP_DIR/.env" ]; then
    cp "$APP_DIR/.env.example" "$APP_DIR/.env"
    echo ""
    echo "    IMPORTANT: .env created from .env.example."
    echo "    You must edit it before starting the service:"
    echo "      nano $APP_DIR/.env"
    echo ""
fi

# -----------------------------------------------------------------------------
# 4. systemd service
# -----------------------------------------------------------------------------
echo "==> Installing systemd service..."

# Substitute placeholders in the template
sed \
    -e "s|__APP_DIR__|$APP_DIR|g" \
    -e "s|__SERVICE_USER__|$SERVICE_USER|g" \
    "$APP_DIR/deploy/executioner.service" \
    > /tmp/executioner.service

sudo cp /tmp/executioner.service /etc/systemd/system/executioner.service
sudo systemctl daemon-reload
sudo systemctl enable executioner
echo "    Service installed and enabled (will start on boot)."

# -----------------------------------------------------------------------------
# Done
# -----------------------------------------------------------------------------
echo ""
echo "==> Setup complete."
echo ""
echo "Next steps:"
echo "  1. Edit .env:           nano $APP_DIR/.env"
echo "  2. Start the service:   sudo systemctl start executioner"
echo "  3. Follow logs:         sudo journalctl -fu executioner"
echo "  4. Open dashboard:      http://$(hostname -I | awk '{print $1}'):8000"
