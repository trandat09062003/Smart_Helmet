"""
SMART HELMET 360 - BỘ QUẢN LÝ SOS KHẨN CẤP, ĐỊNH VỊ GPS TỰ ĐỘNG ĐẢO TX/RX & ĐẨY THÔNG BÁO THỜI GIAN THỰC
1. Nút bấm vật lý SOS (GPIO 25, PULL_UP nội):
   - Nhấn 1 lần: Bật còi + rung liên tục + đẩy ngay sự kiện SOS kèm Vị trí GPS, Mức pin, Trạng thái kết nối
     thời gian thực lên App điện thoại (SSE Realtime + Telegram + ntfy + Webhook).
   - Nhấn 2 lần liên tiếp (<= 1.8s): Tắt còi, dừng rung và thông báo đã an toàn lên App.
2. Module GPS NEO-6M với cơ chế ĐẢO CHÂN TX/RX LIÊN TỤC & ĐA TỐC ĐỘ BAUD:
   - Pha A (Chuẩn phần cứng): Đọc UART phần cứng (/dev/serial0, /dev/ttyS0, /dev/ttyAMA0, /dev/ttyUSB0)
     tại các tốc độ 9600 / 38400 / 115200 / 4800 baud (RX = GPIO 15 / Pin 10, TX = GPIO 14 / Pin 8).
   - Pha B (Kiểm tra điện áp chân & Đảo chân TX/RX bằng phần mềm): Truy cập /dev/gpiomem để kiểm tra
     trạng thái vật lý Pin 8 (GPIO 14) và Pin 10 (GPIO 15). Nếu phát hiện tín hiệu GPS TX cắm nhầm sang
     Pin 8 (GPIO 14 - ngược TX/RX), tự động kích hoạt bộ giải mã Software UART RX ngay trên GPIO 14 để thu
     bản tin NMEA chuẩn xác mà không cần rút dây!
"""
import os
import math
import mmap
import time
import queue
import struct
import logging
import threading
import requests
import config

logger = logging.getLogger("SOSManager")


def verify_nmea_checksum(sentence: str) -> bool:
    """Kiểm tra mã checksum XOR (*XX) của bản tin NMEA để loại bỏ nhiễu serial"""
    if not sentence or not sentence.startswith('$'):
        return False
    if '*' not in sentence:
        return True  # Một số module có thể không gửi checksum ở câu rút gọn
    try:
        body, cs_hex = sentence[1:].split('*', 1)
        expected = int(cs_hex[:2], 16)
        calc = 0
        for ch in body:
            calc ^= ord(ch)
        return calc == expected
    except Exception:
        return False


def parse_nmea_coord(raw_val: str, direction: str, is_lon: bool = False):
    """Chuyển đổi tọa độ NMEA (DDMM.MMMM hoặc DDDMM.MMMM) sang độ thập phân chính xác"""
    if not raw_val:
        return None
    deg_len = 3 if is_lon else 2
    if len(raw_val) < deg_len + 2:
        return None
    try:
        deg = float(raw_val[:deg_len])
        minutes = float(raw_val[deg_len:])
        val = deg + (minutes / 60.0)
        if direction in ('S', 'W'):
            val = -val
        return round(val, 6)
    except ValueError:
        return None


