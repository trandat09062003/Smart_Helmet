"""
================================================================================
SMART HELMET 360° - CHƯƠNG TRÌNH ĐIỀU KHIỂN CHÍNH TRÊN RASPBERRY PI 4
Kiến trúc ADAS 360° Chuyên Nghiệp:
  - 3 Camera tam giác 120° (0°, 120°, 240°) xuất 3 luồng video riêng sắc nét 480x320
  - Phân tích vị trí góc°, khoảng cách (m), hướng di chuyển, tốc độ tiệm cận & TTC
  - Đồng bộ tuyệt đối (Single Source of Truth) giữa khung HUD, Radar 360°, Rung, Còi & Giọng nói 3 cấp
  - GPS tự động đảo TX/RX liên tục + SOS gửi tức thì Vị trí, Mức Pin, Kết nối lên App điện thoại
================================================================================
"""
import sys
import os

# Tối ưu 2 luồng cho PyTorch/OpenBLAS trên Pi 4 (4 nhân ARM64) -> suy luận nhanh ~140ms, CPU vẫn mát
os.environ["OMP_NUM_THREADS"] = "2"
os.environ["OPENBLAS_NUM_THREADS"] = "2"
os.environ["MKL_NUM_THREADS"] = "2"
os.environ["VECLIB_MAXIMUM_THREADS"] = "2"
os.environ["NUMEXPR_NUM_THREADS"] = "2"

import time
import signal
import threading
import logging
import cv2
import numpy as np

logging.basicConfig(
    level=logging.INFO,
    format='[%(asctime)s] [%(levelname)s] [%(name)s]: %(message)s',
    datefmt='%H:%M:%S'
)
logger = logging.getLogger("SmartHelmetMain")

import config
from haptic_controller import HapticController
from camera_manager import CameraManager
from ai_detector import AIDetector, FastLoomingReflex, MOVEMENT_TAG
from voice_alert import VoiceAlert
from sos_manager import SOSManager
from gps_navigator import GPSNavigator
from email_alert import EmailAlertManager
from system_monitor import SystemMonitor
from vision_modules import (
    ContextManager,
    RoadAnalyzer,
    CurrencyDetector,
    ClothingColorAnalyzer,
)
import web_server


def _to_ascii_hud(text: str) -> str:
    """Chuyển chuỗi tiếng Việt sang ASCII sạch để OpenCV putText hiển thị sắc nét (không lỗi ???)"""
    if not text:
        return ""
    repl = (
        ("àáạảãâầấậẩẫăằắặẳẵ", "a"), ("ÀÁẠẢÃÂẦẤẬẨẪĂẰẮẶẲẴ", "A"),
        ("èéẹẻẽêềếệểễ", "e"), ("ÈÉẸẺẼÊỀẾỆỂỄ", "E"),
        ("ìíịỉĩ", "i"), ("ÌÍỊỈĨ", "I"),
        ("òóọỏõôồốộổỗơờớợởỡ", "o"), ("ÒÓỌỎÕÔỒỐỘỔỖƠỜỚỢỞỠ", "O"),
        ("ùúụủũưừứựửữ", "u"), ("ÙÚỤỦŨƯỪỨỰỬỮ", "U"),
        ("ỳýỵỷỹ", "y"), ("ỲÝỴỶỸ", "Y"),
        ("đ", "d"), ("Đ", "D"), ("—", "-"), ("°", "deg"),
    )
    out = str(text)
    for chars, dst in repl:
        for ch in chars:
            out = out.replace(ch, dst)
    return "".join(c if 32 <= ord(c) <= 126 else " " for c in out)


