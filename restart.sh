#!/bin/bash
# ==============================================================================
# restart.sh
# Restart script for Stocks Strike Engine on Raspberry Pi / Linux
# ==============================================================================

SERVICE_NAME="stocks-strike-engine"

echo "=========================================================="
echo "🔄 Restarting Stocks Strike Engine..."
echo "=========================================================="

if systemctl list-unit-files | grep -q "^$SERVICE_NAME.service"; then
    echo "Restarting $SERVICE_NAME..."
    sudo systemctl restart $SERVICE_NAME
else
    echo "WARNING: $SERVICE_NAME service not found in systemd, skipping."
fi

sleep 2

echo ""
echo "Service Status:"
sudo systemctl status $SERVICE_NAME --no-pager || true

echo ""
echo "Recent Logs:"
sudo journalctl -u $SERVICE_NAME -n 15 --no-pager
echo "=========================================================="
