"""
SMART HELMET 360° - CẤU HÌNH HỆ THỐNG ADAS CHUYÊN NGHIỆP TRÊN RASPBERRY PI 4 MODEL B
Đề tài Nghiên Cứu Khoa Học Kỹ Thuật 2026
- Quét 360° đồng thời 3 Camera tam giác 120° + Tiền xử lý ảnh OpenCV (CLAHE + Unsharp Mask)
- Nhận diện đầy đủ 80 lớp đối tượng YOLOv8n + Phân loại rủi ro 3 cấp + GPS tự đảo TX/RX + SOS Realtime
"""
import os

# ==============================================================================
# 1. CẤU HÌNH GPIO (CHÂN BCM TRÊN RASPBERRY PI 4) - KHỚP 100% SƠ ĐỒ ĐẤU DÂY
# ==============================================================================
MOTOR_MODE = 'PARALLEL'

PIN_MOTOR_PARALLEL = 17
PIN_MOTOR_FRONT = 17
PIN_MOTOR_RIGHT = 17 if MOTOR_MODE == 'PARALLEL' else 27
PIN_MOTOR_REAR  = 17 if MOTOR_MODE == 'PARALLEL' else 22
PIN_MOTOR_LEFT  = 17 if MOTOR_MODE == 'PARALLEL' else 23

PIN_BUZZER          = 24
# Lưu ý cực tính còi Buzzer (Pin 18 / GPIO 24):
# - False: Module còi 3 chân Active-LOW (transistor PNP S8550, kích mức 0V là kêu) -> dùng Tri-State High-Z khi tắt
# - True : Mạch rời Transistor NPN S8050 + trở 1kΩ (đúng sơ đồ HTML, kích mức HIGH 3.3V là kêu, im lặng 100% lúc boot Pi)
BUZZER_ACTIVE_HIGH  = False

PIN_BUTTON_SOS      = 25     # Pin 22 + Pin 20 (GND): Active LOW, PULL_UP nội (1 lần = Bật/Chuyển dẫn đường GPS, 2 lần = Bật/Tắt SOS, giữ 1.2s = tắt báo giả)
PIN_BUTTON_MODE     = 16     # Pin 36 + Pin 34 (GND): Active LOW, PULL_UP nội (1 lần = đổi chế độ 1->4, giữ 1.2s = về Mode 1)

MOTOR_PINS = {
    'FRONT': PIN_MOTOR_FRONT,
    'RIGHT': PIN_MOTOR_RIGHT,
    'REAR':  PIN_MOTOR_REAR,
    'LEFT':  PIN_MOTOR_LEFT
}

# ==============================================================================
# 2. CẤU HÌNH GPS NEO-6M (UART PHẦN CỨNG + TỰ ĐỘNG ĐẢO CHÂN TX/RX LIÊN TỤC)
# ==============================================================================
GPS_SERIAL_PORT     = "/dev/serial0"
GPS_BAUDRATE        = 9600
GPS_BAUDRATES       = [9600, 38400, 115200, 4800]
GPS_AUTO_SWAP_TX_RX = True
GPS_GPIO_TX         = 14     # Pin 8
GPS_GPIO_RX         = 15     # Pin 10
GPS_WAYPOINTS_FILE          = os.path.join(os.path.dirname(__file__), 'gps_waypoints.json')
GPS_NAV_ARRIVAL_RADIUS_M    = 15.0   # Bán kính báo đã đến nơi (mét)
GPS_NAV_ANNOUNCE_INTERVAL_SEC = 15.0 # Chu kỳ đọc nhắc chỉ đường GPS (giây)

# ==============================================================================
# 3. CẤU HÌNH KIẾN TRÚC 3 CAMERA TAM GIÁC 360° (CONTINUOUS LOW-FPS 120°)
# ==============================================================================
CAMERA_LAYOUT = 'TRI_120'
ACTIVE_CAMERAS = ['FRONT', 'REAR_RIGHT', 'REAR_LEFT'] if CAMERA_LAYOUT == 'TRI_120' else ['FRONT', 'REAR', 'RIGHT']
AUTO_DISCOVER_CAMERAS = True

CAMERA_INDICES = {
    'FRONT':      0,
    'REAR_RIGHT': 2,
    'REAR_LEFT':  4,
    'REAR':       2,
    'RIGHT':      4
}

