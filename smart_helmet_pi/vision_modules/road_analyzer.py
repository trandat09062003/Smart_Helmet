"""
SMART HELMET 360° - HỆ THỐNG PHÂN TÍCH LÒNG ĐƯỜNG, LÀN ĐƯỜNG & VẠCH KẺ ĐƯỜNG CHUYÊN NGHIỆP (< 12ms / Pi 4)
Kiến trúc thị giác đa tầng chuẩn ADAS cho người khiếm thị trên Camera FRONT:
  1. Obstacle Masking: Loại trừ bounding box Người & Phương tiện trước khi phân tích mặt đường để chống
     lỗi cạnh xe/người biến thành vạch làn đường hay bó vỉa giả.
  2. Tầng Lòng Đường (Roadway Drivable Surface Segmentation):
     - Phân tách vùng mặt đường đi được (nhựa / bê tông) dựa trên nhất quán sắc độ CIELAB (a*, b*) bền vững
       trước bóng râm + độ đồng nhất kết cấu (gradient) + liên thông từ vùng chân người dùng.
     - Trả về đa giác lòng đường (`polygon`), độ phủ lòng đường, biên trái/phải thực tế & khoảng trống phía trước.
  3. Tầng Làn Đường & Bó Vỉa (Lane Marking + Curb Dual-Cue Detector):
     - Kênh A (Vạch sơn trắng/vàng): Morphological White Top-Hat theo phương ngang trên kênh L + lọc vàng LAB/HSV,
       bắt tốt cả vạch liền & vạch đứt nét dưới bóng cây mà KHÔNG bị lỗi triệt tiêu độ tương phản 2 bên vạch!
     - Kênh B (Bó vỉa / Mép đường): Trích xuất biên mặt đường + cạnh chuyển tiếp sáng/màu/kết cấu.
     - Khớp đường thẳng trọng số 1D-RANSAC + Kiểm tra điểm tụ phối cảnh (Vanishing Point) + Làm mượt EMA + Coasting.
  4. Định hướng Bám Lề Phải (Lane & Roadway Alignment):
     - Hợp nhất vạch làn + mép lòng đường -> tính độ lệch ngang chuẩn hóa (`lateral_offset` ∈ [-1..+1]).
     - Phân loại rõ: ON_SIDEWALK / ON_RIGHT_EDGE (An toàn) | MID_ROAD (Giữa lòng đường) | DRIFTING_LEFT (Lệch trái).
  5. Vạch Kẻ Sang Đường (Multi-Band Perspective Zebra Crosswalk):
     - Quét 5 dải ngang theo phối cảnh bằng Top-Hat -> bắt chuẩn vạch ngựa vằn ngay cả khi nhìn hơi nghiêng/ngược sáng.
  6. Bổ trợ Cột Điện / Trụ Dọc (đã lọc trừ bounding box người & xe).
"""
import math
import time
from collections import deque
import cv2
import numpy as np


class _LineTracker:
    """Theo dõi & làm mượt đường biên trái/phải bằng EMA + Coasting chống nhấp nháy."""
    def __init__(self, alpha: float = 0.45, max_coast: int = 3):
        self.alpha = alpha
        self.max_coast = max_coast
        self.x_bot = None
        self.x_top = None
        self.line_type = "NONE"
        self.conf = 0.0
        self.missed = 0
        self.hits = 0

    def reset(self):
        self.x_bot = None
        self.x_top = None
        self.line_type = "NONE"
        self.conf = 0.0
        self.missed = 0
        self.hits = 0

    def update(self, measurement):
        if measurement is not None:
            xb, xt, conf, ltype = measurement
            if self.x_bot is None or self.missed >= self.max_coast:
                self.x_bot = xb
                self.x_top = xt
                self.conf = conf
                self.hits = 1
            else:
                # Lọc mượt EMA; nhảy nhanh hơn nếu phép đo rất tin cậy
                a = min(0.65, self.alpha + 0.15 * conf)
                self.x_bot = a * xb + (1.0 - a) * self.x_bot
                self.x_top = a * xt + (1.0 - a) * self.x_top
                self.conf = 0.6 * conf + 0.4 * self.conf
                self.hits = min(10, self.hits + 1)
            self.line_type = ltype
            self.missed = 0
        else:
            if self.x_bot is not None and self.missed < self.max_coast and self.hits >= 2:
                self.missed += 1
                self.conf *= 0.72
            else:
                self.reset()

    def is_valid(self) -> bool:
        return self.x_bot is not None and self.conf >= 0.25 and (self.hits >= 2 or self.conf >= 0.58)


