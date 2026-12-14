"""
SMART HELMET 360° - BỘ QUẢN LÝ NGỮ CẢNH 4 CHẾ ĐỘ (CONTEXT MANAGER)
Chuyển đổi mượt mà giữa 4 ngữ cảnh phục vụ người khiếm thị:
  1. TRAFFIC_OUTDOOR : Giao thông 360° (người, xe, cột điện, hố/ổ gà, thềm + vạch kẻ đường & bó vỉa hè)
  2. INDOOR_DAILY    : Đồ dùng thiết yếu hàng ngày (chai nước, hộp thuốc, điện thoại, chìa khóa, bát đũa, ghế, cửa)
  3. CURRENCY_VN     : Nhận diện tiền tệ Việt Nam Polymer (10k - 500k)
  4. CLOTHING_COLOR  : Nhận diện màu sắc trang phục
"""
import time
import threading
import logging

logger = logging.getLogger("ContextManager")

MODE_ORDER = [
    "TRAFFIC_OUTDOOR",
    "INDOOR_DAILY",
    "CURRENCY_VN",
    "CLOTHING_COLOR",
]

CONTEXT_MODES = {
    "TRAFFIC_OUTDOOR": {
        "id": "TRAFFIC_OUTDOOR",
        "index": 1,
        "name_vn": "Giao thông 360° & Lòng/Làn đường",
        "short_vn": "Giao thông",
        "hud_tag": "MODE 1: GIAO THONG & LAN DUONG",
        "voice_announce": "Chế độ một: Giao thông ba trăm sáu mươi độ, lòng đường và làn đường.",
        "description": "Phát hiện người, phương tiện, lòng đường, làn đường, vạch sang đường, ổ gà, thềm và cột điện.",
        "use_360": True,
        "enable_reflex": True,
    },
    "INDOOR_DAILY": {
        "id": "INDOOR_DAILY",
        "index": 2,
        "name_vn": "Đồ dùng hàng ngày",
        "short_vn": "Đồ hàng ngày",
        "hud_tag": "MODE 2: DO DUNG HANG NGAY",
        "voice_announce": "Chế độ hai: Nhận diện đồ dùng hàng ngày trong nhà.",
        "description": "Nhận diện chai nước, cốc, bát đũa, điện thoại, laptop, sách, kính, ghế, bàn, cửa, đèn, quạt...",
        "use_360": False,
        "enable_reflex": False,
    },
    "CURRENCY_VN": {
        "id": "CURRENCY_VN",
        "index": 3,
        "name_vn": "Nhận diện Tiền VN (1k-500k)",
        "short_vn": "Tiền VN",
        "hud_tag": "MODE 3: TIEN TE VIET NAM",
        "voice_announce": "Chế độ ba: Nhận diện tiền tệ Việt Nam. Hãy giơ tờ tiền trước mặt.",
        "description": "Nhận diện đầy đủ 9 mệnh giá Việt Nam (1k đến 500k) kèm hậu kiểm màu CIELAB.",
        "use_360": False,
        "enable_reflex": False,
    },
    "CLOTHING_COLOR": {
        "id": "CLOTHING_COLOR",
        "index": 4,
        "name_vn": "Trang phục & Màu sắc",
        "short_vn": "Trang phục",
        "hud_tag": "MODE 4: TRANG PHUC & MAU SAC",
        "voice_announce": "Chế độ bốn: Nhận diện trang phục và màu sắc. Hướng mũ về phía quần áo.",
        "description": "Nhận diện loại trang phục, 17 màu vải CIELAB, màu phối và họa tiết.",
        "use_360": False,
        "enable_reflex": False,
    },
}


class ContextManager:
    def __init__(self, initial_mode: str = "TRAFFIC_OUTDOOR", on_mode_change=None):
        self._lock = threading.Lock()
        self._mode = initial_mode if initial_mode in CONTEXT_MODES else "TRAFFIC_OUTDOOR"
        self._changed_at = time.time()
        self._on_mode_change = on_mode_change

    def set_callback(self, callback):
        self._on_mode_change = callback

    def get_mode(self) -> str:
        with self._lock:
            return self._mode

    def get_mode_info(self, mode_id: str = None) -> dict:
        with self._lock:
            key = mode_id or self._mode
            info = dict(CONTEXT_MODES.get(key, CONTEXT_MODES["TRAFFIC_OUTDOOR"]))
            info["changed_at"] = round(self._changed_at, 2)
            return info

    def set_mode(self, mode_id: str, source: str = "SYSTEM") -> dict:
        key = str(mode_id).strip().upper()
        if key not in CONTEXT_MODES:
            # Cho phép truyền số thứ tự 1..4
            idx_map = {str(v["index"]): k for k, v in CONTEXT_MODES.items()}
            key = idx_map.get(key, "TRAFFIC_OUTDOOR")

        with self._lock:
            prev = self._mode
            self._mode = key
            self._changed_at = time.time()
            info = dict(CONTEXT_MODES[key])
            info["changed_at"] = round(self._changed_at, 2)
            info["prev_mode"] = prev
            info["source"] = source

        logger.info(f"[NGỮ CẢNH] Chuyển chế độ: {prev} -> {key} (nguồn: {source})")
        if callable(self._on_mode_change):
            try:
                self._on_mode_change(info)
            except Exception as e:
                logger.error(f"Lỗi callback on_mode_change: {e}")
        return info

    def cycle_mode(self, source: str = "BUTTON") -> dict:
        with self._lock:
            cur_idx = MODE_ORDER.index(self._mode) if self._mode in MODE_ORDER else 0
            next_mode = MODE_ORDER[(cur_idx + 1) % len(MODE_ORDER)]
        return self.set_mode(next_mode, source=source)

    def to_dict(self) -> dict:
        info = self.get_mode_info()
        info["all_modes"] = [
            {
                "id": CONTEXT_MODES[k]["id"],
                "index": CONTEXT_MODES[k]["index"],
                "name_vn": CONTEXT_MODES[k]["name_vn"],
                "short_vn": CONTEXT_MODES[k]["short_vn"],
                "description": CONTEXT_MODES[k]["description"],
            }
            for k in MODE_ORDER
        ]
        return info