CAM_AZIMUTH_CENTERS = {
    'FRONT':      0.0,
    'REAR_RIGHT': 120.0,
    'REAR_LEFT':  240.0,
    'RIGHT':      90.0,
    'REAR':       180.0,
    'LEFT':       270.0
}

# Hiệu chuẩn quang học pixel vuông (fx = fy)
CAM_HFOV_DEG = 100.0
CAM_VFOV_DEG = 74.0

# Độ phân giải thu gốc giữ ổn định tuyệt đối bus USB 3 cam đồng thời (ưu tiên mát máy & ổn định)
CAM_WIDTH    = 352
CAM_HEIGHT   = 240
CAM_FPS      = 5

# Độ phân giải hiển thị từng luồng camera riêng trên Dashboard / App
STREAM_CAM_WIDTH  = 480
STREAM_CAM_HEIGHT = 320
STREAM_FPS        = 4
JPEG_QUALITY      = 65

# Cấu hình nhịp vòng lặp thích nghi & chống quá nhiệt Pi 4 (giữ ổn định liên tục < 75°C)
AI_LOOP_SLEEP_TRAFFIC_SEC  = 0.08
AI_LOOP_SLEEP_INDOOR_SEC   = 0.14
AI_LOOP_SLEEP_CURRENCY_SEC = 0.08
AI_LOOP_SLEEP_COLOR_SEC    = 0.16
REFLEX_LOOP_INTERVAL_SEC   = 0.18
CPU_THERMAL_WARN_C         = 74.0
CPU_THERMAL_HIGH_C         = 80.0

# Kích thước ảnh đưa vào YOLOv8n NCNN (320px khớp độ phân giải camera 352x240 -> sắc nét hơn hẳn 256px!)
AI_IMG_SIZE  = 320
POTHOLE_IMG_SIZE = 256

CAM_INIT_TIMEOUT_SEC = 1.80
CAM_READ_TIMEOUT_SEC = 0.60

ZONE_FRONT_LEFT_RATIO  = 0.28
ZONE_FRONT_RIGHT_RATIO = 0.72
ZONE_REAR_SPLIT_RATIO  = 0.50

# ==============================================================================
# 4. CẤU HÌNH MÔ HÌNH AI NCNN/YOLOV8N ĐA NGỮ CẢNH + TIỀN XỬ LÝ OPENCV
# ==============================================================================
MODELS_DIR = os.path.join(os.path.dirname(__file__), 'models')
AI_USE_NCNN = True

AI_MODEL_PATH          = os.path.join(MODELS_DIR, 'yolov8n.pt')
AI_NCNN_MODEL_PATH     = os.path.join(MODELS_DIR, 'yolov8n_ncnn_model')
OIV7_MODEL_PATH        = os.path.join(MODELS_DIR, 'yolov8n-oiv7.pt')
OIV7_NCNN_MODEL_PATH   = os.path.join(MODELS_DIR, 'yolov8n-oiv7_ncnn_model')
POTHOLE_MODEL_PATH     = os.path.join(MODELS_DIR, 'pothole_yolov8.pt')
POTHOLE_NCNN_MODEL_PATH= os.path.join(MODELS_DIR, 'pothole_yolov8_ncnn_model')
INDOOR_CUSTOM_MODEL_PATH      = os.path.join(MODELS_DIR, 'indoor_custom.pt')
INDOOR_CUSTOM_NCNN_MODEL_PATH = os.path.join(MODELS_DIR, 'indoor_custom_ncnn_model')
CURRENCY_MODEL_PATH    = os.path.join(MODELS_DIR, 'vnd_currency.pt')
CURRENCY_NCNN_MODEL_PATH = os.path.join(MODELS_DIR, 'vnd_currency_ncnn_model')

DEFAULT_CONTEXT_MODE       = 'TRAFFIC_OUTDOOR'
ENABLE_POTHOLE_DETECTOR    = True
ENABLE_OIV7_TRAFFIC_HELPER = True
ENABLE_ROAD_ANALYZER       = True
CURRENCY_POLYMER_ONLY      = True   # Chỉ nhận diện tiền Polymer (10k, 20k, 50k, 100k, 200k, 500k)
CURRENCY_IMG_SIZE          = 320