class SmartHelmetSystem:
    def __init__(self):
        logger.info("==============================================================")
        logger.info("   ĐANG KHỞI ĐỘNG SMART HELMET 360° ADAS (CHUYÊN NGHIỆP)      ")
        logger.info("==============================================================")

        self.running = True
        self.active_cams = list(getattr(config, 'ACTIVE_CAMERAS', ['FRONT', 'REAR_RIGHT', 'REAR_LEFT']))

        self.state_holder = {
            'quad_frame': None,
            'quad_jpeg': None,
            'cam_jpegs': {d: None for d in self.active_cams},
            'fps': float(config.CAM_FPS),
            'cpu_usage': '25',
            'latest_log': f'Khởi tạo Smart Helmet 360° ADAS ({len(self.active_cams)} Camera)...',
            'alert_control': {
                'global_muted': False,
                'muted_cameras': [],
                'snoozed_until': {}   # cam_name -> timestamp
            },
            'scene_360': {
                'overall_risk_level': 'NORMAL',
                'overall_risk_label_vn': 'Bình thường',
                'overall_risk_score': 0,
                'counts': {'NORMAL': 0, 'POTENTIAL_DANGER': 0, 'HIGH_DANGER': 0},
                'cam_risks': {d: 'NORMAL' for d in self.active_cams},
                'sectors': {},
                'objects': [],
                'updated_at': time.time()
            }
        }

        self.sys_monitor = SystemMonitor()
        self.haptic = HapticController()
        self.voice = VoiceAlert()
        self.camera_mgr = CameraManager()

        # Hệ thống Nhận diện Đa ngữ cảnh Toàn diện (Tính mới 1: 4 chế độ + NCNN)
        self.context_mgr = ContextManager(
            initial_mode=getattr(config, 'DEFAULT_CONTEXT_MODE', 'TRAFFIC_OUTDOOR'),
            on_mode_change=self._on_context_mode_changed
        )
        self.road_analyzer = RoadAnalyzer()
        self.currency_detector = CurrencyDetector(
            models_dir=getattr(config, 'MODELS_DIR', os.path.join(os.path.dirname(__file__), 'models')),
            polymer_only=bool(getattr(config, 'CURRENCY_POLYMER_ONLY', False)),
            imgsz=int(getattr(config, 'CURRENCY_IMG_SIZE', 320)),
        )
        self.color_analyzer = ClothingColorAnalyzer()

        self.state_holder['context'] = {
            'mode': self.context_mgr.to_dict(),
            'road': self.road_analyzer._empty_result(),
            'currency': self.currency_detector._empty_result(),
            'color': self.color_analyzer._empty_result(),
            'indoor_items': [],
        }

        self.email_alert = EmailAlertManager(
            camera_mgr=self.camera_mgr,
            state_holder=self.state_holder,
            system_monitor=self.sys_monitor,
        )
        self.sos = SOSManager(
            self.haptic,
            self.voice,
            system_monitor=self.sys_monitor,
            camera_mgr=self.camera_mgr,
            on_double_press_dismiss=self.dismiss_false_alarm,
            on_mode_cycle=self.cycle_context_mode,
            on_mode_reset=self.reset_context_mode,
            on_gps_nav_press=self.on_gps_nav_button,
            email_alert=self.email_alert,
        )
        self.gps_nav = GPSNavigator(
            haptic_ctrl=self.haptic,
            voice_alert=self.voice,
            sos_mgr=self.sos,
            state_holder=self.state_holder,
        )
        self.email_alert.attach_refs(sos_mgr=self.sos, gps_nav=self.gps_nav)
        self.detector = AIDetector()
        self.reflex = FastLoomingReflex()

        self.latest_obstacles = {d: [] for d in self.active_cams}
        self.reflex_obstacles = {}  # cam_dir -> (obs, expire_ts)
        self.obs_lock = threading.Lock()
        self._last_haptic_time = {'FRONT': 0.0, 'RIGHT': 0.0, 'REAR': 0.0, 'LEFT': 0.0}
        self._last_high_danger_push = 0.0
        self._last_danger_buzz = 0.0
        self._last_lane_haptic = 0.0

    def cycle_context_mode(self):
        return self.context_mgr.cycle_mode(source="NUT_CHE_DO_GPIO16")

    def reset_context_mode(self):
        return self.context_mgr.set_mode("TRAFFIC_OUTDOOR", source="NUT_CHE_DO_GIU")

    def on_gps_nav_button(self):
        return self.gps_nav.on_button_press(source="NUT_GPS_GPIO25")

    def _on_context_mode_changed(self, info: dict):
        self.road_analyzer.reset()
        self.currency_detector.reset_session()
        self.color_analyzer.reset_session()
        with self.obs_lock:
            self.reflex_obstacles.clear()
            if info.get('id') != 'TRAFFIC_OUTDOOR':
                for d in self.active_cams:
                    self.latest_obstacles[d] = []
        self.state_holder['context']['mode'] = self.context_mgr.to_dict()
        self.state_holder['context']['road'] = self.road_analyzer._empty_result()
        self.state_holder['context']['currency'] = self.currency_detector._empty_result()
        self.state_holder['context']['color'] = self.color_analyzer._empty_result()
        self.state_holder['context']['indoor_items'] = []
        self.state_holder['latest_log'] = f"[NGỮ CẢNH] Chuyển sang Chế độ {info['index']}: {info['name_vn']}"
        self.voice.speak(info['voice_announce'], force=True, priority=1, risk_level='NORMAL')
        if hasattr(self, 'sos') and self.sos is not None:
            self.sos.publish_event("MODE_CHANGED", info)

    def dismiss_false_alarm(self, snooze_sec: int = 30):
        """
        Gọi khi người dùng NHẤN ĐÚP 2 LẦN nút vật lý trên mũ (hoặc nút trên App) lúc có cảnh báo giả:
        - Lập tức ngắt giọng nói đang đọc + dừng rung + tắt còi.
        - Tạm im lặng 30s cho các camera đang báo nguy hiểm (nếu không có cam nào đang báo -> tạm im lặng cả 3 cam 30s).
        """
        ac = self.state_holder.setdefault('alert_control', {'global_muted': False, 'muted_cameras': [], 'snoozed_until': {}})
        snoozed = ac.setdefault('snoozed_until', {})
        now_t = time.time()

        cam_risks = self.state_holder.get('scene_360', {}).get('cam_risks', {})
        targets = [c for c, lvl in cam_risks.items() if lvl != 'NORMAL']
        if not targets:
            targets = list(self.active_cams)

        for c in targets:
            snoozed[c] = now_t + snooze_sec
            with self.obs_lock:
                self.reflex_obstacles.pop(c, None)

        if hasattr(self.voice, '_terminate_active_audio'):
            self.voice._terminate_active_audio()
        if not self.sos.is_sos_active:
            self.haptic.stop_all()

        msg = f"[✖ NÚT BẤM 2 LẦN] Đã dừng ngay cảnh báo và tạm im lặng {snooze_sec}s cho: {', '.join(targets)}."
        self.state_holder['latest_log'] = msg
        logger.info(msg)

    def start(self):
        self.camera_mgr.start_all()

        logger.info("Phát tín hiệu còi và rung chào mừng khởi động...")
        self.haptic.vibrate('FRONT', pattern="warning", duration=0.35)
        self.haptic.buzz(duration=0.14, count=2)
        self.voice.speak("Hệ thống mũ thông minh ba trăm sáu mươi độ đã sẵn sàng.", force=True, priority=1)

        # Nạp nền nhẹ model Tiền tệ VN sau khi hệ thống đã ổn định 5s (tránh dồn tải lúc khởi động làm nóng CPU)
        def _preload_aux_models():
            time.sleep(5.0)
            try:
                self.currency_detector.ensure_loaded()
                logger.info("Đã nạp sẵn model Tiền tệ VN (chế độ tiết kiệm CPU & ổn định nhiệt).")
            except Exception as e:
                logger.debug(f"Lỗi preload currency model: {e}")

        threading.Thread(target=_preload_aux_models, daemon=True).start()

        # Luồng 1: Phản xạ quang học siêu tốc < 180ms chạy ĐỒNG THỜI cả 3 camera ở 6 FPS!
        reflex_thread = threading.Thread(target=self._fast_reflex_loop, daemon=True)
        reflex_thread.start()

        # Luồng 2: Ghép & nén luồng video sắc nét cho Dashboard / App
        stream_thread = threading.Thread(target=self._stream_composer_loop, daemon=True)
        stream_thread.start()

        # Luồng 3: Web Server & SSE App
        self._start_web_server()

        # Luồng 4: Dẫn đường GPS thời gian thực (cập nhật khoảng cách & đọc chỉ hướng)
        gps_nav_thread = threading.Thread(target=self._gps_nav_loop, daemon=True)
        gps_nav_thread.start()

        # Luồng chính: Suy luận ngữ nghĩa YOLOv8n (định danh chính xác 80 lớp vật thể)
        self._main_ai_loop()

    def _gps_nav_loop(self):
        """Vòng lặp 1Hz cập nhật dẫn đường GPS và đọc chỉ hướng khi không có SOS/Nguy hiểm cao."""
        while self.running:
            try:
                if self.gps_nav.active:
                    gps_st = self.sos.get_gps_status()
                    risk_lvl = self.state_holder.get('scene_360', {}).get('overall_risk_level', 'NORMAL')
                    self.gps_nav.update_and_guide(
                        gps_status=gps_st,
                        is_sos_active=self.sos.is_sos_active,
                        overall_risk_level=risk_lvl,
                    )
            except Exception as e:
                logger.debug(f"Lỗi trong _gps_nav_loop: {e}")
            time.sleep(1.0)

    def _draw_corner_box(self, img, x1, y1, x2, y2, color, thickness=2):
        """Vẽ khung định vị góc chuẩn ADAS (sắc nét, chuyên nghiệp, không che hình)"""
        w = x2 - x1
        h = y2 - y1
        cl = max(10, min(26, int(min(w, h) * 0.25)))
        # Đường viền mảnh
        cv2.rectangle(img, (x1, y1), (x2, y2), color, 1, cv2.LINE_AA)
        # 4 góc đậm
        cv2.line(img, (x1, y1), (x1 + cl, y1), color, thickness + 1, cv2.LINE_AA)
        cv2.line(img, (x1, y1), (x1, y1 + cl), color, thickness + 1, cv2.LINE_AA)
        cv2.line(img, (x2, y1), (x2 - cl, y1), color, thickness + 1, cv2.LINE_AA)
        cv2.line(img, (x2, y1), (x2, y1 + cl), color, thickness + 1, cv2.LINE_AA)
        cv2.line(img, (x1, y2), (x1 + cl, y2), color, thickness + 1, cv2.LINE_AA)
        cv2.line(img, (x1, y2), (x1, y2 - cl), color, thickness + 1, cv2.LINE_AA)
        cv2.line(img, (x2, y2), (x2 - cl, y2), color, thickness + 1, cv2.LINE_AA)
        cv2.line(img, (x2, y2), (x2, y2 - cl), color, thickness + 1, cv2.LINE_AA)

    def _render_pro_hud(self, raw_frame: np.ndarray, cam_dir: str, obstacles: list) -> np.ndarray:
        """
        Render từng camera riêng biệt lên khung sắc nét 480x320 với HUD ADAS chuyên nghiệp:
        - Khung góc công nghệ cao, pill nhãn nền tối rõ chữ, không chồng chéo.
        - Vạch chia phương vị mờ tinh tế ở chân khung.
        """
        out_w = int(getattr(config, 'STREAM_CAM_WIDTH', 480))
        out_h = int(getattr(config, 'STREAM_CAM_HEIGHT', 320))

        if raw_frame is None:
            canvas = np.zeros((out_h, out_w, 3), dtype=np.uint8)
            canvas[:, :] = (16, 22, 36)
            cv2.putText(canvas, f"{cam_dir} - CHO KET NOI CAMERA", (40, out_h // 2),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.58, (148, 163, 184), 1, cv2.LINE_AA)
            return canvas

        src_h, src_w = raw_frame.shape[:2]
        sx = out_w / float(max(1, src_w))
        sy = out_h / float(max(1, src_h))
        # Tăng nét nhẹ siêu nhanh (< 2ms) cho khung hình hiển thị, giữ CPU Pi 4 luôn mát
        canvas = cv2.resize(raw_frame, (out_w, out_h), interpolation=cv2.INTER_LINEAR)
        cv2.convertScaleAbs(canvas, canvas, alpha=1.08, beta=6)

        # Vẽ lưới dẫn hướng phương vị chuẩn ASCII (TUYỆT ĐỐI không dùng ký tự Unicode °/• gây lỗi ??)
        if cam_dir == 'FRONT':
            xl = int(out_w * getattr(config, 'ZONE_FRONT_LEFT_RATIO', 0.28))
            xr = int(out_w * getattr(config, 'ZONE_FRONT_RIGHT_RATIO', 0.72))
            cv2.line(canvas, (xl, out_h - 28), (xl, out_h), (90, 140, 170), 1)
            cv2.line(canvas, (xr, out_h - 28), (xr, out_h), (90, 140, 170), 1)
            cv2.putText(canvas, "300deg TRAI", (10, out_h - 8), cv2.FONT_HERSHEY_SIMPLEX, 0.42, (255, 205, 80), 1, cv2.LINE_AA)
            cv2.putText(canvas, "0deg CHINH DIEN", (xl + 36, out_h - 8), cv2.FONT_HERSHEY_SIMPLEX, 0.42, (0, 240, 255), 1, cv2.LINE_AA)
            cv2.putText(canvas, "60deg PHAI", (xr + 20, out_h - 8), cv2.FONT_HERSHEY_SIMPLEX, 0.42, (80, 235, 140), 1, cv2.LINE_AA)
        elif cam_dir == 'REAR_RIGHT':
            xm = out_w // 2
            cv2.line(canvas, (xm, out_h - 28), (xm, out_h), (90, 140, 140), 1)
            cv2.putText(canvas, "60-120deg PHAI", (12, out_h - 8), cv2.FONT_HERSHEY_SIMPLEX, 0.42, (80, 235, 140), 1, cv2.LINE_AA)
            cv2.putText(canvas, "120-180deg SAU", (xm + 16, out_h - 8), cv2.FONT_HERSHEY_SIMPLEX, 0.42, (160, 185, 255), 1, cv2.LINE_AA)
        elif cam_dir == 'REAR_LEFT':
            xm = out_w // 2
            cv2.line(canvas, (xm, out_h - 28), (xm, out_h), (140, 130, 90), 1)
            cv2.putText(canvas, "180-240deg SAU", (12, out_h - 8), cv2.FONT_HERSHEY_SIMPLEX, 0.42, (160, 185, 255), 1, cv2.LINE_AA)
            cv2.putText(canvas, "240-300deg TRAI", (xm + 14, out_h - 8), cv2.FONT_HERSHEY_SIMPLEX, 0.42, (255, 205, 80), 1, cv2.LINE_AA)

        # Hiển thị thanh chế độ ngữ cảnh & thông tin chuyên biệt trên Camera FRONT
        ctx = self.state_holder.get('context', {})
        mode_info = ctx.get('mode', {})
        active_mode = mode_info.get('id', 'TRAFFIC_OUTDOOR')
        if cam_dir == 'FRONT':
            hud_tag = _to_ascii_hud(mode_info.get('hud_tag', 'MODE 1: GIAO THONG 360'))
            cv2.rectangle(canvas, (6, 6), (255, 28), (18, 28, 48), -1)
            cv2.rectangle(canvas, (6, 6), (255, 28), (0, 210, 255), 1)
            cv2.putText(canvas, hud_tag, (13, 21), cv2.FONT_HERSHEY_SIMPLEX, 0.43, (0, 235, 255), 1, cv2.LINE_AA)

            if active_mode == 'TRAFFIC_OUTDOOR':
                road = ctx.get('road', {})
                roadway = road.get('roadway', {})
                lane = road.get('lane_alignment', {})
                lane_geom = road.get('lane', {})

                # 1. Vẽ đa giác Lòng đường đi được (Drivable Roadway Overlay chuẩn ADAS)
                poly = roadway.get('polygon') or []
                if roadway.get('detected') and len(poly) >= 4:
                    pts_arr = np.array([(int(px * sx), int(py * sy)) for (px, py) in poly], dtype=np.int32)
                    poly_col = (55, 45, 220) if lane.get('drift_alert') else ((40, 185, 75) if lane.get('hugging_right') else (180, 145, 35))
                    overlay_r = canvas.copy()
                    cv2.fillPoly(overlay_r, [pts_arr], poly_col)
                    cv2.addWeighted(overlay_r, 0.20, canvas, 0.80, 0, canvas)
                    cv2.polylines(canvas, [pts_arr], True, poly_col, 1, cv2.LINE_AA)

                # 2. Vẽ vạch sang đường (Crosswalk)
                cw = road.get('crosswalk', {})
                if cw.get('detected') and cw.get('bbox'):
                    cx1, cy1, cx2, cy2 = cw['bbox']
                    cv2.rectangle(canvas, (int(cx1 * sx), int(cy1 * sy)), (int(cx2 * sx), int(cy2 * sy)), (0, 235, 255), 2)
                    cv2.putText(canvas, f"VACH SANG DUONG ({cw.get('stripes', 0)})", (int(cx1 * sx) + 4, max(44, int(cy1 * sy) - 6)),
                                cv2.FONT_HERSHEY_SIMPLEX, 0.44, (0, 240, 255), 1, cv2.LINE_AA)

                # 3. Vẽ đường biên Làn đường / Bó vỉa & Điểm tụ
                curb = road.get('curb', {})
                for ln in curb.get('lines', []):
                    x1l, y1l, x2l, y2l = ln['pts']
                    is_marking = (ln.get('type') == 'MARKING')
                    lcol = (60, 240, 100) if ln['side'] == 'RIGHT' else ((255, 215, 0) if is_marking else (0, 165, 255))
                    cv2.line(canvas, (int(x1l * sx), int(y1l * sy)), (int(x2l * sx), int(y2l * sy)), lcol, 3, cv2.LINE_AA)
                vp = lane_geom.get('vanishing_point')
                if vp and len(vp) == 2:
                    vpx, vpy = int(vp[0] * sx), int(vp[1] * sy)
                    if 0 <= vpx < out_w and 0 <= vpy < out_h:
                        cv2.circle(canvas, (vpx, vpy), 4, (0, 240, 255), -1, cv2.LINE_AA)

                # 4. Thanh trạng thái Lòng đường & Làn đường + Thước đo độ lệch ngang
                if lane.get('drift_alert'):
                    cv2.rectangle(canvas, (6, 34), (295, 58), (30, 20, 185), -1)
                    lbl_d = _to_ascii_hud(lane.get('label_vn', 'LECH TRAI! BAM SAT LE PHAI')).upper()
                    cv2.putText(canvas, lbl_d[:34], (12, 50), cv2.FONT_HERSHEY_SIMPLEX, 0.42, (255, 255, 255), 1, cv2.LINE_AA)
                elif lane.get('hugging_right'):
                    cv2.rectangle(canvas, (6, 34), (225, 56), (20, 98, 45), -1)
                    cv2.putText(canvas, "BAM LE PHAI: AN TOAN", (12, 49), cv2.FONT_HERSHEY_SIMPLEX, 0.42, (165, 255, 195), 1, cv2.LINE_AA)
                elif roadway.get('detected'):
                    cv2.rectangle(canvas, (6, 34), (245, 56), (22, 42, 68), -1)
                    cov = int(round(roadway.get('free_ahead_pct', 0.0)))
                    cv2.putText(canvas, f"LONG DUONG THONG: {cov}%", (12, 49), cv2.FONT_HERSHEY_SIMPLEX, 0.41, (160, 225, 255), 1, cv2.LINE_AA)

                # Thanh đo độ lệch ngang làn đường góc trên phải (L <--- | ---> R)
                if lane.get('state') != 'UNKNOWN':
                    bx1, by1, bx2, by2 = out_w - 118, 36, out_w - 10, 52
                    cv2.rectangle(canvas, (bx1, by1), (bx2, by2), (18, 26, 40), -1)
                    cv2.rectangle(canvas, (bx1, by1), (bx2, by2), (90, 120, 150), 1)
                    mid_x = (bx1 + bx2) // 2
                    cv2.line(canvas, (mid_x, by1), (mid_x, by2), (110, 120, 130), 1)
                    off = float(lane.get('lateral_offset', 0.0))  # -1 left .. +1 right
                    ind_x = int(mid_x + max(-1.0, min(1.0, off)) * ((bx2 - bx1) * 0.44))
                    ind_col = (60, 240, 100) if off >= 0.2 else ((0, 185, 255) if off > -0.22 else (70, 60, 255))
                    cv2.circle(canvas, (ind_x, (by1 + by2) // 2), 5, ind_col, -1, cv2.LINE_AA)

            elif active_mode == 'INDOOR_DAILY':
                # Tâm ngắm nhẹ giúp hướng mũ vào đồ vật cần tìm
                cx_m, cy_m = out_w // 2, out_h // 2
                cv2.line(canvas, (cx_m - 12, cy_m), (cx_m + 12, cy_m), (0, 220, 255), 1, cv2.LINE_AA)
                cv2.line(canvas, (cx_m, cy_m - 12), (cx_m, cy_m + 12), (0, 220, 255), 1, cv2.LINE_AA)

            elif active_mode == 'CURRENCY_VN':
                # Khung căn tờ tiền trung tâm (khớp với vùng Zoom Fallback 14%..86%)
                gx1, gy1, gx2, gy2 = int(out_w * 0.14), int(out_h * 0.14), int(out_w * 0.86), int(out_h * 0.86)
                self._draw_corner_box(canvas, gx1, gy1, gx2, gy2, (0, 220, 255), thickness=2)
                cur = ctx.get('currency', {})
                if cur.get('detected') and cur.get('bbox'):
                    bx1, by1, bx2, by2 = cur['bbox']
                    bcol = (80, 240, 110) if cur.get('confirmed') else (0, 200, 255)
                    self._draw_corner_box(canvas, int(bx1 * sx), int(by1 * sy), int(bx2 * sx), int(by2 * sy), bcol, thickness=2)
                disp = _to_ascii_hud(cur.get('display', 'DUA TO TIEN VAO KHUNG'))
                conf_s = f" {int(round(cur.get('confidence', 0) * 100))}%" if cur.get('detected') else ""
                ms_txt = f" ({cur.get('inference_ms', '--')}ms)" if cur.get('inference_ms') else ""
                cv2.rectangle(canvas, (6, out_h - 56), (out_w - 6, out_h - 28), (15, 26, 46), -1)
                cv2.putText(canvas, f"TIEN VN: {disp}{conf_s}{ms_txt}", (14, out_h - 37), cv2.FONT_HERSHEY_SIMPLEX, 0.48, (90, 250, 150), 1, cv2.LINE_AA)

            elif active_mode == 'CLOTHING_COLOR':
                col_res = ctx.get('color', {})
                sroi = col_res.get('shirt_roi')
                if sroi:
                    rx1, ry1, rx2, ry2 = sroi
                    self._draw_corner_box(canvas, int(rx1 * sx), int(ry1 * sy), int(rx2 * sx), int(ry2 * sy), (0, 230, 255), thickness=2)
                proi = col_res.get('pants_roi')
                if proi:
                    rx1, ry1, rx2, ry2 = proi
                    self._draw_corner_box(canvas, int(rx1 * sx), int(ry1 * sy), int(rx2 * sx), int(ry2 * sy), (255, 200, 80), thickness=1)
                bgr_sw = col_res.get('primary_bgr', (120, 120, 120))
                cv2.rectangle(canvas, (6, out_h - 56), (out_w - 6, out_h - 28), (15, 26, 46), -1)
                cv2.rectangle(canvas, (12, out_h - 51), (36, out_h - 33), tuple(int(c) for c in bgr_sw), -1)
                cv2.rectangle(canvas, (12, out_h - 51), (36, out_h - 33), (255, 255, 255), 1)
                lbl = _to_ascii_hud(col_res.get('primary_name_vn', 'DUA QUAN AO VAO KHUNG'))
                pat = _to_ascii_hud(col_res.get('pattern_vn', '')).upper()
                sec_lbl = _to_ascii_hud(col_res.get('secondary_name_vn', ''))
                full_lbl = f"{lbl} ({pat})" if pat else lbl
                if sec_lbl:
                    full_lbl = f"{lbl} | {sec_lbl}"
                cv2.putText(canvas, full_lbl[:46], (44, out_h - 37), cv2.FONT_HERSHEY_SIMPLEX, 0.44, (255, 255, 255), 1, cv2.LINE_AA)

        # Vẽ từng đối tượng (chỉ vẽ vật cản trong Mode 1 & Mode 2 để khung Tiền tệ / Màu sắc thoáng sạch)
        ac = self.state_holder.get('alert_control', {})
        now_t = time.time()
        cam_muted = ac.get('global_muted', False) or (cam_dir in ac.get('muted_cameras', [])) or (ac.get('snoozed_until', {}).get(cam_dir, 0.0) > now_t)
        if cam_muted:
            cv2.rectangle(canvas, (out_w - 135, 6), (out_w - 6, 28), (30, 41, 59), -1)
            cv2.putText(canvas, "DA TAT BAO", (out_w - 125, 22), cv2.FONT_HERSHEY_SIMPLEX, 0.46, (148, 163, 184), 1, cv2.LINE_AA)

        draw_order = sorted(obstacles, key=lambda o: o.risk_score) if (active_mode in ('TRAFFIC_OUTDOOR', 'INDOOR_DAILY') or cam_dir != 'FRONT') else []
        for obs in draw_order:
            x1 = max(2, int(obs.bbox[0] * sx))
            y1 = max(2, int(obs.bbox[1] * sy))
            x2 = min(out_w - 3, int(obs.bbox[2] * sx))
            y2 = min(out_h - 3, int(obs.bbox[3] * sy))

            if obs.risk_level == 'HIGH_DANGER':
                col = (70, 55, 255)      # Đỏ rực BGR
                pill_bg = (30, 18, 165)
                tier_txt = "NGUY HIEM CAO"
                thick = 2
            elif obs.risk_level == 'POTENTIAL_DANGER':
                col = (0, 185, 255)      # Cam vàng BGR
                pill_bg = (15, 95, 160)
                tier_txt = "CANH BAO"
                thick = 2
            else:
                col = (118, 230, 0)      # Xanh lá BGR
                pill_bg = (22, 90, 35)
                tier_txt = "AN TOAN"
                thick = 1

            if obs.risk_level == 'HIGH_DANGER':
                overlay = canvas.copy()
                cv2.rectangle(overlay, (x1, y1), (x2, y2), (50, 30, 220), -1)
                cv2.addWeighted(overlay, 0.14, canvas, 0.86, 0, canvas)

            self._draw_corner_box(canvas, x1, y1, x2, y2, col, thickness=thick)

            # Dòng nhãn chuẩn ASCII sắc nét: Chỉ hiện tên cụ thể khi đã xác định chắc chắn, ngược lại hiện 'VAT THE CHUYEN DONG TOI'
            mv_short = MOVEMENT_TAG.get(obs.movement_state, 'DUNG YEN')
            spd_txt = f" {obs.approaching_speed_mps:+.1f}m/s" if abs(obs.approaching_speed_mps) >= 0.3 else ""
            obj_tag = getattr(obs, 'hud_label', obs.class_name.upper())
            is_id = bool(getattr(obs, 'is_identified', True))
            conf_pct = int(round(obs.confidence * 100))
            if is_id:
                label_main = f"{obj_tag} ({conf_pct}%) {obs.distance_m:.1f}m | {tier_txt}"
            else:
                label_main = f"{obj_tag} {obs.distance_m:.1f}m | {tier_txt}"
            label_sub = f"{int(obs.azimuth_deg)}deg | {mv_short}{spd_txt}"
            if obs.ttc_sec is not None and obs.ttc_sec <= 5.0:
                label_sub += f" | TTC {obs.ttc_sec:.1f}s"

            (tw1, th1), _ = cv2.getTextSize(label_main, cv2.FONT_HERSHEY_SIMPLEX, 0.44, 1)
            (tw2, th2), _ = cv2.getTextSize(label_sub, cv2.FONT_HERSHEY_SIMPLEX, 0.36, 1)
            pw = max(tw1, tw2) + 12
            ph = th1 + th2 + 12

            px1 = min(max(4, x1), max(4, out_w - pw - 4))
            py1 = max(4, y1 - ph - 3)
            px2 = min(out_w - 4, px1 + pw)
            py2 = min(out_h - 4, py1 + ph)

            # Nền pill mờ + viền trái màu rủi ro
            sub_roi = canvas[py1:py2, px1:px2]
            dark_box = np.full_like(sub_roi, (14, 20, 34))
            cv2.addWeighted(dark_box, 0.80, sub_roi, 0.20, 0, sub_roi)
            cv2.rectangle(canvas, (px1, py1), (px1 + 4, py2), col, -1)
            cv2.rectangle(canvas, (px1, py1), (px2, py2), pill_bg, 1)

            cv2.putText(canvas, label_main, (px1 + 8, py1 + th1 + 3),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.44, (255, 255, 255), 1, cv2.LINE_AA)
            cv2.putText(canvas, label_sub, (px1 + 8, py1 + th1 + th2 + 8),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.36, (200, 220, 240), 1, cv2.LINE_AA)

        return canvas

    def _get_merged_obstacles_locked(self, now: float) -> dict:
        """Hợp nhất kết quả định danh YOLO + phản xạ quang học nhanh đang còn hiệu lực"""
        merged = {}
        for d in self.active_cams:
            obs_list = list(self.latest_obstacles.get(d, []))
            ref_entry = self.reflex_obstacles.get(d)
            if ref_entry is not None:
                ref_obs, exp_t = ref_entry
                if now <= exp_t:
                    # Nếu chưa có vật thể YOLO nào ở mức nguy hiểm tương đương -> bổ sung phản xạ tức thì!
                    if not any(o.risk_score >= ref_obs.risk_score for o in obs_list):
                        obs_list.insert(0, ref_obs)
                else:
                    self.reflex_obstacles.pop(d, None)
            merged[d] = obs_list
        return merged

    def _fast_reflex_loop(self):
        """
        LUỒNG PHẢN XẠ NHANH 3 CAMERA ĐỒNG THỜI (~6.5 Hz, tổng < 4ms CPU/chu kỳ -> phản ứng < 180ms!):
        Khi có bàn tay, xe máy, ô tô hoặc người lao nhanh vào BẤT KỲ mắt camera nào,
        cảnh báo Rung + Còi + Giọng nói kích hoạt NGAY TỨC THÌ mà không phải chờ PyTorch YOLO!
        """
        logger.info("Đã bật Tầng Phản Xạ Quang Học Tốc Độ Cao (< 180ms đồng thời 3 Camera)...")
        time.sleep(1.5)  # Chờ 3 camera ổn định khung hình đầu tiên
        while self.running:
            t0 = time.time()
            triggered_any = False

            # Chỉ kích hoạt tầng phản xạ va chạm khi đang ở Chế độ 1 (Giao thông 360°)
            if self.context_mgr.get_mode() != 'TRAFFIC_OUTDOOR':
                time.sleep(0.20)
                continue

            for cam_dir in self.active_cams:
                if not self.camera_mgr.is_camera_connected(cam_dir):
                    continue
                frame = self.camera_mgr.get_frame(cam_dir)
                with self.obs_lock:
                    recent_yolo = list(self.latest_obstacles.get(cam_dir, []))
                ref_obs = self.reflex.analyze(cam_dir, frame, recent_yolo, t0)
                if ref_obs is not None:
                    hold_sec = float(getattr(config, 'REFLEX_HOLD_SECONDS', 0.80))
                    with self.obs_lock:
                        self.reflex_obstacles[cam_dir] = (ref_obs, t0 + hold_sec)
                    triggered_any = True

            if triggered_any:
                with self.obs_lock:
                    merged = self._get_merged_obstacles_locked(time.time())
                    fused = self.detector.fuse_360_scene(merged)
                raw_objs = fused.pop('raw_objects', [])
                self.state_holder['scene_360'] = fused
                self._handle_360_feedback(raw_objs, fused)

            elapsed = time.time() - t0
            reflex_int = float(getattr(config, 'REFLEX_LOOP_INTERVAL_SEC', 0.22))
            time.sleep(max(0.05, reflex_int - elapsed))

    def _stream_composer_loop(self):
        """
        Luồng xuất ảnh độc lập cho TỪNG camera (480x320 sắc nét -> /video_feed/<cam>)
        và ảnh ghép 1+2 dự phòng cho /video_feed.
        """
        frame_count = 0
        fps_start_time = time.time()
        target_interval = 1.0 / float(max(1, getattr(config, 'STREAM_FPS', 4)))
        jpeg_quality = int(getattr(config, 'JPEG_QUALITY', 65))

        while self.running:
            t0 = time.time()
            frames_raw = self.camera_mgr.get_all_frames()
            with self.obs_lock:
                obs_snapshot = self._get_merged_obstacles_locked(t0)

            rendered = {}
            for d in self.active_cams:
                hud_img = self._render_pro_hud(frames_raw.get(d), d, obs_snapshot.get(d, []))
                rendered[d] = hud_img
                ret, jpg = cv2.imencode('.jpg', hud_img, [cv2.IMWRITE_JPEG_QUALITY, jpeg_quality])
                if ret:
                    self.state_holder['cam_jpegs'][d] = jpg.tobytes()

            # Tạo ảnh ghép dự phòng bố cục 1+2 (Cam Trước lớn ở trên, 2 Cam sau bên dưới)
            if len(self.active_cams) >= 3:
                top_cam = cv2.resize(rendered[self.active_cams[0]], (640, 320))
                b_left = cv2.resize(rendered[self.active_cams[1]], (320, 214))
                b_right = cv2.resize(rendered[self.active_cams[2]], (320, 214))
                comp = np.vstack([top_cam, np.hstack([b_left, b_right])])
            else:
                comp = rendered[self.active_cams[0]]
            self.state_holder['quad_frame'] = comp
            ret_q, jpg_q = cv2.imencode('.jpg', comp, [cv2.IMWRITE_JPEG_QUALITY, 65])
            if ret_q:
                self.state_holder['quad_jpeg'] = jpg_q.tobytes()

            frame_count += 1
            if frame_count >= 10:
                now = time.time()
                elapsed = now - fps_start_time
                if elapsed > 0:
                    self.state_holder['fps'] = frame_count / elapsed
                cpu_m = self.sys_monitor.get_cpu_metrics()
                if cpu_m['cpu_usage'] != '--':
                    self.state_holder['cpu_usage'] = cpu_m['cpu_usage']
                frame_count = 0
                fps_start_time = now

            elapsed_step = time.time() - t0
            time.sleep(max(0.025, target_interval - elapsed_step))

    def _start_web_server(self):
        def _run_server():
            app = web_server.create_app(
                camera_mgr=self.camera_mgr,
                haptic_ctrl=self.haptic,
                sos_mgr=self.sos,
                ai_detector=self.detector,
                state_holder=self.state_holder,
                system_monitor=self.sys_monitor,
                voice_alert=self.voice,
                context_mgr=self.context_mgr,
                gps_nav=self.gps_nav,
                email_alert=self.email_alert,
            )
            import logging as py_logging
            py_logging.getLogger('werkzeug').setLevel(py_logging.ERROR)
            logger.info(f"Command Center Dashboard & App chạy tại: http://{config.WEB_HOST}:{config.WEB_PORT} (App: /app)")
            app.run(host=config.WEB_HOST, port=config.WEB_PORT, debug=False, use_reloader=False, threaded=True)

        threading.Thread(target=_run_server, daemon=True).start()

    def _get_thermal_cooldown_sec(self) -> float:
        """Tự động giãn nhịp nhẹ nếu nhiệt độ CPU Pi 4 vượt ngưỡng để hoạt động ổn định, không treo/nóng máy"""
        try:
            with open("/sys/class/thermal/thermal_zone0/temp", "r") as f:
                temp_c = float(f.read().strip()) / 1000.0
            high_c = float(getattr(config, 'CPU_THERMAL_HIGH_C', 78.0))
            warn_c = float(getattr(config, 'CPU_THERMAL_WARN_C', 72.0))
            if temp_c >= high_c:
                return 0.50
            if temp_c >= warn_c:
                return 0.22
        except Exception:
            pass
        return 0.0

    def _main_ai_loop(self):
        """Vòng lặp suy luận AI 360° tốc độ cao (ưu tiên FRONT 2x, quét kín 3 camera)"""
        logger.info(f"Bắt đầu vòng lặp ADAS 360° trên {len(self.active_cams)} Camera ({', '.join(self.active_cams)})...")
        if len(self.active_cams) >= 3:
            schedule = [self.active_cams[0], self.active_cams[1], self.active_cams[0], self.active_cams[2]]
        elif len(self.active_cams) == 2:
            schedule = [self.active_cams[0], self.active_cams[1]]
        else:
            schedule = list(self.active_cams)
        sched_idx = 0

        while self.running:
            t_loop = time.perf_counter()

            for cam_dir in self.active_cams:
                if not self.camera_mgr.is_camera_connected(cam_dir):
                    with self.obs_lock:
                        self.latest_obstacles[cam_dir] = []

            active_mode = self.context_mgr.get_mode()

            # ==================================================================
            # CHẾ ĐỘ 3: NHẬN DIỆN TIỀN TỆ VIỆT NAM (1k - 500k, TẬP TRUNG CAM FRONT)
            # ==================================================================
            if active_mode == 'CURRENCY_VN':
                front_cam = self.active_cams[0]
                frame = self.camera_mgr.get_frame(front_cam) if self.camera_mgr.is_camera_connected(front_cam) else None
                if frame is not None:
                    cur_res = self.currency_detector.detect(frame)
                    self.state_holder['context']['currency'] = cur_res
                    if cur_res.get('should_speak') and cur_res.get('speech_vn') and not self.sos.is_sos_active:
                        ac = self.state_holder.get('alert_control', {})
                        if not ac.get('global_muted', False):
                            self.voice.speak(cur_res['speech_vn'], force=True, priority=1, risk_level='NORMAL')
                            if cur_res.get('confirmed'):
                                self.haptic.vibrate('FRONT', pattern='notice', duration=0.14)
                        self.state_holder['latest_log'] = (
                            f"[TIỀN TỆ VN | {cur_res.get('inference_ms', '--')}ms] {cur_res['display']} "
                            f"(conf={cur_res['confidence']}, màu={'OK' if cur_res['color_verified'] else '?'})"
                        )
                    target_dt = float(getattr(config, 'AI_LOOP_SLEEP_CURRENCY_SEC', 0.08))
                    spent = time.perf_counter() - t_loop
                    time.sleep(max(0.03, target_dt - spent) + self._get_thermal_cooldown_sec())
                else:
                    time.sleep(0.18)
                continue

            # ==================================================================
            # CHẾ ĐỘ 4: NHẬN DIỆN TÊN TRANG PHỤC + MÀU SẮC + HỌA TIẾT (CAM FRONT)
            # ==================================================================
            if active_mode == 'CLOTHING_COLOR':
                front_cam = self.active_cams[0]
                frame = self.camera_mgr.get_frame(front_cam) if self.camera_mgr.is_camera_connected(front_cam) else None
                if frame is not None:
                    # 1 lượt OIV7 duy nhất lấy đồng thời Trang phục + Khung người!
                    clothing_items, person_boxes = self.detector.detect_clothing_and_persons(frame)
                    if not clothing_items and not person_boxes:
                        _, p_obs = self.detector.detect_direction(front_cam, frame, context_mode='CLOTHING_COLOR')
                        person_boxes = [o.bbox for o in p_obs if o.class_name == 'person']
                    col_res = self.color_analyzer.analyze(frame, person_boxes=person_boxes, clothing_items=clothing_items)
                    self.state_holder['context']['color'] = col_res
                    if col_res.get('should_speak') and col_res.get('speech_vn') and not self.sos.is_sos_active:
                        ac = self.state_holder.get('alert_control', {})
                        if not ac.get('global_muted', False):
                            self.voice.speak_context_info(col_res['speech_vn'], category='COLOR', cooldown_sec=3.5, force=True)
                        self.state_holder['latest_log'] = f"[TRANG PHỤC & MÀU] {col_res['speech_vn']}"
                    target_dt = float(getattr(config, 'AI_LOOP_SLEEP_COLOR_SEC', 0.16))
                    spent = time.perf_counter() - t_loop
                    time.sleep(max(0.04, target_dt - spent) + self._get_thermal_cooldown_sec())
                else:
                    time.sleep(0.18)
                continue

            # ==================================================================
            # CHẾ ĐỘ 2: ĐỒ DÙNG HÀNG NGÀY TRONG NHÀ (COCO + OIV7 @320px, CAM FRONT)
            # ==================================================================
            if active_mode == 'INDOOR_DAILY':
                front_cam = self.active_cams[0]
                frame = self.camera_mgr.get_frame(front_cam) if self.camera_mgr.is_camera_connected(front_cam) else None
                if frame is not None:
                    _, obs_list = self.detector.detect_direction(front_cam, frame, context_mode='INDOOR_DAILY')
                    with self.obs_lock:
                        for d in self.active_cams:
                            self.latest_obstacles[d] = obs_list if d == front_cam else []
                        merged = self._get_merged_obstacles_locked(time.time())
                        fused = self.detector.fuse_360_scene(merged)
                    fused.pop('raw_objects', None)
                    self.state_holder['scene_360'] = fused

                    essentials = getattr(config, 'DAILY_ESSENTIAL_CLASSES', set())
                    skip_indoor = {'car', 'bus', 'truck', 'train', 'airplane', 'boat', 'traffic light', 'pothole', 'obstacle'}
                    found = [
                        o for o in obs_list
                        if (o.class_name in essentials) or (o.class_name not in skip_indoor and o.confidence >= 0.30)
                    ]
                    # Ưu tiên vật nằm gần TÂM HƯỚNG NHÌN của người dùng (gần 0°) & khoảng cách gần nhất!
                    def _indoor_rank(o):
                        ang_off = abs(((o.azimuth_deg + 180.0) % 360.0) - 180.0)
                        center_penalty = 0.0 if ang_off <= 18.0 else (ang_off / 45.0)
                        return (center_penalty + o.distance_m * 0.55 - o.confidence * 0.6)

                    found.sort(key=_indoor_rank)
                    self.state_holder['context']['indoor_items'] = [o.to_dict() for o in found[:10]]

                    if found and not self.sos.is_sos_active:
                        ac = self.state_holder.get('alert_control', {})
                        if not ac.get('global_muted', False):
                            top_item = found[0]
                            dist_txt = self.voice._format_distance_vn(top_item.distance_m)
                            msg = f"{top_item.vn_label} ở {top_item.sector_vn}, {dist_txt}."
                            self.voice.speak_context_info(msg, category=f"INDOOR_{top_item.class_name}", cooldown_sec=3.4)
                            self.state_holder['latest_log'] = f"[ĐỒ DÙNG] {top_item.vn_label} ({top_item.sector_vn}, {top_item.distance_m:.1f}m, {int(top_item.confidence*100)}%)"
                    target_dt = float(getattr(config, 'AI_LOOP_SLEEP_INDOOR_SEC', 0.14))
                    spent = time.perf_counter() - t_loop
                    time.sleep(max(0.04, target_dt - spent) + self._get_thermal_cooldown_sec())
                else:
                    time.sleep(0.18)
                continue

            # ==================================================================
            # CHẾ ĐỘ 1 (MẶC ĐỊNH): GIAO THÔNG 360° + LÒNG ĐƯỜNG, LÀN ĐƯỜNG & VẠCH KẺ ĐƯỜNG
            # ==================================================================
            # Ưu tiên nhảy ngay sang camera đang có chuyển động mạnh nhất (từ Tầng Phản Xạ < 180ms),
            # vẫn đảm bảo quét xoay vòng đều cả 3 camera khi bình thường!
            target_cam = None
            best_m = 0.0
            for c in self.active_cams:
                if self.camera_mgr.is_camera_connected(c):
                    ms = self.reflex.last_motion_score.get(c, 0.0)
                    if ms >= 13.0 and ms > best_m:
                        best_m = ms
                        target_cam = c

            if target_cam is None or (sched_idx % 3 == 0):
                for _ in range(len(schedule)):
                    cand = schedule[sched_idx % len(schedule)]
                    sched_idx += 1
                    if cand in self.active_cams and self.camera_mgr.is_camera_connected(cand):
                        target_cam = cand
                        break
            else:
                sched_idx += 1

            if target_cam is not None:
                frame = self.camera_mgr.get_frame(target_cam)
                _, obs_list = self.detector.detect_direction(target_cam, frame, context_mode='TRAFFIC_OUTDOOR')
                with self.obs_lock:
                    self.latest_obstacles[target_cam] = obs_list
                    merged = self._get_merged_obstacles_locked(time.time())
                    fused = self.detector.fuse_360_scene(merged)

                raw_objs = fused.pop('raw_objects', [])
                self.state_holder['scene_360'] = fused
                self._handle_360_feedback(raw_objs, fused)

                # Phân tích Lòng đường, Làn đường, Lề phải & Vạch kẻ sang đường trên Camera FRONT (< 12ms)
                # Truyền bounding box Người & Phương tiện để lọc trừ, tránh biến xe/người thành vạch làn giả!
                if target_cam == 'FRONT' and frame is not None and getattr(config, 'ENABLE_ROAD_ANALYZER', True):
                    obs_boxes = [o.bbox for o in obs_list if o.category in ('VEHICLE', 'HUMAN')]
                    road_res = self.road_analyzer.analyze(frame, obstacle_boxes=obs_boxes)
                    self.state_holder['context']['road'] = road_res
                    ac = self.state_holder.get('alert_control', {})
                    if not self.sos.is_sos_active and not ac.get('global_muted', False):
                        now_r = time.time()
                        if road_res.get('haptic_needed'):
                            if now_r - self._last_lane_haptic >= 2.2:
                                self.haptic.vibrate(road_res.get('haptic_dir', 'RIGHT'), pattern='warning', duration=0.35)
                                self._last_lane_haptic = now_r
                            self.voice.speak_context_info(road_res['alert_text'], category='LANE_DRIFT', cooldown_sec=3.2, force=False)
                            self.state_holder['latest_log'] = f"[LÒNG/LÀN ĐƯỜNG] {road_res['lane_alignment']['label_vn']}"
                        elif road_res.get('crosswalk', {}).get('detected') and road_res.get('alert_text'):
                            self.voice.speak_context_info(road_res['alert_text'], category='CROSSWALK', cooldown_sec=6.0)
                        elif road_res.get('pole', {}).get('detected') and not any(o.class_name == 'utility_pole' for o in obs_list):
                            pos_p = road_res['pole'].get('position_vn', 'phía trước')
                            self.voice.speak_context_info(f"Chú ý cột điện {pos_p}.", category='POLE', cooldown_sec=4.5)

                target_dt = float(getattr(config, 'AI_LOOP_SLEEP_TRAFFIC_SEC', 0.08))
                spent = time.perf_counter() - t_loop
                time.sleep(max(0.03, target_dt - spent) + self._get_thermal_cooldown_sec())
            else:
                time.sleep(0.25)

    def _handle_360_feedback(self, all_obs: list, scene_360: dict):
        """
        BỘ ĐIỀU PHỐI PHẢN HỒI ĐỒNG BỘ 100% VỚI KHUNG HÌNH 360°:
        - Nếu trên khung hình có BẤT KỲ vật thể NGUY HIỂM CAO -> Chắc chắn phát:
          Rung mạnh + 2 tiếng Còi Buzzer + Giọng nói khẩn cấp + Đẩy SSE lên App!
        - Nếu mức cao nhất là KHẢ NĂNG NGUY HIỂM -> Rung vừa + Giọng nói ngắn gọn (không kêu còi).
        - Nếu BÌNH THƯỜNG -> Im lặng tuyệt đối.
        """
        if not all_obs or self.sos.is_sos_active:
            return

        # Kiểm tra cấu hình Tắt thông báo từ App (Toàn cục / Riêng từng Camera / Tạm bỏ qua 30s)
        ac = self.state_holder.get('alert_control', {})
        if ac.get('global_muted', False):
            return

        now = time.time()
        muted_cams = set(ac.get('muted_cameras', []))
        snoozed = ac.get('snoozed_until', {})

        actionable = [
            o for o in all_obs
            if o.risk_level != 'NORMAL'
            and o.cam_source not in muted_cams
            and snoozed.get(o.cam_source, 0.0) <= now
        ]
        if not actionable:
            return

        top = actionable[0]
        spatial_dir = top.direction

        last_h = self._last_haptic_time.get(spatial_dir, 0.0)
        haptic_hi_cd = float(getattr(config, 'HAPTIC_COOLDOWN_HIGH_SEC', 1.5))
        haptic_pot_cd = float(getattr(config, 'HAPTIC_COOLDOWN_POTENTIAL_SEC', 2.8))
        buzzer_hi_cd = float(getattr(config, 'BUZZER_COOLDOWN_HIGH_SEC', 2.5))

        if top.risk_level == 'HIGH_DANGER':
            if now - last_h >= haptic_hi_cd:
                self.haptic.vibrate(spatial_dir, pattern="danger")
                self._last_haptic_time[spatial_dir] = now

            # Bíp 2 tiếng còi Buzzer rõ ràng theo ngưỡng giãn cách khi có NGUY HIỂM CAO trên khung hình
            if now - self._last_danger_buzz >= buzzer_hi_cd:
                self.haptic.buzz(duration=0.12, count=2)
                self._last_danger_buzz = now

            spd = f" ({top.approaching_speed_mps:+.1f} m/s)" if abs(top.approaching_speed_mps) >= 0.3 else ""
            mv_desc = "" if (not getattr(top, 'is_identified', True)) else f", {top.movement_vn}"
            self.state_holder['latest_log'] = (
                f"[NGUY HIỂM CAO | {int(top.azimuth_deg)}° {top.sector_vn}] "
                f"{top.vn_label} {top.distance_m:.1f}m{mv_desc}{spd} ({top.risk_score}/100)"
            )

            if now - self._last_high_danger_push >= buzzer_hi_cd:
                self._last_high_danger_push = now
                top_dict = top.to_dict()
                self.sos.publish_event("HIGH_DANGER", {
                    'object': top_dict,
                    'overall_risk_level': scene_360.get('overall_risk_level', 'HIGH_DANGER')
                })
                if self.email_alert is not None:
                    self.email_alert.send_high_danger_async(top_dict)

            self.voice.evaluate_and_alert(spatial_dir, [top])

        elif top.risk_level == 'POTENTIAL_DANGER':
            if now - last_h >= haptic_pot_cd:
                self.haptic.vibrate(spatial_dir, pattern="warning")
                self._last_haptic_time[spatial_dir] = now

            mv_desc = "" if (not getattr(top, 'is_identified', True)) else f", {top.movement_vn}"
            self.state_holder['latest_log'] = (
                f"[KHẢ NĂNG NGUY HIỂM | {int(top.azimuth_deg)}° {top.sector_vn}] "
                f"{top.vn_label} {top.distance_m:.1f}m{mv_desc} ({top.risk_score}/100)"
            )
            self.voice.evaluate_and_alert(spatial_dir, [top])

    def stop(self):
        logger.info("Đang dừng toàn bộ hệ thống Smart Helmet 360...")
        self.running = False
        self.camera_mgr.stop_all()
        self.voice.stop()
        self.sos.stop()
        self.sys_monitor.stop()
        self.haptic.cleanup()
        logger.info("Đã tắt an toàn.")


def main():
    system = SmartHelmetSystem()

    def sig_handler(sig, frame):
        logger.info("Nhận tín hiệu dừng từ người dùng.")
        system.stop()
        sys.exit(0)

    signal.signal(signal.SIGINT, sig_handler)
    signal.signal(signal.SIGTERM, sig_handler)

    try:
        system.start()
    except Exception as e:
        logger.error(f"Lỗi ngoại lệ trong chương trình: {e}", exc_info=True)
        system.stop()


if __name__ == '__main__':
    main()
