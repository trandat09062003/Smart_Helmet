"""
SMART HELMET 360° - PIPELINE THỊ GIÁC LAI OPENCV + YOLOV8N CHUYÊN NGHIỆP (EXPERT ADAS 360°)
Kiến trúc xử lý khung hình 5 tầng chuẩn Robot / ADAS:
  Tầng 1 (OpenCV Vision Pre-Processor):
    - Cân bằng tương phản cục bộ CLAHE trên kênh sáng L (không gian màu LAB) -> khử lóa đèn & sáng vùng tối, giữ màu thật.
    - Unsharp Mask làm sắc nét biên cạnh cho ống kính M12 góc rộng -> giúp YOLOv8n phân loại vật thể chính xác vượt trội.
  Tầng 2 (YOLOv8n Full-80-Class Detector):
    - Nhận diện đầy đủ 80 lớp COCO (Người, Ô tô, Xe máy, Ghế, Bàn, Laptop, Chai nước, Điện thoại, Cốc, Chó, Mèo...).
    - KHÔNG đổi tên vật thể thành 'OBSTACLE' chung chung; lọc bỏ box nhiễu khổng lồ độ tin cậy thấp (>85% khung & conf < 0.45).
  Tầng 3 (OpenCV Motion Verification):
    - Đo năng lượng chuyển động quang học (Frame-Diff ROI) bên trong từng bounding box để xác thực vật đang di chuyển vs đứng yên.
  Tầng 4 (Square-Pixel Optics + Alpha-Beta 2D Kinematic Tracker + Coasting):
    - Ước lượng cự ly chính xác (mét), tốc độ tiệm cận (m/s), hướng di chuyển & TTC (giây) có lọc mượt chống giật.
  Tầng 5 (Category-Aware Hysteresis Risk Engine 3 Cấp):
    - NORMAL (Bình thường) / POTENTIAL_DANGER (Khả năng nguy hiểm) / HIGH_DANGER (Nguy hiểm cao).
    - Tách bạch phương tiện/người/vật cản lớn với đồ vật nhỏ để bàn (vẫn định danh rõ tên nhưng không báo động giả!).
"""
import os
import re
import math
import time
import logging
from collections import deque, Counter
import cv2
import numpy as np
import config

logger = logging.getLogger("AIDetector")

try:
    cv2.setNumThreads(1)
except Exception:
    pass

YOLO_AVAILABLE = False
try:
    import torch
    torch.set_num_threads(2)
    try:
        torch.set_num_interop_threads(1)
    except Exception:
        pass
    from ultralytics import YOLO
    YOLO_AVAILABLE = True
except Exception as e:
    logger.warning(f"Chưa có thư viện Ultralytics YOLO ({e}). Chuyển sang detector dự phòng OpenCV.")


SECTOR_8_VN = {
    'FRONT':       'phía trước',
    'FRONT_RIGHT': 'phía trước bên phải',
    'RIGHT':       'bên phải',
    'REAR_RIGHT':  'phía sau bên phải',
    'REAR':        'phía sau',
    'REAR_LEFT':   'phía sau bên trái',
    'LEFT':        'bên trái',
    'FRONT_LEFT':  'phía trước bên trái'
}

MOVEMENT_VN = {
    'APPROACHING':    'đang chuyển động tới',
    'RECEDING':       'đang đi ra xa',
    'CROSSING_RIGHT': 'cắt ngang sang phải',
    'CROSSING_LEFT':  'cắt ngang sang trái',
    'STATIONARY':     'đứng yên'
}

MOVEMENT_TAG = {
    'APPROACHING':    'CHUYEN DONG TOI',
    'RECEDING':       'RA XA',
    'CROSSING_RIGHT': 'NGANG ->',
    'CROSSING_LEFT':  '<- NGANG',
    'STATIONARY':     'DUNG YEN'
}

RISK_LABEL_VN = {
    'NORMAL':           'Bình thường',
    'POTENTIAL_DANGER': 'Khả năng nguy hiểm',
    'HIGH_DANGER':      'Nguy hiểm cao'
}

RISK_ORDER = {
    'NORMAL': 0,
    'POTENTIAL_DANGER': 1,
    'HIGH_DANGER': 2
}


def shortest_angle_diff(a_deg: float, b_deg: float) -> float:
    return ((a_deg - b_deg + 180.0) % 360.0) - 180.0


def azimuth_to_sector8(azimuth_deg: float) -> str:
    az = azimuth_deg % 360.0
    if az >= 337.5 or az < 22.5:
        return 'FRONT'
    if az < 67.5:
        return 'FRONT_RIGHT'
    if az < 112.5:
        return 'RIGHT'
    if az < 157.5:
        return 'REAR_RIGHT'
    if az < 202.5:
        return 'REAR'
    if az < 247.5:
        return 'REAR_LEFT'
    if az < 292.5:
        return 'LEFT'
    return 'FRONT_LEFT'


def azimuth_to_haptic4(azimuth_deg: float) -> str:
    az = azimuth_deg % 360.0
    if az >= 315.0 or az < 45.0:
        return 'FRONT'
    if az < 135.0:
        return 'RIGHT'
    if az < 225.0:
        return 'REAR'
    return 'LEFT'


def compute_iou(box_a, box_b) -> float:
    ax1, ay1, ax2, ay2 = box_a
    bx1, by1, bx2, by2 = box_b
    ix1, iy1 = max(ax1, bx1), max(ay1, by1)
    ix2, iy2 = min(ax2, bx2), min(ay2, by2)
    iw, ih = max(0, ix2 - ix1), max(0, iy2 - iy1)
    inter = iw * ih
    if inter <= 0:
        return 0.0
    area_a = max(1, (ax2 - ax1) * (ay2 - ay1))
    area_b = max(1, (bx2 - bx1) * (by2 - by1))
    return inter / float(area_a + area_b - inter)


def get_object_category(class_name: str) -> str:
    if class_name in getattr(config, 'VEHICLE_CLASSES', set()):
        return 'VEHICLE'
    if class_name in getattr(config, 'HUMAN_ANIMAL_CLASSES', set()):
        return 'HUMAN'
    if class_name in getattr(config, 'ROAD_HAZARD_CLASSES', set()):
        return 'ROAD_HAZARD'
    if class_name in getattr(config, 'SMALL_OBJECT_CLASSES', set()):
        return 'SMALL'
    return 'OBSTACLE'


class DetectedObstacle:
    """Đối tượng đã qua xử lý OpenCV + YOLOv8n + Alpha-Beta Tracking + Risk Engine 3 cấp"""
    def __init__(
        self,
        direction: str,
        class_name: str,
        confidence: float,
        bbox,
        distance_level: str,
        is_approaching: bool,
        cam_source: str = None,
        track_id: int = 0,
        azimuth_deg: float = 0.0,
        sector_8: str = 'FRONT',
        distance_m: float = 5.0,
        bbox_ratio: float = 0.0,
        movement_state: str = 'STATIONARY',
        approaching_speed_mps: float = 0.0,
        angular_vel_dps: float = 0.0,
        ttc_sec: float = None,
        risk_score: int = 0,
        risk_level: str = 'NORMAL',
        risk_reason_vn: str = '',
        frames_seen: int = 1,
        is_coasting: bool = False,
        motion_energy: float = 0.0,
        is_identified: bool = True
    ):
        self.direction = direction
        self.cam_source = cam_source or direction
        self.track_id = track_id
        self.class_name = class_name
        self.category = get_object_category(class_name)
        self.is_identified = bool(is_identified) and (class_name != 'obstacle')
        if self.is_identified:
            self.vn_label = config.VIETNAMESE_LABELS.get(class_name, class_name.capitalize())
            self.hud_label = getattr(config, 'HUD_ASCII_LABELS', {}).get(class_name, class_name.upper())
        else:
            if movement_state == 'APPROACHING' or risk_level != 'NORMAL':
                self.vn_label = 'Vật thể đang chuyển động tới'
                self.hud_label = 'VAT THE CHUYEN DONG TOI'
            else:
                self.vn_label = 'Vật thể'
                self.hud_label = 'VAT THE'
        self.confidence = round(float(confidence), 2)
        self.bbox = bbox
        self.bbox_ratio = round(float(bbox_ratio), 3)

        self.azimuth_deg = round(float(azimuth_deg) % 360.0, 1)
        self.sector_8 = sector_8
        self.sector_vn = SECTOR_8_VN.get(sector_8, direction)

        self.distance_m = round(float(distance_m), 2)
        self.distance_level = distance_level
        self.movement_state = movement_state
        self.movement_vn = MOVEMENT_VN.get(movement_state, 'đứng yên')
        self.approaching_speed_mps = round(float(approaching_speed_mps), 2)
        self.angular_vel_dps = round(float(angular_vel_dps), 1)
        self.ttc_sec = round(float(ttc_sec), 2) if ttc_sec is not None else None
        self.is_approaching = bool(is_approaching)
        self.frames_seen = int(frames_seen)
        self.is_coasting = bool(is_coasting)
        self.motion_energy = round(float(motion_energy), 2)

        self.risk_score = int(max(0, min(100, risk_score)))
        self.risk_level = risk_level
        self.risk_label_vn = RISK_LABEL_VN.get(risk_level, 'Bình thường')
        self.risk_reason_vn = risk_reason_vn

    def to_dict(self) -> dict:
        return {
            'track_id': self.track_id,
            'cam_source': self.cam_source,
            'direction': self.direction,
            'sector_8': self.sector_8,
            'sector_vn': self.sector_vn,
            'azimuth_deg': self.azimuth_deg,
            'class_name': self.class_name,
            'category': self.category,
            'is_identified': self.is_identified,
            'vn_label': self.vn_label,
            'hud_label': self.hud_label,
            'confidence': self.confidence,
            'distance_m': self.distance_m,
            'bbox_ratio': self.bbox_ratio,
            'movement_state': self.movement_state,
            'movement_vn': self.movement_vn,
            'approaching_speed_mps': self.approaching_speed_mps,
            'angular_vel_dps': self.angular_vel_dps,
            'ttc_sec': self.ttc_sec,
            'is_approaching': self.is_approaching,
            'motion_energy': self.motion_energy,
            'risk_score': self.risk_score,
            'risk_level': self.risk_level,
            'risk_label_vn': self.risk_label_vn,
            'risk_reason_vn': self.risk_reason_vn,
            'frames_seen': self.frames_seen
        }