# Giọng nói Tiếng Việt Neural Offline (Piper TTS - giọng người thật tự nhiên, fallback espeak-ng)
PIPER_VOICE_MODEL_PATH     = os.path.join(MODELS_DIR, 'piper', 'vi_VN-vais1000-medium.onnx')
PIPER_LENGTH_SCALE_URGENT  = 0.80   # Nói nhanh gọn hơn khi cảnh báo khẩn cấp / SOS
PIPER_LENGTH_SCALE_NORMAL  = 0.86   # Nhịp nói tự nhiên, nhanh vừa phải
PIPER_VOLUME_GAIN          = 1.25   # Tăng nhẹ âm lượng đầu ra cho loa / tai nghe mũ

CONFIDENCE_THRESHOLD       = 0.30   # Ngưỡng chuẩn cho đối tượng tổng quát @ 320px NCNN
TRAFFIC_CONF_THRESHOLD     = 0.25   # Ngưỡng nhạy cho Người & Phương tiện (3-10m không bỏ sót)
CLASS_IDENTIFY_CONF_THRESHOLD = 0.50 # Ngưỡng tin cậy để gọi đích danh Người/Ô tô/Xe máy... (dưới ngưỡng này gọi là 'Vật thể đang chuyển động tới')
INDOOR_CONF_THRESHOLD      = 0.23   # Ngưỡng nhạy cho Đồ dùng hàng ngày trong nhà (COCO + OIV7)
INDOOR_CUSTOM_CONF_THRESHOLD = 0.35 # Ngưỡng cho model fine-tune đồ dùng cá nhân (bút, thước, cặp, đũa, bát, chén, ấm)
CLOSE_RANGE_CONF_THRESHOLD = 0.22   # Ngưỡng nhạy cho vật thể lớn ở cự ly gần (>= 30% khung)
POTHOLE_CONF_THRESHOLD     = 0.38   # Ngưỡng phát hiện hố / ổ gà trên ROI mặt đường đã crop
OIV7_CONF_THRESHOLD        = 0.25   # Ngưỡng phát hiện đồ dùng hàng ngày & bậc thềm / cột điện
SHOW_ALL_COCO_CLASSES      = True   # Nhận diện & định danh đầy đủ toàn bộ 80 lớp COCO
ENABLE_OPENCV_PREPROCESS   = True   # Tiền xử lý OpenCV THÍCH NGHI (chỉ nâng sáng/CLAHE khi tối/ngược sáng)

