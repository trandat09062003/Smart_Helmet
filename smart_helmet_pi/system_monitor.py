"""
SMART HELMET 360 - BỘ GIÁM SÁT NGUỒN PIN, NHIỆT ĐỘ VÀ TRẠNG THÁI KẾT NỐI THỜI GIAN THỰC
Tự động nhận diện phần cứng đo pin theo thứ tự ưu tiên:
  1. Cảm biến dòng/áp I2C (INA219 @ 0x40/0x41 hoặc MAX17043/UPS HAT @ 0x36)
  2. Linux sysfs (/sys/class/power_supply/*)
  3. Giám sát PMIC Raspberry Pi (vcgencmd get_throttled) kết hợp ước tính đường cong xả pin Li-ion 2S
Đồng thời giám sát kết nối Wi-Fi (SSID, IP, cường độ tín hiệu dBm/%), Internet và các App điện thoại đang kết nối.
"""
import os
import json
import time
import glob
import socket
import subprocess
import threading
import logging
import config

logger = logging.getLogger("SystemMonitor")

BATTERY_STATE_FILE = "/tmp/smart_helmet_battery_state.json"


class SystemMonitor:
    def __init__(self):
        self._lock = threading.Lock()
        self.start_time = time.time()

        # Trạng thái ước tính pin lưu tạm (có thể reset về 100% sau khi sạc đầy)
        self._est_anchor_time = time.time()
        self._est_anchor_pct = 100.0
        self._load_battery_anchor()

        # Bộ đệm kết nối Internet (kiểm tra bất đồng bộ để không bao giờ gây trễ API)
        self._internet_online = False
        self._internet_checked_at = 0.0
        self._internet_latency_ms = None

        # Bộ đệm kiểm tra PMIC throttled
        self._last_pmic_check = 0.0
        self._throttled_flags = 0
        self._core_volts = 0.0

        # Kiểm tra nhanh I2C INA219 / MAX17043 nếu có smbus2
        self._i2c_bus = None
        self._i2c_sensor = None  # ('ina219', addr) hoặc ('max17043', addr)
        self._probe_i2c_battery()

        # Chạy luồng nền kiểm tra kết nối Internet mỗi 15 giây
        self._running = True
        self._net_thread = threading.Thread(target=self._internet_check_loop, daemon=True)
        self._net_thread.start()

    def _load_battery_anchor(self):
        try:
            if os.path.exists(BATTERY_STATE_FILE):
                with open(BATTERY_STATE_FILE, "r") as f:
                    data = json.load(f)
                saved_ts = float(data.get("anchor_time", time.time()))
                saved_pct = float(data.get("anchor_pct", 100.0))
                # Nếu tệp lưu mới trong vòng 12 giờ, tiếp tục theo dõi mức xả
                if 0 <= time.time() - saved_ts < 12 * 3600:
                    self._est_anchor_time = saved_ts
                    self._est_anchor_pct = max(5.0, min(100.0, saved_pct))
                    return
        except Exception:
            pass
        self._save_battery_anchor(100.0)

    def _save_battery_anchor(self, pct: float):
        try:
            self._est_anchor_time = time.time()
            self._est_anchor_pct = max(0.0, min(100.0, float(pct)))
            with open(BATTERY_STATE_FILE, "w") as f:
                json.dump({
                    "anchor_time": self._est_anchor_time,
                    "anchor_pct": self._est_anchor_pct
                }, f)
        except Exception:
            pass

    def reset_battery_full(self, percent: float = 100.0):
        """Gọi từ App/Dashboard khi vừa sạc đầy pin để đặt lại mốc 100%"""
        with self._lock:
            self._save_battery_anchor(percent)
        logger.info(f"Đã đặt lại mốc pin ước tính về {percent:.0f}%.")

    def _probe_i2c_battery(self):
        """Tự động dò cảm biến pin I2C (INA219 hoặc MAX17043/UPS HAT) nếu người dùng gắn thêm"""
        try:
            import smbus2
            bus = smbus2.SMBus(1)
            for addr in (0x40, 0x41, 0x42, 0x43):
                try:
                    # INA219 Bus Voltage register = 0x02
                    raw = bus.read_word_data(addr, 0x02)
                    # Swap endian
                    val = ((raw & 0xFF) << 8) | (raw >> 8)
                    volts = ((val >> 3) * 4.0) / 1000.0
                    if 2.5 <= volts <= 16.0:
                        self._i2c_bus = bus
                        self._i2c_sensor = ("ina219", addr)
                        logger.info(f"Phát hiện cảm biến pin INA219 tại I2C 0x{addr:02X} ({volts:.2f}V).")
                        return
                except Exception:
                    pass

            for addr in (0x36,):
                try:
                    # MAX17043 / UPS HAT SOC register = 0x04
                    raw_soc = bus.read_word_data(addr, 0x04)
                    soc = (raw_soc & 0xFF) + ((raw_soc >> 8) / 256.0)
                    if 0.0 <= soc <= 105.0:
                        self._i2c_bus = bus
                        self._i2c_sensor = ("max17043", addr)
                        logger.info(f"Phát hiện cảm biến pin MAX17043 tại I2C 0x{addr:02X} ({soc:.1f}%).")
                        return
                except Exception:
                    pass
            bus.close()
        except Exception:
            pass

    def _read_pmic_status(self):
        now = time.time()
        if now - self._last_pmic_check < 4.0:
            return
        self._last_pmic_check = now
        try:
            out = subprocess.check_output(
                ["vcgencmd", "get_throttled"],
                stderr=subprocess.DEVNULL,
                timeout=1.5
            ).decode("ascii", errors="ignore").strip()
            if "=" in out:
                self._throttled_flags = int(out.split("=")[1], 16)
        except Exception:
            pass

        try:
            out_v = subprocess.check_output(
                ["vcgencmd", "measure_volts", "core"],
                stderr=subprocess.DEVNULL,
                timeout=1.5
            ).decode("ascii", errors="ignore").strip()
            if "=" in out_v:
                self._core_volts = float(out_v.split("=")[1].replace("V", ""))
        except Exception:
            pass

    def get_battery_status(self) -> dict:
        """Trả về thông tin chi tiết mức pin (%, điện áp, trạng thái sụt áp, nguồn đo)"""
        self._read_pmic_status()
        undervoltage_now = bool(self._throttled_flags & 0x1)
        undervoltage_past = bool(self._throttled_flags & 0x10000)

        # 1. Ưu tiên cảm biến I2C thực tế nếu có
        if self._i2c_bus is not None and self._i2c_sensor is not None:
            sensor_type, addr = self._i2c_sensor
            try:
                if sensor_type == "ina219":
                    raw = self._i2c_bus.read_word_data(addr, 0x02)
                    val = ((raw & 0xFF) << 8) | (raw >> 8)
                    voltage = round(((val >> 3) * 4.0) / 1000.0, 2)
                    v_full = getattr(config, "BATTERY_FULL_VOLTAGE", 8.4)
                    v_empty = getattr(config, "BATTERY_EMPTY_VOLTAGE", 6.4)
                    pct = max(0.0, min(100.0, ((voltage - v_empty) / max(0.1, v_full - v_empty)) * 100.0))
                    return self._format_battery(pct, voltage, undervoltage_now, undervoltage_past, f"i2c_ina219_0x{addr:02x}")
                elif sensor_type == "max17043":
                    raw_v = self._i2c_bus.read_word_data(addr, 0x02)
                    v_swap = ((raw_v & 0xFF) << 8) | (raw_v >> 8)
                    voltage = round((v_swap >> 4) * 0.00125, 2)
                    raw_soc = self._i2c_bus.read_word_data(addr, 0x04)
                    pct = max(0.0, min(100.0, (raw_soc & 0xFF) + ((raw_soc >> 8) / 256.0)))
                    return self._format_battery(pct, voltage, undervoltage_now, undervoltage_past, f"i2c_max17043_0x{addr:02x}")
            except Exception as e:
                logger.debug(f"Lỗi đọc cảm biến pin I2C: {e}")

        # 2. Thử đọc Linux /sys/class/power_supply
        for ps_path in glob.glob("/sys/class/power_supply/*"):
            cap_file = os.path.join(ps_path, "capacity")
            if os.path.exists(cap_file):
                try:
                    with open(cap_file, "r") as f:
                        pct = float(f.read().strip())
                    voltage = 0.0
                    v_file = os.path.join(ps_path, "voltage_now")
                    if os.path.exists(v_file):
                        with open(v_file, "r") as f:
                            voltage = round(float(f.read().strip()) / 1_000_000.0, 2)
                    return self._format_battery(pct, voltage, undervoltage_now, undervoltage_past, "sysfs_power_supply")
                except Exception:
                    pass

        # 3. Ước tính từ đường cong xả Li-ion 2S + giám sát sụt áp phần cứng PMIC của Pi 4
        with self._lock:
            runtime_hrs = max(0.5, float(getattr(config, "BATTERY_EST_RUNTIME_HRS", 4.5)))
            elapsed_hrs = max(0.0, (time.time() - self._est_anchor_time) / 3600.0)
            drain_pct = (elapsed_hrs / runtime_hrs) * 100.0
            est_pct = max(5.0, min(100.0, self._est_anchor_pct - drain_pct))

        if undervoltage_now:
            est_pct = min(est_pct, 12.0)

        v_full = getattr(config, "BATTERY_FULL_VOLTAGE", 8.4)
        v_empty = getattr(config, "BATTERY_EMPTY_VOLTAGE", 6.4)
        est_voltage = round(v_empty + (v_full - v_empty) * (est_pct / 100.0), 2)
        return self._format_battery(est_pct, est_voltage, undervoltage_now, undervoltage_past, "pmic_estimated_2s")

    def _format_battery(self, pct: float, voltage: float, undervoltage_now: bool,
                        undervoltage_past: bool, source: str) -> dict:
        pct_int = int(round(max(0.0, min(100.0, pct))))
        if undervoltage_now:
            level = "CRITICAL"
            status_vn = "Sụt áp nguồn - Cần sạc ngay!"
        elif pct_int <= 15:
            level = "CRITICAL"
            status_vn = "Pin rất yếu"
        elif pct_int <= 35:
            level = "LOW"
            status_vn = "Pin trung bình thấp"
        elif pct_int <= 70:
            level = "GOOD"
            status_vn = "Ổn định"
        else:
            level = "FULL"
            status_vn = "Pin đầy / Tốt"

        return {
            "percent": pct_int,
            "voltage_v": voltage,
            "core_volts": round(self._core_volts, 3),
            "undervoltage": undervoltage_now,
            "undervoltage_history": undervoltage_past,
            "level": level,
            "status_vn": status_vn,
            "source": source,
            "uptime_min": round((time.time() - self.start_time) / 60.0, 1)
        }

    def _internet_check_loop(self):
        while self._running:
            t0 = time.monotonic()
            ok = False
            latency = None
            for host, port in (("8.8.8.8", 53), ("1.1.1.1", 53)):
                try:
                    sock = socket.create_connection((host, port), timeout=2.0)
                    sock.close()
                    ok = True
                    latency = round((time.monotonic() - t0) * 1000.0, 1)
                    break
                except Exception:
                    continue
            with self._lock:
                self._internet_online = ok
                self._internet_latency_ms = latency
                self._internet_checked_at = time.time()
            time.sleep(15.0)

    def _get_wifi_info(self) -> dict:
        ssid = ""
        signal_dbm = None
        signal_pct = 0
        ip_addr = ""
        iface = "wlan0"
        connected = False

        # Đọc IP thực tế
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.settimeout(0.5)
            s.connect(("8.8.8.8", 80))
            ip_addr = s.getsockname()[0]
            s.close()
            connected = bool(ip_addr and not ip_addr.startswith("127."))
        except Exception:
            try:
                out = subprocess.check_output(["hostname", "-I"], stderr=subprocess.DEVNULL, timeout=1.0).decode().strip()
                if out:
                    ip_addr = out.split()[0]
                    connected = True
            except Exception:
                pass

        # Đọc SSID & cường độ sóng Wi-Fi
        try:
            iw_out = subprocess.check_output(["iwconfig", "wlan0"], stderr=subprocess.DEVNULL, timeout=1.2).decode("utf-8", errors="ignore")
            if 'ESSID:"' in iw_out:
                ssid = iw_out.split('ESSID:"')[1].split('"')[0]
                if ssid:
                    connected = True
            if "Signal level=" in iw_out:
                seg = iw_out.split("Signal level=")[1].split()[0]
                signal_dbm = int(seg.replace("dBm", "").strip())
                # Chuyển đổi dBm (-90..-30) sang % (0..100)
                signal_pct = max(0, min(100, int((signal_dbm + 90) * 100 / 60)))
        except Exception:
            # Fallback đọc /proc/net/wireless
            try:
                if os.path.exists("/proc/net/wireless"):
                    with open("/proc/net/wireless", "r") as f:
                        for line in f.readlines()[2:]:
                            parts = line.split()
                            if len(parts) >= 4:
                                iface = parts[0].rstrip(":")
                                qual = float(parts[2].rstrip("."))
                                lvl = float(parts[3].rstrip("."))
                                signal_dbm = int(lvl) if lvl < 0 else int(lvl - 256)
                                signal_pct = max(0, min(100, int((qual / 70.0) * 100)))
                                connected = True
                                break
            except Exception:
                pass

        return {
            "interface": iface,
            "wifi_connected": connected,
            "ssid": ssid or ("Mạng nội bộ" if connected else "Chưa kết nối"),
            "ip": ip_addr or "0.0.0.0",
            "signal_dbm": signal_dbm,
            "signal_pct": signal_pct
        }

    def get_cpu_metrics(self) -> dict:
        cpu_temp = "--"
        cpu_usage = "--"
        try:
            if os.path.exists("/sys/class/thermal/thermal_zone0/temp"):
                with open("/sys/class/thermal/thermal_zone0/temp", "r") as f:
                    cpu_temp = f"{float(f.read().strip()) / 1000.0:.1f}"
        except Exception:
            pass

        try:
            with open("/proc/loadavg", "r") as f:
                load1 = float(f.read().split()[0])
                cpu_usage = str(min(99, int((load1 / 4.0) * 100)))
        except Exception:
            pass

        return {"cpu_temp": cpu_temp, "cpu_usage": cpu_usage}

    def get_connection_status(self, camera_mgr=None, sos_mgr=None, active_app_clients: int = 0) -> dict:
        """Trả về trạng thái kết nối thời gian thực toàn hệ thống cho App & SOS"""
        wifi = self._get_wifi_info()
        with self._lock:
            internet_online = self._internet_online
            latency_ms = self._internet_latency_ms

        cams_online = 0
        cams_total = 0
        if camera_mgr is not None:
            cam_stat = camera_mgr.get_camera_status()
            cams_total = len(cam_stat)
            cams_online = sum(1 for c in cam_stat.values() if c.get("connected"))

        gps_nmea = False
        gps_fix = False
        if sos_mgr is not None:
            gps_nmea = sos_mgr.nmea_count > 0
            gps_fix = bool(sos_mgr.has_fix)

        if wifi["wifi_connected"] and internet_online:
            overall = "ONLINE"
            overall_vn = f"Trực tuyến ({wifi['ssid']})"
        elif wifi["wifi_connected"]:
            overall = "LAN_ONLY"
            overall_vn = f"Mạng LAN ({wifi['ssid']} - Không Internet)"
        else:
            overall = "OFFLINE"
            overall_vn = "Mất kết nối mạng"

        return {
            "overall": overall,
            "overall_vn": overall_vn,
            "wifi_connected": wifi["wifi_connected"],
            "ssid": wifi["ssid"],
            "ip": wifi["ip"],
            "signal_dbm": wifi["signal_dbm"],
            "signal_pct": wifi["signal_pct"],
            "internet_online": internet_online,
            "latency_ms": latency_ms,
            "cameras_online": cams_online,
            "cameras_total": cams_total,
            "gps_nmea_active": gps_nmea,
            "gps_fix": gps_fix,
            "connected_apps": active_app_clients,
            "timestamp": time.strftime("%H:%M:%S %d/%m/%Y")
        }

    def stop(self):
        self._running = False
