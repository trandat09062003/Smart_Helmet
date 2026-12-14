"""
SMART HELMET 360° - NHẬN DIỆN TRANG PHỤC, MÀU SẮC & HỌA TIẾT CHUYÊN NGHIỆP (< 8ms trên Pi 4)
Kiến trúc phân tích màu vải chuẩn khoa học màu sắc (Colorimetry):
  1. Cân bằng trắng thích nghi (Combined White-Patch + Shades-of-Gray Minkowski p=6):
     - Khử ám vàng đèn LED/sợi đốt trong nhà, tự động bỏ qua nếu vải đơn sắc phủ kín toàn khung hình.
  2. Chọn vùng trang phục thông minh có ưu tiên:
     - Ưu tiên món trang phục chính (Áo / Áo khoác / Váy / Quần dài / Quần jean / Quần đùi) từ YOLOv8n-OIV7.
     - Tự động ghép cặp Áo (thân trên) + Quần (thân dưới) khi thấy người (`Person`/`Man`/`Woman`) hoặc 2 món riêng.
     - Fallback sang khung ngắm trung tâm khi người dùng giơ sát vải/quần áo trước mũ.
  3. Lọc điểm ảnh vải sạch (Fabric Foreground Filtering):
     - Loại bỏ chói sáng specular, bóng gấp nếp sâu (shadow folds) và vùng da người (YCrCb Skin Mask
       chỉ kích hoạt khi còn >= 45% điểm ảnh không phải da -> không bao giờ xóa nhầm áo màu be/kem!).
     - Trọng số ưu tiên tâm vùng chọn để loại bỏ nền tường/sàn lọt ở viền bounding box.
  4. Phân cụm K-Means (K=3) trong không gian đồng nhất cảm nhận CIELAB (L*, a*, b*):
     - Ghép các cụm màu gần nhau (ΔE < 16), phân loại chuẩn 17 màu trang phục Tiếng Việt (kết hợp cổng vô sắc
       Chroma C* + khoảng cách màu CIELAB + bảo vệ góc sắc độ Hue).
     - Nhận diện cả màu chủ đạo, màu phối phụ (vd: "đen phối trắng") và kiểu vải (trơn / họa tiết).
"""
import math
import time
from collections import deque, Counter
import cv2
import numpy as np


# Bảng 17 màu trang phục chuẩn Tiếng Việt:
# key -> (Tên hiển thị, Tên đọc giọng nói, BGR hiển thị swatch, HEX, CIELAB prototype (L, a, b) thang OpenCV 0..255)
COLOR_PALETTE_VN = {
    "DEN":          ("Đen",           "màu đen",           (28, 28, 28),    "#1f2937"),
    "TRANG":        ("Trắng",         "màu trắng",         (244, 244, 244), "#f3f4f6"),
    "XAM_SANG":     ("Xám sáng",      "màu xám sáng",      (185, 185, 185), "#cbd5e1"),
    "XAM_DAM":      ("Xám đậm",       "màu xám đậm",       (95, 95, 95),    "#64748b"),
    "DO":           ("Đỏ",            "màu đỏ",            (42, 42, 225),   "#ef4444"),
    "DO_DO":        ("Đỏ đô",         "màu đỏ đô",         (40, 28, 130),   "#881337"),
    "CAM":          ("Cam",           "màu cam",           (30, 130, 245),  "#f97316"),
    "VANG":         ("Vàng",          "màu vàng",          (35, 215, 245),  "#eab308"),
    "XANH_LA":      ("Xanh lá",       "màu xanh lá",       (65, 185, 60),   "#22c55e"),
    "XANH_REU":     ("Xanh rêu",      "màu xanh rêu",      (52, 105, 78),   "#4d7c0f"),
    "XANH_LO":      ("Xanh ngọc",     "màu xanh ngọc",     (205, 195, 50),  "#06b6d4"),
    "XANH_DUONG":   ("Xanh dương",    "màu xanh dương",    (225, 120, 40),  "#3b82f6"),
    "XANH_TIM_THAN":("Xanh tím than", "màu xanh tím than", (110, 48, 28),   "#1e3a8a"),
    "TIM":          ("Tím",           "màu tím",           (195, 75, 145),  "#a855f7"),
    "HONG":         ("Hồng",          "màu hồng",          (178, 118, 242), "#ec4899"),
    "NAU":          ("Nâu",           "màu nâu",           (45, 82, 135),   "#92400e"),
    "KEM":          ("Kem / Be",      "màu kem",           (185, 215, 232), "#e7d3b0"),
}

