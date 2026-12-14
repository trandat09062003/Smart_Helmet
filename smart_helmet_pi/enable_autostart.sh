#!/bin/bash
# ==============================================================================
# SMART HELMET 360° - KÍCH HOẠT TỰ ĐỘNG CHẠY KHI CẮM NGUỒN (BOOT AUTO-START)
# Cấu hình quyền phần cứng GPIO (Còi S8050, Nút SOS, 4 Motor), UART GPS, Camera & Audio
# ==============================================================================

set -e

SCRIPT_DIR="$( cd "$( dirname "${BASH_SOURCE[0]}" )" && pwd )"
CURRENT_USER="${SUDO_USER:-$(whoami)}"
SERVICE_FILE="/etc/systemd/system/smart_helmet.service"

echo "======================================================================"
echo "   CÀI ĐẶT TỰ ĐỘNG KHỞI ĐỘNG KHI CẮM NGUỒN - SMART HELMET 360°       "
echo "======================================================================"

# 1. Cấp quyền phần cứng cho người dùng (dialout: GPIO /dev/gpiomem & GPS UART, video: Camera, audio: Loa)
echo "[1/4] Đang cấp quyền truy cập GPIO (/dev/gpiomem), GPS UART (/dev/ttyAMA0), Camera & Âm thanh..."
sudo usermod -aG dialout,video,audio,plugdev "$CURRENT_USER" 2>/dev/null || true
if getent group gpio >/dev/null; then
    sudo usermod -aG gpio "$CURRENT_USER" 2>/dev/null || true
fi

# Đảm bảo /dev/gpiomem và /dev/ttyAMA0 có thể truy cập ngay lập tức không cần khởi động lại
sudo chmod 666 /dev/gpiomem 2>/dev/null || true
sudo chmod 666 /dev/gpiochip0 2>/dev/null || true
sudo chmod 666 /dev/ttyAMA0 2>/dev/null || true
sudo chmod 666 /dev/ttyUSB0 2>/dev/null || true

# 2. Tắt user service cũ (nếu có) để tránh xung đột với system service
systemctl --user stop smart_helmet.service 2>/dev/null || true
systemctl --user disable smart_helmet.service 2>/dev/null || true

# 3. Tạo Systemd Service cấp hệ thống (Tự động chạy ngay khi cắm nguồn mà không cần đăng nhập)
echo "[2/4] Đang tạo dịch vụ hệ thống $SERVICE_FILE..."
sudo bash -c "cat > $SERVICE_FILE" <<EOF
[Unit]
Description=Smart Helmet 360 AI Service (Auto-Start on Power-On)
After=network.target sound.target multi-user.target
Wants=network.target

[Service]
Type=simple
User=$CURRENT_USER
SupplementaryGroups=dialout video audio plugdev
WorkingDirectory=$SCRIPT_DIR
Environment="PYTHONUNBUFFERED=1"
Environment="ALSA_CARD=0"
ExecStartPre=/bin/sleep 2
ExecStart=$SCRIPT_DIR/venv/bin/python3 -u $SCRIPT_DIR/main.py
Restart=always
RestartSec=4
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
EOF

# 4. Kích hoạt và khởi chạy dịch vụ ngay lập tức
echo "[3/4] Đang kích hoạt chế độ tự khởi động cùng nguồn điện (systemctl enable)..."
sudo systemctl daemon-reload
sudo systemctl enable smart_helmet.service
sudo loginctl enable-linger "$CURRENT_USER" 2>/dev/null || true
sudo systemctl restart smart_helmet.service

echo "[4/4] Đang kiểm tra trạng thái dịch vụ..."
sleep 2
sudo systemctl status smart_helmet.service --no-pager || true

echo "======================================================================"
echo "[HOÀN TẤT] Từ bây giờ, mỗi khi cắm nguồn vào Raspberry Pi:"
echo "  1. Mũ sẽ tự động khởi động dịch vụ AI 3 Camera ngầm."
echo "  2. Còi Buzzer (S8050 - GPIO 24) sẽ kêu 2 tiếng 'Bíp-Bíp' báo hiệu sẵn sàng."
echo "  3. Nút SOS (GPIO 25) và GPS (UART/USB) luôn trực chiến 24/7."
echo "======================================================================"
