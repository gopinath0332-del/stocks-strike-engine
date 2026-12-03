#!/bin/bash
# ==============================================================================
# deploy/setup_pi.sh
# Production Provisioning & Deployment Script for Raspberry Pi
# Aligned with Pi standards: User pi, /home/pi/stocks-strike-engine
# Reuses Kite token from /home/pi/nifty-strike-engine/.env via KITE_ENV_PATH
# ==============================================================================

set -e

PROJECT_DIR="/home/pi/stocks-strike-engine"
SERVICE_NAME="stocks-strike-engine"
VENV_DIR="${PROJECT_DIR}/venv"

echo "=========================================================="
echo "🚀 Initializing Stocks Strike Engine Production Deployment"
echo "=========================================================="

# 1. Update and install base OS dependencies
echo "📦 Step 1: Installing system dependencies..."
sudo apt-get update
sudo apt-get install -y python3 python3-pip python3-venv git curl

# 2. Setup project directory
if [ ! -d "$PROJECT_DIR" ]; then
    echo "📁 Step 2: Creating directory $PROJECT_DIR..."
    sudo mkdir -p "$PROJECT_DIR"
    sudo chown -R pi:pi "$PROJECT_DIR"
fi

# 3. Setup Python virtual environment
echo "🐍 Step 3: Setting up Python virtual environment in ${VENV_DIR}..."
if [ ! -d "$VENV_DIR" ]; then
    python3 -m venv "$VENV_DIR"
fi

"$VENV_DIR/bin/pip" install --upgrade pip

# 4. Install Python dependencies
echo "📦 Step 4: Installing Python requirements..."
"$VENV_DIR/bin/pip" install -r "$PROJECT_DIR/requirements.txt"

# 5. Ensure runtime directories exist
mkdir -p "$PROJECT_DIR/logs" "$PROJECT_DIR/data" "$PROJECT_DIR/config"
sudo chown -R pi:pi "$PROJECT_DIR"

# 6. Check configuration files
echo "⚙️ Step 5: Checking configuration files..."
if [ ! -f "$PROJECT_DIR/.env" ]; then
    if [ -f "$PROJECT_DIR/.env.example" ]; then
        cp "$PROJECT_DIR/.env.example" "$PROJECT_DIR/.env"
        sed -i 's|KITE_ENV_PATH=.*|KITE_ENV_PATH=/home/pi/nifty-strike-engine/.env|' "$PROJECT_DIR/.env"
        echo "ℹ️ Created $PROJECT_DIR/.env with KITE_ENV_PATH=/home/pi/nifty-strike-engine/.env."
        echo "   Please set DISCORD_WEBHOOK_URL in $PROJECT_DIR/.env before starting."
    fi
fi

# 7. Configure and reload systemd service
echo "🔧 Step 6: Configuring systemd service..."
sudo cp "$PROJECT_DIR/deploy/stocks-strike-engine.service" /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable "${SERVICE_NAME}.service"

echo "=========================================================="
echo "✅ Stocks Strike Engine Deployment Complete!"
echo "=========================================================="
echo "Next steps & Useful commands:"
echo "  1. Edit .env (set DISCORD_WEBHOOK_URL): nano $PROJECT_DIR/.env"
echo "  2. Start Engine:        sudo systemctl start $SERVICE_NAME"
echo "  3. Service Status:      sudo systemctl status $SERVICE_NAME"
echo "  4. Live Engine Logs:    journalctl -u $SERVICE_NAME -f"
echo "  5. Restart / Stop:      ./restart.sh  |  ./stop.sh"
echo "=========================================================="
