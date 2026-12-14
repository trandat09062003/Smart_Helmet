"""
SMART HELMET 360° - NHẬN DIỆN TIỀN TỆ VIỆT NAM CHUYÊN NGHIỆP (1.000đ - 500.000đ)
Kiến trúc 4 tầng độ chính xác cao & phản hồi nhanh (~240ms trên Raspberry Pi 4 @ 320px NCNN):
  1. Kiểm tra điều kiện ánh sáng & độ nét (phát hiện thiếu sáng / chói lóa / rung mờ để nhắc người dùng).
  2. Suy luận 2 giai đoạn trên YOLO26n NCNN 320x320 (2100 anchors - sắc nét gấp 2.8 lần 192px):
     - Giai đoạn 1: Toàn khung hình (có tăng tương phản thích nghi khi thiếu sáng).
     - Giai đoạn 2 (Zoom Fallback): Nếu chưa thấy tờ tiền rõ -> phóng to khung ngắm trung tâm (~1.4x) để bắt
       chính xác tờ tiền cầm cách xa hơn hoặc hơi nghiêng!
  3. Hậu kiểm sắc độ CIELAB bất biến ánh sáng (Cân bằng trắng mềm Shades-of-Gray trước khi đo màu) cho
     cả 9 mệnh giá tiền Việt Nam (1k, 2k, 5k, 10k, 20k, 50k, 100k, 200k, 500k), hỗ trợ phân tách
     cặp dễ nhầm 20.000đ (xanh dương đậm) vs 500.000đ (xanh lơ/cyan sáng) mà không ghi đè nhầm khi AI chắc chắn.
  4. Bỏ phiếu trọng số theo độ tin cậy (Confidence-Weighted Temporal Voting) -> chốt nhanh & chống đọc nhảy mệnh giá.
"""
import os
import re
import time
import logging
from collections import deque, defaultdict
import cv2
import numpy as np

logger = logging.getLogger("CurrencyDetector")

VND_SPEECH_VN = {
    "1000":   "một nghìn đồng",
    "2000":   "hai nghìn đồng",
    "5000":   "năm nghìn đồng",
    "10000":  "mười nghìn đồng",
    "20000":  "hai mươi nghìn đồng",
    "50000":  "năm mươi nghìn đồng",
    "100000": "một trăm nghìn đồng",
    "200000": "hai trăm nghìn đồng",
    "500000": "năm trăm nghìn đồng",
}

VND_DISPLAY = {
    "1000":   "1.000 VND",
    "2000":   "2.000 VND",
    "5000":   "5.000 VND",
    "10000":  "10.000 VND",
    "20000":  "20.000 VND",
    "50000":  "50.000 VND",
    "100000": "100.000 VND",
    "200000": "200.000 VND",
    "500000": "500.000 VND",
}

POLYMER_DENOMS = {"10000", "20000", "50000", "100000", "200000", "500000"}
ALL_DENOMS = set(VND_SPEECH_VN.keys())


def _normalize_denom(raw_label: str) -> str:
    digits = "".join(ch for ch in str(raw_label) if ch.isdigit())
    if digits in VND_SPEECH_VN:
        return digits
    if digits in ("1", "2", "5", "10", "20", "50", "100", "200", "500"):
        return digits + "000"
    return digits


def _read_ncnn_imgsz(ncnn_dir: str, default_size: int) -> int:
    meta_path = os.path.join(ncnn_dir, "metadata.yaml")
    if not os.path.exists(meta_path):
        return default_size
    try:
        with open(meta_path, "r", encoding="utf-8") as f:
            txt = f.read()
        m = re.search(r"imgsz:\s*\n\s*-\s*(\d+)", txt)
        if m:
            return int(m.group(1))
    except Exception:
        pass
    return default_size