# Nhãn tiếng Việt đầy đủ cho 80 lớp COCO + vật cản che ống kính
VIETNAMESE_LABELS = {
    'person': 'Người', 'bicycle': 'Xe đạp', 'car': 'Ô tô', 'motorcycle': 'Xe máy',
    'airplane': 'Máy bay', 'bus': 'Xe buýt', 'train': 'Tàu hỏa', 'truck': 'Xe tải',
    'boat': 'Thuyền', 'traffic light': 'Đèn giao thông', 'fire hydrant': 'Trụ cứu hỏa',
    'stop sign': 'Biển báo dừng', 'parking meter': 'Cột thu phí', 'bench': 'Ghế đá',
    'bird': 'Chim', 'cat': 'Mèo', 'dog': 'Chó', 'horse': 'Ngựa', 'sheep': 'Cừu',
    'cow': 'Bò', 'elephant': 'Voi', 'bear': 'Gấu', 'zebra': 'Ngựa vằn', 'giraffe': 'Hươu cao cổ',
    'backpack': 'Ba lô', 'umbrella': 'Ô / Dù', 'handbag': 'Túi xách', 'tie': 'Cà vạt',
    'suitcase': 'Vali', 'frisbee': 'Đĩa bay', 'skis': 'Ván trượt', 'snowboard': 'Ván tuyết',
    'sports ball': 'Quả bóng', 'kite': 'Diều', 'baseball bat': 'Gậy', 'baseball glove': 'Găng tay',
    'skateboard': 'Ván trượt', 'surfboard': 'Ván lướt', 'tennis racket': 'Vợt',
    'bottle': 'Chai nước', 'wine glass': 'Ly thủy tinh', 'cup': 'Cốc / Ly', 'fork': 'Nĩa',
    'knife': 'Dao', 'spoon': 'Thìa', 'bowl': 'Bát / Tô', 'banana': 'Chuối', 'apple': 'Táo',
    'sandwich': 'Bánh mì', 'orange': 'Cam', 'broccoli': 'Bông cải', 'carrot': 'Cà rốt',
    'hot dog': 'Xúc xích', 'pizza': 'Pizza', 'donut': 'Bánh vòng', 'cake': 'Bánh ngọt',
    'chair': 'Ghế', 'couch': 'Ghế sofa', 'potted plant': 'Chậu cây', 'bed': 'Giường',
    'dining table': 'Bàn', 'toilet': 'Bồn cầu', 'tv': 'Màn hình / TV', 'laptop': 'Laptop',
    'mouse': 'Chuột máy tính', 'remote': 'Điều khiển', 'keyboard': 'Bàn phím',
    'cell phone': 'Điện thoại', 'microwave': 'Lò vi sóng', 'oven': 'Lò nướng',
    'toaster': 'Máy nướng', 'sink': 'Bồn rửa', 'refrigerator': 'Tủ lạnh', 'book': 'Sách',
    'clock': 'Đồng hồ', 'vase': 'Bình hoa', 'scissors': 'Kéo', 'teddy bear': 'Gấu bông',
    'hair drier': 'Máy sấy', 'toothbrush': 'Bàn chải',
    'pothole': 'Hố / Ổ gà', 'stairs': 'Thềm / Bậc thang', 'utility_pole': 'Cột điện',
    'crosswalk': 'Vạch kẻ sang đường', 'door': 'Cửa ra vào',
    'chopsticks': 'Đũa', 'medicine_box': 'Đồ y tế / Thuốc', 'keys': 'Chìa khóa',
    'glasses': 'Kính mắt', 'box': 'Hộp / Thùng', 'can': 'Lon / Hộp thiếc',
    'lamp': 'Đèn', 'fan': 'Quạt', 'pillow': 'Gối', 'towel': 'Khăn',
    'pen': 'Bút', 'ruler': 'Thước kẻ', 'headphones': 'Tai nghe', 'watch': 'Đồng hồ đeo tay',
    'plate': 'Đĩa', 'kettle': 'Ấm nước', 'footwear': 'Giày / Dép',
    'power_outlet': 'Ổ cắm điện', 'light_switch': 'Công tắc đèn',
    'soap_dispenser': 'Bình xà phòng', 'bag': 'Túi / Cặp',
    'obstacle': 'Vật thể đang chuyển động tới'
}

# Nhãn không dấu chuẩn ASCII hiển thị sắc nét trên HUD OpenCV (không bao giờ lỗi font ???)
HUD_ASCII_LABELS = {
    'person': 'NGUOI', 'bicycle': 'XE DAP', 'car': 'O TO', 'motorcycle': 'XE MAY',
    'airplane': 'MAY BAY', 'bus': 'XE BUYT', 'train': 'TAU HOA', 'truck': 'XE TAI',
    'boat': 'THUYEN', 'traffic light': 'DEN GT', 'fire hydrant': 'TRU CAN',
    'stop sign': 'BIEN BAO', 'parking meter': 'COT CAN', 'bench': 'GHE DA',
    'bird': 'CHIM', 'cat': 'MEO', 'dog': 'CHO', 'horse': 'NGUA', 'sheep': 'CUU',
    'cow': 'BO', 'backpack': 'BA LO', 'umbrella': 'O / DU', 'handbag': 'TUI XACH',
    'tie': 'CA VAT', 'suitcase': 'VALI', 'sports ball': 'BONG', 'skateboard': 'VAN TRUOT',
    'bottle': 'CHAI NUOC', 'wine glass': 'LY', 'cup': 'COC', 'fork': 'NIA',
    'knife': 'DAO', 'spoon': 'THIA', 'bowl': 'BAT', 'banana': 'CHUOI', 'apple': 'TAO',
    'sandwich': 'BANH MI', 'orange': 'CAM', 'cake': 'BANH', 'toothbrush': 'BAN CHAI',
    'hair drier': 'MAY SAY', 'chair': 'GHE', 'couch': 'SOFA', 'potted plant': 'CHAU CAY',
    'bed': 'GIUONG', 'dining table': 'BAN', 'toilet': 'BON CAU', 'tv': 'MAN HINH',
    'laptop': 'LAPTOP', 'mouse': 'CHUOT MT', 'remote': 'DIEU KHIEN', 'keyboard': 'BAN PHIM',
    'cell phone': 'DIEN THOAI', 'microwave': 'LO VI SONG', 'oven': 'LO NUONG',
    'sink': 'BON RUA', 'refrigerator': 'TU LANH', 'book': 'SACH', 'clock': 'DONG HO',
    'vase': 'BINH HOA', 'scissors': 'KEO', 'teddy bear': 'GAU BONG',
    'pothole': 'HO / O GA', 'stairs': 'THEM / BAC', 'utility_pole': 'COT DIEN',
    'crosswalk': 'VACH SANG DUONG', 'door': 'CUA RA VAO',
    'chopsticks': 'DUA', 'medicine_box': 'DO Y TE', 'keys': 'CHIA KHOA',
    'glasses': 'KINH MAT', 'box': 'HOP', 'can': 'LON', 'lamp': 'DEN',
    'fan': 'QUAT', 'pillow': 'GOI', 'towel': 'KHAN', 'pen': 'BUT', 'ruler': 'THUOC KE',
    'headphones': 'TAI NGHE', 'watch': 'DONG HO TAY', 'plate': 'DIA',
    'kettle': 'AM NUOC', 'footwear': 'GIAY DEP', 'power_outlet': 'O CAM DIEN',
    'light_switch': 'CONG TAC', 'soap_dispenser': 'BINH XA PHONG', 'bag': 'TUI / CAP',
    'obstacle': 'VAT THE CHUYEN DONG TOI'
}

