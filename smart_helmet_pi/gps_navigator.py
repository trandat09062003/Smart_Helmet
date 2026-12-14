"""
SMART HELMET 360° - MODULE DẪN ĐƯỜNG GPS ĐA ĐIỂM ĐẾN (GPS WAYPOINT NAVIGATOR)
- Lưu trữ không giới hạn số lượng vị trí (waypoints) vào file JSON, cấu hình trực tiếp trên Web Dashboard.
- Điều khiển bằng Nút GPS/SOS (GPIO 25 / Pin 22) nhấn 1 lần:
    * Chưa dẫn đường -> Bắt đầu dẫn đường đến Vị trí 1.
    * Đang dẫn đường -> Chuyển sang Vị trí tiếp theo (2 -> 3 -> ... -> N).
    * Hết danh sách -> Tắt chế độ dẫn đường GPS.
- Tính khoảng cách Haversine, góc phương vị (bearing), hướng rẽ tương đối (đi thẳng / rẽ trái / rẽ phải / quay lại)
  dựa trên hướng di chuyển GPS (NMEA RMC course hoặc vector chuyển động giữa các tọa độ).
- Tự động đọc chỉ đường bằng giọng nói tiếng Việt theo chu kỳ mà không đè lên cảnh báo SOS / Nguy hiểm cao.
"""
import os
import re
import json
import math
import time
import uuid
import logging
import threading
import config

logger = logging.getLogger("GPSNavigator")


COMPASS_8_VN = [
    "hướng Bắc",
    "hướng Đông Bắc",
    "hướng Đông",
    "hướng Đông Nam",
    "hướng Nam",
    "hướng Tây Nam",
    "hướng Tây",
    "hướng Tây Bắc",
]


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Tính khoảng cách đường chim bay (mét) giữa 2 tọa độ WGS84."""
    r = 6371000.0
    p1 = math.radians(lat1)
    p2 = math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp * 0.5) ** 2 + math.cos(p1) * math.cos(p2) * (math.sin(dl * 0.5) ** 2)
    c = 2.0 * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))
    return r * c


def initial_bearing_deg(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Tính góc phương vị ban đầu (0° = Bắc, 90° = Đông, 180° = Nam, 270° = Tây)."""
    p1 = math.radians(lat1)
    p2 = math.radians(lat2)
    dl = math.radians(lon2 - lon1)
    y = math.sin(dl) * math.cos(p2)
    x = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return (math.degrees(math.atan2(y, x)) + 360.0) % 360.0