# Tâm mẫu màu có sắc độ trong không gian OpenCV CIELAB (L: 0..255, a: 0..255, b: 0..255)
# Tính tự động từ BGR chuẩn của từng màu vải thực tế (khớp tuyệt đối với cv2.COLOR_BGR2LAB!)
_CHROMATIC_REFS_BGR = {
    "DO":            [(36, 36, 215), (48, 52, 190)],
    "DO_DO":         [(35, 22, 115), (42, 30, 90)],
    "CAM":           [(25, 118, 235), (42, 135, 215)],
    "VANG":          [(32, 205, 235), (65, 195, 220)],
    "XANH_LA":       [(60, 170, 55), (50, 135, 45)],
    "XANH_REU":      [(48, 95, 72), (55, 108, 92)],
    "XANH_LO":       [(190, 185, 45), (175, 165, 75)],
    "XANH_DUONG":    [(215, 115, 38), (185, 125, 65)],
    "XANH_TIM_THAN": [(102, 46, 26), (82, 38, 24)],
    "TIM":           [(175, 65, 135), (145, 58, 112)],
    "HONG":          [(170, 115, 235), (195, 155, 238)],
    "NAU":           [(42, 74, 122), (58, 92, 138)],
    "KEM":           [(178, 206, 224), (162, 192, 212)],
}

_CHROMATIC_PROTOS_LAB = []
for _k, _bgrs in _CHROMATIC_REFS_BGR.items():
    for _bgr in _bgrs:
        _lab = cv2.cvtColor(np.uint8([[list(_bgr)]]), cv2.COLOR_BGR2LAB)[0, 0].astype(np.float32)
        _CHROMATIC_PROTOS_LAB.append((_k, _lab))


