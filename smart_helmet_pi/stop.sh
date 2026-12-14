#!/bin/bash
if [ -f "/etc/systemd/system/smart_helmet.service" ]; then
    sudo systemctl stop smart_helmet.service 2>/dev/null || true
fi
systemctl --user stop smart_helmet.service 2>/dev/null || true
pkill -f "smart_helmet_pi/main.py" 2>/dev/null || true
echo "[OK] Da dung dich vu Smart Helmet 360."