def bearing_to_compass_vn(bearing_deg: float) -> str:
    idx = int(((bearing_deg % 360.0) + 22.5) // 45.0) % 8
    return COMPASS_8_VN[idx]


def relative_turn_vn(target_bearing: float, heading_deg: float):
    """
    Tính độ lệch góc và câu chỉ hướng tương đối so với hướng đang đi của người dùng.
    Trả về (turn_code, turn_text_vn, delta_deg).
    """
    delta = ((target_bearing - heading_deg + 180.0) % 360.0) - 180.0
    ad = abs(delta)
    if ad <= 22.0:
        return "STRAIGHT", "đi thẳng", delta
    if ad <= 65.0:
        return ("SLIGHT_RIGHT", "chếch sang phải", delta) if delta > 0 else ("SLIGHT_LEFT", "chếch sang trái", delta)
    if ad <= 135.0:
        return ("TURN_RIGHT", "rẽ phải", delta) if delta > 0 else ("TURN_LEFT", "rẽ trái", delta)
    return "UTURN", "quay ngược lại", delta


def format_nav_distance_vn(dist_m: float) -> str:
    """Định dạng khoảng cách dễ nghe bằng tiếng Việt (mét / ki lô mét)."""
    if dist_m < 10.0:
        return f"{max(1, int(round(dist_m)))} mét"
    if dist_m < 100.0:
        return f"{int(round(dist_m / 5.0) * 5)} mét"
    if dist_m < 1000.0:
        return f"{int(round(dist_m / 10.0) * 10)} mét"
    km = dist_m / 1000.0
    whole = int(km)
    tenth = int(round((km - whole) * 10))
    if tenth == 10:
        whole += 1
        tenth = 0
    if tenth == 0:
        return f"{whole} ki lô mét"
    return f"{whole} phẩy {tenth} ki lô mét"


def parse_lat_lon_text(raw: str):
    """
    Phân tích chuỗi tọa độ hoặc đường link Google Maps thành (lat, lon).
    Hỗ trợ:
      - "21.0285, 105.8542" hoặc "21.0285 105.8542"
      - "https://www.google.com/maps?q=21.0285,105.8542"
      - "https://www.google.com/maps/@21.0285,105.8542,17z"
      - "https://www.google.com/maps/place/.../@21.0285,105.8542,..."
      - "!3d21.0285!4d105.8542"
    """
    if not raw or not isinstance(raw, str):
        return None, None
    s = raw.strip()

    # Ưu tiên cặp !3d<lat>!4d<lon> (tọa độ ghim chính xác trong link Google Maps Place)
    m_pin = re.search(r"!3d(-?\d{1,2}\.\d+)!4d(-?\d{1,3}\.\d+)", s)
    if m_pin:
        lat, lon = float(m_pin.group(1)), float(m_pin.group(2))
        if -90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0:
            return round(lat, 6), round(lon, 6)

    # ?q=lat,lon hoặc @lat,lon hoặc ll=lat,lon hoặc destination=lat,lon
    m_url = re.search(r"(?:[?&](?:q|ll|destination|center)=|@)(-?\d{1,2}\.\d+)\s*,\s*(-?\d{1,3}\.\d+)", s)
    if m_url:
        lat, lon = float(m_url.group(1)), float(m_url.group(2))
        if -90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0:
            return round(lat, 6), round(lon, 6)

    # Chuỗi tọa độ trực tiếp: "lat, lon" hoặc "lat lon"
    m_plain = re.search(r"(-?\d{1,2}\.\d+)\s*[,\s;]+\s*(-?\d{1,3}\.\d+)", s)
    if m_plain:
        lat, lon = float(m_plain.group(1)), float(m_plain.group(2))
        if -90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0:
            return round(lat, 6), round(lon, 6)

    return None, None


class GPSNavigator:
    def __init__(self, haptic_ctrl=None, voice_alert=None, sos_mgr=None, state_holder=None, storage_path: str = None):
        self.haptic_ctrl = haptic_ctrl
        self.voice_alert = voice_alert
        self.sos_mgr = sos_mgr
        self.state_holder = state_holder if state_holder is not None else {}

        self.storage_path = storage_path or getattr(
            config,
            'GPS_WAYPOINTS_FILE',
            os.path.join(os.path.dirname(__file__), 'gps_waypoints.json')
        )
        self.arrival_radius_m = float(getattr(config, 'GPS_NAV_ARRIVAL_RADIUS_M', 15.0))
        self.announce_interval_sec = float(getattr(config, 'GPS_NAV_ANNOUNCE_INTERVAL_SEC', 15.0))

        self._lock = threading.RLock()
        self.waypoints = []
        self.active = False
        self.current_index = -1
        self.arrived = False

        # Trạng thái dẫn đường tính toán gần nhất
        self._last_guidance = {
            'distance_m': None,
            'distance_vn': '',
            'bearing_deg': None,
            'compass_vn': '',
            'heading_deg': None,
            'turn_code': 'WAITING_GPS',
            'turn_vn': '',
            'instruction_vn': 'Chưa bật chế độ dẫn đường GPS.',
            'eta_min': None,
            'directions_url': '',
        }
        self._last_announce_time = 0.0
        self._last_turn_code = None
        self._last_milestone_bucket = None

        self._load_waypoints()

    # ==========================================================================
    # LƯU TRỮ & QUẢN LÝ DANH SÁCH VỊ TRÍ (CRUD)
    # ==========================================================================
    def _load_waypoints(self):
        with self._lock:
            if not os.path.exists(self.storage_path):
                self.waypoints = []
                self._save_waypoints_locked()
                return
            try:
                with open(self.storage_path, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                items = data.get('waypoints', data) if isinstance(data, dict) else data
                cleaned = []
                if isinstance(items, list):
                    for idx, item in enumerate(items):
                        if not isinstance(item, dict):
                            continue
                        try:
                            lat = round(float(item['lat']), 6)
                            lon = round(float(item['lon']), 6)
                            if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
                                continue
                            name = str(item.get('name') or f"Vị trí {idx + 1}").strip()[:80]
                            wp_id = str(item.get('id') or uuid.uuid4().hex[:8])
                            note = str(item.get('note') or '').strip()[:160]
                            cleaned.append({
                                'id': wp_id,
                                'name': name,
                                'lat': lat,
                                'lon': lon,
                                'note': note,
                            })
                        except Exception:
                            continue
                self.waypoints = cleaned
                logger.info(f"Đã nạp {len(self.waypoints)} vị trí dẫn đường GPS từ {self.storage_path}.")
            except Exception as e:
                logger.warning(f"Lỗi đọc file vị trí GPS ({e}), khởi tạo danh sách trống.")
                self.waypoints = []

    def _save_waypoints_locked(self):
        try:
            tmp_path = self.storage_path + ".tmp"
            with open(tmp_path, 'w', encoding='utf-8') as f:
                json.dump({'waypoints': self.waypoints}, f, ensure_ascii=False, indent=2)
            os.replace(tmp_path, self.storage_path)
        except Exception as e:
            logger.error(f"Lỗi lưu file vị trí GPS: {e}")

    def list_waypoints(self) -> list:
        with self._lock:
            return [dict(w) for w in self.waypoints]

    def add_waypoint(self, name: str, lat: float, lon: float, note: str = "") -> dict:
        lat_f = round(float(lat), 6)
        lon_f = round(float(lon), 6)
        if not (-90.0 <= lat_f <= 90.0 and -180.0 <= lon_f <= 180.0):
            raise ValueError("Tọa độ vĩ độ/kinh độ không hợp lệ.")
        with self._lock:
            clean_name = (name or "").strip()[:80] or f"Vị trí {len(self.waypoints) + 1}"
            wp = {
                'id': uuid.uuid4().hex[:8],
                'name': clean_name,
                'lat': lat_f,
                'lon': lon_f,
                'note': (note or "").strip()[:160],
            }
            self.waypoints.append(wp)
            self._save_waypoints_locked()
            self.state_holder['latest_log'] = f"[GPS DẪN ĐƯỜNG] Đã thêm vị trí #{len(self.waypoints)}: {clean_name} ({lat_f}, {lon_f})"
            logger.info(f"Đã thêm vị trí GPS: {wp}")
            return dict(wp)

    def update_waypoint(self, wp_id: str, name=None, lat=None, lon=None, note=None):
        with self._lock:
            for wp in self.waypoints:
                if wp['id'] == wp_id:
                    if name is not None and str(name).strip():
                        wp['name'] = str(name).strip()[:80]
                    if lat is not None:
                        lat_f = round(float(lat), 6)
                        if not (-90.0 <= lat_f <= 90.0):
                            raise ValueError("Vĩ độ không hợp lệ.")
                        wp['lat'] = lat_f
                    if lon is not None:
                        lon_f = round(float(lon), 6)
                        if not (-180.0 <= lon_f <= 180.0):
                            raise ValueError("Kinh độ không hợp lệ.")
                        wp['lon'] = lon_f
                    if note is not None:
                        wp['note'] = str(note).strip()[:160]
                    self._save_waypoints_locked()
                    self.state_holder['latest_log'] = f"[GPS DẪN ĐƯỜNG] Đã cập nhật vị trí: {wp['name']}"
                    return dict(wp)
            return None

    def delete_waypoint(self, wp_id: str) -> bool:
        with self._lock:
            del_idx = None
            del_name = ""
            for i, wp in enumerate(self.waypoints):
                if wp['id'] == wp_id:
                    del_idx = i
                    del_name = wp['name']
                    break
            if del_idx is None:
                return False

            self.waypoints.pop(del_idx)
            if self.active:
                if not self.waypoints:
                    self.active = False
                    self.current_index = -1
                    self.arrived = False
                elif del_idx == self.current_index:
                    self.current_index = self.current_index % len(self.waypoints)
                    self.arrived = False
                    self._last_announce_time = 0.0
                elif del_idx < self.current_index:
                    self.current_index -= 1
            self._save_waypoints_locked()
            self.state_holder['latest_log'] = f"[GPS DẪN ĐƯỜNG] Đã xóa vị trí: {del_name}"
            return True

    # ==========================================================================
    # ĐIỀU KHIỂN CHUYỂN VỊ TRÍ BẰNG NÚT GPS (1 LẦN) HOẶC WEB
    # ==========================================================================
    def _speak_nav(self, text: str, force: bool = False):
        if self.voice_alert is not None and text:
            if force:
                self.voice_alert.speak(text, force=True, priority=1, risk_level='NORMAL')
            else:
                self.voice_alert.speak_context_info(text, category='GPS_NAV', cooldown_sec=4.0, force=False)

    def _compute_guidance_locked(self, gps_status: dict) -> dict:
        if not self.active or not (0 <= self.current_index < len(self.waypoints)):
            return {
                'distance_m': None,
                'distance_vn': '',
                'bearing_deg': None,
                'compass_vn': '',
                'heading_deg': gps_status.get('course_deg') if gps_status else None,
                'turn_code': 'INACTIVE',
                'turn_vn': '',
                'instruction_vn': 'Chưa bật chế độ dẫn đường GPS. Nhấn nút GPS 1 lần để bắt đầu.',
                'eta_min': None,
                'directions_url': '',
            }

        target = self.waypoints[self.current_index]
        t_lat, t_lon = target['lat'], target['lon']
        has_loc = bool(gps_status and gps_status.get('has_location') and gps_status.get('lat') is not None and gps_status.get('lon') is not None)

        if not has_loc:
            return {
                'distance_m': None,
                'distance_vn': '--',
                'bearing_deg': None,
                'compass_vn': '--',
                'heading_deg': None,
                'turn_code': 'WAITING_GPS',
                'turn_vn': 'Đang chờ tín hiệu GPS',
                'instruction_vn': f"Đang dẫn đường đến {target['name']} — đang chờ tín hiệu vệ tinh GPS NEO-6M.",
                'eta_min': None,
                'directions_url': f"https://www.google.com/maps/dir/?api=1&destination={t_lat},{t_lon}&travelmode=walking",
            }

        c_lat = float(gps_status['lat'])
        c_lon = float(gps_status['lon'])
        dist_m = round(haversine_m(c_lat, c_lon, t_lat, t_lon), 1)
        dist_vn = format_nav_distance_vn(dist_m)
        bearing = round(initial_bearing_deg(c_lat, c_lon, t_lat, t_lon), 1)
        compass_vn = bearing_to_compass_vn(bearing)
        heading = gps_status.get('course_deg')
        eta_min = max(1, int(round(dist_m / (1.2 * 60.0)))) if dist_m > self.arrival_radius_m else 0
        dir_url = f"https://www.google.com/maps/dir/?api=1&origin={c_lat},{c_lon}&destination={t_lat},{t_lon}&travelmode=walking"

        if dist_m <= self.arrival_radius_m:
            return {
                'distance_m': dist_m,
                'distance_vn': dist_vn,
                'bearing_deg': bearing,
                'compass_vn': compass_vn,
                'heading_deg': heading,
                'turn_code': 'ARRIVED',
                'turn_vn': 'Đã đến nơi',
                'instruction_vn': f"Bạn đã đến vị trí {target['name']}!",
                'eta_min': 0,
                'directions_url': dir_url,
            }

        if heading is not None:
            turn_code, turn_vn, _ = relative_turn_vn(bearing, float(heading))
            instr = f"Đến {target['name']}: {turn_vn}, còn {dist_vn}."
        else:
            turn_code = "COMPASS"
            turn_vn = f"đi về {compass_vn}"
            instr = f"Đến {target['name']}: đi về {compass_vn}, còn {dist_vn}."

        return {
            'distance_m': dist_m,
            'distance_vn': dist_vn,
            'bearing_deg': bearing,
            'compass_vn': compass_vn,
            'heading_deg': heading,
            'turn_code': turn_code,
            'turn_vn': turn_vn,
            'instruction_vn': instr,
            'eta_min': eta_min,
            'directions_url': dir_url,
        }

    def on_button_press(self, source: str = "NUT_GPS") -> dict:
        """
        Nhấn nút GPS 1 lần:
          - Nếu đang tắt -> Bật dẫn đường đến vị trí 1.
          - Nếu đang dẫn đường vị trí k (< N) -> Chuyển sang dẫn đường vị trí k+1.
          - Nếu đang ở vị trí cuối cùng (N) -> Tắt chế độ dẫn đường GPS.
        """
        gps_status = self.sos_mgr.get_gps_status() if self.sos_mgr is not None else {}

        with self._lock:
            if not self.waypoints:
                self.active = False
                self.current_index = -1
                self.arrived = False
                msg = "Chưa có vị trí dẫn đường nào. Vui lòng thêm vị trí trên giao diện web."
                self.state_holder['latest_log'] = f"[GPS DẪN ĐƯỜNG] {msg}"
                self._speak_nav(msg, force=True)
                return self.get_status(gps_status)

            if not self.active:
                self.active = True
                self.current_index = 0
                self.arrived = False
                action_verb = "Bắt đầu dẫn đường"
            elif self.current_index + 1 < len(self.waypoints):
                self.current_index += 1
                self.arrived = False
                action_verb = "Chuyển dẫn đường"
            else:
                self.active = False
                self.current_index = -1
                self.arrived = False
                self._last_turn_code = None
                self._last_milestone_bucket = None
                self._last_guidance = self._compute_guidance_locked(gps_status)
                msg = "Đã tắt chế độ dẫn đường GPS."
                self.state_holder['latest_log'] = f"[GPS DẪN ĐƯỜNG | {source}] {msg}"
                self._speak_nav(msg, force=True)
                if self.sos_mgr is not None:
                    self.sos_mgr.publish_event("GPS_NAV_CHANGED", self.get_status(gps_status))
                return self.get_status(gps_status)

            target = self.waypoints[self.current_index]
            idx_num = self.current_index + 1
            total = len(self.waypoints)
            g = self._compute_guidance_locked(gps_status)
            self._last_guidance = g
            self._last_announce_time = time.time()
            self._last_turn_code = g['turn_code']
            self._last_milestone_bucket = self._distance_bucket(g['distance_m'])

            if g['turn_code'] == 'WAITING_GPS':
                speech = f"{action_verb} vị trí {idx_num} trên {total}: {target['name']}. Đang chờ tín hiệu vệ tinh GPS."
            elif g['turn_code'] == 'ARRIVED':
                self.arrived = True
                speech = f"Vị trí {idx_num}: {target['name']}. Bạn đã ở ngay tại điểm đến."
            else:
                speech = f"{action_verb} vị trí {idx_num} trên {total}: {target['name']}. {g['turn_vn']}, cách {g['distance_vn']}."

            self.state_holder['latest_log'] = f"[GPS DẪN ĐƯỜNG | {source}] {speech}"
            logger.info(f"[GPS NAV {source}] {speech}")
            self._speak_nav(speech, force=True)
            status = self.get_status(gps_status)

        if self.sos_mgr is not None:
            self.sos_mgr.publish_event("GPS_NAV_CHANGED", status)
        return status

    def select_waypoint(self, wp_id: str, source: str = "WEB_APP") -> dict:
        gps_status = self.sos_mgr.get_gps_status() if self.sos_mgr is not None else {}
        with self._lock:
            found_idx = None
            for i, wp in enumerate(self.waypoints):
                if wp['id'] == wp_id:
                    found_idx = i
                    break
            if found_idx is None:
                return None

            self.active = True
            self.current_index = found_idx
            self.arrived = False
            target = self.waypoints[found_idx]
            g = self._compute_guidance_locked(gps_status)
            self._last_guidance = g
            self._last_announce_time = time.time()
            self._last_turn_code = g['turn_code']
            self._last_milestone_bucket = self._distance_bucket(g['distance_m'])

            if g['turn_code'] == 'WAITING_GPS':
                speech = f"Dẫn đường đến {target['name']}. Đang chờ tín hiệu vệ tinh GPS."
            elif g['turn_code'] == 'ARRIVED':
                self.arrived = True
                speech = f"Bạn đã ở ngay tại vị trí {target['name']}."
            else:
                speech = f"Dẫn đường đến {target['name']}. {g['turn_vn']}, cách {g['distance_vn']}."

            self.state_holder['latest_log'] = f"[GPS DẪN ĐƯỜNG | {source}] {speech}"
            self._speak_nav(speech, force=True)
            status = self.get_status(gps_status)

        if self.sos_mgr is not None:
            self.sos_mgr.publish_event("GPS_NAV_CHANGED", status)
        return status

    def stop_navigation(self, source: str = "WEB_APP") -> dict:
        gps_status = self.sos_mgr.get_gps_status() if self.sos_mgr is not None else {}
        with self._lock:
            was_active = self.active
            self.active = False
            self.current_index = -1
            self.arrived = False
            self._last_turn_code = None
            self._last_milestone_bucket = None
            self._last_guidance = self._compute_guidance_locked(gps_status)
            if was_active:
                msg = "Đã dừng dẫn đường GPS."
                self.state_holder['latest_log'] = f"[GPS DẪN ĐƯỜNG | {source}] {msg}"
                self._speak_nav(msg, force=True)
            status = self.get_status(gps_status)

        if self.sos_mgr is not None:
            self.sos_mgr.publish_event("GPS_NAV_CHANGED", status)
        return status

    @staticmethod
    def _distance_bucket(dist_m):
        if dist_m is None:
            return None
        if dist_m <= 20:
            return 20
        if dist_m <= 50:
            return 50
        if dist_m <= 100:
            return 100
        if dist_m <= 250:
            return 250
        if dist_m <= 500:
            return 500
        return int(dist_m // 500) * 500

    # ==========================================================================
    # VÒNG LẶP CẬP NHẬT CHỈ ĐƯỜNG THỜI GIAN THỰC
    # ==========================================================================
    def update_and_guide(self, gps_status: dict, is_sos_active: bool = False, overall_risk_level: str = 'NORMAL'):
        """Gọi định kỳ mỗi ~1 giây từ main.py để cập nhật khoảng cách, hướng rẽ và phát giọng nói chỉ đường."""
        now = time.time()
        speak_msg = None
        speak_urgent = False
        buzz_arrival = False

        with self._lock:
            if not self.active or not (0 <= self.current_index < len(self.waypoints)):
                return

            g = self._compute_guidance_locked(gps_status)
            self._last_guidance = g
            target = self.waypoints[self.current_index]

            # Không chen giọng chỉ đường khi đang SOS hoặc đang có NGUY HIỂM CAO!
            if is_sos_active or overall_risk_level == 'HIGH_DANGER':
                return

            if g['turn_code'] == 'WAITING_GPS':
                return

            if g['turn_code'] == 'ARRIVED':
                if not self.arrived:
                    self.arrived = True
                    speak_msg = f"Bạn đã đến nơi: {target['name']}!"
                    speak_urgent = True
                    buzz_arrival = True
                    self._last_announce_time = now
                    self.state_holder['latest_log'] = f"[GPS DẪN ĐƯỜNG] Đã đến điểm đến: {target['name']}"
            else:
                self.arrived = False
                bucket = self._distance_bucket(g['distance_m'])
                turn_changed = (
                    self._last_turn_code not in (None, 'WAITING_GPS', 'INACTIVE', g['turn_code'])
                    and (now - self._last_announce_time) >= 5.0
                )
                milestone_crossed = (
                    self._last_milestone_bucket is not None
                    and bucket is not None
                    and bucket < self._last_milestone_bucket
                    and (now - self._last_announce_time) >= 4.0
                )
                periodic_due = (now - self._last_announce_time) >= self.announce_interval_sec

                if turn_changed or milestone_crossed or periodic_due:
                    speak_msg = f"Dẫn đường đến {target['name']}: {g['turn_vn']}, còn {g['distance_vn']}."
                    self._last_announce_time = now
                    self._last_turn_code = g['turn_code']
                    self._last_milestone_bucket = bucket

        if buzz_arrival and self.haptic_ctrl is not None:
            try:
                self.haptic_ctrl.buzz(duration=0.12, count=2)
            except Exception:
                pass

        if speak_msg:
            self._speak_nav(speak_msg, force=speak_urgent)

    def get_status(self, gps_status: dict = None) -> dict:
        if gps_status is None and self.sos_mgr is not None:
            gps_status = self.sos_mgr.get_gps_status()
        with self._lock:
            g = self._compute_guidance_locked(gps_status or {})
            self._last_guidance = g
            target = dict(self.waypoints[self.current_index]) if (self.active and 0 <= self.current_index < len(self.waypoints)) else None
            return {
                'active': self.active,
                'arrived': self.arrived,
                'current_index': self.current_index,
                'current_number': (self.current_index + 1) if (self.active and self.current_index >= 0) else 0,
                'total_waypoints': len(self.waypoints),
                'target': target,
                'waypoints': [dict(w) for w in self.waypoints],
                'distance_m': g['distance_m'],
                'distance_vn': g['distance_vn'],
                'bearing_deg': g['bearing_deg'],
                'compass_vn': g['compass_vn'],
                'heading_deg': g['heading_deg'],
                'turn_code': g['turn_code'],
                'turn_vn': g['turn_vn'],
                'instruction_vn': g['instruction_vn'],
                'eta_min': g['eta_min'],
                'directions_url': g['directions_url'],
            }
