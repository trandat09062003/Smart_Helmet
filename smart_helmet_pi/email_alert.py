"""
SMART HELMET 360° - MODULE GỬI CẢNH BÁO QUA GMAIL (KÈM VỊ TRÍ GPS + ẢNH 3 CAMERA + THÔNG SỐ MŨ)
- Mặc định gửi về địa chỉ nhận: anhduiongktvn@gmail.com (có thể cấu hình trực tiếp trên Web Dashboard).
- Hỗ trợ gửi tự động khi:
    1) Kích hoạt SOS khẩn cấp (gửi ngay lập tức).
    2) Phát hiện NGUY HIỂM CAO (có giãn cách cooldown chống spam, mặc định 60 giây).
    3) Nhấn nút "Gửi báo cáo / Thử Gmail" trực tiếp trên Web Dashboard.
- Đính kèm trực tiếp (inline + attachment) ảnh chụp tức thời của cả 3 camera:
    * Camera Trước (0° - FRONT)
    * Camera Sau Phải (120° - REAR_RIGHT)
    * Camera Sau Trái (240° - REAR_LEFT)
"""
import os
import json
import time
import html
import ssl
import smtplib
import logging
import threading
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.mime.image import MIMEImage
import cv2
import config

logger = logging.getLogger("EmailAlert")

CAM_LABELS_VN = {
    'FRONT':      ('Camera Trước (0°)', 'cam_front_0deg.jpg'),
    'REAR_RIGHT': ('Camera Sau Phải (120°)', 'cam_rear_right_120deg.jpg'),
    'REAR_LEFT':  ('Camera Sau Trái (240°)', 'cam_rear_left_240deg.jpg'),
}


DEFAULT_ALERT_EMAILS = "anhduiongktvn@gmail.com, trandat09062003@gmail.com"


def parse_recipient_emails(raw) -> list:
    """Tách danh sách nhiều địa chỉ Gmail ngăn cách bằng dấu phẩy hoặc chấm phẩy."""
    if not raw:
        return []
    if isinstance(raw, (list, tuple)):
        parts = [str(x).strip() for x in raw]
    else:
        parts = str(raw).replace(';', ',').replace('\n', ',').split(',')
    out = []
    seen = set()
    for p in parts:
        addr = p.strip()
        if addr and '@' in addr and addr.lower() not in seen:
            seen.add(addr.lower())
            out.append(addr)
    return out


