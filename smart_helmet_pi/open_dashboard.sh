#!/bin/bash
# ==============================================================================
# SMART HELMET 360° - TỰ ĐỘNG MỞ WEB DASHBOARD KHI KHỞI ĐỘNG PI DESKTOP
# Đợi dịch vụ smart_helmet.service (port 5000) sẵn sàng rồi mở trình duyệt
# ==============================================================================

URL="http://localhost:5000"
MAX_WAIT=60
export DISPLAY="${DISPLAY:-:0}"

# Đợi Web Server (port 5000) khởi động xong (tối đa 60 giây)
for ((i=1; i<=MAX_WAIT; i++)); do
    if curl -sf --max-time 2 "$URL" >/dev/null 2>&1; then
        break
    fi
    sleep 1
done

# Mở Web Dashboard bằng trình duyệt mặc định
if command -v xdg-open >/dev/null 2>&1; then
    setsid -f xdg-open "$URL" </dev/null >/dev/null 2>&1
elif [ -x /snap/bin/firefox ]; then
    setsid -f /snap/bin/firefox "$URL" </dev/null >/dev/null 2>&1
elif command -v firefox >/dev/null 2>&1; then
    setsid -f firefox "$URL" </dev/null >/dev/null 2>&1
fi