class SOSManager:
    def __init__(self, haptic_ctrl, voice_alert, system_monitor=None, camera_mgr=None,
                 on_double_press_dismiss=None, on_mode_cycle=None, on_mode_reset=None,
                 on_gps_nav_press=None, email_alert=None):
        self.haptic_ctrl = haptic_ctrl
        self.voice_alert = voice_alert
        self.system_monitor = system_monitor
        self.camera_mgr = camera_mgr
        self.on_double_press_dismiss = on_double_press_dismiss
        self.on_mode_cycle = on_mode_cycle
        self.on_mode_reset = on_mode_reset
        self.on_gps_nav_press = on_gps_nav_press
        self.email_alert = email_alert

        self.is_sos_active = False
        self.last_sos_time = 0.0
        self.latest_sos_event = None
        self.sos_history = []
        self._sos_seq = 0

        # Kênh sự kiện thời gian thực (SSE) đẩy tức thì lên App điện thoại
        self._sse_lock = threading.Lock()
        self._sse_listeners = []

        # Thông tin chi tiết định vị vệ tinh GPS phần cứng NEO-6M
        self.gps_lock = threading.Lock()
        self.gps_coords = {'lat': None, 'lon': None}
        self.has_fix = False
        self.nmea_count = 0
        self.last_nmea_sentence = ""
        self.satellites = 0
        self.satellites_in_view = 0
        self.speed_kmh = 0.0
        self.course_deg = None
        self._prev_fix_coord = None
        self.altitude_m = None
        self.hdop = None
        self.connected_port = None
        self.active_baudrate = config.GPS_BAUDRATE
        self.last_nmea_time = 0.0
        self.last_fix_time = 0.0

        # Trạng thái dò đảo chân TX/RX liên tục
        self.rx_mode = "PROBING_UART_GPIO15"
        self.tx_rx_swapped = False
        self.active_rx_pin = "GPIO15 (Pin 10 - Chuẩn)"
        self.pin14_state = "UNKNOWN"
        self.pin15_state = "UNKNOWN"
        self.pin14_edges = 0
        self.pin15_edges = 0
        self.probe_cycle = 0
        self.diagnosis_vi = "Đang kết nối module GPS vệ tinh NEO-6M..."
        self._reprobe_requested = threading.Event()

        self.running = True
        self._alarm_thread = None

        self._init_gpio_button()
        self._start_gps_listener()

    def attach_monitors(self, system_monitor=None, camera_mgr=None):
        if system_monitor is not None:
            self.system_monitor = system_monitor
        if camera_mgr is not None:
            self.camera_mgr = camera_mgr

    # ==========================================================================
    # KÊNH ĐẨY SỰ KIỆN THỜI GIAN THỰC (SSE REALTIME CHO APP ĐIỆN THOẠI)
    # ==========================================================================
    def register_event_listener(self) -> queue.Queue:
        q = queue.Queue(maxsize=32)
        with self._sse_lock:
            self._sse_listeners.append(q)
        return q

    def unregister_event_listener(self, q: queue.Queue):
        with self._sse_lock:
            if q in self._sse_listeners:
                self._sse_listeners.remove(q)

    def get_active_app_count(self) -> int:
        with self._sse_lock:
            return len(self._sse_listeners)

    def publish_event(self, event_type: str, payload: dict):
        event_obj = {
            'type': event_type,
            'ts': time.time(),
            'time_str': time.strftime('%H:%M:%S %d/%m/%Y'),
            'data': payload
        }
        with self._sse_lock:
            listeners = list(self._sse_listeners)
        for q in listeners:
            try:
                if q.full():
                    try:
                        q.get_nowait()
                    except queue.Empty:
                        pass
                q.put_nowait(event_obj)
            except Exception:
                pass

    # ==========================================================================
    # HỆ THỐNG 2 NÚT BẤM VẬT LÝ:
    #   - NÚT 1 (SOS): GPIO 25 (Pin 22) + GND (Pin 20)
    #   - NÚT 2 (CHẾ ĐỘ): GPIO 16 (Pin 36) + GND (Pin 34)
    # ==========================================================================
    def _init_gpio_button(self):
        if self.haptic_ctrl.is_hardware:
            try:
                import RPi.GPIO as GPIO
                GPIO.setup(config.PIN_BUTTON_SOS, GPIO.IN, pull_up_down=GPIO.PUD_UP)
                mode_pin = getattr(config, 'PIN_BUTTON_MODE', 16)
                GPIO.setup(mode_pin, GPIO.IN, pull_up_down=GPIO.PUD_UP)

                t_sos = threading.Thread(target=self._button_poll_loop, daemon=True)
                t_sos.start()
                t_mode = threading.Thread(target=self._mode_button_poll_loop, daemon=True)
                t_mode.start()
                logger.info(
                    f"Đã kích hoạt 2 nút vật lý (PULL_UP nội): "
                    f"Nút GPS/SOS = GPIO {config.PIN_BUTTON_SOS} (Pin 22: 1 lần dẫn đường/chuyển vị trí GPS, 2 lần bật/tắt SOS, giữ 1.2s tắt báo giả) | "
                    f"Nút Chế độ = GPIO {mode_pin} (Pin 36: 1 lần đổi chế độ 1->4, giữ 1.2s về Mode 1)."
                )
            except Exception as e:
                logger.warning(f"Lỗi khởi tạo nút bấm GPIO: {e}")

    def _mode_button_poll_loop(self):
        """
        Nút Chế Độ riêng biệt (GPIO 16 / Pin 36 + GND Pin 34, PULL_UP nội):
        - Nhấn 1 lần ngắn: Chuyển TỨC THÌ sang chế độ tiếp theo (1 -> 2 -> 3 -> 4 -> 1)!
        - Nhấn giữ >= 1.15s: Quay nhanh về Chế độ 1 (Giao thông 360° mặc định).
        """
        import RPi.GPIO as GPIO

        mode_pin = getattr(config, 'PIN_BUTTON_MODE', 16)
        last_state = GPIO.HIGH
        long_press_sec = 1.15

        while self.running:
            try:
                current_state = GPIO.input(mode_pin)
                if last_state == GPIO.HIGH and current_state == GPIO.LOW:
                    time.sleep(0.03)
                    if GPIO.input(mode_pin) == GPIO.LOW:
                        press_start = time.time()
                        is_long = False
                        while self.running and GPIO.input(mode_pin) == GPIO.LOW:
                            if (time.time() - press_start) >= long_press_sec:
                                is_long = True
                                break
                            time.sleep(0.02)

                        if not self.is_sos_active:
                            if is_long:
                                logger.info("[NÚT CHẾ ĐỘ - GIỮ 1.2s] Quay nhanh về Chế độ 1 (Giao thông 360°)!")
                                self.haptic_ctrl.buzz(duration=0.07, count=2)
                                if callable(self.on_mode_reset):
                                    self.on_mode_reset()
                            else:
                                logger.info("[NÚT CHẾ ĐỘ - 1 LẦN] Chuyển chế độ ngữ cảnh tiếp theo...")
                                self.haptic_ctrl.buzz(duration=0.06, count=1)
                                if callable(self.on_mode_cycle):
                                    self.on_mode_cycle()

                        # Chờ nhả nút & chống dội nhả nút
                        while self.running and GPIO.input(mode_pin) == GPIO.LOW:
                            time.sleep(0.02)
                        time.sleep(0.12)
                        last_state = GPIO.HIGH
                        continue

                last_state = current_state
            except Exception as e:
                logger.error(f"Lỗi trong mode_button_poll_loop: {e}")

            time.sleep(0.02)

    def _button_poll_loop(self):
        """
        Nút bấm GPS/SOS (GPIO 25 / Pin 22 + GND Pin 20, PULL_UP nội):
        1. Khi KHÔNG ở trạng thái SOS:
           - Nhấn 1 LẦN đơn lẻ: Bật / Chuyển sang vị trí dẫn đường GPS tiếp theo (sau 0.55s xác nhận không phải nhấn đúp SOS).
           - Nhấn 2 LẦN LIÊN TIẾP (<= 0.55s): KÍCH HOẠT BÁO ĐỘNG KHẨN CẤP SOS!
           - Nhấn GIỮ (>= 1.15s): DỪNG NGAY cảnh báo AI giả + tạm im lặng 30s!
        2. Khi ĐANG ở trạng thái báo động SOS:
           - Nhấn 2 LẦN LIÊN TIẾP (<= 1.8s) hoặc GIỮ (>= 1.15s): TẮT BÁO ĐỘNG SOS!
        """
        import RPi.GPIO as GPIO

        press_count = 0
        first_press_time = 0.0
        last_state = GPIO.HIGH
        long_press_sec = 1.15
        double_window_normal = 0.55
        double_window_sos = 1.80

        while self.running:
            try:
                current_state = GPIO.input(config.PIN_BUTTON_SOS)
                now = time.time()

                if last_state == GPIO.HIGH and current_state == GPIO.LOW:
                    time.sleep(0.03)
                    if GPIO.input(config.PIN_BUTTON_SOS) == GPIO.LOW:
                        press_start = time.time()
                        is_long_press = False

                        while self.running and GPIO.input(config.PIN_BUTTON_SOS) == GPIO.LOW:
                            if (time.time() - press_start) >= long_press_sec:
                                is_long_press = True
                                break
                            time.sleep(0.02)

                        if is_long_press:
                            press_count = 0
                            first_press_time = 0.0
                            if self.is_sos_active:
                                logger.info("[NÚT SOS - GIỮ 1.2s] Tắt báo động SOS!")
                                self.stop_sos(source="NUT_GIU")
                            else:
                                logger.info("[NÚT SOS - GIỮ 1.2s] Dừng ngay cảnh báo giả & tạm im lặng 30s!")
                                if callable(self.on_double_press_dismiss):
                                    try:
                                        self.on_double_press_dismiss()
                                    except Exception as ex:
                                        logger.error(f"Lỗi on_double_press_dismiss: {ex}")
                                else:
                                    if hasattr(self.voice_alert, '_terminate_active_audio'):
                                        self.voice_alert._terminate_active_audio()
                                    self.haptic_ctrl.stop_all()
                                self.haptic_ctrl.buzz(duration=0.08, count=1)
                            while self.running and GPIO.input(config.PIN_BUTTON_SOS) == GPIO.LOW:
                                time.sleep(0.03)
                            time.sleep(0.25)
                            last_state = GPIO.HIGH
                            continue

                        # Chống dội cơ học khi nhả nút
                        time.sleep(0.09)
                        now = time.time()
                        if not self.is_sos_active:
                            if press_count == 0:
                                press_count = 1
                                first_press_time = now
                                logger.info("Nút SOS: Đã nhận lần nhấn [1/2] (Nhấn thêm 1 lần để bật SOS)...")
                            elif press_count == 1 and (now - first_press_time <= double_window_normal):
                                press_count = 0
                                first_press_time = 0.0
                                logger.info("[NÚT SOS 2 LẦN] Kích hoạt báo động khẩn cấp SOS!")
                                self.trigger_sos(source="NUT_BAM_2_LAN")
                                time.sleep(0.45)
                            else:
                                press_count = 1
                                first_press_time = now
                        else:
                            if press_count == 0:
                                press_count = 1
                                first_press_time = now
                                logger.info("Đang báo động SOS: Đã nhận lần nhấn [1/2] (Nhấn thêm 1 lần để tắt)...")
                                self.haptic_ctrl.buzz(duration=0.08, count=1)
                            elif press_count == 1 and (now - first_press_time <= double_window_sos):
                                logger.info("[NÚT SOS 2 LẦN] Đã nhận [2/2] -> DỪNG BÁO ĐỘNG SOS!")
                                self.stop_sos(source="NUT_BAM_2_LAN")
                                press_count = 0
                                first_press_time = 0.0
                                time.sleep(0.55)
                            else:
                                press_count = 1
                                first_press_time = now
                                self.haptic_ctrl.buzz(duration=0.08, count=1)

                        last_state = GPIO.HIGH
                        continue

                if not self.is_sos_active and press_count == 1 and (now - first_press_time > double_window_normal):
                    press_count = 0
                    first_press_time = 0.0
                    logger.info("[NÚT GPS - 1 LẦN] Bật / Chuyển vị trí dẫn đường GPS!")
                    self.haptic_ctrl.buzz(duration=0.06, count=1)
                    if callable(self.on_gps_nav_press):
                        try:
                            self.on_gps_nav_press()
                        except Exception as ex:
                            logger.error(f"Lỗi on_gps_nav_press: {ex}")
                elif self.is_sos_active and press_count == 1 and (now - first_press_time > double_window_sos):
                    press_count = 0
                    first_press_time = 0.0

                last_state = current_state
            except Exception as e:
                logger.error(f"Lỗi trong button_poll_loop: {e}")

            time.sleep(0.02)

    def _build_sos_payload(self, source: str, active: bool) -> dict:
        gps = self.get_gps_status()
        maps_url = gps.get('maps_url', '')

        if self.system_monitor is not None:
            battery = self.system_monitor.get_battery_status()
            connectivity = self.system_monitor.get_connection_status(
                camera_mgr=self.camera_mgr,
                sos_mgr=self,
                active_app_clients=self.get_active_app_count()
            )
        else:
            battery = {'percent': 0, 'voltage_v': 0.0, 'status_vn': 'Không rõ', 'undervoltage': False, 'source': 'none'}
            connectivity = {
                'overall': 'UNKNOWN', 'overall_vn': 'Đang kiểm tra',
                'wifi_connected': False, 'ssid': '', 'ip': '', 'signal_pct': 0,
                'internet_online': False, 'cameras_online': 0, 'cameras_total': 0,
                'connected_apps': self.get_active_app_count()
            }

        self._sos_seq += 1
        return {
            'event_id': self._sos_seq,
            'sos_active': active,
            'source': source,
            'timestamp': time.time(),
            'time_str': time.strftime('%H:%M:%S %d/%m/%Y'),
            'maps_url': maps_url,
            'gps': gps,
            'battery': battery,
            'connectivity': connectivity
        }

    def trigger_sos(self, source: str = "THU_CONG"):
        """Kích hoạt SOS: Còi + Rung + Giọng nói + Gửi ngay Vị trí GPS, Mức Pin, Trạng thái kết nối lên App"""
        now = time.time()
        if self.is_sos_active:
            return
        if now - self.last_sos_time < 2.0:
            return

        self.last_sos_time = now
        self.is_sos_active = True

        payload = self._build_sos_payload(source=source, active=True)
        self.latest_sos_event = payload
        self.sos_history.insert(0, payload)
        self.sos_history = self.sos_history[:20]

        logger.warning(
            f"[🚨 SOS KÍCH HOẠT TỪ {source}] GPS=({payload['gps']['lat']}, {payload['gps']['lon']}) "
            f"Fix={payload['gps']['has_fix']} | Pin={payload['battery']['percent']}% ({payload['battery']['voltage_v']}V) | "
            f"Kết nối={payload['connectivity']['overall_vn']} (WiFi {payload['connectivity']['signal_pct']}%)"
        )

        # 1. Đẩy tức thì (<50ms) lên toàn bộ App điện thoại đang kết nối qua SSE
        self.publish_event("SOS_TRIGGERED", payload)

        # 2. Bật luồng còi và motor rung liên tục
        if self._alarm_thread is None or not self._alarm_thread.is_alive():
            self._alarm_thread = threading.Thread(target=self._alarm_loop, daemon=True)
            self._alarm_thread.start()

        # 3. Phát giọng nói khẩn cấp
        self.voice_alert.speak(
            "Báo động khẩn cấp SOS! Đã gửi vị trí, mức pin và trạng thái kết nối lên điện thoại. Nhấn nút hai lần để tắt.",
            force=True,
            priority=0,
            risk_level='HIGH_DANGER'
        )

        # 4. Đẩy thông báo ngoài mạng (Gmail kèm 3 ảnh cam + GPS, Telegram / ntfy.sh / Webhook) chạy nền
        if self.email_alert is not None:
            self.email_alert.send_sos_async(payload)
        threading.Thread(target=self._dispatch_external_sos_notifications, args=(payload,), daemon=True).start()

    def _alarm_loop(self):
        logger.info("Bắt đầu chu kỳ rung và còi báo động SOS liên tục...")
        while self.running and self.is_sos_active:
            self.haptic_ctrl._set_pin('BUZZER', True)
            self.haptic_ctrl._set_pin('FRONT', True)
            for _ in range(8):
                if not self.is_sos_active or not self.running:
                    break
                time.sleep(0.05)

            self.haptic_ctrl._set_pin('BUZZER', False)
            self.haptic_ctrl._set_pin('FRONT', False)
            for _ in range(3):
                if not self.is_sos_active or not self.running:
                    break
                time.sleep(0.05)

        self.haptic_ctrl.stop_all()
        logger.info("Đã kết thúc chu kỳ rung và còi báo động SOS.")

    def stop_sos(self, source: str = "NGUOI_DUNG"):
        if not self.is_sos_active:
            return

        self.is_sos_active = False
        self.last_sos_time = time.time()
        self.haptic_ctrl.stop_all()
        logger.info(f"Đã dừng báo động SOS thành công từ [{source}].")

        payload = self._build_sos_payload(source=source, active=False)
        self.publish_event("SOS_STOPPED", payload)

        self.haptic_ctrl.buzz(duration=0.1, count=2)
        self.voice_alert.speak("Đã tắt báo động SOS.", force=True, priority=0, risk_level='NORMAL')

    def reset_sos(self):
        self.stop_sos(source="RESET")

    # ==========================================================================
    # BỘ THU GPS NEO-6M: PHÂN TÍCH NMEA CHUẨN + TỰ ĐỘNG ĐẢO CHÂN TX/RX LIÊN TỤC
    # ==========================================================================
    def force_gps_reprobe(self):
        """Cho phép người dùng nhấn nút trên App để kích hoạt chu kỳ dò đảo TX/RX ngay"""
        self._reprobe_requested.set()
        logger.info("Đã nhận yêu cầu dò lại GPS (đảo TX/RX & đa tốc độ baud).")

    def _parse_nmea_line(self, line: str) -> bool:
        """Phân tích chuẩn bản tin NMEA ($GPRMC/$GNRMC, $GPGGA/$GNGGA, $GPGSV/$GNGSV)"""
        if not line:
            return False
        idx = line.find('$')
        if idx > 0:
            line = line[idx:]
        if not (line.startswith('$GP') or line.startswith('$GN') or line.startswith('$GL')):
            return False
        if not verify_nmea_checksum(line):
            return False

        now = time.time()
        parts = line.split('*')[0].split(',')
        sentence_type = parts[0][3:] if len(parts[0]) >= 6 else ""

        with self.gps_lock:
            self.nmea_count += 1
            self.last_nmea_sentence = line
            self.last_nmea_time = now

            if self.nmea_count == 1:
                logger.info(f"[GPS OK] ĐÃ NHẬN BẢN TIN NMEA ĐẦU TIÊN ({self.active_rx_pin} @ {self.active_baudrate}): {line}")
            elif self.nmea_count % 60 == 0:
                logger.info(f"[GPS] Tổng {self.nmea_count} bản tin NMEA | Fix={self.has_fix} | Vệ tinh={self.satellites} | Chế độ={self.rx_mode}")

            # 1. RMC: Tọa độ, trạng thái Fix (A/V), tốc độ di chuyển (knots -> km/h), góc hướng đi (course_deg)
            if sentence_type == 'RMC' and len(parts) > 7:
                status = parts[2]
                if status == 'A':
                    lat = parse_nmea_coord(parts[3], parts[4], is_lon=False)
                    lon = parse_nmea_coord(parts[5], parts[6], is_lon=True)
                    if lat is not None and lon is not None:
                        self._update_heading_from_fix(lat, lon)
                        self.has_fix = True
                        self.gps_coords = {'lat': lat, 'lon': lon}
                        self.last_fix_time = now
                    try:
                        if parts[7]:
                            self.speed_kmh = round(float(parts[7]) * 1.852, 1)
                    except ValueError:
                        pass
                    try:
                        if len(parts) > 8 and parts[8] and self.speed_kmh >= 1.2:
                            self.course_deg = round(float(parts[8]) % 360.0, 1)
                    except ValueError:
                        pass
                else:
                    self.has_fix = False

            # 2. GGA: Tọa độ dự phòng, chất lượng fix, số vệ tinh, HDOP, độ cao
            elif sentence_type == 'GGA' and len(parts) > 9:
                fix_q = parts[6]
                if fix_q and fix_q != '0':
                    lat = parse_nmea_coord(parts[2], parts[3], is_lon=False)
                    lon = parse_nmea_coord(parts[4], parts[5], is_lon=True)
                    if lat is not None and lon is not None:
                        self._update_heading_from_fix(lat, lon)
                        self.has_fix = True
                        self.gps_coords = {'lat': lat, 'lon': lon}
                        self.last_fix_time = now
                try:
                    self.satellites = int(parts[7]) if parts[7] else 0
                except ValueError:
                    pass
                try:
                    self.hdop = float(parts[8]) if parts[8] else None
                except ValueError:
                    pass
                try:
                    self.altitude_m = float(parts[9]) if parts[9] else None
                except ValueError:
                    pass

            # 3. GSV: Tổng số vệ tinh đang quét thấy
            elif sentence_type == 'GSV' and len(parts) > 3:
                try:
                    if parts[3]:
                        self.satellites_in_view = int(parts[3])
                except ValueError:
                    pass

            if self.tx_rx_swapped:
                self.diagnosis_vi = (
                    f"ĐÃ KẾT NỐI NMEA (ĐANG ĐẢO CHÂN TX/RX: đọc trên Pin 8 / GPIO 14 @ {self.active_baudrate} baud). "
                    "Khuyến nghị đảo lại 2 dây Pin 8 <-> Pin 10 để dùng UART phần cứng tối ưu."
                )
            else:
                fix_msg = f"Đã khóa {self.satellites} vệ tinh" if self.has_fix else f"Đã nhận NMEA, đang tìm vệ tinh ngoài trời ({self.satellites_in_view} vệ tinh)"
                self.diagnosis_vi = f"GPS hoạt động bình thường trên {self.connected_port} @ {self.active_baudrate} baud ({fix_msg})."

        return True

    def _update_heading_from_fix(self, lat: float, lon: float):
        """Tính hướng di chuyển dự phòng (0..360°) khi người dùng đi bộ dịch chuyển >= 3 mét."""
        if self._prev_fix_coord is not None:
            p_lat, p_lon = self._prev_fix_coord
            dlat = math.radians(lat - p_lat)
            dlon = math.radians(lon - p_lon)
            p1, p2 = math.radians(p_lat), math.radians(lat)
            a = math.sin(dlat * 0.5) ** 2 + math.cos(p1) * math.cos(p2) * (math.sin(dlon * 0.5) ** 2)
            dist_m = 6371000.0 * 2.0 * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))
            if dist_m >= 3.0:
                y = math.sin(dlon) * math.cos(p2)
                x = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dlon)
                self.course_deg = round((math.degrees(math.atan2(y, x)) + 360.0) % 360.0, 1)
                self._prev_fix_coord = (lat, lon)
        else:
            self._prev_fix_coord = (lat, lon)

    def _start_gps_listener(self):
        t = threading.Thread(target=self._gps_auto_swap_worker, daemon=True)
        t.start()

    def _try_hardware_uart_phase(self, port: str, baud: int, listen_sec: float) -> bool:
        """
        Pha A: Đọc UART phần cứng chuẩn (Pi RX = GPIO 15 / Pin 10, Pi TX = GPIO 14 / Pin 8).
        Nếu nhận được NMEA hợp lệ, tiếp tục giữ kết nối cho đến khi mất tín hiệu > 8 giây.
        """
        try:
            import serial
        except ImportError:
            return False

        if not os.path.exists(port):
            return False

        ser = None
        try:
            ser = serial.Serial(port, baudrate=baud, timeout=0.6)
            with self.gps_lock:
                self.connected_port = port
                self.active_baudrate = baud
                self.tx_rx_swapped = False
                self.rx_mode = f"UART_NORMAL_{os.path.basename(port)}_{baud}"
                self.active_rx_pin = f"GPIO15 (Pin 10 - Chuẩn) [{port}]"

            start_t = time.time()
            got_nmea = False
            last_valid_t = 0.0

            while self.running and not self._reprobe_requested.is_set():
                raw = ser.readline()
                if raw:
                    line = raw.decode('ascii', errors='ignore').strip()
                    if self._parse_nmea_line(line):
                        got_nmea = True
                        last_valid_t = time.time()

                now = time.time()
                if got_nmea:
                    # Đã khóa luồng NMEA! Chỉ thoát để dò lại nếu mất tín hiệu liên tục > 8s
                    if now - last_valid_t > 8.0:
                        logger.warning(f"[GPS] Mất tín hiệu NMEA > 8s trên {port}@{baud}. Chuyển sang tự động dò đảo TX/RX...")
                        return False
                else:
                    if now - start_t >= listen_sec:
                        return False

            return got_nmea
        except Exception as e:
            logger.debug(f"[GPS] Không thể mở {port}@{baud}: {e}")
            return False
        finally:
            if ser is not None:
                try:
                    ser.close()
                except Exception:
                    pass

    def _inspect_pins_and_decode_swapped_gpio14(self) -> bool:
        """
        Pha B: Kiểm tra điện áp thực tế Pin 8 (GPIO 14) & Pin 10 (GPIO 15) qua /dev/gpiomem.
        - Phát hiện chính xác chân nào đang nổi (floating / mất nguồn) hoặc chân nào có xung UART!
        - Nếu phát hiện xung UART trên GPIO 14 (Pin 8 - tức là dây TX/RX đang bị ĐẢO NGƯỢC):
          chạy bộ giải mã Software UART RX (bit-bang 8N1) trực tiếp trên GPIO 14 để nhận NMEA liên tục!
        - Luôn khôi phục thanh ghi GPFSEL1 & pull-up/down về ALT5 ban đầu trước khi thoát.
        """
        if not os.path.exists("/dev/gpiomem"):
            return False

        fd = None
        mem = None
        orig_gpfsel1 = None
        orig_pup0 = None

        try:
            fd = os.open("/dev/gpiomem", os.O_RDWR | os.O_SYNC)
            mem = mmap.mmap(fd, 4096, mmap.MAP_SHARED, mmap.PROT_READ | mmap.PROT_WRITE, offset=0)

            def r32(off):
                return struct.unpack_from("<I", mem, off)[0]

            def w32(off, val):
                struct.pack_into("<I", mem, off, val)

            orig_gpfsel1 = r32(0x04)
            orig_pup0 = r32(0xE4)

            pin_tx = getattr(config, 'GPS_GPIO_TX', 14)
            pin_rx = getattr(config, 'GPS_GPIO_RX', 15)

            with self.gps_lock:
                self.rx_mode = "PROBING_SWAPPED_GPIO14"
                self.active_rx_pin = "Đang đảo kiểm tra GPIO14 (Pin 8) <-> GPIO15 (Pin 10)"

            # 1. Chuyển cả GPIO 14 & GPIO 15 sang INPUT để đo điện áp thực không bị Pi kéo cưỡng bức
            gpfsel_in = orig_gpfsel1 & ~((0x7 << 12) | (0x7 << 15))
            w32(0x04, gpfsel_in)

            # Kiểm tra nhanh với PULL_DOWN (0x2) trong 0.08s:
            # Chân GPS TX có nguồn luôn kéo HIGH mạnh thắng nổi 50k pull-down!
            pup_pd = (orig_pup0 & ~((0x3 << 28) | (0x3 << 30))) | (0x2 << 28) | (0x2 << 30)
            w32(0xE4, pup_pd)
            time.sleep(0.04)
            v_pd = r32(0x34)
            pd14 = (v_pd >> pin_tx) & 1
            pd15 = (v_pd >> pin_rx) & 1

            # Chuyển sang PULL_UP (0x1 - chuẩn idle UART) và đếm sườn xung trong 1.4s
            pup_pu = (orig_pup0 & ~((0x3 << 28) | (0x3 << 30))) | (0x1 << 28) | (0x1 << 30)
            w32(0xE4, pup_pu)
            time.sleep(0.02)

            t0 = time.monotonic()
            prev = r32(0x34)
            p14 = (prev >> pin_tx) & 1
            p15 = (prev >> pin_rx) & 1
            e14 = e15 = 0
            while self.running and not self._reprobe_requested.is_set() and (time.monotonic() - t0 < 1.4):
                v = r32(0x34)
                b14 = (v >> pin_tx) & 1
                b15 = (v >> pin_rx) & 1
                if b14 != p14:
                    e14 += 1
                    p14 = b14
                if b15 != p15:
                    e15 += 1
                    p15 = b15

            def _classify_pin(pd_lvl, pu_lvl, edges):
                if edges >= 10:
                    return f"CO_XUNG_UART ({edges} edges)"
                if pd_lvl == 0 and pu_lvl == 1:
                    return "FLOATING (Hở mạch / Không có tín hiệu)"
                if pd_lvl == 1 and pu_lvl == 1:
                    return "DRIVEN_HIGH (Có nguồn idle HIGH, chờ xung)"
                return "STUCK_LOW (Chạm mass / 0V)"

            s14 = _classify_pin(pd14, p14, e14)
            s15 = _classify_pin(pd15, p15, e15)

            with self.gps_lock:
                self.pin14_state = s14
                self.pin15_state = s15
                self.pin14_edges = e14
                self.pin15_edges = e15

            # 2. NẾU PHÁT HIỆN XUNG UART TRÊN GPIO 14 (PIN 8) -> DÂY TX/RX ĐANG BỊ ĐẢO!
            # Kích hoạt ngay bộ giải mã Software UART Bit-Bang RX trên GPIO 14 để thu NMEA!
            if e14 >= 10 and e15 < 10:
                logger.warning(
                    f"[GPS ĐẢO CHÂN] Phát hiện {e14} xung UART trên Pin 8 (GPIO 14)! "
                    "Kích hoạt chế độ ĐẢO CHÂN TX/RX (Software UART RX trên GPIO 14)..."
                )
                for sw_baud in (9600, 38400):
                    if not self.running or self._reprobe_requested.is_set():
                        break
                    if self._soft_uart_rx_loop(mem, pin_tx, sw_baud):
                        return True

            # 3. Cập nhật chẩn đoán chi tiết cho người dùng xem trên App/Dashboard
            with self.gps_lock:
                if e15 >= 10:
                    self.diagnosis_vi = (
                        f"Phát hiện {e15} xung tín hiệu trên Pin 10 (GPIO 15) nhưng chưa khớp NMEA -> "
                        "Đang tự động quét lại tốc độ baud (9600/38400/115200/4800)."
                    )
                elif e14 >= 10:
                    self.diagnosis_vi = (
                        f"Phát hiện {e14} xung trên Pin 8 (GPIO 14 - ngược TX/RX)! "
                        "Hãy đảo chéo 2 dây Pin 8 <-> Pin 10 để UART phần cứng đọc ổn định nhất."
                    )
                elif pd14 == 0 and pd15 == 0 and p14 == 1 and p15 == 1:
                    self.diagnosis_vi = (
                        "Cả Pin 8 (GPIO 14) và Pin 10 (GPIO 15) đều đang HỞ MẠCH (0 xung dù đã đảo TX/RX). "
                        "Kiểm tra: 1) Cấp nguồn VCC GPS vào Pin 4 (+5V) thay vì 3.3V nếu dùng mạch GY-NEO6MV2 có LDO; "
                        "2) Kiểm tra dây GND chung & dây Dupont Pin 8/Pin 10."
                    )
                else:
                    self.diagnosis_vi = (
                        f"Chưa có bản tin NMEA (Pin 8: {s14} | Pin 10: {s15}). "
                        "Hệ thống vẫn đang đảo TX/RX dò liên tục..."
                    )

            return False
        except Exception as e:
            logger.debug(f"[GPS] Lỗi kiểm tra /dev/gpiomem: {e}")
            return False
        finally:
            if mem is not None and orig_gpfsel1 is not None and orig_pup0 is not None:
                try:
                    struct.pack_into("<I", mem, 0xE4, orig_pup0)
                    struct.pack_into("<I", mem, 0x04, orig_gpfsel1)
                except Exception:
                    pass
                mem.close()
            if fd is not None:
                try:
                    os.close(fd)
                except Exception:
                    pass

    def _soft_uart_rx_loop(self, mem, gpio_pin: int, baud: int) -> bool:
        """
        Bộ giải mã Software UART RX (8N1) chính xác mức micro-giây qua /dev/gpiomem cho GPIO 14 (Pin 8)
        khi phát hiện dây TX/RX bị cắm đảo ngược.
        """
        bit_ns = int(1_000_000_000 / baud)
        half_bit_ns = bit_ns // 2
        mask = 1 << gpio_pin

        with self.gps_lock:
            self.rx_mode = f"SWAPPED_SOFT_UART_GPIO{gpio_pin}_{baud}"
            self.tx_rx_swapped = True
            self.active_baudrate = baud
            self.connected_port = f"GPIO{gpio_pin}_SW_UART"
            self.active_rx_pin = f"GPIO{gpio_pin} (Pin 8 - ĐÃ ĐẢO CHÂN TX/RX)"

        line_buf = bytearray()
        got_valid_nmea = False
        start_t = time.time()
        last_valid_t = start_t

        while self.running and not self._reprobe_requested.is_set():
            # Đợi cạnh xuống Start Bit (1 -> 0) trong tối đa 0.25s mỗi lượt
            wait_deadline = time.perf_counter_ns() + 250_000_000
            saw_start = False

            # Đảm bảo đang ở mức HIGH trước khi bắt cạnh xuống
            while time.perf_counter_ns() < wait_deadline:
                if (struct.unpack_from("<I", mem, 0x34)[0] & mask) != 0:
                    break

            while time.perf_counter_ns() < wait_deadline:
                if (struct.unpack_from("<I", mem, 0x34)[0] & mask) == 0:
                    t_start = time.perf_counter_ns()
                    saw_start = True
                    break

            if not saw_start:
                now = time.time()
                if got_valid_nmea and (now - last_valid_t > 8.0):
                    return False
                if not got_valid_nmea and (now - start_t > 2.8):
                    return False
                time.sleep(0.005)
                continue

            # Đọc 8 bit dữ liệu (LSB trước) tại chính giữa mỗi bit
            byte_val = 0
            sample_t = t_start + bit_ns + half_bit_ns
            for bit_idx in range(8):
                while time.perf_counter_ns() < sample_t:
                    pass
                if (struct.unpack_from("<I", mem, 0x34)[0] & mask) != 0:
                    byte_val |= (1 << bit_idx)
                sample_t += bit_ns

            # Chờ qua giữa Stop Bit
            while time.perf_counter_ns() < sample_t:
                pass
            stop_ok = (struct.unpack_from("<I", mem, 0x34)[0] & mask) != 0

            if stop_ok:
                if byte_val == 10:  # '\n'
                    if line_buf:
                        s = line_buf.decode('ascii', errors='ignore').strip()
                        line_buf.clear()
                        if self._parse_nmea_line(s):
                            got_valid_nmea = True
                            last_valid_t = time.time()
                elif byte_val == 13:
                    pass
                elif 32 <= byte_val <= 126:
                    if len(line_buf) < 128:
                        line_buf.append(byte_val)
                    else:
                        line_buf.clear()

            now = time.time()
            if not got_valid_nmea and (now - start_t > 2.8):
                return False
            if got_valid_nmea and (now - last_valid_t > 8.0):
                return False

        return got_valid_nmea

    def _gps_auto_swap_worker(self):
        """
        Luồng nền GPS chạy LIÊN TỤC:
        - Liên tục thử UART phần cứng (GPIO 15 RX) ở nhiều cổng & nhiều tốc độ baud
        - Xen kẽ tự động đảo kiểm tra GPIO 14 (Pin 8) qua /dev/gpiomem nếu chưa nhận được NMEA
        - Ngay khi người dùng cắm dây (dù xuôi hay đảo ngược TX/RX), hệ thống tự khóa NMEA tức thì!
        """
        baudrates = list(getattr(config, 'GPS_BAUDRATES', [9600, 38400, 115200, 4800]))
        auto_swap = bool(getattr(config, 'GPS_AUTO_SWAP_TX_RX', True))

        while self.running:
            self._reprobe_requested.clear()
            with self.gps_lock:
                self.probe_cycle += 1
                cycle_num = self.probe_cycle

            # Danh sách cổng serial thực tế hiện có (ưu tiên /dev/serial0 và USB GPS nếu có)
            cand_ports = []
            for p in [config.GPS_SERIAL_PORT, "/dev/serial0", "/dev/ttyUSB0", "/dev/ttyACM0", "/dev/ttyAMA0", "/dev/ttyS0"]:
                if os.path.exists(p) and p not in cand_ports:
                    # Tránh mở trùng symlink (vd /dev/serial0 -> /dev/ttyS0)
                    real_p = os.path.realpath(p)
                    if all(os.path.realpath(x) != real_p for x in cand_ports):
                        cand_ports.append(p)

            # PHA A: Thử đọc UART phần cứng chuẩn (Pin 10 = RX, Pin 8 = TX)
            # Ưu tiên thử baud 9600 đầu tiên (chuẩn mặc định NEO-6M) trong 3.2s
            for port in cand_ports:
                if not self.running or self._reprobe_requested.is_set():
                    break
                # Chỉ quét các baud phụ ở vòng đầu hoặc khi thực sự phát hiện có xung trên Pin 10
                bauds_to_scan = [baudrates[0]] if (cycle_num > 1 and self.pin15_edges < 5) else baudrates
                for baud in bauds_to_scan:
                    if not self.running or self._reprobe_requested.is_set():
                        break
                    win = 3.2 if baud == 9600 else 1.5
                    self._try_hardware_uart_phase(port, baud, listen_sec=win)

            if not self.running:
                break

            # PHA B: Nếu chưa nhận được NMEA -> tự động ĐẢO CHÂN TX/RX kiểm tra điện áp & giải mã GPIO 14 (Pin 8)
            if auto_swap:
                self._inspect_pins_and_decode_swapped_gpio14()

            # Nghỉ ngắn giữa các vòng dò để giữ CPU Raspberry Pi 4 mát mẻ
            for _ in range(15):
                if not self.running or self._reprobe_requested.is_set():
                    break
                time.sleep(0.2)

    def get_gps_status(self) -> dict:
        with self.gps_lock:
            age = round(time.time() - self.last_nmea_time, 1) if self.last_nmea_time > 0 else None

            # Chỉ sử dụng nguồn định vị GPS vệ tinh phần cứng NEO-6M (không dùng IP mạng)
            if self.has_fix and self.gps_coords['lat'] is not None:
                eff_lat = self.gps_coords['lat']
                eff_lon = self.gps_coords['lon']
                loc_source = 'GPS_HARDWARE'
                loc_source_vn = f"GPS Vệ tinh NEO-6M ({self.satellites} vệ tinh)"
                has_location = True
            elif self.gps_coords['lat'] is not None:
                eff_lat = self.gps_coords['lat']
                eff_lon = self.gps_coords['lon']
                loc_source = 'GPS_LAST_FIX'
                loc_source_vn = f"GPS NEO-6M (tọa độ gần nhất · đang tìm vệ tinh)"
                has_location = True
            else:
                eff_lat = None
                eff_lon = None
                loc_source = 'GPS_WAITING'
                if self.nmea_count > 0:
                    loc_source_vn = f"GPS NEO-6M (đang tìm vệ tinh · {self.satellites_in_view} vệ tinh thấy)"
                else:
                    loc_source_vn = "GPS NEO-6M (đang chờ tín hiệu NMEA)"
                has_location = False

            maps_url = f"https://www.google.com/maps?q={eff_lat},{eff_lon}" if has_location else ""

            return {
                'lat': eff_lat,
                'lon': eff_lon,
                'has_fix': self.has_fix,
                'has_location': has_location,
                'location_source': loc_source,
                'location_source_vn': loc_source_vn,
                'nmea_count': self.nmea_count,
                'last_nmea': self.last_nmea_sentence,
                'satellites': self.satellites,
                'satellites_in_view': self.satellites_in_view,
                'speed_kmh': self.speed_kmh,
                'course_deg': self.course_deg,
                'altitude_m': self.altitude_m,
                'hdop': self.hdop,
                'connected_port': self.connected_port,
                'baudrate': self.active_baudrate,
                'rx_mode': self.rx_mode,
                'tx_rx_swapped': self.tx_rx_swapped,
                'active_rx_pin': self.active_rx_pin,
                'pin14_state': self.pin14_state,
                'pin15_state': self.pin15_state,
                'pin14_edges': self.pin14_edges,
                'pin15_edges': self.pin15_edges,
                'probe_cycle': self.probe_cycle,
                'diagnosis_vi': self.diagnosis_vi,
                'maps_url': maps_url,
                'last_update_sec': age
            }

    # ==========================================================================
    # ĐẨY THÔNG BÁO SOS RA NGOÀI (TELEGRAM / NTFY.SH / CUSTOM WEBHOOK)
    # ==========================================================================
    def _dispatch_external_sos_notifications(self, payload: dict):
        gps = payload['gps']
        bat = payload['battery']
        net = payload['connectivity']
        maps_link = payload['maps_url']

        gps_fix_str = gps.get('location_source_vn') or (
            f"Đã định vị vệ tinh ({gps['satellites']} vệ tinh)"
            if gps['has_fix']
            else "Đang tìm vị trí"
        )
        coord_str = f"{gps['lat']}, {gps['lon']}" if gps.get('has_location') else "Chưa có tọa độ"
        maps_txt = maps_link if maps_link else "Chưa khả dụng"
        bat_str = f"{bat['percent']}% ({bat['voltage_v']}V - {bat['status_vn']})"
        sig_str = f"{net['signal_pct']}% ({net['signal_dbm']} dBm)" if net.get('signal_dbm') is not None else f"{net['signal_pct']}%"
        net_str = f"{net['overall_vn']} | IP: {net['ip']} | Sóng: {sig_str} | Cam: {net['cameras_online']}/{net['cameras_total']}"

        msg = (
            "🚨 CẢNH BÁO KHẨN CẤP SOS - SMART HELMET 360° 🚨\n\n"
            f"• Nguồn kích hoạt: {payload['source']}\n"
            f"• Thời gian: {payload['time_str']}\n"
            f"• Nguồn định vị: {gps_fix_str}\n"
            f"• Tọa độ: {coord_str}\n"
            f"• Google Maps: {maps_txt}\n"
            f"• Mức Pin: {bat_str}\n"
            f"• Trạng thái kết nối: {net_str}\n\n"
            "Vui lòng kiểm tra App điện thoại hoặc liên hệ ngay!"
        )

        # 1. Telegram Bot
        if getattr(config, 'TELEGRAM_BOT_TOKEN', '') and getattr(config, 'TELEGRAM_CHAT_ID', ''):
            try:
                url = f"https://api.telegram.org/bot{config.TELEGRAM_BOT_TOKEN}/sendMessage"
                resp = requests.post(url, json={"chat_id": config.TELEGRAM_CHAT_ID, "text": msg}, timeout=5)
                if resp.ok and resp.json().get("ok"):
                    logger.info("Đã gửi thông báo SOS tới Telegram thành công.")
                else:
                    logger.error(f"Telegram từ chối gửi SOS ({resp.status_code}): {resp.text}")
            except Exception as e:
                logger.error(f"Lỗi gửi Telegram SOS: {e}")

        # 2. ntfy.sh Push Notification tới điện thoại Android/iOS
        ntfy_topic = getattr(config, 'NTFY_TOPIC', '')
        if ntfy_topic:
            try:
                ntfy_url = f"{getattr(config, 'NTFY_SERVER', 'https://ntfy.sh').rstrip('/')}/{ntfy_topic}"
                requests.post(
                    ntfy_url,
                    data=msg.encode('utf-8'),
                    headers={
                        "Title": "SOS KHAN CAP - Smart Helmet 360",
                        "Priority": "urgent",
                        "Tags": "rotating_light,sos",
                        "Click": maps_link
                    },
                    timeout=5
                )
                logger.info(f"Đã đẩy thông báo SOS tới ntfy topic [{ntfy_topic}].")
            except Exception as e:
                logger.error(f"Lỗi gửi ntfy SOS: {e}")

        # 3. Webhook JSON tùy chọn cho App di động
        webhook_url = getattr(config, 'SOS_WEBHOOK_URL', '')
        if webhook_url:
            try:
                requests.post(webhook_url, json=payload, timeout=5)
                logger.info(f"Đã đẩy payload SOS JSON tới Webhook [{webhook_url}].")
            except Exception as e:
                logger.error(f"Lỗi gửi SOS Webhook: {e}")

        logger.info(f"Nội dung thông báo SOS đã phát tới {self.get_active_app_count()} App đang kết nối:\n{msg}")

    def stop(self):
        self.running = False
        self.is_sos_active = False
        self.last_sos_time = time.time()
        self.haptic_ctrl.stop_all()