class _KinematicTrack:
    __slots__ = (
        'track_id', 'class_name', 'class_votes', 'bbox', 'smooth_bbox', 'confidence', 'area_ratio',
        'last_seen', 'hits', 'missed', 'motion_energy',
        'dist_m', 'v_closing', 'az_deg', 'v_az',
        'risk_level', 'smooth_risk_score', 'history'
    )

    def __init__(self, track_id: int, det: dict, now: float):
        self.track_id = track_id
        self.class_name = det['class_name']
        self.class_votes = deque([det['class_name']], maxlen=5)
        self.bbox = det['bbox']
        self.smooth_bbox = tuple(float(v) for v in det['bbox'])
        self.confidence = det['conf']
        self.area_ratio = det['area_ratio']
        self.motion_energy = det.get('motion_energy', 0.0)
        self.last_seen = now
        self.hits = 1
        self.missed = 0

        self.dist_m = det['dist_m']
        self.v_closing = 0.0
        self.az_deg = det['az_deg']
        self.v_az = 0.0

        self.risk_level = 'NORMAL'
        self.smooth_risk_score = 0.0
        self.history = deque(maxlen=8)
        self.history.append((now, det['dist_m'], det['az_deg'], det['area_ratio']))

    def update(self, det: dict, now: float):
        dt = max(0.08, min(2.0, now - self.last_seen))
        self.last_seen = now
        self.hits += 1
        self.missed = 0
        self.class_votes.append(det['class_name'])
        self.class_name = Counter(self.class_votes).most_common(1)[0][0]
        self.confidence = 0.65 * det['conf'] + 0.35 * self.confidence
        self.area_ratio = 0.60 * det['area_ratio'] + 0.40 * self.area_ratio
        self.motion_energy = 0.60 * det.get('motion_energy', 0.0) + 0.40 * self.motion_energy

        b_alpha = 0.60
        self.smooth_bbox = tuple(
            b_alpha * float(det['bbox'][i]) + (1.0 - b_alpha) * self.smooth_bbox[i]
            for i in range(4)
        )
        self.bbox = tuple(int(round(v)) for v in self.smooth_bbox)

        pred_dist = max(0.25, self.dist_m - self.v_closing * dt)
        residual_d = det['dist_m'] - pred_dist
        self.dist_m = max(0.25, min(25.0, pred_dist + 0.52 * residual_d))
        self.v_closing = max(-18.0, min(22.0, self.v_closing - (0.22 / dt) * residual_d))

        pred_az = (self.az_deg + self.v_az * dt) % 360.0
        residual_az = shortest_angle_diff(det['az_deg'], pred_az)
        self.az_deg = (pred_az + 0.55 * residual_az) % 360.0
        self.v_az = max(-90.0, min(90.0, self.v_az + (0.20 / dt) * residual_az))

        self.history.append((now, self.dist_m, self.az_deg, self.area_ratio))

    def coast(self, now: float):
        dt = max(0.05, min(0.8, now - self.last_seen))
        self.missed += 1
        self.v_closing *= 0.68
        self.v_az *= 0.68
        self.dist_m = max(0.25, min(25.0, self.dist_m - self.v_closing * dt * 0.5))

    def compute_motion_and_ttc(self, now: float):
        if self.hits < 2 or len(self.history) < 2:
            return 0.0, 0.0, 'STATIONARY', None

        ref = self.history[0]
        for s in self.history:
            dt_s = now - s[0]
            if 0.30 <= dt_s <= 1.6:
                ref = s
                break
        t_ref, d_ref, az_ref, area_ref = ref
        t_cur, d_cur, az_cur, area_cur = self.history[-1]
        dt_win = t_cur - t_ref

        # motion_energy nay la ty le % diem anh thuc su thay doi tren nen (0.0 .. 100.0%) sau khi tru nhieu nen median!
        # Vat dung yen thuc su thuong < 4%, vat/nguoi/xe dang di chuyen thuong 7% .. 70%.
        moving_pct = float(self.motion_energy)

        if dt_win >= 0.22:
            win_v = (d_ref - d_cur) / dt_win
            v_eff = 0.50 * self.v_closing + 0.50 * win_v
            scale_ref = math.sqrt(max(area_ref, 1e-5))
            scale_cur = math.sqrt(max(area_cur, 1e-5))
            scale_change = (scale_cur - scale_ref) / scale_ref  # ty le phong to / thu nho tong trong cua so
            exp_rate = scale_change / dt_win
            az_shift = shortest_angle_diff(az_cur, az_ref)
            w_eff = 0.45 * self.v_az + 0.55 * (az_shift / dt_win)
        else:
            v_eff = self.v_closing
            w_eff = self.v_az
            scale_change = 0.0
            exp_rate = 0.0
            az_shift = 0.0

        # Phan tach CHUAN XAC Dung yen vs Chuyen dong bang 3 tin hieu doc lap (chong nhieu rung bbox YOLO):
        min_energy = float(getattr(config, 'MOTION_MIN_ENERGY_PCT', 8.5))
        min_scale  = float(getattr(config, 'MOTION_MIN_SCALE_CHANGE', 0.12))
        min_az     = float(getattr(config, 'MOTION_MIN_AZ_SHIFT_DEG', 7.0))

        # Xe/nguoi co mau dong nhat (vd: oto trang/den) co the it pixel thay doi ben trong box nhung phinh to ro ret!
        # Do area_ratio da qua loc EMA (alpha=0.60), muc scale_change >= 0.78 * min_scale tuong duong ~16% thay doi thuc.
        is_really_moving = (
            moving_pct >= min_energy
            or (abs(scale_change) >= (min_scale * 0.78) and moving_pct >= 3.5)
            or (abs(scale_change) >= 0.15 and dt_win >= 0.25)
            or (abs(v_eff) >= 0.65 and abs(scale_change) >= 0.06 and moving_pct >= 3.5)
            or (abs(az_shift) >= min_az and moving_pct >= 4.5)
        )

        if not is_really_moving:
            return 0.0, 0.0, 'STATIONARY', None

        v_eff = max(-18.0, min(22.0, v_eff))
        app_thr = 0.35 if self.dist_m < 3.5 else 0.55
        rec_thr = -0.38 if self.dist_m < 3.5 else -0.55

        if (v_eff >= app_thr and scale_change >= 0.04 and moving_pct >= 4.0) or (exp_rate >= 0.14 and scale_change >= 0.09 and moving_pct >= 3.5) or (scale_change >= 0.16 and v_eff >= 0.45):
            mv = 'APPROACHING'
            if v_eff < 0.38 and exp_rate >= 0.14:
                v_eff = max(v_eff, round(self.dist_m * exp_rate * 0.75, 2))
        elif (v_eff <= rec_thr and scale_change <= -0.04) or (exp_rate <= -0.14 and scale_change <= -0.09):
            mv = 'RECEDING'
        elif (w_eff >= 9.0 or az_shift >= min_az) and moving_pct >= 5.5:
            mv = 'CROSSING_RIGHT'
        elif (w_eff <= -9.0 or az_shift <= -min_az) and moving_pct >= 5.5:
            mv = 'CROSSING_LEFT'
        elif moving_pct >= 15.0 and v_eff >= 0.25:
            # Nguoi/xe di thang lai gan nhung cham mep khung hinh (khong phong to them duoc) -> van nhan ra TIEN LAI!
            mv = 'APPROACHING'
            v_eff = max(v_eff, 0.50)
        else:
            mv = 'STATIONARY'

        ttc = None
        if mv == 'APPROACHING' and v_eff > 0.25 and self.dist_m > 0.1:
            ttc = min(25.0, self.dist_m / v_eff)

        return v_eff, w_eff, mv, ttc


_TRACK_COMPAT_GROUP = {
    'car': 'FOUR_WHEEL', 'truck': 'FOUR_WHEEL', 'bus': 'FOUR_WHEEL',
    'motorcycle': 'TWO_WHEEL', 'bicycle': 'TWO_WHEEL',
    'cup': 'DRINKWARE', 'wine glass': 'DRINKWARE',
    'chair': 'SEAT', 'couch': 'SEAT', 'bench': 'SEAT',
}


def _classes_track_compatible(cls_a: str, cls_b: str) -> bool:
    if cls_a == cls_b:
        return True
    ga = _TRACK_COMPAT_GROUP.get(cls_a)
    return ga is not None and ga == _TRACK_COMPAT_GROUP.get(cls_b)


class CameraObjectTracker:
    def __init__(self, max_missed: int = 2, max_age_sec: float = 2.4):
        self.max_missed = max_missed
        self.max_age_sec = max_age_sec
        self.tracks = {}
        self._next_id = 1

    def update(self, detections: list, frame_w: int, frame_h: int, now: float) -> list:
        pairs = []
        for d_idx, det in enumerate(detections):
            dx = (det['bbox'][0] + det['bbox'][2]) * 0.5 / max(1.0, float(frame_w))
            dy = (det['bbox'][1] + det['bbox'][3]) * 0.5 / max(1.0, float(frame_h))
            for tid, tr in self.tracks.items():
                if not _classes_track_compatible(tr.class_name, det['class_name']):
                    continue
                iou = compute_iou(det['bbox'], tr.bbox)
                tx = (tr.bbox[0] + tr.bbox[2]) * 0.5 / max(1.0, float(frame_w))
                ty = (tr.bbox[1] + tr.bbox[3]) * 0.5 / max(1.0, float(frame_h))
                cdist = math.hypot(dx - tx, dy - ty)
                same_cls_bonus = 0.25 if tr.class_name == det['class_name'] else 0.0
                if iou >= 0.12 or cdist <= 0.26:
                    score = iou * 2.2 + max(0.0, 1.0 - cdist * 3.0) + same_cls_bonus
                    pairs.append((score, d_idx, tid))

        pairs.sort(key=lambda x: x[0], reverse=True)
        matched_dets = set()
        matched_tids = set()

        for _, d_idx, tid in pairs:
            if d_idx in matched_dets or tid in matched_tids:
                continue
            self.tracks[tid].update(detections[d_idx], now)
            matched_dets.add(d_idx)
            matched_tids.add(tid)

        for d_idx, det in enumerate(detections):
            if d_idx not in matched_dets:
                tid = self._next_id
                self._next_id += 1
                self.tracks[tid] = _KinematicTrack(tid, det, now)
                matched_tids.add(tid)

        to_delete = []
        for tid, tr in self.tracks.items():
            if tid not in matched_tids:
                if tr.hits >= 2 and tr.missed < self.max_missed and (now - tr.last_seen) <= self.max_age_sec:
                    tr.coast(now)
                else:
                    to_delete.append(tid)
        for tid in to_delete:
            del self.tracks[tid]

        active = []
        for tr in self.tracks.values():
            v_eff, w_eff, mv, ttc = tr.compute_motion_and_ttc(now)
            active.append((tr, v_eff, w_eff, mv, ttc))
        return active