class CurrencyDetector:
    def __init__(self, models_dir: str, polymer_only: bool = False, imgsz: int = 320):
        self.models_dir = models_dir
        self.polymer_only = polymer_only
        self.imgsz = imgsz
        self.model = None
        self.backend = "NONE"
        self._load_attempted = False

        self._vote_window = deque(maxlen=6)
        self._last_announced_denom = None
        self._last_announced_ts = 0.0
        self._last_light_warn_ts = 0.0
        self._zoom_tick = 0
        self._clahe = cv2.createCLAHE(clipLimit=1.8, tileGridSize=(6, 6))
        self._last_result = self._empty_result()

    def _empty_result(self) -> dict:
        return {
            "detected": False,
            "confirmed": False,
            "denomination": None,
            "display": "Đưa tờ tiền vào khung giữa",
            "speech_vn": "",
            "confidence": 0.0,
            "color_verified": False,
            "lighting": "OK",
            "lighting_vn": "Ánh sáng tốt",
            "bbox": None,
            "all_bills": [],
            "should_speak": False,
            "inference_ms": 0.0,
            "updated_at": round(time.time(), 2),
        }

    def ensure_loaded(self) -> bool:
        if self.model is not None:
            return True
        if self._load_attempted:
            return False
        self._load_attempted = True

        os.environ.setdefault("YOLO_CONFIG_DIR", "/tmp/Ultralytics")
        ncnn_dir = os.path.join(self.models_dir, "vnd_currency_ncnn_model")
        pt_path = os.path.join(self.models_dir, "vnd_currency.pt")

        try:
            from ultralytics import YOLO
            if os.path.isdir(ncnn_dir) and os.path.exists(os.path.join(ncnn_dir, "model.ncnn.param")):
                self.imgsz = _read_ncnn_imgsz(ncnn_dir, self.imgsz)
                logger.info(f"Đang nạp model tiền tệ VN (NCNN @{self.imgsz}px): {ncnn_dir}")
                self.model = YOLO(ncnn_dir, task="detect")
                self.backend = "NCNN"
                # Warmup 1 khung nhỏ để lần nhận diện thực đầu tiên phản hồi ngay ~230ms
                try:
                    self.model.predict(np.zeros((160, 160, 3), dtype=np.uint8), imgsz=self.imgsz, conf=0.5, verbose=False)
                except Exception:
                    pass
                return True
            if os.path.exists(pt_path):
                logger.info(f"Đang nạp model tiền tệ VN (PyTorch @{self.imgsz}px): {pt_path}")
                self.model = YOLO(pt_path)
                self.backend = "PYTORCH"
                return True
            logger.warning("Chưa tìm thấy model vnd_currency trong thư mục models/.")
        except Exception as e:
            logger.error(f"Lỗi nạp model tiền tệ VN: {e}")
        return False

    def reset_session(self):
        self._vote_window.clear()
        self._last_announced_denom = None
        self._last_announced_ts = 0.0

    def _check_lighting_and_focus(self, frame: np.ndarray):
        h, w = frame.shape[:2]
        roi = frame[int(h * 0.18):int(h * 0.82), int(w * 0.16):int(w * 0.84)]
        gray = cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY)
        mean_luma = float(np.mean(gray))
        lap_var = float(cv2.Laplacian(gray, cv2.CV_64F).var())
        if mean_luma < 36.0:
            return "LOW_LIGHT", "Thiếu sáng — đưa tờ tiền ra chỗ sáng hơn", mean_luma, lap_var
        if mean_luma > 242.0:
            return "OVEREXPOSED", "Quá chói sáng — nghiêng nhẹ tờ tiền", mean_luma, lap_var
        if lap_var < 16.0:
            return "BLURRY", "Ảnh hơi mờ — giữ tờ tiền ổn định cách 20 đến 35 cm", mean_luma, lap_var
        return "OK", "Ánh sáng & độ nét tốt", mean_luma, lap_var

    def _white_balance_soft(self, frame: np.ndarray) -> np.ndarray:
        """Cân bằng trắng mềm Shades-of-Gray (Minkowski p=6) giúp khử ám đèn vàng mà không tẩy màu tờ tiền."""
        arr = frame.astype(np.float32) + 1e-3
        # Chỉ dùng 50% độ mạnh và kẹp gain hẹp để giữ đặc trưng sắc độ của tiền polymer
        p = 6.0
        norm = np.power(np.mean(np.power(arr, p), axis=(0, 1)), 1.0 / p)
        avg = float(np.mean(norm))
        if avg < 20.0:
            return frame
        gains = np.clip(avg / np.maximum(norm, 1.0), 0.82, 1.22)
        gains = 0.55 + 0.45 * gains
        return np.clip(arr * gains, 0, 255).astype(np.uint8)

    def _enhance_for_inference(self, frame: np.ndarray, mean_luma: float) -> np.ndarray:
        """Chỉ nâng sáng/tương phản nhẹ khi khung hình tối hoặc tương phản kém."""
        if mean_luma >= 82.0:
            return frame
        try:
            lab = cv2.cvtColor(frame, cv2.COLOR_BGR2LAB)
            l_ch, a_ch, b_ch = cv2.split(lab)
            l_eq = self._clahe.apply(l_ch)
            return cv2.cvtColor(cv2.merge((l_eq, a_ch, b_ch)), cv2.COLOR_LAB2BGR)
        except Exception:
            return frame

    def _verify_bill_color(self, wb_frame: np.ndarray, bbox, denom: str):
        """
        Hậu kiểm màu sắc CIELAB/HSV trên khung hình đã cân bằng trắng (lõi 60% bbox, lọc bóng lóa & tối).
        Hỗ trợ đầy đủ 9 mệnh giá 1.000đ - 500.000đ.
        """
        x1, y1, x2, y2 = bbox
        bw, bh = x2 - x1, y2 - y1
        if bw < 16 or bh < 12:
            return denom, True

        ix1 = max(0, x1 + int(bw * 0.20))
        iy1 = max(0, y1 + int(bh * 0.20))
        ix2 = min(wb_frame.shape[1], x2 - int(bw * 0.20))
        iy2 = min(wb_frame.shape[0], y2 - int(bh * 0.20))
        crop = wb_frame[iy1:iy2, ix1:ix2]
        if crop.size == 0:
            return denom, True

        hsv = cv2.cvtColor(crop, cv2.COLOR_BGR2HSV)
        lab = cv2.cvtColor(crop, cv2.COLOR_BGR2LAB)

        # Loại trừ bóng lóa polymer (V>242, S<25) và vùng tối sâu (V<35)
        valid = (hsv[:, :, 2] >= 35) & ~((hsv[:, :, 2] > 242) & (hsv[:, :, 1] < 25))
        sat_mask = valid & (hsv[:, :, 1] >= 28)
        if np.count_nonzero(sat_mask) < 18:
            sat_mask = valid
        if np.count_nonzero(sat_mask) < 12:
            return denom, False

        # Tính trung vị vòng tròn cho Hue (tránh sai lệch quanh 0°/180° cho tờ đỏ 50k / 200k!)
        h_vals = hsv[:, :, 0][sat_mask].astype(np.float32) * (2.0 * np.pi / 180.0)
        h_circ = (np.degrees(np.arctan2(float(np.mean(np.sin(h_vals))), float(np.mean(np.cos(h_vals))))) % 360.0) * 0.5
        l_med = float(np.median(lab[:, :, 0][sat_mask]))
        a_med = float(np.median(lab[:, :, 1][sat_mask]))
        b_med = float(np.median(lab[:, :, 2][sat_mask]))

        match = False
        if denom == "1000":
            # Giấy nâu tím xám
            match = (a_med >= 122.0 and b_med >= 120.0) or (l_med < 175.0)
        elif denom == "2000":
            # Giấy xám nâu / xanh xám nhẹ
            match = (115.0 <= a_med <= 142.0) and (118.0 <= b_med <= 148.0)
        elif denom == "5000":
            # Giấy xanh lơ sẫm / xanh tím
            match = (88.0 <= h_circ <= 138.0) and (b_med <= 130.0)
        elif denom == "10000":
            # Polymer vàng nâu
            match = (10.0 <= h_circ <= 45.0) and (b_med >= 131.0)
        elif denom == "20000":
            # Polymer xanh dương đậm
            match = (96.0 <= h_circ <= 138.0) and (b_med <= 125.0)
        elif denom == "50000":
            # Polymer hồng đỏ / nâu tím hồng
            match = (h_circ >= 140.0 or h_circ <= 20.0) and (a_med >= 131.0)
        elif denom == "100000":
            # Polymer xanh lá cây
            match = (32.0 <= h_circ <= 90.0) and (a_med <= 126.0)
        elif denom == "200000":
            # Polymer đỏ cam / nâu đỏ
            match = (h_circ <= 28.0 or h_circ >= 165.0) and (a_med >= 132.0) and (b_med >= 130.0)
        elif denom == "500000":
            # Polymer xanh lơ / cyan sáng
            match = (76.0 <= h_circ <= 114.0) and (a_med <= 128.0) and (b_med <= 129.0)
        else:
            match = True

        # Chỉ hỗ trợ phân tách 20k vs 500k khi màu cực kỳ rõ rệt (sẽ chỉ áp dụng nếu YOLO conf < 0.55)
        adjusted = denom
        if denom == "20000" and (78.0 <= h_circ <= 96.0) and (a_med <= 121.0) and (l_med >= 130.0):
            adjusted = "500000"
            match = True
        elif denom == "500000" and (108.0 <= h_circ <= 134.0) and (a_med >= 129.0) and (b_med <= 114.0):
            adjusted = "20000"
            match = True

        return adjusted, match

    def _run_yolo_pass(self, img: np.ndarray, wb_full: np.ndarray,
                       ox: int, oy: int, full_w: int, full_h: int, conf_thr: float) -> list:
        cands = []
        frame_area = max(1.0, float(full_w * full_h))
        results = self.model.predict(
            source=img,
            conf=conf_thr,
            iou=0.45,
            imgsz=self.imgsz,
            verbose=False,
        )
        for r in results:
            for box in r.boxes:
                cls_id = int(box.cls[0])
                raw_name = self.model.names[cls_id]
                denom = _normalize_denom(raw_name)
                if not denom or denom not in VND_SPEECH_VN:
                    continue
                if self.polymer_only and denom not in POLYMER_DENOMS:
                    continue
                conf = float(box.conf[0])
                bx1, by1, bx2, by2 = map(int, box.xyxy[0])
                x1 = max(0, min(full_w - 1, bx1 + ox))
                y1 = max(0, min(full_h - 1, by1 + oy))
                x2 = max(0, min(full_w - 1, bx2 + ox))
                y2 = max(0, min(full_h - 1, by2 + oy))
                bw, bh = x2 - x1, y2 - y1
                if bw < 22 or bh < 14:
                    continue
                area_ratio = (bw * bh) / frame_area
                if area_ratio < 0.025:
                    continue
                # Tỉ lệ khung hình tờ tiền (dài/rộng ~ 2.1, khi nghiêng hoặc gập đôi vẫn trong [0.35 .. 4.5])
                aspect = max(bw, bh) / max(1.0, float(min(bw, bh)))
                if aspect > 5.0:
                    continue

                adj_denom, color_ok = self._verify_bill_color(wb_full, (x1, y1, x2, y2), denom)
                # Không bao giờ ghi đè quyết định AI khi độ tin cậy gốc đã vững (>= 0.55)
                final_denom = adj_denom if conf < 0.55 else denom
                eff_conf = max(0.05, min(0.99, conf + (0.07 if color_ok else -0.04)))
                cands.append({
                    "denomination": final_denom,
                    "display": VND_DISPLAY[final_denom],
                    "conf": round(eff_conf, 2),
                    "raw_conf": round(conf, 2),
                    "color_verified": color_ok,
                    "bbox": (x1, y1, x2, y2),
                })
        return cands

    def detect(self, frame: np.ndarray) -> dict:
        now = time.time()
        if frame is None or frame.size == 0:
            return self._last_result

        lighting_code, lighting_vn, mean_luma, _ = self._check_lighting_and_focus(frame)
        if lighting_code in ("LOW_LIGHT", "OVEREXPOSED"):
            res = self._empty_result()
            res["lighting"] = lighting_code
            res["lighting_vn"] = lighting_vn
            res["display"] = lighting_vn
            if now - self._last_light_warn_ts >= 6.0:
                self._last_light_warn_ts = now
                res["speech_vn"] = lighting_vn
                res["should_speak"] = True
            self._last_result = res
            return res

        if not self.ensure_loaded():
            res = self._empty_result()
            res["display"] = "Chưa nạp được model tiền tệ VN"
            self._last_result = res
            return res

        h, w = frame.shape[:2]
        t_infer_start = time.perf_counter()
        wb_frame = self._white_balance_soft(frame)
        infer_frame = self._enhance_for_inference(frame, mean_luma)

        candidates = []
        try:
            # Giai đoạn 1: Toàn khung hình (ngưỡng nhạy 0.22 để không bỏ sót tờ tiền hơi nghiêng/xa)
            candidates = self._run_yolo_pass(infer_frame, wb_frame, 0, 0, w, h, conf_thr=0.22)

            # Giai đoạn 2 (Zoom Fallback thông minh):
            # - Chạy ngay nếu Pass 1 có ứng viên mờ/nhỏ (0 < best_c < 0.44)
            # - Hoặc chạy xen kẽ mỗi 2 khung rỗng để tiết kiệm CPU khi chưa có tờ tiền!
            best_c = max((c["conf"] for c in candidates), default=0.0)
            self._zoom_tick += 1
            should_zoom = (0.0 < best_c < 0.44) or (not candidates and (self._zoom_tick % 2 == 0))
            if should_zoom:
                gx1, gy1 = int(w * 0.14), int(h * 0.14)
                gx2, gy2 = int(w * 0.86), int(h * 0.86)
                crop_guide = infer_frame[gy1:gy2, gx1:gx2]
                if crop_guide.size > 0:
                    zoom_cands = self._run_yolo_pass(crop_guide, wb_frame, gx1, gy1, w, h, conf_thr=0.24)
                    candidates.extend(zoom_cands)
        except Exception as e:
            logger.error(f"Lỗi suy luận tiền tệ VN: {e}")

        infer_ms = round((time.perf_counter() - t_infer_start) * 1000.0, 1)

        if not candidates:
            while self._vote_window and (now - self._vote_window[0][0]) > 2.2:
                self._vote_window.popleft()
            res = self._empty_result()
            res["lighting"] = lighting_code
            res["lighting_vn"] = lighting_vn
            res["display"] = lighting_vn if lighting_code == "BLURRY" else "Đưa tờ tiền vào khung giữa"
            res["inference_ms"] = infer_ms
            self._last_result = res
            return res

        # Khử trùng bbox giữa pass 1 và pass 2, giữ ứng viên có điểm tin cậy cao nhất
        candidates.sort(key=lambda c: (c["conf"], 1 if c["color_verified"] else 0), reverse=True)
        deduped = []
        for c in candidates:
            x1, y1, x2, y2 = c["bbox"]
            is_dup = False
            for k in deduped:
                kx1, ky1, kx2, ky2 = k["bbox"]
                ix1, iy1 = max(x1, kx1), max(y1, ky1)
                ix2, iy2 = min(x2, kx2), min(y2, ky2)
                inter = max(0, ix2 - ix1) * max(0, iy2 - iy1)
                a1 = max(1, (x2 - x1) * (y2 - y1))
                a2 = max(1, (kx2 - kx1) * (ky2 - ky1))
                if inter / float(a1 + a2 - inter) >= 0.45:
                    is_dup = True
                    break
            if not is_dup:
                deduped.append(c)

        top = deduped[0]
        self._vote_window.append((now, top["denomination"], top["conf"], top["color_verified"]))
        while self._vote_window and (now - self._vote_window[0][0]) > 2.2:
            self._vote_window.popleft()

        # Bỏ phiếu trọng số theo độ tin cậy (Confidence-Weighted Temporal Voting)
        weight_by_denom = defaultdict(float)
        count_by_denom = defaultdict(int)
        total_weight = 0.0
        for _, d_val, c_val, col_ok in self._vote_window:
            w_vote = c_val * (1.15 if col_ok else 0.90)
            weight_by_denom[d_val] += w_vote
            count_by_denom[d_val] += 1
            total_weight += w_vote

        best_denom = max(weight_by_denom.keys(), key=lambda d: weight_by_denom[d])
        best_votes = count_by_denom[best_denom]
        best_weight = weight_by_denom[best_denom]
        weight_share = best_weight / max(1e-5, total_weight)

        # Chốt kết quả nhanh & chắc chắn:
        # 1) Chốt tức thì 1 khung nếu độ tin cậy cao & khớp màu (>= 0.62) hoặc rất cao (>= 0.76)
        # 2) Hoặc >= 2 khung đồng thuận với tổng trọng số >= 0.62 và chiếm >= 55% phiếu
        fast_single = (top["conf"] >= 0.62 and top["color_verified"]) or (top["conf"] >= 0.76)
        confirmed = fast_single or (best_votes >= 2 and best_weight >= 0.62 and weight_share >= 0.55)

        speech = ""
        should_speak = False
        final_d = top["denomination"] if fast_single else best_denom
        if confirmed:
            speech = f"Tờ {VND_SPEECH_VN[final_d]}."
            is_new = (final_d != self._last_announced_denom)
            if is_new or (now - self._last_announced_ts >= 3.2):
                should_speak = True
                self._last_announced_denom = final_d
                self._last_announced_ts = now

        res = {
            "detected": True,
            "confirmed": bool(confirmed),
            "denomination": final_d if confirmed else top["denomination"],
            "display": VND_DISPLAY.get(final_d if confirmed else top["denomination"], ""),
            "speech_vn": speech,
            "confidence": top["conf"],
            "color_verified": top["color_verified"],
            "lighting": lighting_code,
            "lighting_vn": lighting_vn,
            "bbox": top["bbox"],
            "all_bills": deduped[:4],
            "should_speak": should_speak,
            "votes": f"{best_votes}/{len(self._vote_window)}",
            "inference_ms": infer_ms,
            "updated_at": round(now, 2),
        }
        self._last_result = res
        return res
