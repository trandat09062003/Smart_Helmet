"""
SMART HELMET 360° - TẢI & XUẤT TOÀN BỘ MODEL PRETRAINED SANG NCNN CHO RASPBERRY PI 4
Không cần train lại: sử dụng các model mã nguồn mở đã huấn luyện sẵn kết hợp tối ưu NCNN (ARM64).
"""
import os
import sys
import shutil
import urllib.request

os.environ.setdefault("YOLO_CONFIG_DIR", "/tmp/Ultralytics")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
MODELS_DIR = os.path.join(BASE_DIR, "models")
os.makedirs(MODELS_DIR, exist_ok=True)


def download_hf_file(repo_id: str, filename: str, dest_path: str) -> bool:
    if os.path.exists(dest_path) and os.path.getsize(dest_path) > 500_000:
        print(f"[SKIP] Đã có sẵn: {os.path.basename(dest_path)} ({os.path.getsize(dest_path) / 1e6:.2f} MB)")
        return True
    try:
        from huggingface_hub import hf_hub_download
        print(f"[DOWNLOAD] {repo_id}/{filename} -> {dest_path}")
        cached = hf_hub_download(repo_id=repo_id, filename=filename)
        shutil.copy2(cached, dest_path)
        print(f"[OK] Đã tải {os.path.basename(dest_path)} ({os.path.getsize(dest_path) / 1e6:.2f} MB)")
        return True
    except Exception as e:
        print(f"[WARN] Lỗi tải từ HF ({repo_id}/{filename}): {e}")
        return False


def download_all():
    from ultralytics import YOLO

    # 1. yolov8n.pt (COCO 80 lớp - đã có sẵn)
    coco_pt = os.path.join(MODELS_DIR, "yolov8n.pt")
    if not os.path.exists(coco_pt):
        print("[DOWNLOAD] yolov8n.pt...")
        YOLO("yolov8n.pt")
        if os.path.exists("yolov8n.pt"):
            shutil.move("yolov8n.pt", coco_pt)
    else:
        print(f"[SKIP] Đã có sẵn: yolov8n.pt ({os.path.getsize(coco_pt) / 1e6:.2f} MB)")

    # 2. yolov8n-oiv7.pt (Open Images V7 - 601 lớp: Stairs, Door, Chopsticks, Street light, Bottle, Mobile phone, Bowl, Chair, Box...)
    oiv7_pt = os.path.join(MODELS_DIR, "yolov8n-oiv7.pt")
    if not os.path.exists(oiv7_pt) or os.path.getsize(oiv7_pt) < 500_000:
        print("[DOWNLOAD] yolov8n-oiv7.pt (Ultralytics Open Images V7 - 601 classes)...")
        m = YOLO(oiv7_pt)
        print(f"[OK] yolov8n-oiv7.pt: {len(m.names)} lớp")
    else:
        print(f"[SKIP] Đã có sẵn: yolov8n-oiv7.pt ({os.path.getsize(oiv7_pt) / 1e6:.2f} MB)")

    # 3. Tiền tệ Việt Nam (Polymer 10k-500k)
    vnd_pt = os.path.join(MODELS_DIR, "vnd_currency.pt")
    ok_vnd = download_hf_file("DangKhoa09/yolo26-vietnamese-money", "best.pt", vnd_pt)
    if not ok_vnd:
        print("[ERROR] Không tải được model tiền tệ VN!")

    # 4. Hố / Ổ gà (Pothole Detection)
    pothole_pt = os.path.join(MODELS_DIR, "pothole_yolov8.pt")
    ok_pot = download_hf_file("peterhdd/pothole-detection-yolov8", "best.pt", pothole_pt)
    if not ok_pot:
        ok_pot = download_hf_file("vinothvikas1987/pothole-detection-yolov8", "best.pt", pothole_pt)
    if not ok_pot:
        download_hf_file("Samdutse/pothole-yolov8", "best.pt", pothole_pt)

    # 5. Giọng nói Tiếng Việt Neural Offline (Piper TTS - vi_VN-vais1000-medium)
    piper_dir = os.path.join(MODELS_DIR, "piper")
    os.makedirs(piper_dir, exist_ok=True)
    for pf in ("vi/vi_VN/vais1000/medium/vi_VN-vais1000-medium.onnx", "vi/vi_VN/vais1000/medium/vi_VN-vais1000-medium.onnx.json"):
        download_hf_file("rhasspy/piper-voices", pf, os.path.join(piper_dir, os.path.basename(pf)))

    # 5. Kiểm tra nhanh các lớp của từng model đã tải
    print("\n=== KIỂM TRA CÁC MODEL ĐÃ TẢI ===")
    for name in ("yolov8n.pt", "yolov8n-oiv7.pt", "vnd_currency.pt", "pothole_yolov8.pt"):
        p = os.path.join(MODELS_DIR, name)
        if os.path.exists(p):
            try:
                m = YOLO(p)
                names_sample = list(m.names.values())[:15]
                print(f"  - {name}: {len(m.names)} classes | sample={names_sample}")
            except Exception as e:
                print(f"  - {name}: LOAD ERROR: {e}")


def export_all_ncnn():
    from ultralytics import YOLO

    export_plan = [
        ("yolov8n.pt", 320),
        ("yolov8n-oiv7.pt", 320),
        ("indoor_custom.pt", 320),
        ("pothole_yolov8.pt", 256),
        ("vnd_currency.pt", 320),
    ]
    print("\n=== XUẤT SANG NCNN (TỐI ƯU ARM64 PI 4) ===")
    for fname, imgsz in export_plan:
        pt_path = os.path.join(MODELS_DIR, fname)
        ncnn_dir = os.path.join(MODELS_DIR, fname.replace(".pt", "_ncnn_model"))
        if not os.path.exists(pt_path):
            print(f"[SKIP] Không thấy {fname}")
            continue
        if os.path.isdir(ncnn_dir) and os.path.exists(os.path.join(ncnn_dir, "model.ncnn.param")):
            print(f"[SKIP] Đã có NCNN: {os.path.basename(ncnn_dir)}")
            continue
        try:
            print(f"[EXPORT] {fname} -> NCNN (imgsz={imgsz})...")
            m = YOLO(pt_path)
            out = m.export(format="ncnn", imgsz=imgsz)
            print(f"[OK] Đã xuất: {out}")
        except Exception as e:
            print(f"[WARN] Lỗi xuất NCNN cho {fname}: {e}")


if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else "all"
    if mode in ("download", "all"):
        download_all()
    if mode in ("export", "all"):
        export_all_ncnn()