TARGET_CLASSES = list(VIETNAMESE_LABELS.keys())

# Nhóm đối tượng theo mức độ rủi ro thực tế trong giao thông & di chuyển
VEHICLE_CLASSES = {'car', 'motorcycle', 'bus', 'truck', 'bicycle', 'train'}
HUMAN_ANIMAL_CLASSES = {'person', 'dog', 'cat', 'horse', 'cow', 'sheep'}
ROAD_HAZARD_CLASSES = {'pothole', 'stairs', 'utility_pole'}
DAILY_ESSENTIAL_CLASSES = {
    # Đồ cầm tay / cá nhân / bàn ăn / sinh hoạt hàng ngày
    'bottle', 'cup', 'wine glass', 'bowl', 'plate', 'chopsticks', 'spoon', 'fork', 'knife',
    'kettle', 'can', 'box', 'medicine_box', 'keys', 'glasses', 'watch', 'pen', 'ruler',
    'cell phone', 'laptop', 'keyboard', 'mouse', 'remote', 'tv', 'headphones',
    'book', 'clock', 'scissors', 'toothbrush', 'hair drier', 'towel', 'pillow',
    'soap_dispenser', 'umbrella', 'backpack', 'handbag', 'suitcase', 'bag', 'footwear',
    'lamp', 'fan', 'power_outlet', 'light_switch', 'vase', 'potted plant',
    'apple', 'banana', 'orange', 'sandwich', 'cake',
    # Nội thất & lối đi trong nhà
    'chair', 'couch', 'dining table', 'bed', 'door', 'stairs',
    'refrigerator', 'microwave', 'oven', 'toaster', 'sink', 'toilet', 'bench',
}
LARGE_OBSTACLE_CLASSES = {
    'chair', 'bench', 'couch', 'dining table', 'bed', 'potted plant',
    'fire hydrant', 'stop sign', 'parking meter', 'traffic light',
    'refrigerator', 'tv', 'sink', 'toilet', 'oven', 'door', 'obstacle'
}
# Đồ vật cá nhân / cầm tay / để bàn (cặp sách, ba lô, vali, chai, cốc, laptop, điện thoại...):
# Vẫn nhận diện hiển thị rõ tên trên khung hình nhưng KHÔNG gây báo động giả khi đứng yên bên cạnh!
SMALL_OBJECT_CLASSES = {
    'backpack', 'suitcase', 'handbag',
    'bottle', 'wine glass', 'cup', 'fork', 'spoon', 'bowl', 'chopsticks', 'pen', 'ruler', 'kettle', 'banana', 'apple',
    'sandwich', 'orange', 'broccoli', 'carrot', 'hot dog', 'pizza', 'donut', 'cake',
    'laptop', 'mouse', 'remote', 'keyboard', 'cell phone', 'book', 'clock', 'vase',
    'teddy bear', 'hair drier', 'toothbrush', 'tie', 'umbrella', 'frisbee',
    'sports ball', 'kite', 'baseball glove', 'toaster', 'microwave'
}