class EmailAlertManager:
    def __init__(self, camera_mgr=None, state_holder=None, system_monitor=None, sos_mgr=None, gps_nav=None, config_path: str = None):
        self.camera_mgr = camera_mgr
        self.state_holder = state_holder if state_holder is not None else {}
        self.system_monitor = system_monitor
        self.sos_mgr = sos_mgr
        self.gps_nav = gps_nav

        self.config_path = config_path or getattr(
            config,
            'ALERT_EMAIL_CONFIG_FILE',
            os.path.join(os.path.dirname(__file__), 'email_config.json')
        )
        self._lock = threading.RLock()
        self._send_lock = threading.Lock()

        self.settings = {
            'enabled': True,
            'to_email': getattr(config, 'ALERT_EMAIL_TO', DEFAULT_ALERT_EMAILS) or DEFAULT_ALERT_EMAILS,
            'smtp_user': getattr(config, 'ALERT_SMTP_USER', ''),
            'smtp_pass': getattr(config, 'ALERT_SMTP_PASS', ''),
            'smtp_host': getattr(config, 'ALERT_SMTP_HOST', 'smtp.gmail.com'),
            'smtp_port': int(getattr(config, 'ALERT_SMTP_PORT', 465)),
            'send_on_sos': True,
            'send_on_high_danger': True,
            'high_danger_cooldown_sec': float(getattr(config, 'ALERT_EMAIL_DANGER_CD_SEC', 60.0)),
        }

        self.last_sent_time = 0.0
        self.last_danger_email_time = 0.0
        self.last_event_type = ""
        self.last_status_vn = "Chưa gửi email nào."
        self.last_error = ""
        self.sent_count = 0
        self.sending = False

        self._load_config()

    def attach_refs(self, sos_mgr=None, gps_nav=None, camera_mgr=None, system_monitor=None, state_holder=None):
        if sos_mgr is not None:
            self.sos_mgr = sos_mgr
        if gps_nav is not None:
            self.gps_nav = gps_nav
        if camera_mgr is not None:
            self.camera_mgr = camera_mgr
        if system_monitor is not None:
            self.system_monitor = system_monitor
        if state_holder is not None:
            self.state_holder = state_holder

    # ==========================================================================
    # LƯU / NẠP CẤU HÌNH GMAIL
    # ==========================================================================
    def _load_config(self):
        with self._lock:
            if os.path.exists(self.config_path):
                try:
                    with open(self.config_path, 'r', encoding='utf-8') as f:
                        saved = json.load(f)
                    if isinstance(saved, dict):
                        for k in self.settings:
                            if k in saved and saved[k] is not None:
                                self.settings[k] = saved[k]
                except Exception as e:
                    logger.warning(f"Lỗi đọc cấu hình Gmail ({e}), dùng mặc định.")
            else:
                self._save_config_locked()

            # Biến môi trường ưu tiên nếu file chưa có thông tin đăng nhập
            if not self.settings.get('smtp_user') and getattr(config, 'ALERT_SMTP_USER', ''):
                self.settings['smtp_user'] = config.ALERT_SMTP_USER
            if not self.settings.get('smtp_pass') and getattr(config, 'ALERT_SMTP_PASS', ''):
                self.settings['smtp_pass'] = str(config.ALERT_SMTP_PASS).replace(' ', '').strip()
            else:
                self.settings['smtp_pass'] = str(self.settings.get('smtp_pass', '')).replace(' ', '').strip()
            if not self.settings.get('to_email'):
                self.settings['to_email'] = DEFAULT_ALERT_EMAILS

            if self.is_configured():
                self.last_status_vn = f"Sẵn sàng gửi tới {self.settings['to_email']}"
            else:
                self.last_status_vn = f"Cần nhập Gmail gửi & Mật khẩu ứng dụng (App Password) để gửi tới {self.settings['to_email']}"

    def _save_config_locked(self):
        try:
            tmp = self.config_path + ".tmp"
            with open(tmp, 'w', encoding='utf-8') as f:
                json.dump(self.settings, f, ensure_ascii=False, indent=2)
            try:
                os.chmod(tmp, 0o600)
            except Exception:
                pass
            os.replace(tmp, self.config_path)
        except Exception as e:
            logger.error(f"Lỗi lưu cấu hình Gmail: {e}")

    def is_configured(self) -> bool:
        with self._lock:
            return bool(
                self.settings.get('enabled', True)
                and len(parse_recipient_emails(self.settings.get('to_email', ''))) > 0
                and str(self.settings.get('smtp_user', '')).strip()
                and str(self.settings.get('smtp_pass', '')).strip()
            )

    def update_config(self, data: dict) -> dict:
        with self._lock:
            if 'enabled' in data:
                self.settings['enabled'] = bool(data['enabled'])
            if 'to_email' in data and str(data['to_email']).strip():
                recips = parse_recipient_emails(data['to_email'])
                if recips:
                    self.settings['to_email'] = ", ".join(recips)
            if 'smtp_user' in data:
                self.settings['smtp_user'] = str(data['smtp_user']).strip()
            if 'smtp_pass' in data and str(data['smtp_pass']).strip():
                # Loại bỏ khoảng trắng copy từ Google App Password (vd: "abcd efgh ijkl mnop")
                self.settings['smtp_pass'] = str(data['smtp_pass']).replace(' ', '').strip()
            if 'smtp_host' in data and str(data['smtp_host']).strip():
                self.settings['smtp_host'] = str(data['smtp_host']).strip()
            if 'smtp_port' in data:
                try:
                    self.settings['smtp_port'] = int(data['smtp_port'])
                except Exception:
                    pass
            if 'send_on_sos' in data:
                self.settings['send_on_sos'] = bool(data['send_on_sos'])
            if 'send_on_high_danger' in data:
                self.settings['send_on_high_danger'] = bool(data['send_on_high_danger'])
            if 'high_danger_cooldown_sec' in data:
                try:
                    self.settings['high_danger_cooldown_sec'] = max(15.0, float(data['high_danger_cooldown_sec']))
                except Exception:
                    pass
            self._save_config_locked()
            if self.is_configured():
                self.last_error = ""
                self.last_status_vn = f"Đã lưu cấu hình — sẵn sàng gửi tới {self.settings['to_email']}"
            else:
                self.last_status_vn = f"Chưa đủ Gmail gửi / App Password để gửi tới {self.settings['to_email']}"
            self.state_holder['latest_log'] = f"[GMAIL] Cập nhật cấu hình gửi cảnh báo tới {self.settings['to_email']}."
            return self.get_status()

    def get_status(self) -> dict:
        with self._lock:
            return {
                'enabled': bool(self.settings.get('enabled', True)),
                'configured': self.is_configured(),
                'to_email': self.settings.get('to_email', DEFAULT_ALERT_EMAILS),
                'to_emails': parse_recipient_emails(self.settings.get('to_email', DEFAULT_ALERT_EMAILS)),
                'smtp_user': self.settings.get('smtp_user', ''),
                'has_password': bool(str(self.settings.get('smtp_pass', '')).strip()),
                'smtp_host': self.settings.get('smtp_host', 'smtp.gmail.com'),
                'smtp_port': int(self.settings.get('smtp_port', 465)),
                'send_on_sos': bool(self.settings.get('send_on_sos', True)),
                'send_on_high_danger': bool(self.settings.get('send_on_high_danger', True)),
                'high_danger_cooldown_sec': float(self.settings.get('high_danger_cooldown_sec', 60.0)),
                'sending': self.sending,
                'sent_count': self.sent_count,
                'last_sent_time': self.last_sent_time,
                'last_event_type': self.last_event_type,
                'last_status_vn': self.last_status_vn,
                'last_error': self.last_error,
            }

    # ==========================================================================
    # CHỤP ẢNH TỨC THỜI TỪ 3 CAMERA (FRONT, REAR_RIGHT, REAR_LEFT)
    # ==========================================================================
    def _capture_3_cameras(self) -> list:
        """Trả về danh sách (cam_key, vn_title, filename, jpeg_bytes) từ 3 camera hiện tại."""
        active_cams = list(getattr(config, 'ACTIVE_CAMERAS', ['FRONT', 'REAR_RIGHT', 'REAR_LEFT']))
        cam_jpegs = self.state_holder.get('cam_jpegs', {}) if isinstance(self.state_holder, dict) else {}
        snapshots = []

        for cam_key in active_cams:
            title_vn, fname = CAM_LABELS_VN.get(cam_key, (f"Camera {cam_key}", f"cam_{cam_key.lower()}.jpg"))
            jpg_bytes = cam_jpegs.get(cam_key)

            if not jpg_bytes and self.camera_mgr is not None:
                try:
                    raw = self.camera_mgr.get_frame(cam_key)
                    if raw is not None:
                        ok, enc = cv2.imencode('.jpg', raw, [cv2.IMWRITE_JPEG_QUALITY, 82])
                        if ok:
                            jpg_bytes = enc.tobytes()
                except Exception as e:
                    logger.debug(f"Không chụp được ảnh {cam_key}: {e}")

            if jpg_bytes:
                snapshots.append((cam_key, title_vn, fname, bytes(jpg_bytes)))

        return snapshots

    # ==========================================================================
    # TẠO NỘI DUNG EMAIL HTML + ẢNH 3 CAM + GPS + PIN + KẾT NỐI
    # ==========================================================================
    def _build_email_message(self, event_type: str, title: str, summary: str,
                             gps: dict, battery: dict, connectivity: dict,
                             nav_status: dict, extra_object: dict, snapshots: list,
                             from_addr: str, to_addr: str) -> MIMEMultipart:
        time_str = time.strftime('%H:%M:%S %d/%m/%Y')

        if event_type == 'SOS':
            subject = f"🚨 [SOS KHẨN CẤP] Smart Helmet 360° - {time_str}"
            banner_bg = "#dc2626"
            badge_txt = "BÁO ĐỘNG KHẨN CẤP SOS"
        elif event_type == 'HIGH_DANGER':
            obj_lbl = (extra_object or {}).get('vn_label', 'Vật thể đang chuyển động tới')
            obj_sec = (extra_object or {}).get('sector_vn', '')
            obj_dist = (extra_object or {}).get('distance_m', '')
            subject = f"⚠️ [NGUY HIỂM CAO] {obj_lbl} ({obj_sec}, {obj_dist}m) - Smart Helmet 360°"
            banner_bg = "#d97706"
            badge_txt = "CẢNH BÁO NGUY HIỂM CAO 360°"
        else:
            subject = f"📸 [BÁO CÁO GPS & 3 CAMERA] Smart Helmet 360° - {time_str}"
            banner_bg = "#2563eb"
            badge_txt = "BÁO CÁO GIÁM SÁT TỨC THÌ"

        msg = MIMEMultipart('related')
        msg['Subject'] = subject
        msg['From'] = f"Smart Helmet 360 <{from_addr}>"
        msg['To'] = to_addr

        gps = gps or {}
        battery = battery or {}
        connectivity = connectivity or {}

        has_loc = bool(gps.get('has_location') and gps.get('lat') is not None and gps.get('lon') is not None)
        coord_str = f"{gps['lat']}, {gps['lon']}" if has_loc else "Chưa khóa được vệ tinh GPS"
        maps_url = gps.get('maps_url', '') if has_loc else ''
        gps_src = gps.get('location_source_vn') or "GPS NEO-6M"
        sats = gps.get('satellites', 0)

        bat_str = f"{battery.get('percent', '--')}% ({battery.get('voltage_v', '--')}V - {battery.get('status_vn', '--')})"
        net_str = (
            f"{connectivity.get('overall_vn', '--')} | IP: {connectivity.get('ip', '--')} | "
            f"Wi-Fi: {connectivity.get('signal_pct', 0)}% | "
            f"Camera: {connectivity.get('cameras_online', 0)}/{connectivity.get('cameras_total', 3)}"
        )

        # Thông tin vật thể nguy hiểm (nếu có)
        obj_html = ""
        obj_plain = ""
        if extra_object:
            o_lbl = html.escape(str(extra_object.get('vn_label', 'Vật thể đang chuyển động tới')))
            o_sec = html.escape(str(extra_object.get('sector_vn', '--')))
            o_dist = extra_object.get('distance_m', '--')
            o_mv = html.escape(str(extra_object.get('movement_vn', '--')))
            o_score = extra_object.get('risk_score', '--')
            obj_html = f"""
            <div style="background:#fef2f2;border:1px solid #fecaca;border-radius:8px;padding:12px 14px;margin:12px 0;">
                <div style="font-weight:700;color:#991b1b;margin-bottom:4px;">Chi tiết đối tượng cảnh báo</div>
                <div style="color:#1f2937;font-size:14px;">
                    <strong>{o_lbl}</strong> · Vị trí: <strong>{o_sec}</strong> · Khoảng cách: <strong>{o_dist} m</strong><br>
                    Trạng thái: {o_mv} · Điểm rủi ro: <strong>{o_score}/100</strong>
                </div>
            </div>
            """
            obj_plain = f"\n• Đối tượng: {extra_object.get('vn_label')} | {extra_object.get('sector_vn')} | {o_dist}m | {extra_object.get('movement_vn')} ({o_score}/100)\n"

        # Thông tin dẫn đường GPS (nếu đang bật)
        nav_html = ""
        nav_plain = ""
        if nav_status and nav_status.get('active') and nav_status.get('target'):
            tgt = nav_status['target']
            nav_html = f"""
            <tr>
                <td style="padding:8px 10px;color:#6b7280;border-bottom:1px solid #e5e7eb;">Đang dẫn đường tới</td>
                <td style="padding:8px 10px;font-weight:600;color:#111827;border-bottom:1px solid #e5e7eb;">
                    {html.escape(str(tgt.get('name', '')))} ({nav_status.get('distance_vn') or '--'} · {html.escape(str(nav_status.get('turn_vn') or ''))})
                </td>
            </tr>
            """
            nav_plain = f"• Đang dẫn đường tới: {tgt.get('name')} ({nav_status.get('distance_vn')} - {nav_status.get('turn_vn')})\n"

        maps_btn_html = (
            f'<a href="{html.escape(maps_url)}" style="display:inline-block;margin-top:10px;padding:10px 16px;'
            f'background:#111827;color:#ffffff;text-decoration:none;border-radius:6px;font-weight:600;font-size:13px;">'
            f'📍 Mở vị trí trên Google Maps</a>'
        ) if maps_url else '<span style="color:#6b7280;font-size:12px;">(Chưa có liên kết Google Maps do GPS chưa khóa vệ tinh)</span>'

        # Khối hiển thị 3 ảnh camera inline
        cams_html_parts = []
        for cam_key, title_vn, fname, _ in snapshots:
            cid = f"cam_{cam_key}"
            cams_html_parts.append(f"""
            <div style="margin-bottom:14px;border:1px solid #e5e7eb;border-radius:8px;overflow:hidden;background:#0f172a;">
                <div style="padding:7px 12px;background:#1e293b;color:#f8fafc;font-size:13px;font-weight:600;">
                    📷 {html.escape(title_vn)}
                </div>
                <img src="cid:{cid}" alt="{html.escape(title_vn)}" style="width:100%;max-width:560px;display:block;">
            </div>
            """)

        cams_html = (
            "".join(cams_html_parts)
            if cams_html_parts
            else '<p style="color:#6b7280;font-size:13px;">Không có khung hình camera nào tại thời điểm chụp.</p>'
        )

        plain_text = (
            f"{badge_txt} - SMART HELMET 360°\n"
            f"Tiêu đề: {title}\n"
            f"Thời gian: {time_str}\n"
            f"Nội dung: {summary}\n"
            f"{obj_plain}"
            f"• Tọa độ GPS: {coord_str}\n"
            f"• Nguồn GPS: {gps_src} ({sats} vệ tinh)\n"
            f"• Google Maps: {maps_url or 'Chưa khả dụng'}\n"
            f"{nav_plain}"
            f"• Mức Pin: {bat_str}\n"
            f"• Kết nối: {net_str}\n"
            f"• Ảnh đính kèm: {len(snapshots)} camera hiện tại.\n"
        )

        html_body = f"""
        <html>
        <body style="margin:0;padding:16px;background:#f3f4f6;font-family:Arial,Helvetica,sans-serif;color:#111827;">
            <div style="max-width:620px;margin:0 auto;background:#ffffff;border-radius:12px;overflow:hidden;border:1px solid #e5e7eb;">
                <div style="background:{banner_bg};color:#ffffff;padding:16px 20px;">
                    <div style="font-size:12px;letter-spacing:0.06em;opacity:0.9;font-weight:700;">SMART HELMET 360° ADAS</div>
                    <div style="font-size:19px;font-weight:700;margin-top:4px;">{html.escape(badge_txt)}</div>
                    <div style="font-size:13px;opacity:0.95;margin-top:4px;">{html.escape(title)} · {html.escape(time_str)}</div>
                </div>
                <div style="padding:18px 20px;">
                    <p style="margin:0 0 12px 0;font-size:14px;line-height:1.5;color:#1f2937;">{html.escape(summary)}</p>
                    {obj_html}
                    <table style="width:100%;border-collapse:collapse;font-size:13px;margin:10px 0;">
                        <tr>
                            <td style="padding:8px 10px;color:#6b7280;border-bottom:1px solid #e5e7eb;width:36%;">Tọa độ GPS</td>
                            <td style="padding:8px 10px;font-weight:700;color:#111827;border-bottom:1px solid #e5e7eb;font-family:monospace;">{html.escape(coord_str)}</td>
                        </tr>
                        <tr>
                            <td style="padding:8px 10px;color:#6b7280;border-bottom:1px solid #e5e7eb;">Nguồn định vị</td>
                            <td style="padding:8px 10px;color:#111827;border-bottom:1px solid #e5e7eb;">{html.escape(str(gps_src))} ({sats} vệ tinh)</td>
                        </tr>
                        {nav_html}
                        <tr>
                            <td style="padding:8px 10px;color:#6b7280;border-bottom:1px solid #e5e7eb;">Mức Pin</td>
                            <td style="padding:8px 10px;color:#111827;border-bottom:1px solid #e5e7eb;">{html.escape(bat_str)}</td>
                        </tr>
                        <tr>
                            <td style="padding:8px 10px;color:#6b7280;border-bottom:1px solid #e5e7eb;">Kết nối &amp; Camera</td>
                            <td style="padding:8px 10px;color:#111827;border-bottom:1px solid #e5e7eb;">{html.escape(net_str)}</td>
                        </tr>
                    </table>
                    <div style="margin:10px 0 18px 0;">{maps_btn_html}</div>

                    <div style="font-size:14px;font-weight:700;color:#111827;margin:16px 0 10px 0;">
                        Ảnh thực tế từ {len(snapshots)} Camera tại thời điểm cảnh báo
                    </div>
                    {cams_html}
                </div>
            </div>
        </body>
        </html>
        """

        alt = MIMEMultipart('alternative')
        alt.attach(MIMEText(plain_text, 'plain', 'utf-8'))
        alt.attach(MIMEText(html_body, 'html', 'utf-8'))
        msg.attach(alt)

        for cam_key, _, fname, jpg_bytes in snapshots:
            img_part = MIMEImage(jpg_bytes, _subtype='jpeg', name=fname)
            img_part.add_header('Content-ID', f'<cam_{cam_key}>')
            img_part.add_header('Content-Disposition', 'inline', filename=fname)
            msg.attach(img_part)

        return msg

    # ==========================================================================
    # GỬI EMAIL SMTP (SSL 465 / FALLBACK STARTTLS 587)
    # ==========================================================================
    def send_alert_sync(self, event_type: str = 'MANUAL', title: str = 'Báo cáo tức thời',
                        summary: str = '', payload: dict = None, extra_object: dict = None) -> tuple:
        with self._lock:
            cfg = dict(self.settings)

        recipients = parse_recipient_emails(cfg.get('to_email', ''))
        to_addr_display = ", ".join(recipients)
        smtp_user = str(cfg.get('smtp_user', '')).strip()
        smtp_pass = str(cfg.get('smtp_pass', '')).replace(' ', '').strip()
        smtp_host = str(cfg.get('smtp_host', 'smtp.gmail.com')).strip()
        smtp_port = int(cfg.get('smtp_port', 465))

        if not cfg.get('enabled', True):
            return False, "Tính năng gửi Gmail đang tắt."
        if not recipients:
            return False, "Chưa thiết lập địa chỉ Gmail nhận hợp lệ."
        if not smtp_user or not smtp_pass:
            err = f"Chưa nhập Gmail gửi hoặc Mật khẩu ứng dụng (App Password) để gửi tới {to_addr_display}."
            with self._lock:
                self.last_error = err
                self.last_status_vn = err
            logger.warning(f"[GMAIL] {err}")
            return False, err

        # Thu thập dữ liệu GPS, Pin, Kết nối, Dẫn đường & 3 ảnh Camera hiện tại
        gps = (payload or {}).get('gps') or (self.sos_mgr.get_gps_status() if self.sos_mgr else {})
        battery = (payload or {}).get('battery') or (self.system_monitor.get_battery_status() if self.system_monitor else {})
        connectivity = (payload or {}).get('connectivity') or (
            self.system_monitor.get_connection_status(
                camera_mgr=self.camera_mgr,
                sos_mgr=self.sos_mgr,
                active_app_clients=self.sos_mgr.get_active_app_count() if self.sos_mgr else 0
            ) if self.system_monitor else {}
        )
        nav_status = self.gps_nav.get_status(gps) if self.gps_nav else None
        snapshots = self._capture_3_cameras()

        msg = self._build_email_message(
            event_type=event_type,
            title=title,
            summary=summary or "Hệ thống Smart Helmet 360° gửi kèm vị trí GPS và hình ảnh 3 camera hiện tại.",
            gps=gps,
            battery=battery,
            connectivity=connectivity,
            nav_status=nav_status,
            extra_object=extra_object,
            snapshots=snapshots,
            from_addr=smtp_user,
            to_addr=to_addr_display,
        )

        with self._send_lock:
            with self._lock:
                self.sending = True
            try:
                ctx = ssl.create_default_context()
                if smtp_port == 465:
                    with smtplib.SMTP_SSL(smtp_host, smtp_port, timeout=15, context=ctx) as server:
                        server.login(smtp_user, smtp_pass)
                        server.sendmail(smtp_user, recipients, msg.as_string())
                else:
                    with smtplib.SMTP(smtp_host, smtp_port, timeout=15) as server:
                        server.ehlo()
                        server.starttls(context=ctx)
                        server.ehlo()
                        server.login(smtp_user, smtp_pass)
                        server.sendmail(smtp_user, recipients, msg.as_string())

                now = time.time()
                ok_msg = f"Đã gửi Gmail [{event_type}] kèm {len(snapshots)} ảnh camera tới {to_addr_display} lúc {time.strftime('%H:%M:%S')}."
                with self._lock:
                    self.last_sent_time = now
                    self.last_event_type = event_type
                    self.sent_count += 1
                    self.last_error = ""
                    self.last_status_vn = ok_msg
                    self.sending = False
                self.state_holder['latest_log'] = f"[GMAIL OK] {ok_msg}"
                logger.info(f"[GMAIL OK] {ok_msg}")
                return True, ok_msg
            except Exception as e:
                err_msg = f"Lỗi gửi Gmail tới {to_addr_display}: {e}"
                with self._lock:
                    self.last_error = str(e)
                    self.last_status_vn = err_msg
                    self.sending = False
                self.state_holder['latest_log'] = f"[GMAIL LỖI] {err_msg}"
                logger.error(f"[GMAIL LỖI] {err_msg}")
                return False, err_msg

    def send_sos_async(self, payload: dict):
        with self._lock:
            if not self.settings.get('enabled', True) or not self.settings.get('send_on_sos', True):
                return
        summary = (
            f"Người dùng vừa kích hoạt BÁO ĐỘNG KHẨN CẤP SOS (nguồn: {(payload or {}).get('source', 'NUT_BAM')}). "
            "Vui lòng xem vị trí GPS và hình ảnh 3 camera đính kèm để hỗ trợ kịp thời!"
        )
        threading.Thread(
            target=self.send_alert_sync,
            kwargs={
                'event_type': 'SOS',
                'title': f"Kích hoạt SOS từ {(payload or {}).get('source', 'NUT_BAM')}",
                'summary': summary,
                'payload': payload,
            },
            daemon=True,
        ).start()

    def send_high_danger_async(self, obs_dict: dict):
        now = time.time()
        with self._lock:
            if not self.settings.get('enabled', True) or not self.settings.get('send_on_high_danger', True):
                return
            if not self.is_configured():
                return
            cd = float(self.settings.get('high_danger_cooldown_sec', 60.0))
            if (now - self.last_danger_email_time) < cd:
                return
            self.last_danger_email_time = now

        lbl = (obs_dict or {}).get('vn_label', 'Vật thể đang chuyển động tới')
        sec = (obs_dict or {}).get('sector_vn', 'xung quanh')
        dist = (obs_dict or {}).get('distance_m', '--')
        summary = (
            f"Phát hiện tình huống NGUY HIỂM CAO: {lbl} tại {sec}, khoảng cách {dist} mét. "
            "Đính kèm tọa độ GPS và ảnh chụp tức thời từ 3 camera 360°."
        )
        threading.Thread(
            target=self.send_alert_sync,
            kwargs={
                'event_type': 'HIGH_DANGER',
                'title': f"Nguy hiểm cao: {lbl} ({sec})",
                'summary': summary,
                'extra_object': obs_dict,
            },
            daemon=True,
        ).start()