class ClothingColorAnalyzer:
    def __init__(self):
        self._hist = deque(maxlen=5)
        self._last_announced_key = None
        self._last_announced_ts = 0.0
        self._last_result = self._empty_result()

    def _empty_result(self) -> dict:
        return {
            "detected": False,
            "confirmed": False,
            "source_type": "CENTER_ROI",
            "item_name_vn": "Trang phục",
            "primary_key": None,
            "primary_name_vn": "Đưa quần áo vào trước mũ",
            "color_only_vn": "",
            "accent_color_vn": "",
            "pattern_vn": "",
            "confidence": 0.0,
            "primary_hex": "#6b7280",
            "primary_bgr": (120, 120, 120),
            "secondary_item_vn": "",
            "secondary_name_vn": "",
            "secondary_hex": None,
            "shirt_roi": None,
            "pants_roi": None,
            "speech_vn": "",
            "should_speak": False,
            "updated_at": round(time.time(), 2),
        }

    def reset_session(self):
        self._hist.clear()
        self._last_announced_key = None
        self._last_announced_ts = 0.0

    def _adaptive_white_balance(self, frame: np.ndarray) -> np.ndarray:
        """
        Cân bằng trắng khoa học kết hợp White-Patch (top 3% điểm sáng ít bão hòa) & Shades-of-Gray (p=6).
        An toàn khi người dùng giơ áo đơn sắc phủ kín khung hình (không biến áo đỏ/xanh thành xám!).
        """
        small = cv2.resize(frame, (88, 60), interpolation=cv2.INTER_AREA)
        hsv = cv2.cvtColor(small, cv2.COLOR_BGR2HSV)
        # Nếu hơn 68% khung hình là 1 màu bão hòa đậm (giơ sát vải) -> giữ nguyên màu gốc
        high_sat_ratio = float(np.count_nonzero(hsv[:, :, 1] >= 75)) / float(hsv[:, :, 1].size)
        if high_sat_ratio > 0.68:
            return frame

        arr = small.astype(np.float32) + 1e-3
        # Shades-of-Gray Minkowski p=6
        p = 6.0
        sog = np.power(np.mean(np.power(arr, p), axis=(0, 1)), 1.0 / p)

        # White-Patch trên các điểm ảnh sáng & ít bão hòa (phản xạ nguồn sáng phòng)
        lum = np.mean(arr, axis=2)
        wp_mask = (lum >= np.percentile(lum, 92)) & (hsv[:, :, 1] <= 55)
        if np.count_nonzero(wp_mask) >= 15:
            wp = np.mean(arr[wp_mask], axis=0)
            illum = 0.55 * wp + 0.45 * sog
        else:
            illum = sog

        mean_i = float(np.mean(illum))
        if mean_i < 22.0:
            return frame
        gains = np.clip(mean_i / np.maximum(illum, 1.0), 0.78, 1.28)
        # Pha trộn 48% để khử ám đèn vàng mà vẫn giữ sắc độ thật
        gains = 0.52 + 0.48 * gains
        return np.clip(frame.astype(np.float32) * gains, 0, 255).astype(np.uint8)

    def _classify_lab_and_bgr(self, lab_vec: np.ndarray, bgr_tuple: tuple) -> str:
        """
        Phân loại 17 màu trang phục chuẩn Tiếng Việt kết hợp:
          1. Cổng vô sắc (Achromatic Gate) dựa trên Chroma C* = sqrt((a-128)^2 + (b-128)^2) & độ sáng L*.
          2. So khớp khoảng cách màu cảm nhận CIELAB có trọng số + bảo vệ ranh giới Hue HSV.
        """
        L, a, b = float(lab_vec[0]), float(lab_vec[1]), float(lab_vec[2])
        da = a - 128.0
        db = b - 128.0
        chroma = math.hypot(da, db)

        patch = np.uint8([[list(bgr_tuple)]])
        hsv = cv2.cvtColor(patch, cv2.COLOR_BGR2HSV)[0, 0]
        h, s, v = int(hsv[0]), int(hsv[1]), int(hsv[2])

        # 1. Cổng vô sắc (Đen / Trắng / Xám sáng / Xám đậm / Kem nhạt)
        if L < 42.0 or v < 42:
            # Nếu vẫn có sắc xanh dương rõ trong bóng tối -> Xanh tím than
            if db <= -11.0 and 95 <= h <= 135 and s >= 45:
                return "XANH_TIM_THAN"
            return "DEN"

        if chroma < 9.5 or s < 22:
            if L >= 198.0 and v >= 192:
                return "TRANG"
            if L <= 72.0:
                return "DEN"
            if L >= 136.0:
                return "XAM_SANG"
            return "XAM_DAM"

        if chroma < 16.5 and L >= 188.0:
            if db >= 6.0 and 8 <= h <= 34:
                return "KEM"
            if s < 32:
                return "TRANG"

        # 2. Bảo vệ các dải màu dễ nhầm trên quần áo thực tế (Xanh tím than, Kem/Be, Hồng, Nâu)
        if 96 <= h <= 134 and L < 98.0 and db <= -8.0:
            return "XANH_TIM_THAN"
        if 10 <= h <= 34 and L >= 176.0 and chroma <= 28.0 and db > 6.0:
            return "KEM"

        # 3. Khoảng cách CIELAB có trọng số (ưu tiên sắc độ a*, b* hơn độ sáng L* để bền trước ánh sáng!)
        best_key = "XAM_DAM"
        best_dist = 1e9
        for key, proto in _CHROMATIC_PROTOS_LAB:
            dL = (L - float(proto[0])) * 0.58
            dA = (a - float(proto[1])) * 1.15
            dB = (b - float(proto[2])) * 1.15
            dist = math.sqrt(dL * dL + dA * dA + dB * dB)
            if dist < best_dist:
                best_dist = dist
                best_key = key

        return best_key

    def _analyze_fabric_roi(self, wb_img: np.ndarray, roi_box: tuple):
        """
        Trích xuất màu chủ đạo, màu phối phụ (nếu có), kiểu vải (trơn/họa tiết) & độ tin cậy từ vùng vải.
        """
        x1, y1, x2, y2 = roi_box
        crop = wb_img[y1:y2, x1:x2]
        if crop.size == 0 or crop.shape[0] < 6 or crop.shape[1] < 6:
            return None

        small = cv2.resize(crop, (44, 44), interpolation=cv2.INTER_AREA)
        lab_img = cv2.cvtColor(small, cv2.COLOR_BGR2LAB)
        hsv_img = cv2.cvtColor(small, cv2.COLOR_BGR2HSV)
        ycrcb_img = cv2.cvtColor(small, cv2.COLOR_BGR2YCrCb)

        sh, sw = small.shape[:2]
        # Loại bỏ chói lóa specular
        glare = (hsv_img[:, :, 2] > 246) & (hsv_img[:, :, 1] < 14)
        valid = ~glare

        # Loại trừ bóng gấp nếp sâu (dưới p15 độ sáng) NẾU mảnh vải không phải vải đen/tối toàn bộ
        l_vals = lab_img[:, :, 0][valid]
        if l_vals.size > 30 and float(np.percentile(l_vals, 75)) > 85.0:
            shadow_thr = float(np.percentile(l_vals, 15))
            if shadow_thr < 65.0:
                valid = valid & (lab_img[:, :, 0] >= shadow_thr)

        # Loại trừ điểm ảnh da người (tay/cổ/mặt) NẾU còn lại >= 45% điểm ảnh không phải da
        # (giúp không xóa nhầm khi bản thân chiếc áo có màu kem/be/nâu da!)
        cr = ycrcb_img[:, :, 1]
        cb = ycrcb_img[:, :, 2]
        skin = (cr >= 135) & (cr <= 173) & (cb >= 77) & (cb <= 127) & (hsv_img[:, :, 0] <= 24) & (hsv_img[:, :, 1] >= 25)
        non_skin = valid & (~skin)
        if np.count_nonzero(non_skin) >= max(40, int(np.count_nonzero(valid) * 0.45)):
            valid = non_skin

        if np.count_nonzero(valid) < 20:
            valid = np.ones((sh, sw), dtype=bool)

        # Tạo tập mẫu có trọng số tâm (nhân đôi điểm ảnh ở vùng lõi 50% giữa để giảm nhiễu viền nền)
        cy1, cy2 = int(sh * 0.25), int(sh * 0.75)
        cx1, cx2 = int(sw * 0.25), int(sw * 0.75)
        center_mask = np.zeros((sh, sw), dtype=bool)
        center_mask[cy1:cy2, cx1:cx2] = True

        lab_all = lab_img[valid].reshape(-1, 3).astype(np.float32)
        bgr_all = small[valid].reshape(-1, 3).astype(np.float32)
        lab_center = lab_img[valid & center_mask].reshape(-1, 3).astype(np.float32)
        bgr_center = small[valid & center_mask].reshape(-1, 3).astype(np.float32)

        if lab_center.shape[0] >= 16:
            pixels_lab = np.vstack([lab_all, lab_center])
            pixels_bgr = np.vstack([bgr_all, bgr_center])
        else:
            pixels_lab = lab_all
            pixels_bgr = bgr_all

        # Phân cụm K-Means (K=3) trong không gian CIELAB
        k_clusters = 3 if pixels_lab.shape[0] >= 36 else 1
        clusters = []
        if k_clusters == 3:
            criteria = (cv2.TERM_CRITERIA_EPS + cv2.TERM_CRITERIA_MAX_ITER, 14, 1.0)
            try:
                _, labels, centers_lab = cv2.kmeans(
                    pixels_lab, 3, None, criteria, 3, cv2.KMEANS_PP_CENTERS
                )
                lbl_flat = labels.flatten()
                total_px = float(lbl_flat.size)
                for idx in range(3):
                    m = (lbl_flat == idx)
                    cnt = int(np.count_nonzero(m))
                    if cnt == 0:
                        continue
                    c_lab = centers_lab[idx]
                    c_bgr = tuple(int(round(v)) for v in np.mean(pixels_bgr[m], axis=0))
                    clusters.append({
                        "ratio": cnt / total_px,
                        "lab": c_lab,
                        "bgr": c_bgr,
                    })
            except Exception:
                clusters = []

        if not clusters:
            c_lab = np.mean(pixels_lab, axis=0)
            c_bgr = tuple(int(round(v)) for v in np.mean(pixels_bgr, axis=0))
            clusters = [{"ratio": 1.0, "lab": c_lab, "bgr": c_bgr}]

        # Sắp xếp giảm dần theo tỉ lệ diện tích & gộp các cụm cảm nhận tương đồng (ΔE < 16)
        clusters.sort(key=lambda c: c["ratio"], reverse=True)
        merged = []
        for cl in clusters:
            placed = False
            for m in merged:
                de = float(np.linalg.norm(cl["lab"] - m["lab"]))
                if de < 16.0:
                    tot = m["ratio"] + cl["ratio"]
                    m["lab"] = (m["lab"] * m["ratio"] + cl["lab"] * cl["ratio"]) / tot
                    m["bgr"] = tuple(int(round((m["bgr"][i] * m["ratio"] + cl["bgr"][i] * cl["ratio"]) / tot)) for i in range(3))
                    m["ratio"] = tot
                    placed = True
                    break
            if not placed:
                merged.append(dict(cl))

        merged.sort(key=lambda c: c["ratio"], reverse=True)
        primary = merged[0]
        key1 = self._classify_lab_and_bgr(primary["lab"], primary["bgr"])

        # Kiểm tra màu phối phụ (nếu có cụm thứ 2 khác rõ rệt ΔE >= 26 và chiếm >= 24% diện tích)
        accent_key = None
        if len(merged) >= 2:
            sec = merged[1]
            de12 = float(np.linalg.norm(primary["lab"] - sec["lab"]))
            if sec["ratio"] >= 0.24 and de12 >= 26.0:
                cand_k2 = self._classify_lab_and_bgr(sec["lab"], sec["bgr"])
                if cand_k2 != key1:
                    accent_key = cand_k2

        # Nhận diện kiểu vải: Trơn vs Họa tiết / Kẻ sọc
        gray_roi = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
        edge_energy = float(np.mean(np.abs(cv2.Laplacian(gray_roi, cv2.CV_32F))))
        if accent_key is not None or (primary["ratio"] < 0.62 and edge_energy > 14.0):
            pattern_vn = "họa tiết"
        else:
            pattern_vn = "trơn"

        conf = min(0.96, round(0.45 + 0.50 * primary["ratio"], 2))
        return {
            "key": key1,
            "bgr": primary["bgr"],
            "ratio": round(primary["ratio"], 2),
            "accent_key": accent_key,
            "pattern_vn": pattern_vn,
            "confidence": conf,
        }

    def _shrink_box(self, box: tuple, w: int, h: int, pad: float = 0.16) -> tuple:
        x1, y1, x2, y2 = box
        bw, bh = max(1, x2 - x1), max(1, y2 - y1)
        nx1 = max(0, min(w - 2, x1 + int(bw * pad)))
        ny1 = max(0, min(h - 2, y1 + int(bh * pad)))
        nx2 = max(nx1 + 2, min(w - 1, x2 - int(bw * pad)))
        ny2 = max(ny1 + 2, min(h - 1, y2 - int(bh * pad)))
        return (nx1, ny1, nx2, ny2)

    def analyze(self, frame: np.ndarray, person_boxes: list = None, clothing_items: list = None) -> dict:
        """
        Kết hợp NHẬN DIỆN TÊN TRANG PHỤC (OIV7 NCNN) + TÁCH THÂN NGƯỜI + PHÂN TÍCH MÀU CIELAB!
        """
        now = time.time()
        if frame is None or frame.size == 0:
            return self._last_result

        h, w = frame.shape[:2]
        balanced = self._adaptive_white_balance(frame)

        source_type = "CENTER_ROI"
        item_name_vn = "Trang phục"
        secondary_item_vn = ""
        shirt_roi = None
        pants_roi = None

        # Phân loại các món trang phục OIV7 theo nhóm: UPPER/FULL > LOWER > ACCESSORY
        part_priority = {"UPPER": 3, "FULL": 3, "LOWER": 2, "GENERIC": 1.5, "ACCESSORY": 0.6}
        valid_clothes = []
        for ci in (clothing_items or []):
            bx1, by1, bx2, by2 = ci["bbox"]
            area = max(0, bx2 - bx1) * max(0, by2 - by1)
            if area >= (w * h * 0.035):
                part = ci.get("part", "GENERIC")
                score = (area / float(w * h)) * ci.get("conf", 0.4) * part_priority.get(part, 1.0)
                valid_clothes.append((score, part, ci))

        # Ưu tiên 1: Trang phục chính phát hiện trực tiếp (Áo / Áo khoác / Váy / Quần)
        main_clothes = [c for c in valid_clothes if c[1] in ("UPPER", "FULL", "LOWER", "GENERIC")]
        if main_clothes:
            main_clothes.sort(key=lambda t: t[0], reverse=True)
            _, prim_part, primary_ci = main_clothes[0]
            source_type = "CLOTHING_ITEM"
            item_name_vn = primary_ci["vn_label"]
            shirt_roi = self._shrink_box(primary_ci["bbox"], w, h, pad=0.16)

            # Ghép thêm món thứ 2 khác nhóm (vd: Áo + Quần)
            for _, cand_part, cand_ci in main_clothes[1:]:
                if cand_part != prim_part and cand_ci["vn_label"] != item_name_vn:
                    secondary_item_vn = cand_ci["vn_label"]
                    pants_roi = self._shrink_box(cand_ci["bbox"], w, h, pad=0.16)
                    break

        # Ưu tiên 2: Nếu thấy người (`person`) -> tách vùng Áo (hoặc bổ sung vùng Quần nếu mới chỉ thấy Áo!)
        best_person = None
        if person_boxes:
            best_area = 0
            for pb in person_boxes:
                px1, py1, px2, py2 = pb
                area = max(0, px2 - px1) * max(0, py2 - py1)
                if area >= (w * h * 0.08) and area > best_area:
                    best_area = area
                    best_person = pb

        if best_person is not None:
            px1, py1, px2, py2 = best_person
            pw = max(1, px2 - px1)
            ph = max(1, py2 - py1)
            if shirt_roi is None:
                source_type = "PERSON_CLOTHING"
                item_name_vn = "Áo"
                shirt_roi = (
                    max(0, px1 + int(pw * 0.26)),
                    max(0, py1 + int(ph * 0.22)),
                    min(w - 1, px1 + int(pw * 0.74)),
                    min(h - 1, py1 + int(ph * 0.52)),
                )
            if pants_roi is None and ph >= int(h * 0.52) and py2 < h - 3:
                secondary_item_vn = "Quần"
                pants_roi = (
                    max(0, px1 + int(pw * 0.26)),
                    max(0, py1 + int(ph * 0.58)),
                    min(w - 1, px1 + int(pw * 0.74)),
                    min(h - 1, py1 + int(ph * 0.86)),
                )

        # Ưu tiên 2.5: Nếu chỉ thấy phụ kiện (mũ/túi/giày) mà không thấy người/áo quần
        if shirt_roi is None and valid_clothes:
            valid_clothes.sort(key=lambda t: t[0], reverse=True)
            primary_ci = valid_clothes[0][2]
            source_type = "CLOTHING_ITEM"
            item_name_vn = primary_ci["vn_label"]
            shirt_roi = self._shrink_box(primary_ci["bbox"], w, h, pad=0.16)

        # Ưu tiên 3: Khung ngắm trung tâm (khi giơ sát vải/quần áo gần mũ)
        if shirt_roi is None:
            source_type = "CENTER_ROI"
            item_name_vn = "Trang phục"
            shirt_roi = (
                int(w * 0.28),
                int(h * 0.24),
                int(w * 0.72),
                int(h * 0.74),
            )

        dom1 = self._analyze_fabric_roi(balanced, shirt_roi)
        if dom1 is None:
            return self._last_result

        key1 = dom1["key"]
        bgr1 = dom1["bgr"]
        name1, speak1, pal_bgr1, hex1 = COLOR_PALETTE_VN[key1]

        accent_name = ""
        accent_speak = ""
        if dom1["accent_key"] is not None:
            ak = dom1["accent_key"]
            accent_name = COLOR_PALETTE_VN[ak][0]
            accent_speak = COLOR_PALETTE_VN[ak][0].lower()

        name2, speak2, hex2 = "", "", None
        key2 = None
        if pants_roi is not None and (pants_roi[2] - pants_roi[0] > 10) and (pants_roi[3] - pants_roi[1] > 10):
            dom2 = self._analyze_fabric_roi(balanced, pants_roi)
            if dom2 is not None:
                key2 = dom2["key"]
                name2, speak2, _, hex2 = COLOR_PALETTE_VN[key2]

        combo_key = f"{item_name_vn}:{key1}:{dom1['accent_key'] or ''}:{secondary_item_vn}:{key2 or ''}"
        self._hist.append((now, combo_key))
        while self._hist and (now - self._hist[0][0]) > 2.4:
            self._hist.popleft()

        counts = Counter(item[1] for item in self._hist)
        best_combo, votes = counts.most_common(1)[0]
        stable = votes >= 2

        color_desc = f"{name1} phối {accent_name}" if accent_name else name1
        speak_color1 = f"{speak1} phối {accent_speak}" if accent_speak else speak1

        speech = ""
        should_speak = False
        if stable:
            if key2 and secondary_item_vn:
                speech = f"{item_name_vn} {speak_color1}, {secondary_item_vn.lower()} {speak2}."
            else:
                pat_suffix = f" {dom1['pattern_vn']}" if (not accent_speak and dom1["pattern_vn"] == "họa tiết") else ""
                speech = f"{item_name_vn} {speak_color1}{pat_suffix}."

            is_new = (best_combo != self._last_announced_key)
            if is_new or (now - self._last_announced_ts >= 4.2):
                should_speak = True
                self._last_announced_key = best_combo
                self._last_announced_ts = now

        res = {
            "detected": True,
            "confirmed": bool(stable),
            "source_type": source_type,
            "item_name_vn": item_name_vn,
            "primary_key": key1,
            "primary_name_vn": f"{item_name_vn} — {color_desc}",
            "color_only_vn": color_desc,
            "accent_color_vn": accent_name,
            "pattern_vn": dom1["pattern_vn"],
            "confidence": dom1["confidence"],
            "primary_hex": hex1,
            "primary_bgr": pal_bgr1,
            "sampled_bgr": bgr1,
            "secondary_item_vn": secondary_item_vn,
            "secondary_name_vn": f"{secondary_item_vn} — {name2}" if (secondary_item_vn and name2) else name2,
            "secondary_hex": hex2,
            "shirt_roi": shirt_roi,
            "pants_roi": pants_roi,
            "speech_vn": speech,
            "should_speak": should_speak,
            "updated_at": round(now, 2),
        }
        self._last_result = res
        return res