# Chiều cao thực tế trung bình (mét) để ước lượng khoảng cách Pinhole
OBJECT_REAL_HEIGHT_M = {
    'person': 1.65, 'bicycle': 1.10, 'car': 1.48, 'motorcycle': 1.15,
    'bus': 3.00, 'truck': 2.65, 'dog': 0.55, 'cat': 0.30,
    'chair': 0.85, 'bench': 0.80, 'couch': 0.88, 'dining table': 0.78,
    'bed': 0.70, 'potted plant': 0.75, 'stop sign': 0.80, 'fire hydrant': 0.75,
    'traffic light': 0.90, 'suitcase': 0.60, 'backpack': 0.48, 'handbag': 0.35,
    'refrigerator': 1.65, 'tv': 0.55, 'laptop': 0.26, 'cell phone': 0.15,
    'bottle': 0.24, 'cup': 0.11, 'book': 0.23, 'keyboard': 0.15, 'mouse': 0.06,
    'clock': 0.30, 'vase': 0.28, 'umbrella': 0.80, 'knife': 0.25, 'scissors': 0.20,
    'pothole': 0.30, 'stairs': 0.55, 'utility_pole': 2.20, 'door': 2.00,
    'chopsticks': 0.24, 'medicine_box': 0.12, 'keys': 0.08, 'glasses': 0.06,
    'box': 0.22, 'can': 0.13, 'lamp': 0.38, 'fan': 0.85, 'pillow': 0.22,
    'towel': 0.35, 'pen': 0.15, 'ruler': 0.25, 'headphones': 0.19, 'watch': 0.05,
    'plate': 0.05, 'kettle': 0.22, 'footwear': 0.14, 'power_outlet': 0.11,
    'light_switch': 0.11, 'soap_dispenser': 0.18, 'bag': 0.38,
    'bowl': 0.09, 'spoon': 0.18, 'fork': 0.18, 'remote': 0.18,
    'obstacle': 0.75
}

# Bề rộng thực tế trung bình (mét)
OBJECT_REAL_WIDTH_M = {
    'person': 0.50, 'bicycle': 0.75, 'car': 1.80, 'motorcycle': 0.75,
    'bus': 2.50, 'truck': 2.40, 'dog': 0.45, 'cat': 0.25,
    'chair': 0.52, 'bench': 1.30, 'couch': 1.60, 'dining table': 1.20,
    'bed': 1.50, 'potted plant': 0.42, 'stop sign': 0.60, 'fire hydrant': 0.35,
    'traffic light': 0.40, 'suitcase': 0.45, 'backpack': 0.35, 'handbag': 0.32,
    'refrigerator': 0.75, 'tv': 0.85, 'laptop': 0.36, 'cell phone': 0.08,
    'bottle': 0.08, 'cup': 0.09, 'book': 0.18, 'keyboard': 0.42, 'mouse': 0.07,
    'clock': 0.30, 'vase': 0.14, 'umbrella': 0.95, 'knife': 0.05, 'scissors': 0.08,
    'pothole': 0.65, 'stairs': 1.10, 'utility_pole': 0.28, 'door': 0.90,
    'chopsticks': 0.04, 'medicine_box': 0.10, 'keys': 0.06, 'glasses': 0.15,
    'box': 0.28, 'can': 0.07, 'lamp': 0.22, 'fan': 0.42, 'pillow': 0.45,
    'towel': 0.32, 'pen': 0.02, 'ruler': 0.04, 'headphones': 0.17, 'watch': 0.05,
    'plate': 0.24, 'kettle': 0.18, 'footwear': 0.26, 'power_outlet': 0.11,
    'light_switch': 0.09, 'soap_dispenser': 0.08, 'bag': 0.34,
    'bowl': 0.16, 'spoon': 0.04, 'fork': 0.03, 'remote': 0.05,
    'obstacle': 0.55
}