class FastLoomingReflex:
    """
    TẦNG PHẢN XẠ NHANH OPENCV (< 2ms/camera, chạy 6 FPS ĐỒNG THỜI cả 3 Camera -> độ trễ < 180ms!):
    Phát hiện tức thì vật thể/bàn tay/xe máy/ô tô lao nhanh vào bất kỳ mắt camera nào
    MÀ KHÔNG PHẢI CHỜ PyTorch YOLO (~1 giây)!
    - Khử nhiễu cảm biến & rung nhẹ bằng ngưỡng nền median.
    - Chống báo giả khi quay đầu (so sánh tỷ lệ vùng chuyển động tập trung vs toàn khung).
    - Tự động mượn nhãn YOLO gần nhất (Người / Xe máy / Ô tô...) nếu có ở cùng hướng!
    """
    def __init__(self):
        self.prev_gray = {}
        self.area_history = {}       # cam -> deque of (t, area_ratio, cx_ratio)
        self.last_motion_score = {}  # cam -> float (ưu tiên lập lịch YOLO cho cam đang có chuyển động!)
        self.consec_hits = {}        # cam -> int (xác thực liên tiếp chống báo giả 1 khung hình)

    def analyze(self, cam_source: str, frame: np.ndarray, recent_yolo_obs: list, now: float):
        if frame is None:
            return None

        h, w = frame.shape[:2]
        # Thu nhỏ 110x75 -> xử lý < 1.2ms trên Pi 4!
        small = cv2.resize(frame, (110, 75))
        gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
        gray_blur = cv2.GaussianBlur(gray, (5, 5), 0)

        prev = self.prev_gray.get(cam_source)
        self.prev_gray[cam_source] = gray_blur
        if prev is None or prev.shape != gray_blur.shape:
            return None

        diff = cv2.absdiff(gray_blur, prev)
        # Dùng phân vị thứ 20 (p20) để loại bỏ chuyển động toàn khung khi người dùng quay đầu mũ
        bg_p20 = float(np.percentile(diff, 20))
        ego_max = float(getattr(config, 'REFLEX_BG_EGO_MAX', 16.0))
        if bg_p20 >= ego_max:
            self.last_motion_score[cam_source] = 0.0
            self.consec_hits[cam_source] = 0
            return None

        thr = max(16.0, min(44.0, bg_p20 * 2.6 + 12.0))
        _, fg = cv2.threshold(diff, thr, 255, cv2.THRESH_BINARY)
        # Gộp các mảng chuyển động gần nhau để tạo thành khối vật thể liền mạch
        kernel = np.ones((3, 3), np.uint8)
        fg = cv2.morphologyEx(fg, cv2.MORPH_CLOSE, kernel)

        moving_pct = (float(np.count_nonzero(fg)) / float(fg.size)) * 100.0
        self.last_motion_score[cam_source] = moving_pct

        min_motion = float(getattr(config, 'REFLEX_MIN_MOTION_PCT', 10.0))
        if moving_pct < min_motion:
            hist = self.area_history.setdefault(cam_source, deque(maxlen=5))
            hist.append((now, 0.0, 0.5))
            self.consec_hits[cam_source] = 0
            return None

        contours, _ = cv2.findContours(fg, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        if not contours:
            self.consec_hits[cam_source] = 0
            return None

        largest = max(contours, key=cv2.contourArea)
        bx, by, bw_s, bh_s = cv2.boundingRect(largest)
        box_area_ratio = float(bw_s * bh_s) / float(110 * 75)
        contour_fill = float(cv2.contourArea(largest)) / max(1.0, float(bw_s * bh_s))

        cx_ratio = (bx + bw_s * 0.5) / 110.0
        hist = self.area_history.setdefault(cam_source, deque(maxlen=5))
        prev_area = hist[-1][1] if hist else 0.0
        prev_t = hist[-1][0] if hist else now
        hist.append((now, box_area_ratio, cx_ratio))

        dt = max(0.08, now - prev_t)
        area_growth = box_area_ratio - prev_area
        growth_rate = area_growth / dt  # tăng diện tích / giây

        high_area = float(getattr(config, 'REFLEX_HIGH_AREA_RATIO', 0.28))
        high_mot  = float(getattr(config, 'REFLEX_HIGH_MOTION_PCT', 18.0))
        pot_area  = float(getattr(config, 'REFLEX_POT_AREA_RATIO', 0.16))
        pot_mot   = float(getattr(config, 'REFLEX_POT_MOTION_PCT', 13.0))
        req_consec = int(getattr(config, 'REFLEX_CONSEC_FRAMES', 2))

        # Điều kiện Phản xạ nhanh (yêu cầu xác thực liên tiếp để chống báo giả quay đầu / chớp sáng):
        # 1) NGUY HIỂM CAO: Vật/xe lao mạnh áp sát đột ngột
        is_high_reflex = (
            (box_area_ratio >= high_area and moving_pct >= high_mot and (area_growth >= 0.07 or growth_rate >= 0.35))
            or (box_area_ratio >= 0.42 and moving_pct >= 26.0 and contour_fill >= 0.30)
        )
        # 2) KHẢ NĂNG NGUY HIỂM: Vật chuyển động rõ đang tiến tới
        is_pot_reflex = (
            box_area_ratio >= pot_area and moving_pct >= pot_mot and (area_growth >= 0.05 or growth_rate >= 0.24)
        )

        if not (is_high_reflex or is_pot_reflex):
            self.consec_hits[cam_source] = max(0, self.consec_hits.get(cam_source, 0) - 1)
            return None

        hits = self.consec_hits.get(cam_source, 0) + 1
        self.consec_hits[cam_source] = hits
        # Chỉ bỏ qua chờ khung thứ 2 nếu vật phủ cực lớn (>55% khung hình, áp sát ngay trước mặt)
        if hits < req_consec and not (box_area_ratio >= 0.55 and moving_pct >= 32.0):
            return None

        # Quy đổi bounding box từ 110x75 về kích thước ảnh gốc (w x h)
        sx = w / 110.0
        sy = h / 75.0
        x1, y1 = int(bx * sx), int(by * sy)
        x2, y2 = int((bx + bw_s) * sx), int((by + bh_s) * sy)

        # Tính phương vị 360° & 8 vùng
        center_deg = getattr(config, 'CAM_AZIMUTH_CENTERS', {
            'FRONT': 0.0, 'REAR_RIGHT': 120.0, 'REAR_LEFT': 240.0
        }).get(cam_source, 0.0)
        span_deg = 120.0 if getattr(config, 'CAMERA_LAYOUT', 'TRI_120') == 'TRI_120' else 90.0
        az_deg = (center_deg + (cx_ratio - 0.5) * span_deg) % 360.0
        sector_8 = azimuth_to_sector8(az_deg)
        haptic_dir = azimuth_to_haptic4(az_deg)

        # Chỉ kế thừa tên cụ thể (Người / Xe máy / Ô tô...) khi YOLO đã nhận diện CHẮC CHẮN (>= ngưỡng tin cậy)
        identify_conf = float(getattr(config, 'CLASS_IDENTIFY_CONF_THRESHOLD', 0.50))
        cls_name = 'obstacle'
        is_identified = False
        best_iou = 0.18
        for yo in (recent_yolo_obs or []):
            if get_object_category(yo.class_name) == 'SMALL':
                continue
            if not getattr(yo, 'is_identified', True) or float(getattr(yo, 'confidence', 0.0)) < identify_conf:
                continue
            iou = compute_iou((x1, y1, x2, y2), yo.bbox)
            if iou > best_iou:
                best_iou = iou
                cls_name = yo.class_name
                is_identified = True

        # Ước lượng nhanh cự ly & tốc độ theo độ phủ & tốc độ phình quang học (Optical Looming)
        est_dist = max(0.30, min(3.5, round(1.85 * (1.0 - min(0.82, math.sqrt(box_area_ratio))) + 0.25, 2)))
        est_speed = max(0.8, min(8.0, round(est_dist * max(0.35, growth_rate * 1.4), 2)))
        est_ttc = round(est_dist / max(0.5, est_speed), 2)

        if is_high_reflex:
            risk_level = 'HIGH_DANGER'
            risk_score = min(98, int(82 + min(16, moving_pct * 0.45)))
            dist_level = 'CRITICAL'
            reason = f'phản xạ nhanh: lao tới đột ngột ({moving_pct:.0f}% chuyển động)'
        else:
            risk_level = 'POTENTIAL_DANGER'
            risk_score = min(66, int(48 + min(18, moving_pct * 0.6)))
            dist_level = 'WARNING'
            reason = f'phản xạ nhanh: đang tiến gần ({moving_pct:.0f}% chuyển động)'

        obs = DetectedObstacle(
            direction=haptic_dir,
            class_name=cls_name,
            confidence=0.88,
            bbox=(x1, y1, x2, y2),
            distance_level=dist_level,
            is_approaching=True,
            cam_source=cam_source,
            track_id=8000 + abs(hash(cam_source)) % 100,
            azimuth_deg=az_deg,
            sector_8=sector_8,
            distance_m=est_dist,
            bbox_ratio=box_area_ratio,
            movement_state='APPROACHING',
            approaching_speed_mps=est_speed,
            angular_vel_dps=0.0,
            ttc_sec=est_ttc,
            risk_score=risk_score,
            risk_level=risk_level,
            risk_reason_vn=reason,
            frames_seen=2,
            motion_energy=moving_pct,
            is_identified=is_identified
        )
        return obs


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


# Ánh xạ lớp Open Images V7 (601 lớp) sang nhãn chuẩn đa ngữ cảnh Tiếng Việt (CHÍNH XÁC, KHÔNG GÁN BỪA)
OIV7_TRAFFIC_MAP = {
    'Stairs':       'stairs',
    'Street light': 'utility_pole',
    'Tower':        'utility_pole',
    'Traffic sign': 'stop sign',
    'Traffic light':'traffic light',
    'Stop sign':    'stop sign',
}

OIV7_INDOOR_MAP = {
    # Đồ uống & bàn ăn
    'Bottle':            'bottle',
    'Coffee cup':        'cup',
    'Mug':               'cup',
    'Measuring cup':     'cup',
    'Wine glass':        'wine glass',
    'Bowl':              'bowl',
    'Mixing bowl':       'bowl',
    'Plate':             'plate',
    'Tableware':         'plate',
    'Chopsticks':        'chopsticks',
    'Spoon':             'spoon',
    'Fork':              'fork',
    'Knife':             'knife',
    'Kitchen knife':     'knife',
    'Kettle':            'kettle',
    'Teapot':            'kettle',
    # Điện tử & cá nhân
    'Mobile phone':      'cell phone',
    'Telephone':         'cell phone',
    'Corded phone':      'cell phone',
    'Tablet computer':   'cell phone',
    'Laptop':            'laptop',
    'Computer keyboard': 'keyboard',
    'Computer mouse':    'mouse',
    'Computer monitor':  'tv',
    'Remote control':    'remote',
    'Headphones':        'headphones',
    'Watch':             'watch',
    'Clock':             'clock',
    'Wall clock':        'clock',
    'Alarm clock':       'clock',
    'Digital clock':     'clock',
    'Glasses':           'glasses',
    'Sunglasses':        'glasses',
    'Goggles':           'glasses',
    'Book':              'book',
    'Pen':               'pen',
    'Pencil case':       'pen',
    'Ruler':             'ruler',
    'Scissors':          'scissors',
    'Toothbrush':        'toothbrush',
    # Hộp / đồ y tế / gia dụng
    'Medical equipment': 'medicine_box',
    'Band-aid':          'medicine_box',
    'Box':               'box',
    'Tin can':           'can',
    'Soap dispenser':    'soap_dispenser',
    'Towel':             'towel',
    'Paper towel':       'towel',
    'Pillow':            'pillow',
    'Lamp':              'lamp',
    'Flashlight':        'lamp',
    'Ceiling fan':       'fan',
    'Mechanical fan':    'fan',
    'Power plugs and sockets': 'power_outlet',
    'Light switch':      'light_switch',
    'Umbrella':          'umbrella',
    'Backpack':          'backpack',
    'Handbag':           'handbag',
    'Suitcase':          'suitcase',
    'Briefcase':         'bag',
    'Luggage and bags':  'bag',
    'Footwear':          'footwear',
    'Boot':              'footwear',
    'Sandal':            'footwear',
    'Flowerpot':         'potted plant',
    # Nội thất & lối đi
    'Chair':             'chair',
    'Stool':             'chair',
    'Bench':             'bench',
    'Couch':             'couch',
    'Sofa bed':          'couch',
    'Studio couch':      'couch',
    'Bed':               'bed',
    'Infant bed':        'bed',
    'Desk':              'dining table',
    'Table':             'dining table',
    'Coffee table':      'dining table',
    'Kitchen & dining room table': 'dining table',
    'Door':              'door',
    'Door handle':       'door',
    'Stairs':            'stairs',
}

# Ánh xạ lớp Trang phục OIV7 -> (Tên tiếng Việt, nhóm bộ phận UPPER / LOWER / FULL / ACCESSORY / GENERIC)
OIV7_CLOTHING_MAP = {
    'Shirt':     ('Áo',            'UPPER'),
    'Jacket':    ('Áo khoác',      'UPPER'),
    'Coat':      ('Áo choàng',     'UPPER'),
    'Suit':      ('Áo vest',       'UPPER'),
    'Trousers':  ('Quần dài',      'LOWER'),
    'Jeans':     ('Quần jean',     'LOWER'),
    'Shorts':    ('Quần đùi',      'LOWER'),
    'Dress':     ('Váy liền',      'FULL'),
    'Skirt':     ('Chân váy',      'LOWER'),
    'Miniskirt': ('Chân váy ngắn', 'LOWER'),
    'Swimwear':  ('Đồ bơi',        'FULL'),
    'Clothing':  ('Quần áo',       'GENERIC'),
    'Hat':       ('Mũ',            'ACCESSORY'),
    'Sun hat':   ('Mũ rộng vành',  'ACCESSORY'),
    'Cowboy hat':('Mũ',            'ACCESSORY'),
    'Scarf':     ('Khăn choàng',   'ACCESSORY'),
    'Tie':       ('Cà vạt',        'ACCESSORY'),
    'Sock':      ('Tất',           'ACCESSORY'),
    'Glove':     ('Găng tay',      'ACCESSORY'),
    'Boot':      ('Giày bốt',      'ACCESSORY'),
    'Sandal':    ('Dép xăng đan',  'ACCESSORY'),
    'Footwear':  ('Giày dép',      'ACCESSORY'),
}

OIV7_PERSON_CLASSES = {'Person', 'Man', 'Woman', 'Boy', 'Girl', 'Human body'}


class AIDetector:
    def __init__(self):
        self.model = None
        self.model_backend = "NONE"
        self.model_imgsz = int(getattr(config, 'AI_IMG_SIZE', 320))
        self.oiv7_model = None
        self.oiv7_imgsz = int(getattr(config, 'AI_IMG_SIZE', 320))
        self._oiv7_load_tried = False
        self.pothole_model = None
        self.pothole_imgsz = int(getattr(config, 'POTHOLE_IMG_SIZE', 256))
        self._pothole_load_tried = False
        self.indoor_custom_model = None
        self.indoor_custom_imgsz = int(getattr(config, 'AI_IMG_SIZE', 320))
        self._indoor_custom_load_tried = False
        self._front_aux_tick = 0

        self.trackers = {}
        self.cam_optical_state = {}
        self.prev_gray_frames = {}
        self._clahe = cv2.createCLAHE(clipLimit=1.8, tileGridSize=(6, 6))
        self._gamma_lut_dark = np.array([min(255, int(round(((i / 255.0) ** 0.74) * 255.0))) for i in range(256)], dtype=np.uint8)
        self._tof_sensor = None
        self._init_tof_sensor()
        self._init_model()

    def _init_tof_sensor(self):
        """Hỗ trợ tùy chọn cảm biến khoảng cách Laser ToF VL53L0X trên I2C (nếu có gắn phần cứng)"""
        try:
            import board
            import busio
            import adafruit_vl53l0x
            i2c = busio.I2C(board.SCL, board.SDA)
            self._tof_sensor = adafruit_vl53l0x.VL53L0X(i2c)
            logger.info("Đã kích hoạt cảm biến khoảng cách Laser ToF VL53L0X trên I2C.")
        except Exception:
            self._tof_sensor = None

    def read_tof_distance_m(self):
        if self._tof_sensor is None:
            return None
        try:
            mm = int(self._tof_sensor.range)
            if 50 <= mm <= 2200:
                return round(mm / 1000.0, 2)
        except Exception:
            pass
        return None

    def detect_clothing_and_persons(self, frame: np.ndarray):
        """
        1 lượt suy luận duy nhất trên YOLOv8n-OIV7 NCNN @320px để lấy ĐỒNG THỜI:
          - Danh sách món trang phục (kèm nhóm UPPER/LOWER/FULL/ACCESSORY)
          - Danh sách khung người (Person/Man/Woman/Boy/Girl) phục vụ tách vùng Áo & Quần!
        """
        if frame is None or not self._ensure_oiv7():
            return [], []
        h, w = frame.shape[:2]
        proc = self.preprocess_frame(frame)
        items = []
        person_boxes = []
        try:
            res = self.oiv7_model.predict(
                source=proc,
                conf=0.20,
                iou=0.45,
                verbose=False,
                imgsz=self.oiv7_imgsz,
            )
            for r in res:
                for box in r.boxes:
                    raw_cls = self.oiv7_model.names[int(box.cls[0])]
                    x1, y1, x2, y2 = map(int, box.xyxy[0])
                    x1, y1 = max(0, x1), max(0, y1)
                    x2, y2 = min(w - 1, x2), min(h - 1, y2)
                    if x2 <= x1 + 12 or y2 <= y1 + 12:
                        continue
                    conf_val = float(box.conf[0])

                    if raw_cls in OIV7_PERSON_CLASSES and conf_val >= 0.25:
                        person_boxes.append((x1, y1, x2, y2))
                        continue

                    mapped = OIV7_CLOTHING_MAP.get(raw_cls)
                    if not mapped:
                        continue
                    vn_name, part = mapped
                    priority_boost = 0.0 if part == 'GENERIC' else (0.15 if part in ('UPPER', 'LOWER', 'FULL') else 0.0)
                    items.append({
                        'raw_class': raw_cls,
                        'vn_label': vn_name,
                        'part': part,
                        'conf': round(min(0.99, conf_val + priority_boost), 2),
                        'bbox': (x1, y1, x2, y2),
                    })
        except Exception as e:
            logger.debug(f"Lỗi detect_clothing_and_persons: {e}")
        return items, person_boxes

    def detect_clothing_items(self, frame: np.ndarray) -> list:
        """Tương thích ngược: trả về danh sách trang phục từ YOLOv8n-OIV7 NCNN."""
        items, _ = self.detect_clothing_and_persons(frame)
        return items

    def _load_yolo_prefer_ncnn(self, ncnn_dir: str, pt_path: str, label: str, default_imgsz: int = 320):
        if not YOLO_AVAILABLE:
            return None, "NONE", default_imgsz
        os.environ.setdefault("YOLO_CONFIG_DIR", "/tmp/Ultralytics")
        use_ncnn = bool(getattr(config, 'AI_USE_NCNN', True))
        if use_ncnn and ncnn_dir and os.path.isdir(ncnn_dir) and os.path.exists(os.path.join(ncnn_dir, "model.ncnn.param")):
            try:
                actual_sz = _read_ncnn_imgsz(ncnn_dir, default_imgsz)
                logger.info(f"Đang nạp {label} (NCNN ARM64 @{actual_sz}px): [{ncnn_dir}]...")
                m = YOLO(ncnn_dir, task="detect")
                logger.info(f"Đã nạp thành công {label} (NCNN @{actual_sz}px).")
                return m, "NCNN", actual_sz
            except Exception as e:
                logger.warning(f"Lỗi nạp {label} NCNN ({e}), chuyển sang .pt...")
        if pt_path and os.path.exists(pt_path):
            try:
                logger.info(f"Đang nạp {label} (PyTorch @{default_imgsz}px): [{pt_path}]...")
                m = YOLO(pt_path)
                logger.info(f"Đã nạp thành công {label} (PyTorch).")
                return m, "PYTORCH", default_imgsz
            except Exception as e:
                logger.warning(f"Không thể nạp {label} ({e}).")
        return None, "NONE", default_imgsz

    def _init_model(self):
        ncnn_dir = getattr(config, 'AI_NCNN_MODEL_PATH', '')
        pt_path = config.AI_MODEL_PATH if os.path.exists(config.AI_MODEL_PATH) else "yolov8n.pt"
        self.model, self.model_backend, self.model_imgsz = self._load_yolo_prefer_ncnn(
            ncnn_dir, pt_path, "YOLOv8n COCO 80-class", int(getattr(config, 'AI_IMG_SIZE', 320))
        )

    def _ensure_oiv7(self):
        if self.oiv7_model is not None:
            return True
        if self._oiv7_load_tried:
            return False
        self._oiv7_load_tried = True
        self.oiv7_model, _, self.oiv7_imgsz = self._load_yolo_prefer_ncnn(
            getattr(config, 'OIV7_NCNN_MODEL_PATH', ''),
            getattr(config, 'OIV7_MODEL_PATH', ''),
            "YOLOv8n-OIV7 (Đồ hàng ngày / Trang phục / Thềm / Cột)",
            int(getattr(config, 'AI_IMG_SIZE', 320))
        )
        return self.oiv7_model is not None

    def _ensure_pothole(self):
        if self.pothole_model is not None:
            return True
        if self._pothole_load_tried:
            return False
        self._pothole_load_tried = True
        self.pothole_model, _, self.pothole_imgsz = self._load_yolo_prefer_ncnn(
            getattr(config, 'POTHOLE_NCNN_MODEL_PATH', ''),
            getattr(config, 'POTHOLE_MODEL_PATH', ''),
            "Pothole-YOLOv8 (Hố/Ổ gà)",
            int(getattr(config, 'POTHOLE_IMG_SIZE', 256))
        )
        return self.pothole_model is not None

    def _ensure_indoor_custom(self):
        if self.indoor_custom_model is not None:
            return True
        if self._indoor_custom_load_tried:
            return False
        self._indoor_custom_load_tried = True
        self.indoor_custom_model, _, self.indoor_custom_imgsz = self._load_yolo_prefer_ncnn(
            getattr(config, 'INDOOR_CUSTOM_NCNN_MODEL_PATH', ''),
            getattr(config, 'INDOOR_CUSTOM_MODEL_PATH', ''),
            "YOLOv8n-IndoorCustom (Đồ dùng fine-tune)",
            int(getattr(config, 'AI_IMG_SIZE', 320))
        )
        return self.indoor_custom_model is not None

    def preprocess_frame(self, frame: np.ndarray) -> np.ndarray:
        """
        TẦNG 1 — TIỀN XỬ LÝ ẢNH THÍCH NGHI (ADAPTIVE ILLUMINATION ENHANCER, < 2ms trên Pi 4):
        - Đo độ sáng & dải tương phản thực tế:
          + Nếu ảnh ĐỦ SÁNG & RÕ NÉT -> giữ nguyên ảnh gốc sạch (KHÔNG khuếch đại nhiễu JPEG bằng Unsharp Mask!).
          + Nếu ảnh TỐI (mean < 82) -> nâng gamma nhẹ + CLAHE trên kênh L (không gian LAB).
          + Nếu ảnh NGƯỢC SÁNG / TƯƠNG PHẢN THẤP -> chỉ áp dụng CLAHE nhẹ trên kênh L để cứu chi tiết vùng tối.
        """
        if frame is None or not getattr(config, 'ENABLE_OPENCV_PREPROCESS', True):
            return frame
        try:
            # Ước lượng nhanh trên bản thu nhỏ
            small_g = cv2.cvtColor(cv2.resize(frame, (64, 48)), cv2.COLOR_BGR2GRAY)
            mean_l = float(np.mean(small_g))
            p5, p95 = float(np.percentile(small_g, 5)), float(np.percentile(small_g, 95))
            dyn_range = p95 - p5

            if 82.0 <= mean_l <= 195.0 and dyn_range >= 88.0:
                # Điều kiện sáng tốt -> ảnh nguyên bản cho độ tin cậy YOLO cao nhất!
                return frame

            work = cv2.LUT(frame, self._gamma_lut_dark) if mean_l < 82.0 else frame
            lab = cv2.cvtColor(work, cv2.COLOR_BGR2LAB)
            l_ch, a_ch, b_ch = cv2.split(lab)
            l_eq = self._clahe.apply(l_ch)
            return cv2.cvtColor(cv2.merge((l_eq, a_ch, b_ch)), cv2.COLOR_LAB2BGR)
        except Exception:
            return frame

    def _compute_motion_map(self, cam_source: str, frame: np.ndarray):
        """
        Tầng 3 — Mặt nạ chuyển động nhị phân OpenCV khử nhiễu nền (Background-Compensated Motion Mask):
        Trừ mức nhiễu nền median (do cảm biến ISO / tự động phơi sáng), trả về mặt nạ điểm ảnh
        thực sự chuyển động (0 hoặc 255) -> đo chính xác % pixel chuyển động trong mỗi bounding box!
        """
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        gray_blur = cv2.GaussianBlur(gray, (5, 5), 0)
        prev = self.prev_gray_frames.get(cam_source)
        self.prev_gray_frames[cam_source] = gray_blur
        if prev is None or prev.shape != gray_blur.shape:
            return None
        diff = cv2.absdiff(gray_blur, prev)
        bg_noise = float(np.percentile(diff, 20))
        thr = max(12.0, min(38.0, bg_noise * 2.6 + 8.0))
        _, fg_mask = cv2.threshold(diff, thr, 255, cv2.THRESH_BINARY)
        return fg_mask

    def _compute_azimuth(self, cam_source: str, x1: int, x2: int, frame_w: int) -> float:
        center_deg = getattr(config, 'CAM_AZIMUTH_CENTERS', {
            'FRONT': 0.0, 'REAR_RIGHT': 120.0, 'REAR_LEFT': 240.0,
            'RIGHT': 90.0, 'REAR': 180.0, 'LEFT': 270.0
        }).get(cam_source, 0.0)
        span_deg = 120.0 if getattr(config, 'CAMERA_LAYOUT', 'TRI_120') == 'TRI_120' else 90.0
        cx_ratio = ((x1 + x2) * 0.5) / max(1.0, float(frame_w))
        offset_deg = (cx_ratio - 0.5) * span_deg
        return (center_deg + offset_deg) % 360.0

    def _estimate_distance_m(self, class_name: str, bbox, frame_w: int, frame_h: int) -> float:
        x1, y1, x2, y2 = bbox
        bw = max(6.0, float(x2 - x1))
        bh = max(6.0, float(y2 - y1))
        area_ratio = (bw * bh) / max(1.0, float(frame_w * frame_h))

        hfov_rad = math.radians(float(getattr(config, 'CAM_HFOV_DEG', 100.0)))
        f_px = (frame_w * 0.5) / max(0.15, math.tan(hfov_rad * 0.5))

        real_h = float(getattr(config, 'OBJECT_REAL_HEIGHT_M', {}).get(class_name, 0.55))
        real_w = float(getattr(config, 'OBJECT_REAL_WIDTH_M', {}).get(class_name, 0.45))

        dist_h = (real_h * f_px) / bh
        dist_w = (real_w * f_px) / bw

        clipped_top = y1 <= 5
        clipped_bot = y2 >= frame_h - 5
        clipped_h = (x1 <= 5) or (x2 >= frame_w - 5)

        if (clipped_top or clipped_bot) and clipped_h:
            dist = min(dist_w, max(0.30, 1.35 * (1.0 - min(0.75, area_ratio))))
        elif clipped_bot and not clipped_top and class_name == 'person':
            dist_upper = (0.95 * f_px) / bh
            dist = 0.55 * dist_w + 0.45 * dist_upper
        elif clipped_top or clipped_bot:
            dist = 0.65 * dist_w + 0.35 * dist_h
        elif clipped_h:
            dist = dist_h
        else:
            dist = 0.72 * dist_h + 0.28 * dist_w

        if area_ratio >= 0.62:
            dist = min(dist, max(0.28, 0.95 * (1.0 - area_ratio) + 0.25))

        # Hợp nhất với khoảng cách mặt phẳng đất (Ground-Plane Contact y2) cho đối tượng đứng trên mặt đường
        # giúp ổn định cự ly ngay cả khi người/xe bị che khuất một phần!
        if class_name in ('person', 'car', 'motorcycle', 'bus', 'truck', 'bicycle', 'dog', 'pothole'):
            if not clipped_bot and y2 > int(frame_h * 0.52):
                vfov_rad = math.radians(float(getattr(config, 'CAM_VFOV_DEG', 74.0)))
                fy = (frame_h * 0.5) / max(0.15, math.tan(vfov_rad * 0.5))
                horizon_y = frame_h * 0.45
                dy_ground = max(6.0, float(y2) - horizon_y)
                cam_height_m = 1.55
                dist_ground = (cam_height_m * fy) / dy_ground
                if 0.4 <= dist_ground <= 18.0:
                    w_gp = 0.40 if (clipped_top or clipped_h) else 0.25
                    dist = (1.0 - w_gp) * dist + w_gp * dist_ground

        return max(0.25, min(25.0, dist))

    def _check_strict_lens_occlusion(self, cam_source: str, frame: np.ndarray,
                                     obstacles: list, now: float, frame_motion: float = 0.0):
        """
        Chỉ báo 'Vật cản lao sát ống kính' khi có chuyển động tiến lại thực sự áp sát che kín ống kính
        (không bao giờ báo giả khi đặt mũ đứng yên trước bàn, ghế, cặp sách hay tường phòng!).
        """
        st = self.cam_optical_state.setdefault(cam_source, {
            'baseline_lap': None,
            'baseline_luma': None,
            'last_approach_t': 0.0,
            'last_approach_cls': 'obstacle',
            'last_approach_identified': False,
            'last_approach_az': None
        })

        h, w = frame.shape[:2]
        small = cv2.resize(frame, (88, 60))
        gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
        lap_var = float(cv2.Laplacian(gray, cv2.CV_64F).var())
        luma = float(np.mean(gray))
        edges = cv2.Canny(gray, 40, 110)
        edge_density = float(np.count_nonzero(edges)) / float(edges.size)

        # Chỉ ghi nhận khi có vật ĐANG TIẾN LẠI GẦN ở cự ly gần (< 1.4m)
        approaching_close = [
            o for o in obstacles
            if (not o.is_coasting) and o.movement_state == 'APPROACHING' and o.distance_m <= 1.4
        ]
        if approaching_close:
            top_c = min(approaching_close, key=lambda o: o.distance_m)
            st['last_approach_t'] = now
            st['last_approach_cls'] = top_c.class_name
            st['last_approach_identified'] = bool(getattr(top_c, 'is_identified', False))
            st['last_approach_az'] = top_c.azimuth_deg
            return None

        if st['baseline_lap'] is None:
            if lap_var >= 45.0 and edge_density >= 0.03:
                st['baseline_lap'] = lap_var
                st['baseline_luma'] = max(30.0, luma)
            return None

        recently_approaching = (now - st['last_approach_t']) <= 2.2
        is_blocked = (lap_var < 14.0 and edge_density < 0.014) or (luma < st['baseline_luma'] * 0.28 and lap_var < 20.0)

        # Chỉ kích hoạt nếu vừa có vật lao tới HOẶC vừa có >= 18% diện tích khung hình chuyển động mạnh che ống kính!
        if is_blocked and (recently_approaching or frame_motion >= 18.0):
            center_deg = getattr(config, 'CAM_AZIMUTH_CENTERS', {
                'FRONT': 0.0, 'REAR_RIGHT': 120.0, 'REAR_LEFT': 240.0
            }).get(cam_source, 0.0)
            az_deg = st['last_approach_az'] if (recently_approaching and st['last_approach_az'] is not None) else center_deg
            occ_identified = bool(recently_approaching and st.get('last_approach_identified', False))
            cls_name = st['last_approach_cls'] if occ_identified else 'obstacle'
            sector_8 = azimuth_to_sector8(az_deg)
            haptic_dir = azimuth_to_haptic4(az_deg)

            return DetectedObstacle(
                direction=haptic_dir,
                class_name=cls_name,
                confidence=0.92,
                bbox=(8, 8, w - 8, h - 8),
                distance_level='CRITICAL',
                is_approaching=True,
                cam_source=cam_source,
                track_id=9000 + abs(hash(cam_source)) % 100,
                azimuth_deg=az_deg,
                sector_8=sector_8,
                distance_m=0.30,
                bbox_ratio=0.90,
                movement_state='APPROACHING',
                approaching_speed_mps=1.0,
                angular_vel_dps=0.0,
                ttc_sec=0.30,
                risk_score=92,
                risk_level='HIGH_DANGER',
                risk_reason_vn='lao sát che kín ống kính (< 0.3m)',
                frames_seen=3,
                is_identified=occ_identified
            )

        if lap_var >= 40.0 and edge_density >= 0.025:
            st['baseline_lap'] = 0.94 * st['baseline_lap'] + 0.06 * lap_var
            st['baseline_luma'] = 0.94 * st['baseline_luma'] + 0.06 * luma
        return None

    def _evaluate_risk_with_hysteresis(
        self,
        class_name: str,
        sector_8: str,
        dist_m: float,
        bbox_ratio: float,
        move_state: str,
        v_approach: float,
        ttc_sec,
        confidence: float,
        hits: int,
        prev_level: str = 'NORMAL',
        prev_score: float = 0.0,
        motion_energy: float = 0.0
    ):
        """
        ĐÁNH GIÁ NGUY HIỂM CHUẨN ĐỘNG HỌC (MOTION-FIRST COLLISION RISK ENGINE):
        - Nguy hiểm thực sự = vật thể ĐANG CHUYỂN ĐỘNG TIẾN TỚI / LAO VÀO / CẮT NGANG SÁT người dùng!
        - Cặp sách, ba lô, ghế, bàn, tường, người ĐỨNG YÊN xung quanh -> LUÔN LÀ 'Bình thường' (Xanh, im lặng),
          chỉ cảnh báo khi thực sự có chuyển động tiến gần / lao vào hoặc người dùng đi thẳng vào vật cản phía trước!
        """
        category = get_object_category(class_name)

        # 1. Đồ cá nhân / đồ vật nhỏ (ba lô, cặp sách, vali, chai, cốc, laptop, điện thoại...):
        #    Đứng yên hoặc gần bên cạnh -> LUÔN BÌNH THƯỜNG! Chỉ cảnh báo nếu bị ném/lao cực nhanh thẳng vào mặt!
        if category == 'SMALL':
            if move_state == 'APPROACHING' and v_approach >= 2.0 and dist_m <= 1.0 and motion_energy >= 16.0:
                return 60, 60.0, 'POTENTIAL_DANGER', 'WARNING', f'vật bay/lao tới nhanh ({v_approach:.1f} m/s)'
            score = int(round(max(3.0, min(22.0, (2.0 - min(2.0, dist_m)) * 10.0))))
            return score, float(score), 'NORMAL', 'FAR', f'đồ vật tĩnh ({dist_m:.1f}m)'

        # 1.5. Hiểm họa mặt đường & hạ tầng tĩnh (Hố/Ổ gà, Thềm/Bậc thang, Cột điện):
        #      Những vật này ĐỨNG YÊN nhưng cực kỳ nguy hiểm với người khiếm thị khi nằm trên hướng đi phía trước!
        if category == 'ROAD_HAZARD':
            in_front_path = sector_8 in ('FRONT', 'FRONT_LEFT', 'FRONT_RIGHT')
            if in_front_path and dist_m <= 1.4:
                return 82, 82.0, 'HIGH_DANGER', 'CRITICAL', f'hiểm họa đường đi rất gần ({dist_m:.1f}m)'
            if in_front_path and dist_m <= 3.0:
                return 56, 56.0, 'POTENTIAL_DANGER', 'WARNING', f'chú ý phía trước ({dist_m:.1f}m)'
            return 28, 28.0, 'NORMAL', 'FAR', f'ở xa ({dist_m:.1f}m)'

        # 2. Vật thể ĐANG ĐI RA XA -> LUÔN BÌNH THƯỜNG (không nguy hiểm)
        if move_state == 'RECEDING':
            score = int(round(max(2.0, min(24.0, (2.5 - min(2.5, dist_m)) * 9.0))))
            return score, float(score), 'NORMAL', 'FAR', 'đang đi ra xa (an toàn)'

        threat_w = float(getattr(config, 'CLASS_THREAT_WEIGHT', {}).get(class_name, 0.80))
        is_vehicle = (category == 'VEHICLE')
        is_human = (category == 'HUMAN')

        pot_in = int(getattr(config, 'RISK_SCORE_POTENTIAL', 45))
        pot_out = pot_in - 8
        high_in = int(getattr(config, 'RISK_SCORE_HIGH', 75))
        high_out = high_in - 10

        # 3. Vật thể ĐỨNG YÊN (STATIONARY):
        #    - Với người khiếm thị: xe đỗ / người đứng chắn trực tiếp LỐI ĐI CHÍNH DIỆN phía trước (FRONT)
        #      VẪN PHẢI CẢNH BÁO kịp thời để tránh đâm vào!
        #    - Vật cản/người/xe đứng yên ở 2 bên / phía sau hoặc ở xa -> BÌNH THƯỜNG (im lặng, không báo rác).
        if move_state == 'STATIONARY':
            in_direct_front = (sector_8 == 'FRONT')
            if is_vehicle and in_direct_front and dist_m <= 1.15:
                raw_score = 78.0
                reason_vn = f'phương tiện chắn sát phía trước ({dist_m:.1f}m)'
            elif is_vehicle and in_direct_front and dist_m <= 2.40:
                raw_score = 54.0
                reason_vn = f'phương tiện chắn lối đi phía trước ({dist_m:.1f}m)'
            elif is_human and in_direct_front and dist_m <= 0.78:
                raw_score = 76.0
                reason_vn = f'người đứng rất sát phía trước ({dist_m:.1f}m)'
            elif is_human and in_direct_front and dist_m <= 1.45:
                raw_score = 50.0
                reason_vn = f'người chắn lối đi phía trước ({dist_m:.1f}m)'
            elif category == 'OBSTACLE' and in_direct_front and dist_m <= 0.90:
                raw_score = 50.0
                reason_vn = f'vật cản chắn sát phía trước ({dist_m:.1f}m)'
            else:
                raw_score = max(4.0, min(28.0, (3.0 - min(3.0, dist_m)) * 8.5))
                reason_vn = f'đứng yên ({dist_m:.1f}m - an toàn)'
            risk_score = int(round(raw_score))
            risk_level = 'HIGH_DANGER' if risk_score >= high_in else ('POTENTIAL_DANGER' if risk_score >= pot_in else 'NORMAL')
            dist_level = 'CRITICAL' if risk_level == 'HIGH_DANGER' else ('WARNING' if risk_level == 'POTENTIAL_DANGER' else 'FAR')
            return risk_score, raw_score, risk_level, dist_level, reason_vn

        # 4. VẬT THỂ ĐANG CHUYỂN ĐỘNG CẮT NGANG (CROSSING_LEFT / CROSSING_RIGHT):
        if move_state in ('CROSSING_LEFT', 'CROSSING_RIGHT'):
            if is_vehicle and dist_m <= 2.2:
                raw_score = 78.0
                reason_vn = f'xe cắt ngang rất gần ({dist_m:.1f}m)'
            elif is_vehicle and dist_m <= 4.5:
                raw_score = 54.0
                reason_vn = f'xe cắt ngang ({dist_m:.1f}m)'
            elif is_human and dist_m <= 1.5 and sector_8 in ('FRONT', 'FRONT_LEFT', 'FRONT_RIGHT'):
                raw_score = 48.0
                reason_vn = f'người cắt ngang sát phía trước ({dist_m:.1f}m)'
            else:
                raw_score = 26.0
                reason_vn = f'di chuyển ngang ({dist_m:.1f}m)'
        else:
            # 5. VẬT THỂ ĐANG TIẾN LẠI / LAO VÀO NGƯỜI DÙNG (APPROACHING — TRỌNG TÂM ĐÁNH GIÁ NGUY HIỂM!):
            reason_parts = []
            if is_vehicle:
                v_hi_ttc  = float(getattr(config, 'VEHICLE_HIGH_TTC_SEC', 2.2))
                v_hi_dist = float(getattr(config, 'VEHICLE_HIGH_DIST_M', 2.5))
                v_hi_spd  = float(getattr(config, 'VEHICLE_HIGH_SPEED_MPS', 0.8))
                v_fa_dist = float(getattr(config, 'VEHICLE_FAST_DIST_M', 5.0))
                v_fa_spd  = float(getattr(config, 'VEHICLE_FAST_SPEED_MPS', 2.2))
                v_po_ttc  = float(getattr(config, 'VEHICLE_POT_TTC_SEC', 4.5))
                v_po_dist = float(getattr(config, 'VEHICLE_POT_DIST_M', 5.0))

                if (ttc_sec is not None and ttc_sec <= v_hi_ttc) or (dist_m <= v_hi_dist and v_approach >= v_hi_spd) or (dist_m <= v_fa_dist and v_approach >= v_fa_spd):
                    raw_score = 86.0 + min(14.0, v_approach * 3.0)
                    reason_parts.append(f'phương tiện lao nhanh ({v_approach:.1f} m/s, TTC {ttc_sec:.1f}s)' if ttc_sec else f'phương tiện tiến sát ({v_approach:.1f} m/s)')
                elif (ttc_sec is not None and ttc_sec <= v_po_ttc) or (dist_m <= v_po_dist and v_approach >= 0.4):
                    raw_score = 52.0 + min(16.0, v_approach * 4.0)
                    reason_parts.append(f'phương tiện đang tiến lại ({v_approach:.1f} m/s)')
                else:
                    raw_score = 30.0
                    reason_parts.append(f'phương tiện còn xa ({dist_m:.1f}m)')
            elif is_human:
                h_hi_ttc  = float(getattr(config, 'HUMAN_HIGH_TTC_SEC', 1.6))
                h_hi_dist = float(getattr(config, 'HUMAN_HIGH_DIST_M', 1.2))
                h_hi_spd  = float(getattr(config, 'HUMAN_HIGH_SPEED_MPS', 0.6))
                h_fa_dist = float(getattr(config, 'HUMAN_FAST_DIST_M', 2.2))
                h_fa_spd  = float(getattr(config, 'HUMAN_FAST_SPEED_MPS', 1.6))
                h_po_ttc  = float(getattr(config, 'HUMAN_POT_TTC_SEC', 3.5))
                h_po_dist = float(getattr(config, 'HUMAN_POT_DIST_M', 2.8))

                if (ttc_sec is not None and ttc_sec <= h_hi_ttc) or (dist_m <= h_hi_dist and v_approach >= h_hi_spd) or (dist_m <= h_fa_dist and v_approach >= h_fa_spd):
                    raw_score = 82.0 + min(14.0, v_approach * 4.0)
                    reason_parts.append(f'tiến rất sát ({v_approach:.1f} m/s)')
                elif (ttc_sec is not None and ttc_sec <= h_po_ttc) or (dist_m <= h_po_dist and v_approach >= 0.4):
                    raw_score = 48.0 + min(16.0, (3.0 - min(3.0, dist_m)) * 6.0)
                    reason_parts.append(f'đang tiến lại gần ({v_approach:.1f} m/s)')
                else:
                    raw_score = 26.0
                    reason_parts.append(f'đang đi lại từ xa ({dist_m:.1f}m)')
            else:
                # Vật cản lớn (ghế, bàn, cột, chậu cây...): CHỈ cảnh báo khi đang lao thẳng tới nó phía trước!
                o_hi_ttc  = float(getattr(config, 'OBSTACLE_HIGH_TTC_SEC', 1.3))
                o_hi_dist = float(getattr(config, 'OBSTACLE_HIGH_DIST_M', 0.85))
                o_po_dist = float(getattr(config, 'OBSTACLE_POT_DIST_M', 1.8))

                if sector_8 in ('FRONT', 'FRONT_LEFT', 'FRONT_RIGHT'):
                    if (ttc_sec is not None and ttc_sec <= o_hi_ttc) or (dist_m <= o_hi_dist and v_approach >= 0.55):
                        raw_score = 78.0
                        reason_parts.append(f'sắp va chạm phía trước ({dist_m:.1f}m)')
                    elif dist_m <= o_po_dist and v_approach >= 0.50:
                        raw_score = 52.0
                        reason_parts.append(f'đang tiến tới vật cản phía trước ({dist_m:.1f}m)')
                    else:
                        raw_score = 25.0
                        reason_parts.append(f'vật cản ({dist_m:.1f}m)')
                else:
                    raw_score = 22.0
                    reason_parts.append(f'vật cản ngoài hướng đi ({dist_m:.1f}m)')

            # Trọng số vùng ưu tiên phía trước & xe lao từ phía sau
            if sector_8 == 'FRONT':
                raw_score *= 1.06
            elif sector_8 in ('REAR', 'REAR_LEFT', 'REAR_RIGHT') and is_vehicle:
                raw_score *= 1.05

            reason_vn = ", ".join(reason_parts)

        # Chặn nhiễu 1 khung hình cho vật đứng xa/tĩnh; phương tiện gần / người sát chính diện / vật lao tới báo ngay!
        fast_first_hit = (
            (is_vehicle and dist_m <= 3.5 and confidence >= 0.36)
            or (is_human and sector_8 == 'FRONT' and dist_m <= 1.2 and confidence >= 0.40)
            or (move_state == 'APPROACHING' and (is_vehicle or (dist_m <= 1.6 and motion_energy >= 14.0)))
        )
        if hits < 2 and not fast_first_hit:
            raw_score = min(raw_score, 36.0)

        raw_score = max(0.0, min(100.0, raw_score))
        if hits <= 1 or prev_score is None:
            smooth_score = raw_score
        elif raw_score >= prev_score:
            # Leo thang nguy hiểm: phản ứng nhanh (fast attack) để không bị trễ khi xe/người bất ngờ lao tới
            smooth_score = 0.88 * raw_score + 0.12 * prev_score
        else:
            # Hạ mức nguy hiểm: lọc mượt chống nhấp nháy
            smooth_score = 0.65 * raw_score + 0.35 * prev_score
        risk_score = int(round(smooth_score))

        if prev_level == 'HIGH_DANGER':
            risk_level = 'HIGH_DANGER' if risk_score >= high_out else ('POTENTIAL_DANGER' if risk_score >= pot_out else 'NORMAL')
        elif prev_level == 'POTENTIAL_DANGER':
            risk_level = 'HIGH_DANGER' if risk_score >= high_in else ('POTENTIAL_DANGER' if risk_score >= pot_out else 'NORMAL')
        else:
            risk_level = 'HIGH_DANGER' if risk_score >= high_in else ('POTENTIAL_DANGER' if risk_score >= pot_in else 'NORMAL')

        dist_level = 'CRITICAL' if risk_level == 'HIGH_DANGER' else ('WARNING' if risk_level == 'POTENTIAL_DANGER' else 'FAR')
        return risk_score, smooth_score, risk_level, dist_level, reason_vn

    def _evaluate_risk(self, class_name, sector_8, dist_m, bbox_ratio, move_state, v_approach, ttc_sec, confidence, frames_seen, motion_energy=8.0):
        rs, _, rl, dl, rsn = self._evaluate_risk_with_hysteresis(
            class_name, sector_8, dist_m, bbox_ratio, move_state, v_approach, ttc_sec, confidence, frames_seen,
            prev_level='NORMAL', prev_score=None, motion_energy=motion_energy
        )
        return rs, rl, dl, rsn

    def _append_dedup_det(self, raw_dets: list, new_det: dict, cross_class_iou: float = 0.52, prefer_new: bool = False):
        """Khử trùng lặp NMS cả trong cùng 1 lớp lẫn giữa các model khi hộp phủ chồng mạnh."""
        for existing in raw_dets:
            iou = compute_iou(existing['bbox'], new_det['bbox'])
            same_or_compat = (
                existing['class_name'] == new_det['class_name']
                or _classes_track_compatible(existing['class_name'], new_det['class_name'])
            )
            if (same_or_compat and iou >= 0.42) or (iou >= cross_class_iou):
                if prefer_new and new_det['conf'] >= existing['conf'] - 0.12:
                    existing.update(new_det)
                elif new_det['conf'] > existing['conf'] + 0.04:
                    existing.update(new_det)
                return
        raw_dets.append(new_det)

    def _run_aux_detectors(self, cam_source: str, proc_frame: np.ndarray, motion_map,
                           w: int, h: int, frame_area: float, context_mode: str, raw_dets: list):
        """
        Chạy bổ trợ đa ngữ cảnh NCNN @320px/256px:
          - Mode TRAFFIC_OUTDOOR (trên Cam FRONT, giãn nhịp 1/5 để giữ FRONT cực nhạy & mát máy):
            + Pothole NCNN (crop riêng vùng mặt đường 58% dưới -> tăng gấp đôi độ nét mặt đường!) -> 'pothole'
            + OIV7 NCNN (Thềm/Bậc thang, Cột điện, Biển báo giao thông)
          - Mode INDOOR_DAILY (trên Cam FRONT):
            + OIV7 NCNN @320px nhận diện đầy đủ đồ dùng hàng ngày + Cross-Model NMS hợp nhất với COCO!
        """
        if cam_source != 'FRONT':
            return

        if context_mode == 'TRAFFIC_OUTDOOR':
            self._front_aux_tick += 1
            slot = self._front_aux_tick % 5
            if slot == 2 and getattr(config, 'ENABLE_POTHOLE_DETECTOR', True):
                if self._ensure_pothole():
                    pot_conf = float(getattr(config, 'POTHOLE_CONF_THRESHOLD', 0.38))
                    try:
                        # Crop riêng nửa dưới mặt đường (42%..100%) -> tăng gần 2x độ phân giải hiệu dụng trên mặt đường!
                        y_crop = int(h * 0.42)
                        road_crop = proc_frame[y_crop:h, :]
                        if road_crop.size > 0:
                            res = self.pothole_model.predict(
                                source=road_crop,
                                conf=pot_conf,
                                iou=0.45,
                                verbose=False,
                                imgsz=self.pothole_imgsz,
                            )
                            for r in res:
                                for box in r.boxes:
                                    bx1, by1, bx2, by2 = map(int, box.xyxy[0])
                                    x1 = max(0, min(w - 1, bx1))
                                    y1 = max(y_crop, min(h - 1, by1 + y_crop))
                                    x2 = max(0, min(w - 1, bx2))
                                    y2 = max(y_crop, min(h - 1, by2 + y_crop))
                                    if x2 <= x1 + 10 or y2 <= y1 + 8:
                                        continue
                                    area_ratio = ((x2 - x1) * (y2 - y1)) / frame_area
                                    if area_ratio > 0.55:
                                        continue
                                    m_en = 0.0
                                    if motion_map is not None:
                                        roi = motion_map[y1:y2, x1:x2]
                                        if roi.size > 0:
                                            m_en = (float(np.count_nonzero(roi)) / float(roi.size)) * 100.0
                                    self._append_dedup_det(raw_dets, {
                                        'class_name': 'pothole',
                                        'conf': float(box.conf[0]),
                                        'bbox': (x1, y1, x2, y2),
                                        'area_ratio': area_ratio,
                                        'motion_energy': m_en,
                                        'az_deg': self._compute_azimuth(cam_source, x1, x2, w),
                                        'dist_m': self._estimate_distance_m('pothole', (x1, y1, x2, y2), w, h)
                                    }, cross_class_iou=0.65)
                    except Exception as e:
                        logger.debug(f"Lỗi pothole detector: {e}")

            elif slot == 4 and getattr(config, 'ENABLE_OIV7_TRAFFIC_HELPER', True):
                if self._ensure_oiv7():
                    oiv_conf = float(getattr(config, 'OIV7_CONF_THRESHOLD', 0.25))
                    try:
                        res = self.oiv7_model.predict(
                            source=proc_frame, conf=oiv_conf, iou=0.45, verbose=False, imgsz=self.oiv7_imgsz
                        )
                        for r in res:
                            for box in r.boxes:
                                raw_cls = self.oiv7_model.names[int(box.cls[0])]
                                mapped = OIV7_TRAFFIC_MAP.get(raw_cls)
                                if not mapped:
                                    continue
                                x1, y1, x2, y2 = map(int, box.xyxy[0])
                                x1, y1 = max(0, x1), max(0, y1)
                                x2, y2 = min(w - 1, x2), min(h - 1, y2)
                                if x2 <= x1 + 8 or y2 <= y1 + 8:
                                    continue
                                area_ratio = ((x2 - x1) * (y2 - y1)) / frame_area
                                if area_ratio > 0.80:
                                    continue
                                m_en = 0.0
                                if motion_map is not None:
                                    roi = motion_map[y1:y2, x1:x2]
                                    if roi.size > 0:
                                        m_en = (float(np.count_nonzero(roi)) / float(roi.size)) * 100.0
                                self._append_dedup_det(raw_dets, {
                                    'class_name': mapped,
                                    'conf': float(box.conf[0]),
                                    'bbox': (x1, y1, x2, y2),
                                    'area_ratio': area_ratio,
                                    'motion_energy': m_en,
                                    'az_deg': self._compute_azimuth(cam_source, x1, x2, w),
                                    'dist_m': self._estimate_distance_m(mapped, (x1, y1, x2, y2), w, h)
                                })
                    except Exception as e:
                        logger.debug(f"Lỗi OIV7 traffic helper: {e}")

        elif context_mode == 'INDOOR_DAILY':
            if self._ensure_indoor_custom():
                cust_conf = float(getattr(config, 'INDOOR_CUSTOM_CONF_THRESHOLD', 0.35))
                try:
                    res = self.indoor_custom_model.predict(
                        source=proc_frame, conf=cust_conf, iou=0.45, agnostic_nms=True, verbose=False, imgsz=self.indoor_custom_imgsz
                    )
                    for r in res:
                        for box in r.boxes:
                            cls_name = str(self.indoor_custom_model.names[int(box.cls[0])])
                            x1, y1, x2, y2 = map(int, box.xyxy[0])
                            x1, y1 = max(0, x1), max(0, y1)
                            x2, y2 = min(w - 1, x2), min(h - 1, y2)
                            if x2 <= x1 + 6 or y2 <= y1 + 6:
                                continue
                            area_ratio = ((x2 - x1) * (y2 - y1)) / frame_area
                            conf_val = float(box.conf[0])
                            if area_ratio > 0.90 and conf_val < 0.45:
                                continue
                            self._append_dedup_det(raw_dets, {
                                'class_name': cls_name,
                                'conf': conf_val,
                                'bbox': (x1, y1, x2, y2),
                                'area_ratio': area_ratio,
                                'motion_energy': 0.0,
                                'az_deg': self._compute_azimuth(cam_source, x1, x2, w),
                                'dist_m': self._estimate_distance_m(cls_name, (x1, y1, x2, y2), w, h)
                            }, cross_class_iou=0.45, prefer_new=True)
                except Exception as e:
                    logger.debug(f"Lỗi indoor_custom detector: {e}")

            if self._ensure_oiv7():
                oiv_conf = float(getattr(config, 'INDOOR_CONF_THRESHOLD', 0.23))
                try:
                    res = self.oiv7_model.predict(
                        source=proc_frame, conf=oiv_conf, iou=0.45, verbose=False, imgsz=self.oiv7_imgsz
                    )
                    for r in res:
                        for box in r.boxes:
                            raw_cls = self.oiv7_model.names[int(box.cls[0])]
                            mapped = OIV7_INDOOR_MAP.get(raw_cls)
                            if not mapped:
                                continue
                            x1, y1, x2, y2 = map(int, box.xyxy[0])
                            x1, y1 = max(0, x1), max(0, y1)
                            x2, y2 = min(w - 1, x2), min(h - 1, y2)
                            if x2 <= x1 + 6 or y2 <= y1 + 6:
                                continue
                            area_ratio = ((x2 - x1) * (y2 - y1)) / frame_area
                            if area_ratio > 0.88 and float(box.conf[0]) < 0.42:
                                continue
                            self._append_dedup_det(raw_dets, {
                                'class_name': mapped,
                                'conf': float(box.conf[0]),
                                'bbox': (x1, y1, x2, y2),
                                'area_ratio': area_ratio,
                                'motion_energy': 0.0,
                                'az_deg': self._compute_azimuth(cam_source, x1, x2, w),
                                'dist_m': self._estimate_distance_m(mapped, (x1, y1, x2, y2), w, h)
                            }, cross_class_iou=0.52)
                except Exception as e:
                    logger.debug(f"Lỗi OIV7 indoor detector: {e}")

    def detect_direction(self, cam_source: str, frame: np.ndarray, context_mode: str = 'TRAFFIC_OUTDOOR'):
        if frame is None:
            return frame, []

        now = time.time()
        h, w = frame.shape[:2]
        frame_area = max(1.0, float(w * h))

        # Tầng 1: Tiền xử lý ảnh OpenCV thích nghi (chỉ nâng sáng khi tối / ngược sáng)
        proc_frame = self.preprocess_frame(frame)

        # Tầng 3 (chuẩn bị): Bản đồ chuyển động OpenCV Frame-Diff
        motion_map = self._compute_motion_map(cam_source, frame)

        raw_dets = []
        norm_conf = float(getattr(config, 'CONFIDENCE_THRESHOLD', 0.30))
        traffic_conf = float(getattr(config, 'TRAFFIC_CONF_THRESHOLD', 0.25))
        indoor_conf = float(getattr(config, 'INDOOR_CONF_THRESHOLD', 0.23))
        close_conf = float(getattr(config, 'CLOSE_RANGE_CONF_THRESHOLD', 0.22))
        allow_all_coco = bool(getattr(config, 'SHOW_ALL_COCO_CLASSES', True))
        priority_traffic = getattr(config, 'VEHICLE_CLASSES', set()) | {'person', 'dog', 'traffic light', 'stop sign'}

        infer_conf = min(norm_conf, traffic_conf, indoor_conf, close_conf)

        # Tầng 2: Suy luận YOLOv8n NCNN @320px đầy đủ 80 lớp COCO
        if self.model is not None:
            try:
                results = self.model.predict(
                    source=proc_frame,
                    conf=infer_conf,
                    iou=0.45,
                    verbose=False,
                    imgsz=self.model_imgsz
                )
                for r in results:
                    for box in r.boxes:
                        cls_id = int(box.cls[0])
                        cls_name = self.model.names[cls_id]
                        conf = float(box.conf[0])

                        if (not allow_all_coco) and (cls_name not in config.TARGET_CLASSES):
                            continue

                        x1, y1, x2, y2 = map(int, box.xyxy[0])
                        x1, y1 = max(0, x1), max(0, y1)
                        x2, y2 = min(w - 1, x2), min(h - 1, y2)
                        if x2 <= x1 + 6 or y2 <= y1 + 6:
                            continue

                        bbox = (x1, y1, x2, y2)
                        area_ratio = ((x2 - x1) * (y2 - y1)) / frame_area

                        # Bộ lọc chống box ảo khổng lồ mờ toàn khung
                        if area_ratio >= 0.88 and conf < 0.42:
                            continue

                        # Ngưỡng tin cậy thích nghi theo ngữ cảnh & loại đối tượng
                        if context_mode == 'INDOOR_DAILY':
                            req_conf = close_conf if area_ratio >= 0.30 else indoor_conf
                        elif cls_name in priority_traffic:
                            req_conf = close_conf if area_ratio >= 0.30 else traffic_conf
                        else:
                            req_conf = close_conf if area_ratio >= 0.30 else norm_conf

                        if conf < req_conf:
                            continue

                        # Tính tỷ lệ % điểm ảnh thực sự chuyển động (0..100%) bên trong bounding box
                        m_energy = 0.0
                        if motion_map is not None:
                            roi = motion_map[y1:y2, x1:x2]
                            if roi.size > 0:
                                m_energy = (float(np.count_nonzero(roi)) / float(roi.size)) * 100.0

                        self._append_dedup_det(raw_dets, {
                            'class_name': cls_name,
                            'conf': conf,
                            'bbox': bbox,
                            'area_ratio': area_ratio,
                            'motion_energy': m_energy,
                            'az_deg': self._compute_azimuth(cam_source, x1, x2, w),
                            'dist_m': self._estimate_distance_m(cls_name, bbox, w, h)
                        }, cross_class_iou=0.65)
            except Exception as e:
                logger.error(f"Lỗi suy luận AI trên camera [{cam_source}]: {e}")

        # Tầng 2B: Bộ nhận diện bổ trợ Đa ngữ cảnh (Hố/Ổ gà, Thềm, Cột điện, Cửa, Đũa, Hộp thuốc, Chìa khóa)
        self._run_aux_detectors(cam_source, proc_frame, motion_map, w, h, frame_area, context_mode, raw_dets)

        # Hợp nhất khoảng cách từ cảm biến Laser ToF VL53L0X (nếu gắn) cho vật thể chính diện Camera FRONT
        tof_dist = self.read_tof_distance_m() if cam_source == 'FRONT' else None
        if tof_dist is not None and raw_dets:
            center_dets = [d for d in raw_dets if (d['az_deg'] >= 342.0 or d['az_deg'] <= 18.0)]
            if center_dets:
                closest_c = min(center_dets, key=lambda d: d['dist_m'])
                closest_c['dist_m'] = tof_dist

        # Tầng 4: Alpha-Beta 2D Tracker + Coasting
        tracker = self.trackers.setdefault(cam_source, CameraObjectTracker())
        tracked_items = tracker.update(raw_dets, w, h, now)

        # Tầng 5: Đánh giá nguy hiểm 3 cấp có Hysteresis
        obstacles = []
        for tr, v_eff, w_eff, mv, ttc in tracked_items:
            sector_8 = azimuth_to_sector8(tr.az_deg)
            haptic_dir = azimuth_to_haptic4(tr.az_deg)

            risk_score, smooth_s, risk_level, dist_level, reason_vn = self._evaluate_risk_with_hysteresis(
                class_name=tr.class_name,
                sector_8=sector_8,
                dist_m=tr.dist_m,
                bbox_ratio=tr.area_ratio,
                move_state=mv,
                v_approach=v_eff,
                ttc_sec=ttc,
                confidence=tr.confidence,
                hits=tr.hits,
                prev_level=tr.risk_level,
                prev_score=tr.smooth_risk_score,
                motion_energy=tr.motion_energy
            )
            tr.risk_level = risk_level
            tr.smooth_risk_score = smooth_s

            identify_conf = float(getattr(config, 'CLASS_IDENTIFY_CONF_THRESHOLD', 0.50))
            road_hazards = getattr(config, 'ROAD_HAZARD_CLASSES', set())
            if context_mode == 'INDOOR_DAILY':
                is_identified = (tr.class_name != 'obstacle')
            elif tr.class_name in road_hazards:
                is_identified = True
            elif tr.class_name == 'obstacle':
                is_identified = False
            else:
                is_identified = (float(tr.confidence) >= identify_conf)

            obs = DetectedObstacle(
                direction=haptic_dir,
                class_name=tr.class_name,
                confidence=tr.confidence,
                bbox=tr.bbox,
                distance_level=dist_level,
                is_approaching=(mv == 'APPROACHING'),
                cam_source=cam_source,
                track_id=tr.track_id,
                azimuth_deg=tr.az_deg,
                sector_8=sector_8,
                distance_m=tr.dist_m,
                bbox_ratio=tr.area_ratio,
                movement_state=mv,
                approaching_speed_mps=v_eff,
                angular_vel_dps=w_eff,
                ttc_sec=ttc,
                risk_score=risk_score,
                risk_level=risk_level,
                risk_reason_vn=reason_vn,
                frames_seen=tr.hits,
                is_coasting=(tr.missed > 0),
                motion_energy=tr.motion_energy,
                is_identified=is_identified
            )
            obstacles.append(obs)

        frame_motion = (float(np.count_nonzero(motion_map)) / float(motion_map.size)) * 100.0 if motion_map is not None else 0.0
        occ_obs = self._check_strict_lens_occlusion(cam_source, frame, obstacles, now, frame_motion=frame_motion)
        if occ_obs is not None:
            obstacles.append(occ_obs)

        obstacles.sort(key=lambda o: (RISK_ORDER.get(o.risk_level, 0), o.risk_score, -o.distance_m), reverse=True)
        return proc_frame, obstacles

    def fuse_360_scene(self, obstacles_by_cam: dict) -> dict:
        all_obs = []
        for obs_list in obstacles_by_cam.values():
            all_obs.extend(obs_list)

        all_obs.sort(key=lambda o: (RISK_ORDER.get(o.risk_level, 0), o.risk_score, -o.distance_m), reverse=True)

        fused = []
        for obs in all_obs:
            is_dup = False
            for kept in fused:
                if kept.cam_source != obs.cam_source and kept.class_name == obs.class_name:
                    ang_delta = abs(shortest_angle_diff(kept.azimuth_deg, obs.azimuth_deg))
                    dist_delta = abs(kept.distance_m - obs.distance_m)
                    if ang_delta <= 16.0 and dist_delta <= max(1.0, kept.distance_m * 0.35):
                        is_dup = True
                        break
            if not is_dup:
                fused.append(obs)

        sectors = {
            s: {'risk_level': 'NORMAL', 'risk_score': 0, 'count': 0, 'closest_m': None}
            for s in SECTOR_8_VN.keys()
        }
        cam_risks = {}
        for cam_name, cam_obs in obstacles_by_cam.items():
            cam_risks[cam_name] = cam_obs[0].risk_level if cam_obs else 'NORMAL'

        overall_level = 'NORMAL'
        overall_score = 0
        counts = {'NORMAL': 0, 'POTENTIAL_DANGER': 0, 'HIGH_DANGER': 0}

        for obs in fused:
            counts[obs.risk_level] = counts.get(obs.risk_level, 0) + 1
            if obs.risk_score > overall_score:
                overall_score = obs.risk_score
            if RISK_ORDER.get(obs.risk_level, 0) > RISK_ORDER.get(overall_level, 0):
                overall_level = obs.risk_level

            sec = sectors[obs.sector_8]
            sec['count'] += 1
            if sec['closest_m'] is None or obs.distance_m < sec['closest_m']:
                sec['closest_m'] = obs.distance_m
            if obs.risk_score > sec['risk_score']:
                sec['risk_score'] = obs.risk_score
                sec['risk_level'] = obs.risk_level

        return {
            'overall_risk_level': overall_level,
            'overall_risk_label_vn': RISK_LABEL_VN.get(overall_level, 'Bình thường'),
            'overall_risk_score': overall_score,
            'counts': counts,
            'cam_risks': cam_risks,
            'sectors': sectors,
            'objects': [o.to_dict() for o in fused[:16]],
            'raw_objects': fused,
            'updated_at': round(time.time(), 2)
        }