class RoadAnalyzer:
    def __init__(self):
        self._cw_hist = deque(maxlen=4)
        self._drift_hist = deque(maxlen=4)
        self._safe_hist = deque(maxlen=3)
        self._pole_hist = deque(maxlen=3)

        self._left_tracker = _LineTracker(alpha=0.45, max_coast=3)
        self._right_tracker = _LineTracker(alpha=0.45, max_coast=3)
        self._road_offset_ema = None

        self._last_result = self._empty_result()

    def reset(self):
        self._cw_hist.clear()
        self._drift_hist.clear()
        self._safe_hist.clear()
        self._pole_hist.clear()
        self._left_tracker.reset()
        self._right_tracker.reset()
        self._road_offset_ema = None
        self._last_result = self._empty_result()

    def _empty_result(self) -> dict:
        return {
            "roadway": {
                "detected": False,
                "coverage_pct": 0.0,
                "free_ahead_pct": 0.0,
                "left_x_ratio": None,
                "right_x_ratio": None,
                "center_x_ratio": 0.5,
                "polygon": [],
                "state": "UNKNOWN",
                "label_vn": "Đang quét mặt đường",
                "confidence": 0.0,
            },
            "lane": {
                "detected": False,
                "left_detected": False,
                "right_detected": False,
                "left_line": None,
                "right_line": None,
                "left_type": "NONE",
                "right_type": "NONE",
                "vanishing_point": None,
                "width_ratio": None,
                "confidence": 0.0,
            },
            "crosswalk": {
                "detected": False,
                "confidence": 0.0,
                "stripes": 0,
                "position_vn": "",
                "bbox": None,
            },
            "curb": {
                "left": False,
                "right": False,
                "right_x_ratio": None,
                "left_x_ratio": None,
                "lines": [],
                "warning_vn": "",
            },
            "lane_alignment": {
                "state": "UNKNOWN",          # ON_SIDEWALK | ON_RIGHT_EDGE | MID_ROAD | DRIFTING_LEFT | UNKNOWN
                "label_vn": "Đang theo dõi lòng & làn đường",
                "lateral_offset": 0.0,       # -1.0 (trái) .. 0.0 (giữa) .. +1.0 (lề phải)
                "confidence": 0.0,
                "source": "NONE",
                "hugging_right": False,
                "drift_alert": False,
                "haptic_dir": "RIGHT",
                "alert_text": "",
            },
            "pole": {
                "detected": False,
                "bbox": None,
                "position_vn": "",
            },
            "summary_vn": "Đang quét mặt đường",
            "alert_text": "",
            "haptic_needed": False,
            "haptic_dir": "FRONT",
            "updated_at": round(time.time(), 2),
        }

    def _build_valid_mask(self, roi_h: int, roi_w: int, y_top: int, obstacle_boxes: list) -> np.ndarray:
        """Tạo mặt nạ loại trừ người/xe khỏi ROI mặt đường để tránh tạo vạch giả."""
        mask = np.full((roi_h, roi_w), 255, dtype=np.uint8)
        if not obstacle_boxes:
            return mask
        for box in obstacle_boxes:
            if box is None or len(box) < 4:
                continue
            x1, y1, x2, y2 = int(box[0]), int(box[1]), int(box[2]), int(box[3])
            ry1 = max(0, y1 - y_top)
            # Giữ lại 6% dưới cùng nơi bánh xe/chân chạm đường, chỉ che thân xe/người
            ry2 = min(roi_h, max(0, y2 - y_top - max(2, int((y2 - y1) * 0.06))))
            rx1 = max(0, x1)
            rx2 = min(roi_w, x2)
            if rx2 > rx1 and ry2 > ry1:
                mask[ry1:ry2, rx1:rx2] = 0
        return mask

    def analyze(self, frame: np.ndarray, obstacle_boxes: list = None) -> dict:
        if frame is None or frame.size == 0:
            return self._last_result

        h, w = frame.shape[:2]
        y_top = int(h * 0.44)
        y_bot = int(h * 0.98)
        roi = frame[y_top:y_bot, :]
        rh, rw = roi.shape[:2]
        if rh < 24 or rw < 40:
            return self._last_result

        valid_mask = self._build_valid_mask(rh, rw, y_top, obstacle_boxes or [])

        # Tiền tính các không gian màu dùng chung cho cả 3 tầng (tối ưu < 10ms trên Pi 4)
        roi_blur = cv2.GaussianBlur(roi, (5, 5), 0)
        lab = cv2.cvtColor(roi_blur, cv2.COLOR_BGR2LAB)
        hsv = cv2.cvtColor(roi_blur, cv2.COLOR_BGR2HSV)
        gray = cv2.cvtColor(roi_blur, cv2.COLOR_BGR2GRAY)

        # 1. Phân tách Lòng đường (Drivable Road Surface)
        roadway, road_mask = self._segment_roadway(lab, hsv, gray, valid_mask, y_top, w, h)

        # 2. Mặt nạ vạch sơn đường (Top-Hat đa kích thước trắng + vàng) cho Làn đường & Vạch sang đường
        lane_paint, cw_paint = self._extract_road_paint_mask(lab, hsv, valid_mask)

        # 3. Phát hiện Làn đường & Bó vỉa (Dual-Cue: Vạch sơn + Mép lòng đường/Bó vỉa)
        lane_info, curb_info = self._detect_lanes_and_curbs(
            gray, lab, lane_paint, road_mask, valid_mask, y_top, w, h
        )

        # 4. Đánh giá vị trí trên Lòng đường & Làn đường (Bám lề phải vs Giữa lòng đường vs Lệch trái)
        alignment = self._evaluate_alignment(lane_info, curb_info, roadway, w)

        # 5. Vạch kẻ sang đường phối cảnh đa dải
        crosswalk = self._detect_crosswalk(cw_paint, valid_mask, y_top, w, h)

        # 6. Cột điện / Trụ dọc (loại trừ người & phương tiện)
        pole = self._detect_vertical_pole(frame, obstacle_boxes or [])

        # Tổng hợp thông điệp & quyết định cảnh báo
        summary_parts = []
        alert_text = ""
        haptic_needed = False
        haptic_dir = "FRONT"

        if alignment["drift_alert"]:
            summary_parts.append(alignment["label_vn"])
            alert_text = alignment["alert_text"]
            haptic_needed = True
            haptic_dir = alignment["haptic_dir"]
        elif alignment["hugging_right"]:
            summary_parts.append(alignment["label_vn"])
        elif roadway["detected"]:
            summary_parts.append(roadway["label_vn"])

        if crosswalk["detected"]:
            summary_parts.append(f"Vạch sang đường ({crosswalk['position_vn']})")
            if not alert_text:
                alert_text = f"Phía trước {crosswalk['position_vn']} có vạch kẻ sang đường."

        if lane_info["detected"] and not alignment["drift_alert"] and not alignment["hugging_right"]:
            lane_desc = "Làn đường 2 bên" if (lane_info["left_detected"] and lane_info["right_detected"]) else (
                "Biên làn phải" if lane_info["right_detected"] else "Biên làn trái"
            )
            summary_parts.append(lane_desc)

        if pole["detected"]:
            summary_parts.append(f"Cột dọc ({pole['position_vn']})")

        res = {
            "roadway": roadway,
            "lane": lane_info,
            "crosswalk": crosswalk,
            "curb": curb_info,
            "lane_alignment": alignment,
            "pole": pole,
            "summary_vn": " | ".join(summary_parts) if summary_parts else "Mặt đường bình thường",
            "alert_text": alert_text,
            "haptic_needed": haptic_needed,
            "haptic_dir": haptic_dir,
            "updated_at": round(time.time(), 2),
        }
        self._last_result = res
        return res

    # ==========================================================================
    # TẦNG 1: PHÂN TÁCH LÒNG ĐƯỜNG (DRIVABLE ROADWAY SEGMENTATION)
    # ==========================================================================
    def _segment_roadway(self, lab: np.ndarray, hsv: np.ndarray, gray: np.ndarray,
                         valid_mask: np.ndarray, y_offset: int, full_w: int, full_h: int):
        rh, rw = gray.shape[:2]
        empty = {
            "detected": False,
            "coverage_pct": 0.0,
            "free_ahead_pct": 0.0,
            "left_x_ratio": None,
            "right_x_ratio": None,
            "center_x_ratio": 0.5,
            "polygon": [],
            "state": "UNKNOWN",
            "label_vn": "Chưa nhận diện rõ lòng đường",
            "confidence": 0.0,
        }

        # Hạt giống mặt đường ở vùng đáy-giữa (phía trước bước chân người dùng)
        sy1, sy2 = int(rh * 0.68), int(rh * 0.96)
        sx1, sx2 = int(rw * 0.24), int(rw * 0.76)
        seed_valid = valid_mask[sy1:sy2, sx1:sx2] > 0
        if np.count_nonzero(seed_valid) < 40:
            return empty, np.zeros((rh, rw), dtype=np.uint8)

        l_ch = lab[:, :, 0].astype(np.float32)
        a_ch = lab[:, :, 1].astype(np.float32)
        b_ch = lab[:, :, 2].astype(np.float32)
        s_ch = hsv[:, :, 1].astype(np.float32)

        seed_l = l_ch[sy1:sy2, sx1:sx2][seed_valid]
        seed_a = a_ch[sy1:sy2, sx1:sx2][seed_valid]
        seed_b = b_ch[sy1:sy2, sx1:sx2][seed_valid]
        seed_s = s_ch[sy1:sy2, sx1:sx2][seed_valid]

        med_l = float(np.median(seed_l))
        med_a = float(np.median(seed_a))
        med_b = float(np.median(seed_b))
        med_s = float(np.median(seed_s))

        # Mặt đường nhựa/bê tông/đất có độ bão hòa trung bình thấp-vừa; loại bỏ nền cỏ xanh rực hoặc màu chói
        is_bright_grass = (med_a < 114.0 and med_b > 136.0 and med_s > 65.0)
        if med_s > 115.0 or is_bright_grass:
            return empty, np.zeros((rh, rw), dtype=np.uint8)

        # Bản đồ kết cấu (Sobel magnitude) để loại trừ bụi cây / tường gạch rối
        gx = cv2.Sobel(gray, cv2.CV_32F, 1, 0, ksize=3)
        gy = cv2.Sobel(gray, cv2.CV_32F, 0, 1, ksize=3)
        grad = cv2.magnitude(gx, gy)
        grad_smooth = cv2.blur(grad, (7, 7))
        seed_grad = float(np.median(grad_smooth[sy1:sy2, sx1:sx2][seed_valid]))

        # Khoảng cách sắc độ CIELAB (bền vững khi mặt đường có bóng cây / nắng xen kẽ!)
        d_ab = np.hypot(a_ch - med_a, b_ch - med_b)
        d_l = np.abs(l_ch - med_l)

        iqr_ab = max(5.5, min(14.0, float(np.percentile(d_ab[sy1:sy2, sx1:sx2][seed_valid], 75)) * 2.2))
        iqr_l = max(24.0, min(58.0, float(np.percentile(d_l[sy1:sy2, sx1:sx2][seed_valid], 75)) * 2.6))
        grad_thr = max(32.0, min(85.0, seed_grad * 2.5 + 22.0))

        # Điểm ảnh thuộc mặt đường:
        #   - Khớp sắc độ (a*, b*) + độ sáng trong ngưỡng mở rộng (chịu bóng râm)
        #   - HOẶC nằm trên mặt đường có sắc độ trung tính rất gần hạt giống (chịu nắng gắt / bóng râm sâu)
        road_bool = (
            (valid_mask > 0)
            & (s_ch <= max(95.0, med_s + 45.0))
            & (grad_smooth <= grad_thr)
            & (
                ((d_ab <= iqr_ab) & (d_l <= iqr_l))
                | ((d_ab <= max(7.0, iqr_ab * 0.72)) & (d_l <= min(78.0, iqr_l * 1.45)))
            )
        )
        road_mask = (road_bool.astype(np.uint8)) * 255

        k_close = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (9, 7))
        k_open = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5))
        road_mask = cv2.morphologyEx(road_mask, cv2.MORPH_CLOSE, k_close)
        road_mask = cv2.morphologyEx(road_mask, cv2.MORPH_OPEN, k_open)

        # Chỉ giữ thành phần liên thông lớn nhất chạm vào vùng đáy (ngay trước chân người dùng)
        num_labels, labels, stats, _ = cv2.connectedComponentsWithStats(road_mask, connectivity=8)
        best_lbl = -1
        best_area = 0
        bottom_strip = labels[int(rh * 0.78):, :]
        for lbl in range(1, num_labels):
            area = int(stats[lbl, cv2.CC_STAT_AREA])
            if area < int(rh * rw * 0.08):
                continue
            if np.any(bottom_strip == lbl) and area > best_area:
                best_area = area
                best_lbl = lbl

        if best_lbl < 0:
            return empty, np.zeros((rh, rw), dtype=np.uint8)

        clean_mask = ((labels == best_lbl).astype(np.uint8)) * 255
        coverage_pct = round((float(best_area) / float(rh * rw)) * 100.0, 1)

        # Hành lang phía trước chính diện (35%..65% chiều ngang)
        ahead_roi = clean_mask[int(rh * 0.25):, int(rw * 0.34):int(rw * 0.66)]
        free_ahead_pct = round((float(np.count_nonzero(ahead_roi)) / max(1.0, float(ahead_roi.size))) * 100.0, 1)

        # Trích xuất đa giác lòng đường theo 7 lát ngang từ đáy lên đỉnh
        left_pts = []
        right_pts = []
        bot_l_ratios = []
        bot_r_ratios = []
        for frac in (0.94, 0.82, 0.70, 0.56, 0.42, 0.28, 0.14):
            yy = int(rh * frac)
            xs = np.where(clean_mask[yy, :] > 0)[0]
            if xs.size >= max(10, int(rw * 0.12)):
                lx, rx = int(xs[0]), int(xs[-1])
                left_pts.append((lx, yy + y_offset))
                right_pts.append((rx, yy + y_offset))
                if frac >= 0.70:
                    bot_l_ratios.append(lx / float(rw))
                    bot_r_ratios.append(rx / float(rw))

        polygon = left_pts + list(reversed(right_pts)) if len(left_pts) >= 2 else []
        l_ratio = round(float(np.median(bot_l_ratios)), 3) if bot_l_ratios else None
        r_ratio = round(float(np.median(bot_r_ratios)), 3) if bot_r_ratios else None
        c_ratio = round(0.5 * (l_ratio + r_ratio), 3) if (l_ratio is not None and r_ratio is not None) else 0.5

        conf = min(0.95, round(0.35 + min(0.45, coverage_pct / 110.0) + (0.15 if len(left_pts) >= 4 else 0.0), 2))
        if free_ahead_pct >= 55.0:
            state = "CLEAR_ROAD"
            label_vn = f"Lòng đường thông thoáng ({int(round(free_ahead_pct))}%)"
        elif free_ahead_pct >= 28.0:
            state = "PARTIAL_ROAD"
            label_vn = f"Lòng đường hẹp phía trước ({int(round(free_ahead_pct))}%)"
        else:
            state = "BLOCKED_ROAD"
            label_vn = "Mặt đường phía trước bị chắn / kết thúc"

        return {
            "detected": bool(coverage_pct >= 12.0),
            "coverage_pct": coverage_pct,
            "free_ahead_pct": free_ahead_pct,
            "left_x_ratio": l_ratio,
            "right_x_ratio": r_ratio,
            "center_x_ratio": c_ratio,
            "polygon": polygon,
            "state": state,
            "label_vn": label_vn,
            "confidence": conf,
        }, clean_mask

    # ==========================================================================
    # TẦNG 2: TRÍCH XUẤT VẠCH SƠN ĐƯỜNG (TOP-HAT ĐA KÍCH THƯỚC — BỀN BÓNG RÂM)
    # ==========================================================================
    def _extract_road_paint_mask(self, lab: np.ndarray, hsv: np.ndarray, valid_mask: np.ndarray):
        """
        Trả về 2 mặt nạ vạch sơn bền bóng râm:
          1. `lane_paint`: Top-Hat hẹp (17x3) chuyên bắt vạch kẻ làn đường mảnh (2..16px) ngay cả khi 2 bên cùng nhựa.
          2. `cw_paint`  : Top-Hat rộng (45x3) + tương phản cục bộ chuyên bắt dải vạch sang đường bản lớn (6..44px).
        """
        l_ch = lab[:, :, 0]
        b_ch = lab[:, :, 2]
        h_ch = hsv[:, :, 0]
        s_ch = hsv[:, :, 1]
        v_ch = hsv[:, :, 2]

        valid_bool = valid_mask > 0
        if np.count_nonzero(valid_bool) < 40:
            z = np.zeros_like(l_ch)
            return z, z

        med_l = float(np.median(l_ch[valid_bool]))

        # Kênh 1: Top-Hat hẹp cho vạch làn đường (2..16px)
        k_narrow = cv2.getStructuringElement(cv2.MORPH_RECT, (17, 3))
        th_narrow = cv2.morphologyEx(l_ch, cv2.MORPH_TOPHAT, k_narrow)
        th_thr = max(14.0, min(42.0, float(np.percentile(th_narrow[valid_bool], 90)) * 1.15 + 6.0))

        white_lane = valid_bool & (th_narrow >= th_thr) & (l_ch >= max(105.0, med_l + 16.0)) & (s_ch <= 92)
        yellow_mask = (
            valid_bool
            & (h_ch >= 12) & (h_ch <= 38)
            & (s_ch >= 58)
            & (v_ch >= 85)
            & (b_ch >= 138)
            & ((th_narrow >= 8) | (l_ch >= max(95.0, med_l + 6.0)))
        )

        # Kênh 2: Top-Hat rộng + sáng nổi bật cục bộ cho vạch ngựa vằn bản lớn (6..44px)
        k_wide = cv2.getStructuringElement(cv2.MORPH_RECT, (47, 3))
        th_wide = cv2.morphologyEx(l_ch, cv2.MORPH_TOPHAT, k_wide)
        white_cw = (
            valid_bool
            & (s_ch <= 88)
            & (
                ((th_wide >= 22.0) & (l_ch >= max(115.0, med_l + 22.0)))
                | (l_ch >= max(150.0, min(225.0, med_l + 44.0)))
            )
        )

        k_clean = cv2.getStructuringElement(cv2.MORPH_RECT, (3, 3))
        lane_paint = ((white_lane | yellow_mask).astype(np.uint8)) * 255
        lane_paint = cv2.morphologyEx(lane_paint, cv2.MORPH_OPEN, k_clean)
        lane_paint = cv2.morphologyEx(lane_paint, cv2.MORPH_CLOSE, k_clean)

        cw_paint = ((white_cw | yellow_mask).astype(np.uint8)) * 255
        cw_paint = cv2.morphologyEx(cw_paint, cv2.MORPH_OPEN, k_clean)
        cw_paint = cv2.morphologyEx(cw_paint, cv2.MORPH_CLOSE, k_clean)
        return lane_paint, cw_paint

    # ==========================================================================
    # TẦNG 3: PHÁT HIỆN LÀN ĐƯỜNG & BÓ VỈA (DUAL-CUE + 1D-RANSAC + VANISHING POINT)
    # ==========================================================================
    def _collect_line_candidates(self, edge_img: np.ndarray, cue_weight: float, cue_type: str,
                                 gray: np.ndarray, lab: np.ndarray, rh: int, rw: int,
                                 check_step_contrast: bool = False):
        """Chạy HoughLinesP & gom ứng viên biên trái / phải."""
        left_cands = []
        right_cands = []

        min_len = max(14, int(min(rw, rh) * 0.14))
        lines = cv2.HoughLinesP(
            edge_img,
            rho=1,
            theta=np.pi / 180.0,
            threshold=14 if cue_type == "MARKING" else 18,
            minLineLength=min_len,
            maxLineGap=18,
        )
        if lines is None:
            return left_cands, right_cands

        for ln in lines[:, 0]:
            x1, y1, x2, y2 = int(ln[0]), int(ln[1]), int(ln[2]), int(ln[3])
            if y1 < y2:
                x1, y1, x2, y2 = x2, y2, x1, y1
            dx = x2 - x1
            dy = y1 - y2  # > 0 hướng từ đáy lên trên
            if dy < 10:
                continue

            length = math.hypot(dx, dy)
            angle_deg = math.degrees(math.atan2(dy, dx))  # 0..180

            contrast_bonus = 1.0
            if check_step_contrast:
                mx = int((x1 + x2) * 0.5)
                my = int((y1 + y2) * 0.5)
                off = 9
                if mx - off < 1 or mx + off >= rw - 1 or my < 2 or my >= rh - 2:
                    continue
                l_l = float(np.mean(gray[my - 2:my + 3, mx - off:mx - 2]))
                r_l = float(np.mean(gray[my - 2:my + 3, mx + 2:mx + off]))
                l_ab = np.mean(lab[my - 2:my + 3, mx - off:mx - 2, 1:3].astype(np.float32), axis=(0, 1))
                r_ab = np.mean(lab[my - 2:my + 3, mx + 2:mx + off, 1:3].astype(np.float32), axis=(0, 1))
                c_diff = abs(l_l - r_l) + 1.8 * float(np.hypot(l_ab[0] - r_ab[0], l_ab[1] - r_ab[1]))
                if c_diff < 12.0:
                    continue
                contrast_bonus = 1.0 + min(1.2, c_diff / 45.0)

            # Chiếu đoạn thẳng về chân ROI (y = rh) và đỉnh ROI (y = 0)
            slope_x = dx / float(dy)
            x_bot = x1 - slope_x * (rh - y1)
            x_top = x1 + slope_x * y1
            x_bot_r = x_bot / float(rw)
            x_top_r = x_top / float(rw)

            # Trọng số ưu tiên đoạn dài, nằm gần nửa dưới (gần người dùng) và tín hiệu rõ
            pos_bonus = 0.8 + 0.4 * (y1 / float(rh))
            weight = length * cue_weight * contrast_bonus * pos_bonus

            if 16.0 <= angle_deg <= 78.0 and -0.45 <= x_bot_r <= 0.72 and -0.15 <= x_top_r <= 0.90:
                left_cands.append((weight, x_bot_r, x_top_r, cue_type))
            elif 102.0 <= angle_deg <= 164.0 and 0.28 <= x_bot_r <= 1.45 and 0.10 <= x_top_r <= 1.15:
                right_cands.append((weight, x_bot_r, x_top_r, cue_type))

        return left_cands, right_cands

    def _fit_robust_line(self, cands: list):
        """Khớp đường biên bền vững (1D-RANSAC theo trọng số trên x_bot & x_top)."""
        if not cands:
            return None

        # Tìm ứng viên hạt nhân tốt nhất theo tổng trọng số các láng giềng trong cửa sổ ±0.14w
        best_inliers = []
        best_wsum = 0.0
        for i, (_, xb_i, xt_i, _) in enumerate(cands):
            inliers = []
            wsum = 0.0
            for c in cands:
                if abs(c[1] - xb_i) <= 0.15 and abs(c[2] - xt_i) <= 0.18:
                    inliers.append(c)
                    wsum += c[0]
            if wsum > best_wsum:
                best_wsum = wsum
                best_inliers = inliers

        if not best_inliers or best_wsum < 22.0:
            return None

        tot_w = sum(c[0] for c in best_inliers)
        xb = sum(c[0] * c[1] for c in best_inliers) / tot_w
        xt = sum(c[0] * c[2] for c in best_inliers) / tot_w

        # Xác định loại nguồn chủ đạo (MARKING > CURB > ROAD_EDGE)
        marking_w = sum(c[0] for c in best_inliers if c[3] == "MARKING")
        curb_w = sum(c[0] for c in best_inliers if c[3] == "CURB")
        if marking_w >= tot_w * 0.35:
            ltype = "MARKING"
        elif curb_w >= tot_w * 0.35:
            ltype = "CURB"
        else:
            ltype = "ROAD_EDGE"

        conf = min(0.96, round(0.30 + min(0.55, tot_w / 140.0) + (0.12 if ltype == "MARKING" else 0.0), 2))
        return (xb, xt, conf, ltype)

    def _detect_lanes_and_curbs(self, gray: np.ndarray, lab: np.ndarray, paint_mask: np.ndarray,
                                road_mask: np.ndarray, valid_mask: np.ndarray,
                                y_offset: int, full_w: int, full_h: int):
        rh, rw = gray.shape[:2]

        # 1) Kênh A: Vạch kẻ sơn trắng/vàng (ưu tiên cao nhất — không bị contrast=0!)
        paint_edges = cv2.Canny(paint_mask, 40, 120)
        # Dùng cả skeleton/edge lẫn bản thân paint_mask mảnh cho Hough
        paint_for_hough = cv2.bitwise_or(paint_edges, cv2.erode(paint_mask, np.ones((2, 2), np.uint8)))
        l_mark, r_mark = self._collect_line_candidates(
            paint_for_hough, cue_weight=1.65, cue_type="MARKING",
            gray=gray, lab=lab, rh=rh, rw=rw, check_step_contrast=False
        )

        # 2) Kênh B: Biên mặt đường đi được (bó vỉa / mép nhựa vs vỉa hè/cỏ)
        l_road, r_road = [], []
        if np.count_nonzero(road_mask) > int(rh * rw * 0.10):
            road_edges = cv2.Canny(road_mask, 50, 150)
            road_edges = cv2.bitwise_and(road_edges, valid_mask)
            l_road, r_road = self._collect_line_candidates(
                road_edges, cue_weight=1.15, cue_type="ROAD_EDGE",
                gray=gray, lab=lab, rh=rh, rw=rw, check_step_contrast=False
            )

        # 3) Kênh C: Cạnh tương phản mạnh (bó vỉa bê tông / rãnh thoát nước)
        edges = cv2.Canny(gray, 38, 115)
        edges = cv2.bitwise_and(edges, valid_mask)
        l_curb, r_curb = self._collect_line_candidates(
            edges, cue_weight=1.0, cue_type="CURB",
            gray=gray, lab=lab, rh=rh, rw=rw, check_step_contrast=True
        )

        left_meas = self._fit_robust_line(l_mark + l_road + l_curb)
        right_meas = self._fit_robust_line(r_mark + r_road + r_curb)

        # Kiểm tra hình học điểm tụ phối cảnh (Vanishing Point) nếu có cả 2 biên
        vp = None
        if left_meas is not None and right_meas is not None:
            l_xb, l_xt, l_conf, _ = left_meas
            r_xb, r_xt, r_conf, _ = right_meas
            width_bot = r_xb - l_xb
            width_top = r_xt - l_xt
            # 2 đường làn phải hẹp dần về phía chân trời và có bề rộng hợp lý ở đáy
            denom = (r_xb - l_xb) - (r_xt - l_xt)
            valid_geom = (0.20 <= width_bot <= 1.55) and (width_top < width_bot - 0.04) and (abs(denom) > 1e-4)
            if valid_geom:
                t_vp = (r_xb - l_xb) / denom  # tỉ lệ tính từ đáy lên đỉnh ROI (t=1 là y_offset)
                vp_y = y_offset + rh * (1.0 - t_vp)
                vp_x = (l_xb + t_vp * (l_xt - l_xb)) * full_w
                if (-0.15 * full_h <= vp_y <= 0.72 * full_h) and (-0.15 * full_w <= vp_x <= 1.15 * full_w):
                    vp = (int(round(vp_x)), int(round(vp_y)))
                else:
                    valid_geom = False

            if not valid_geom:
                # Giữ biên có độ tin cậy cao hơn
                if l_conf >= r_conf:
                    right_meas = None
                else:
                    left_meas = None

        self._left_tracker.update(left_meas)
        self._right_tracker.update(right_meas)

        left_ok = self._left_tracker.is_valid()
        right_ok = self._right_tracker.is_valid()

        out_lines = []
        left_pts = None
        right_pts = None
        left_x_ratio = None
        right_x_ratio = None

        if left_ok:
            left_x_ratio = round(float(self._left_tracker.x_bot), 3)
            x1 = int(round(self._left_tracker.x_bot * full_w))
            x2 = int(round(self._left_tracker.x_top * full_w))
            left_pts = (x1, y_offset + rh, x2, y_offset)
            out_lines.append({"side": "LEFT", "pts": left_pts, "type": self._left_tracker.line_type})

        if right_ok:
            right_x_ratio = round(float(self._right_tracker.x_bot), 3)
            x1 = int(round(self._right_tracker.x_bot * full_w))
            x2 = int(round(self._right_tracker.x_top * full_w))
            right_pts = (x1, y_offset + rh, x2, y_offset)
            out_lines.append({"side": "RIGHT", "pts": right_pts, "type": self._right_tracker.line_type})

        # Tính lại điểm tụ từ đường đã làm mượt nếu cả 2 đều hợp lệ
        if left_ok and right_ok and vp is None:
            l_xb, l_xt = self._left_tracker.x_bot, self._left_tracker.x_top
            r_xb, r_xt = self._right_tracker.x_bot, self._right_tracker.x_top
            denom = (r_xb - l_xb) - (r_xt - l_xt)
            if abs(denom) > 1e-4:
                t_vp = (r_xb - l_xb) / denom
                vp_x = int(round((l_xb + t_vp * (l_xt - l_xb)) * full_w))
                vp_y = int(round(y_offset + rh * (1.0 - t_vp)))
                if -0.15 * full_h <= vp_y <= 0.72 * full_h:
                    vp = (vp_x, vp_y)

        width_ratio = round(right_x_ratio - left_x_ratio, 3) if (left_ok and right_ok) else None
        lane_conf = round(max(
            self._left_tracker.conf if left_ok else 0.0,
            self._right_tracker.conf if right_ok else 0.0
        ), 2)

        warn = ""
        if left_ok and right_ok:
            warn = "Phát hiện 2 biên làn đường"
        elif right_ok:
            warn = "Phát hiện lề / vạch làn bên phải"
        elif left_ok:
            warn = "Phát hiện lề / vạch làn bên trái"

        lane_info = {
            "detected": bool(left_ok or right_ok),
            "left_detected": bool(left_ok),
            "right_detected": bool(right_ok),
            "left_line": left_pts,
            "right_line": right_pts,
            "left_type": self._left_tracker.line_type if left_ok else "NONE",
            "right_type": self._right_tracker.line_type if right_ok else "NONE",
            "vanishing_point": vp,
            "width_ratio": width_ratio,
            "confidence": lane_conf,
        }
        curb_info = {
            "left": bool(left_ok),
            "right": bool(right_ok),
            "left_x_ratio": left_x_ratio,
            "right_x_ratio": right_x_ratio,
            "lines": out_lines,
            "warning_vn": warn,
        }
        return lane_info, curb_info

    # ==========================================================================
    # TẦNG 4: ĐÁNH GIÁ VỊ TRÍ LÒNG ĐƯỜNG & LÀN ĐƯỜNG (BÁM LỀ PHẢI AN TOÀN)
    # ==========================================================================
    def _evaluate_alignment(self, lane_info: dict, curb: dict, roadway: dict, full_w: int) -> dict:
        """
        Hợp nhất vạch làn/bó vỉa + biên lòng đường để xác định vị trí ngang:
          - `lateral_offset` ∈ [-1.0, +1.0]:
              +1.0 = sát mép lề phải (An toàn)
               0.0 = chính giữa lòng đường (Nguy hiểm)
              -1.0 = lệch sang mép trái đường (Rất nguy hiểm)
        """
        lx = curb.get("left_x_ratio")
        rx = curb.get("right_x_ratio")
        has_l = curb.get("left", False) and lx is not None
        has_r = curb.get("right", False) and rx is not None
        source = "LANE_LINE"
        conf = lane_info.get("confidence", 0.0)

        # Nếu chưa có vạch làn nhưng nhận diện rõ lòng đường -> dùng biên lòng đường dự phòng
        if not has_l and not has_r and roadway.get("detected") and roadway.get("confidence", 0.0) >= 0.48:
            rl = roadway.get("left_x_ratio")
            rr = roadway.get("right_x_ratio")
            if rl is not None and rr is not None and (rr - rl) >= 0.30:
                lx, rx = rl, rr
                has_l = (rl > 0.03)
                has_r = (rr < 0.97)
                source = "ROADWAY_SEG"
                conf = roadway["confidence"]

        raw_state = "UNKNOWN"
        label_vn = "Đang theo dõi lòng & làn đường"
        hugging_right = False
        raw_drift = False
        alert_text = ""
        offset = 0.0

        if has_l and has_r:
            road_center = 0.5 * (lx + rx)
            road_width = max(0.25, rx - lx)
            half_w = road_width * 0.5
            # Khi người dùng đi sang PHẢI -> đường dịch sang TRÁI ảnh -> road_center < 0.5 -> offset > 0
            offset = max(-1.0, min(1.0, (0.5 - road_center) / half_w))

            if self._road_offset_ema is None:
                self._road_offset_ema = offset
            else:
                self._road_offset_ema = 0.5 * offset + 0.5 * self._road_offset_ema
            offset = self._road_offset_ema

            if offset <= -0.22:
                raw_state = "DRIFTING_LEFT"
                raw_drift = True
                label_vn = "Lệch sang trái lòng đường!"
                alert_text = "Chú ý, bạn đang lệch sang trái lòng đường, hãy di chuyển sang lề phải!"
            elif -0.22 < offset < 0.24 and road_width >= 0.48:
                raw_state = "MID_ROAD"
                raw_drift = True
                label_vn = "Đang đi giữa lòng đường!"
                alert_text = "Cảnh báo, bạn đang đi giữa lòng đường, hãy bám sát lề phải!"
            else:
                raw_state = "ON_RIGHT_EDGE"
                hugging_right = True
                label_vn = "Bám sát lề phải (An toàn)"

        elif has_r:
            # Chỉ thấy biên phải: rx càng nhỏ (0.45..0.88) nghĩa là người dùng đang đi sát lề phải
            if rx < 0.42:
                offset = 0.90
                raw_state = "ON_SIDEWALK"
                hugging_right = True
                label_vn = "Đang sát lề / vỉa hè phải (An toàn)"
            elif rx <= 0.95:
                offset = max(0.25, min(0.85, (1.0 - rx) * 1.4))
                raw_state = "ON_RIGHT_EDGE"
                hugging_right = True
                label_vn = "Bám sát lề phải (An toàn)"
            else:
                offset = -0.35
                raw_state = "DRIFTING_LEFT"
                raw_drift = True
                label_vn = "Đang rời xa lề phải ra lòng đường!"
                alert_text = "Chú ý, bạn đang rời xa lề phải, hãy dịch sang phải!"

        elif has_l:
            # Chỉ thấy biên trái sát gần người dùng (lx >= 0.14) -> đang đi bên trái đường!
            if lx >= 0.14:
                offset = -0.60
                raw_state = "DRIFTING_LEFT"
                raw_drift = True
                label_vn = "Đang sát mép trái lòng đường!"
                alert_text = "Cảnh báo, bạn đang lệch sát bên trái đường, hãy di chuyển về lề phải!"
            else:
                offset = -0.15
                raw_state = "UNKNOWN"

        self._drift_hist.append(1 if raw_drift else 0)
        self._safe_hist.append(1 if hugging_right else 0)
        drift_alert = (sum(self._drift_hist) >= 2) and raw_drift
        safe_confirmed = (sum(self._safe_hist) >= 1) and hugging_right and not drift_alert

        final_state = raw_state if (drift_alert or safe_confirmed) else "UNKNOWN"
        final_label = label_vn if (drift_alert or safe_confirmed) else "Đang theo dõi lòng & làn đường"

        return {
            "state": final_state,
            "label_vn": final_label,
            "lateral_offset": round(float(offset), 2),
            "confidence": round(float(conf), 2),
            "source": source if (drift_alert or safe_confirmed) else "NONE",
            "hugging_right": bool(safe_confirmed),
            "drift_alert": bool(drift_alert),
            "haptic_dir": "RIGHT",
            "alert_text": alert_text if drift_alert else "",
        }

    # ==========================================================================
    # TẦNG 5: VẠCH KẺ SANG ĐƯỜNG PHỐI CẢNH ĐA DẢI (ZEBRA CROSSWALK)
    # ==========================================================================
    def _detect_crosswalk(self, paint_mask: np.ndarray, valid_mask: np.ndarray,
                          y_offset: int, full_w: int, full_h: int) -> dict:
        rh, rw = paint_mask.shape[:2]
        bands = [(0.12, 0.30), (0.28, 0.48), (0.44, 0.64), (0.60, 0.80), (0.74, 0.94)]

        matched_bands = 0
        best_stripes = 0
        box_x1, box_x2 = rw, 0
        box_y1, box_y2 = rh, 0

        for f1, f2 in bands:
            by1, by2 = int(rh * f1), int(rh * f2)
            strip = paint_mask[by1:by2, :]
            if strip.size == 0:
                continue
            ratio = float(np.count_nonzero(strip)) / float(strip.size)
            if not (0.04 <= ratio <= 0.62):
                continue

            col_density = np.mean(strip > 0, axis=0)
            active = col_density >= 0.25

            runs = []
            in_run = False
            s_x = 0
            min_sw = max(3, int(rw * 0.018))
            max_sw = int(rw * 0.22)
            for x in range(rw):
                if active[x] and not in_run:
                    in_run = True
                    s_x = x
                elif not active[x] and in_run:
                    in_run = False
                    if min_sw <= (x - s_x) <= max_sw:
                        runs.append((s_x, x))
            if in_run and min_sw <= (rw - s_x) <= max_sw:
                runs.append((s_x, rw))

            if len(runs) >= 3:
                widths = [r[1] - r[0] for r in runs]
                gaps = [runs[i + 1][0] - runs[i][1] for i in range(len(runs) - 1)]
                valid_gaps = [g for g in gaps if max(2, int(rw * 0.015)) <= g <= int(rw * 0.22)]
                w_std_ratio = float(np.std(widths)) / max(1.0, float(np.mean(widths)))
                if len(valid_gaps) >= 2 and w_std_ratio <= 0.65:
                    matched_bands += 1
                    best_stripes = max(best_stripes, len(runs))
                    box_x1 = min(box_x1, runs[0][0])
                    box_x2 = max(box_x2, runs[-1][1])
                    box_y1 = min(box_y1, by1)
                    box_y2 = max(box_y2, by2)

        raw_detected = (matched_bands >= 2) or (matched_bands == 1 and best_stripes >= 4)
        best_bbox = None
        pos_vn = ""
        conf = 0.0
        if raw_detected and box_x2 > box_x1 and box_y2 > box_y1:
            best_bbox = (
                max(0, int(box_x1)),
                max(0, int(y_offset + box_y1)),
                min(full_w - 1, int(box_x2)),
                min(full_h - 1, int(y_offset + box_y2)),
            )
            cx = (best_bbox[0] + best_bbox[2]) * 0.5 / float(full_w)
            pos_vn = "bên trái" if cx < 0.36 else ("bên phải" if cx > 0.64 else "chính diện")
            conf = min(0.95, round(0.50 + 0.08 * best_stripes + 0.06 * matched_bands, 2))

        self._cw_hist.append(1 if raw_detected else 0)
        stable = sum(self._cw_hist) >= 2 and raw_detected
        return {
            "detected": bool(stable),
            "confidence": conf if stable else 0.0,
            "stripes": best_stripes if stable else 0,
            "position_vn": pos_vn if stable else "",
            "bbox": best_bbox if stable else None,
        }

    # ==========================================================================
    # TẦNG 6: CỘT ĐIỆN / TRỤ DỌC (LOẠI TRỪ NGƯỜI & PHƯƠNG TIỆN)
    # ==========================================================================
    def _detect_vertical_pole(self, frame: np.ndarray, obstacle_boxes: list) -> dict:
        h, w = frame.shape[:2]
        x_l = int(w * 0.24)
        x_r = int(w * 0.76)
        y_t = int(h * 0.05)
        y_b = int(h * 0.92)
        roi = frame[y_t:y_b, x_l:x_r]
        rh, rw = roi.shape[:2]
        if rh < 40 or rw < 40:
            self._pole_hist.append(0)
            return {"detected": False, "bbox": None, "position_vn": ""}

        gray = cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY)
        gx = cv2.Sobel(gray, cv2.CV_32F, 1, 0, ksize=3)
        abs_gx = np.abs(gx)
        col_energy = np.mean(abs_gx, axis=0)
        strong_edge = abs_gx > max(28.0, float(np.percentile(abs_gx, 88)))
        vert_continuity = np.mean(strong_edge, axis=0)

        edge_cols = np.where((vert_continuity >= 0.55) & (col_energy >= 24.0))[0]
        raw_box = None
        if edge_cols.size >= 2:
            clusters = []
            c_start = edge_cols[0]
            prev = edge_cols[0]
            for c in edge_cols[1:]:
                if c - prev > 4:
                    clusters.append(int((c_start + prev) * 0.5))
                    c_start = c
                prev = c
            clusters.append(int((c_start + prev) * 0.5))

            min_pw = max(8, int(w * 0.04))
            max_pw = int(w * 0.16)
            for i in range(len(clusters) - 1):
                pw = clusters[i + 1] - clusters[i]
                if min_pw <= pw <= max_pw:
                    strip = gray[:, clusters[i] + 2:max(clusters[i] + 3, clusters[i + 1] - 2)]
                    if strip.size > 0 and float(np.std(strip)) < 45.0:
                        px1 = x_l + clusters[i]
                        px2 = x_l + clusters[i + 1]
                        cand_box = (px1, y_t, px2, y_b)
                        # Không báo nhầm cột điện nếu trùng vị trí với người / xe đã nhận diện!
                        overlaps_obs = False
                        for ob in obstacle_boxes:
                            ox1, oy1, ox2, oy2 = ob[:4]
                            ix1, iy1 = max(px1, ox1), max(y_t, oy1)
                            ix2, iy2 = min(px2, ox2), min(y_b, oy2)
                            if ix2 > ix1 and iy2 > iy1:
                                inter = (ix2 - ix1) * (iy2 - iy1)
                                pole_area = max(1, (px2 - px1) * (y_b - y_t))
                                if inter / float(pole_area) >= 0.30:
                                    overlaps_obs = True
                                    break
                        if not overlaps_obs:
                            raw_box = cand_box
                            break

        self._pole_hist.append(1 if raw_box is not None else 0)
        stable = sum(self._pole_hist) >= 2 and raw_box is not None
        pos_vn = ""
        if stable:
            cx = (raw_box[0] + raw_box[2]) * 0.5 / float(w)
            pos_vn = "bên trái" if cx < 0.42 else ("bên phải" if cx > 0.58 else "chính diện")
        return {
            "detected": bool(stable),
            "bbox": raw_box if stable else None,
            "position_vn": pos_vn,
        }