# Trọng số mức độ nguy hiểm theo loại đối tượng
CLASS_THREAT_WEIGHT = {
    'truck': 1.45, 'bus': 1.45, 'train': 1.50, 'car': 1.35, 'motorcycle': 1.30, 'bicycle': 1.10,
    'person': 0.98, 'dog': 0.90, 'horse': 1.10, 'cow': 1.10, 'cat': 0.65,
    'pothole': 1.28, 'stairs': 1.18, 'utility_pole': 1.12,
    'chair': 0.78, 'bench': 0.80, 'couch': 0.82, 'dining table': 0.82, 'bed': 0.78,
    'potted plant': 0.75, 'fire hydrant': 0.82, 'stop sign': 0.65, 'parking meter': 0.78,
    'suitcase': 0.78, 'backpack': 0.70, 'refrigerator': 0.85, 'tv': 0.72, 'door': 0.82,
    'knife': 1.20, 'scissors': 1.00, 'obstacle': 1.20
}

# ==============================================================================
# 5. NGƯỠNG ĐÁNH GIÁ MỨC ĐỘ NGUY HIỂM (3 CẤP), PHẢN XẠ NHANH & COOLDOWN
# ==============================================================================
# Ngưỡng điểm rủi ro (0-100) kèm độ trễ Hysteresis chống nhấp nháy
RISK_SCORE_POTENTIAL = 45    # >= 45 vào Cảnh báo (POTENTIAL_DANGER), < 37 thoát về Bình thường
RISK_SCORE_HIGH      = 75    # >= 75 vào Nguy hiểm cao (HIGH_DANGER), < 65 hạ xuống Cảnh báo

BBOX_RATIO_CRITICAL  = 0.30
BBOX_RATIO_WARNING   = 0.16

# Ngưỡng lọc chuyển động thật vs nhiễu khung hình (chống báo giả vật đứng yên)
MOTION_MIN_ENERGY_PCT    = 8.5   # % pixel thay đổi tối thiểu trong ROI vật thể
MOTION_MIN_SCALE_CHANGE  = 0.12  # Thay đổi kích thước bbox tối thiểu (12%)
MOTION_MIN_AZ_SHIFT_DEG  = 7.0   # Dịch chuyển góc phương vị tối thiểu (7°)

# Ngưỡng cự ly (mét), tốc độ tiệm cận (m/s) & thời gian va chạm TTC (giây)
VEHICLE_HIGH_TTC_SEC     = 2.2   # Phương tiện: TTC <= 2.2s -> Nguy hiểm cao
VEHICLE_HIGH_DIST_M      = 2.5   # hoặc <= 2.5m đang tiến vào >= 0.8 m/s
VEHICLE_HIGH_SPEED_MPS   = 0.8
VEHICLE_FAST_DIST_M      = 5.0   # hoặc <= 5.0m lao nhanh >= 2.2 m/s
VEHICLE_FAST_SPEED_MPS   = 2.2
VEHICLE_POT_TTC_SEC      = 4.5   # TTC <= 4.5s hoặc <= 5.0m tiến vào -> Cảnh báo
VEHICLE_POT_DIST_M       = 5.0

HUMAN_HIGH_TTC_SEC       = 1.6   # Người / động vật: TTC <= 1.6s -> Nguy hiểm cao
HUMAN_HIGH_DIST_M        = 1.2   # hoặc <= 1.2m tiến vào >= 0.6 m/s
HUMAN_HIGH_SPEED_MPS     = 0.6
HUMAN_FAST_DIST_M        = 2.2   # hoặc <= 2.2m chạy tới >= 1.6 m/s
HUMAN_FAST_SPEED_MPS     = 1.6
HUMAN_POT_TTC_SEC        = 3.5   # TTC <= 3.5s hoặc <= 2.8m tiến vào -> Cảnh báo
HUMAN_POT_DIST_M         = 2.8

OBSTACLE_HIGH_TTC_SEC    = 1.3   # Vật cản lớn phía trước: TTC <= 1.3s hoặc <= 0.85m
OBSTACLE_HIGH_DIST_M     = 0.85
OBSTACLE_POT_DIST_M      = 1.8

