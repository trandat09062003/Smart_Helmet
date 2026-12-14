#!/bin/bash
if [ -f "/etc/systemd/system/smart_helmet.service" ]; then
    sudo systemctl restart smart_helmet.service
    echo "[OK] Da khoi dong dich vu he thong Smart Helmet 360 (Tu chay khi cam nguon)."
else
    systemctl --user restart smart_helmet.service
    echo "[OK] Da khoi dong dich vu Smart Helmet 360."
fi
echo "Web Dashboard: http://$(hostname -I | awk '{print $1}'):5000"
echo "Xem log: sudo journalctl -u smart_helmet.service -f"
