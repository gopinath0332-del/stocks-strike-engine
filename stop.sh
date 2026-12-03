#!/bin/bash
# ==============================================================================
# stop.sh
# Stop script for Stocks Strike Engine on Raspberry Pi / Linux
# ==============================================================================

SERVICE_NAME="stocks-strike-engine"

echo "=========================================================="
echo "🛑 Stopping Stocks Strike Engine Service..."
echo "=========================================================="

if systemctl list-unit-files | grep -q "^$SERVICE_NAME.service"; then
    echo "Stopping $SERVICE_NAME..."
    sudo systemctl stop $SERVICE_NAME
    echo "✅ $SERVICE_NAME stopped."
else
    echo "WARNING: $SERVICE_NAME service not found in systemd."
fi

sleep 1

echo ""
echo "Current Service Status:"
sudo systemctl status $SERVICE_NAME --no-pager || true
echo "=========================================================="
echo "To restart: ./restart.sh or sudo systemctl start $SERVICE_NAME"
echo "=========================================================="