# Ngưỡng Tầng Phản Xạ Quang Học Nhanh (FastLoomingReflex) - cân bằng nhạy & chống quay đầu báo giả
REFLEX_BG_EGO_MAX        = 16.0  # Bỏ qua khi nền thay đổi mạnh (quay đầu đột ngột)
REFLEX_MIN_MOTION_PCT    = 10.0  # % diện tích khung chuyển động tối thiểu
REFLEX_CONSEC_FRAMES     = 2     # Yêu cầu 2 khung liên tiếp (~300ms) để triệt tiêu nhiễu 1 khung
REFLEX_HIGH_AREA_RATIO   = 0.28  # >= 28% khung hình & phình to -> Nguy hiểm cao
REFLEX_HIGH_MOTION_PCT   = 18.0
REFLEX_POT_AREA_RATIO    = 0.16  # >= 16% khung hình & phình to -> Cảnh báo
REFLEX_POT_MOTION_PCT    = 13.0
REFLEX_HOLD_SECONDS      = 0.80  # Thời gian giữ trạng thái phản xạ nhanh

# Thời gian giãn cách (Cooldown) tránh đọc dồn / kêu liên tục gây khó chịu
VOICE_COOLDOWN_SECONDS        = 5.0   # Cảnh báo POTENTIAL_DANGER
VOICE_COOLDOWN_HIGH_SECONDS   = 2.8   # Cảnh báo HIGH_DANGER
VOICE_GLOBAL_COOLDOWN_SECONDS = 2.5   # Giãn cách tối thiểu toàn cục
VOICE_ESCALATION_BYPASS_SEC   = 0.8   # Độ trễ ngắt ưu tiên khi leo thang lên HIGH_DANGER

HAPTIC_COOLDOWN_HIGH_SEC      = 1.5   # Giãn cách rung mức Nguy hiểm cao
HAPTIC_COOLDOWN_POTENTIAL_SEC = 2.8   # Giãn cách rung mức Cảnh báo
BUZZER_COOLDOWN_HIGH_SEC      = 2.5   # Giãn cách bíp còi mức Nguy hiểm cao

# ==============================================================================
# 6. GIÁM SÁT PIN, WEB DASHBOARD & THÔNG BÁO SOS
# ==============================================================================
BATTERY_CAPACITY_MAH    = 5000.0
BATTERY_EST_RUNTIME_HRS = 4.5
BATTERY_FULL_VOLTAGE    = 8.4
BATTERY_EMPTY_VOLTAGE   = 6.4

WEB_HOST = '0.0.0.0'
WEB_PORT = 5000

TELEGRAM_BOT_TOKEN = os.environ.get("SMART_HELMET_TG_TOKEN", "9030543949:AAEWLbp9djbgJmENcKk5sBEg8i4pfibL4y4")
TELEGRAM_CHAT_ID   = os.environ.get("SMART_HELMET_TG_CHAT_ID", "-5348321214")
NTFY_TOPIC         = os.environ.get("SMART_HELMET_NTFY_TOPIC", "")
NTFY_SERVER        = os.environ.get("SMART_HELMET_NTFY_SERVER", "https://ntfy.sh")
SOS_WEBHOOK_URL    = os.environ.get("SMART_HELMET_SOS_WEBHOOK", "")

# Cấu hình gửi cảnh báo qua Gmail (kèm vị trí GPS, ảnh 3 camera, pin & trạng thái)
ALERT_EMAIL_CONFIG_FILE    = os.path.join(os.path.dirname(__file__), 'email_config.json')
ALERT_EMAIL_TO             = os.environ.get("SMART_HELMET_EMAIL_TO", "anhduiongktvn@gmail.com, trandat09062003@gmail.com")
ALERT_SMTP_USER            = os.environ.get("SMART_HELMET_SMTP_USER", "dubbies09062003@gmail.com")
ALERT_SMTP_PASS            = os.environ.get("SMART_HELMET_SMTP_PASS", "yfhiydfehdbrdkwu")
ALERT_SMTP_HOST            = os.environ.get("SMART_HELMET_SMTP_HOST", "smtp.gmail.com")
ALERT_SMTP_PORT            = int(os.environ.get("SMART_HELMET_SMTP_PORT", "465"))
ALERT_EMAIL_DANGER_CD_SEC  = 60.0  # Giãn cách gửi Gmail cho cảnh báo NGUY HIỂM CAO (chống spam)
