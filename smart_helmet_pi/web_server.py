"""
SMART HELMET 360 - GIAO DIỆN GIÁM SÁT & ĐIỀU KHIỂN THỜI GIAN THỰC (PRECISION AUTOMOTIVE UI)
Thiết kế tối giản chuẩn công nghiệp (Neutral Obsidian + Hairline Borders + Inline SVG Icons + Tabular Mono).
- 3 luồng Camera độc lập độ nét cao (/video_feed/FRONT, /video_feed/REAR_RIGHT, /video_feed/REAR_LEFT)
- Radar 360° cực chính xác, bảng phân tích chuyển động & khoảng cách, điều khiển tắt báo từng camera / bỏ qua 30s
- Đẩy cảnh báo SOS tức thì (< 50ms) qua SSE (/api/events) kèm Vị trí GPS NEO-6M, Mức Pin & Trạng thái kết nối
"""
import json
import time
import queue
import logging
import cv2
from flask import Flask, Response, render_template_string, jsonify, request, stream_with_context
from gps_navigator import parse_lat_lon_text

logger = logging.getLogger("WebServer")


def create_app(camera_mgr, haptic_ctrl, sos_mgr, ai_detector, state_holder,
               system_monitor=None, voice_alert=None, context_mgr=None,
               gps_nav=None, email_alert=None):
    app = Flask(__name__)

    @app.after_request
    def _add_cors_headers(resp):
        resp.headers["Access-Control-Allow-Origin"] = "*"
        resp.headers["Access-Control-Allow-Headers"] = "Content-Type"
        resp.headers["Access-Control-Allow-Methods"] = "GET, POST, PUT, DELETE, OPTIONS"
        return resp

    def _build_full_status():
        cpu = system_monitor.get_cpu_metrics() if system_monitor else {'cpu_temp': '--', 'cpu_usage': state_holder.get('cpu_usage', '--')}
        battery = system_monitor.get_battery_status() if system_monitor else {
            'percent': 0, 'voltage_v': 0.0, 'status_vn': 'Không rõ', 'level': 'GOOD', 'undervoltage': False, 'source': 'none'
        }
        connectivity = system_monitor.get_connection_status(
            camera_mgr=camera_mgr,
            sos_mgr=sos_mgr,
            active_app_clients=sos_mgr.get_active_app_count()
        ) if system_monitor else {
            'overall': 'ONLINE', 'overall_vn': 'Đang kết nối', 'wifi_connected': True,
            'ssid': '', 'ip': '', 'signal_pct': 0, 'signal_dbm': None,
            'internet_online': False, 'cameras_online': 0, 'cameras_total': 0,
            'connected_apps': sos_mgr.get_active_app_count()
        }

        ac = state_holder.setdefault('alert_control', {
            'global_muted': False,
            'muted_cameras': [],
            'snoozed_until': {}
        })
        now_t = time.time()
        active_snoozes = {
            k: int(round(v - now_t))
            for k, v in ac.get('snoozed_until', {}).items()
            if v > now_t
        }

        gps_st = sos_mgr.get_gps_status()
        return {
            'haptic': haptic_ctrl.get_status(),
            'cameras': camera_mgr.get_camera_status(),
            'gps': gps_st,
            'gps_nav': gps_nav.get_status(gps_st) if gps_nav else None,
            'email_alert': email_alert.get_status() if email_alert else None,
            'battery': battery,
            'connectivity': connectivity,
            'alert_control': {
                'global_muted': bool(ac.get('global_muted', False)),
                'muted_cameras': list(ac.get('muted_cameras', [])),
                'snoozed_sec': active_snoozes
            },
            'scene_360': state_holder.get('scene_360', {
                'overall_risk_level': 'NORMAL',
                'overall_risk_label_vn': 'Bình thường',
                'overall_risk_score': 0,
                'counts': {'NORMAL': 0, 'POTENTIAL_DANGER': 0, 'HIGH_DANGER': 0},
                'cam_risks': {},
                'sectors': {},
                'objects': []
            }),
            'voice': voice_alert.get_last_alert() if voice_alert else {'text': '', 'risk_level': 'NORMAL'},
            'context': state_holder.get('context', {}),
            'sos_active': sos_mgr.is_sos_active,
            'latest_sos': sos_mgr.latest_sos_event,
            'sos_history': sos_mgr.sos_history[:10],
            'cpu_temp': cpu['cpu_temp'],
            'cpu_usage': state_holder.get('cpu_usage', cpu['cpu_usage']),
            'fps': state_holder.get('fps', 6.0),
            'recent_log': state_holder.get('latest_log', None),
            'server_time': time.strftime('%H:%M:%S %d/%m/%Y')
        }

    HTML_TEMPLATE = """
    <!DOCTYPE html>
    <html lang="vi">
    <head>
        <meta charset="UTF-8">
        <meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0, user-scalable=no">
        <meta name="theme-color" content="#0a0b0e">
        <meta name="apple-mobile-web-app-capable" content="yes">
        <link rel="manifest" href="/manifest.json">
        <title>HELMET 360 — Hệ thống Giám sát An toàn</title>
        <link rel="preconnect" href="https://fonts.googleapis.com">
        <link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&family=JetBrains+Mono:wght@400;500;600&display=swap" rel="stylesheet">
        <style>
            :root {
                --bg: #0a0b0e;
                --surface: #111318;
                --surface-elevated: #171a21;
                --surface-hover: #1e222b;
                --border: rgba(255, 255, 255, 0.075);
                --border-strong: rgba(255, 255, 255, 0.14);
                --text: #f3f4f6;
                --text-secondary: #9ca3af;
                --text-muted: #6b7280;
                --safe: #10b981;
                --safe-bg: rgba(16, 185, 129, 0.12);
                --warn: #f59e0b;
                --warn-bg: rgba(245, 158, 11, 0.14);
                --danger: #ef4444;
                --danger-bg: rgba(239, 68, 68, 0.16);
                --info: #e5e7eb;
                --radius: 12px;
                --radius-sm: 8px;
                --mono: 'JetBrains Mono', ui-monospace, SFMono-Regular, monospace;
            }
            * { box-sizing: border-box; margin: 0; padding: 0; }
            html, body {
                background: var(--bg);
                color: var(--text);
                font-family: 'Inter', -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif;
                font-size: 14px;
                line-height: 1.45;
                -webkit-font-smoothing: antialiased;
                min-height: 100vh;
            }
            svg { display: block; flex-shrink: 0; }
            .mono { font-family: var(--mono); font-variant-numeric: tabular-nums; }

            /* === TOP HEADER === */
            .nav {
                position: sticky; top: 0; z-index: 50;
                height: 56px;
                background: rgba(10, 11, 14, 0.88);
                backdrop-filter: blur(16px);
                -webkit-backdrop-filter: blur(16px);
                border-bottom: 1px solid var(--border);
                padding: 0 20px;
                display: flex; align-items: center; justify-content: space-between; gap: 16px;
            }
            .nav-left { display: flex; align-items: center; gap: 14px; min-width: 0; }
            .logo {
                display: flex; align-items: center; gap: 10px;
                font-weight: 700; font-size: 14px; letter-spacing: 0.04em; color: #fff;
            }
            .logo-mark {
                width: 28px; height: 28px; border-radius: 7px;
                background: #f3f4f6; color: #0a0b0e;
                display: flex; align-items: center; justify-content: center;
                font-family: var(--mono); font-weight: 700; font-size: 11px;
            }
            .divider-v { width: 1px; height: 20px; background: var(--border); }

            .link-state {
                display: inline-flex; align-items: center; gap: 7px;
                font-size: 12px; font-weight: 500; color: var(--text-secondary);
            }
            .status-dot { width: 7px; height: 7px; border-radius: 50%; background: var(--text-muted); }
            .status-dot.ok { background: var(--safe); }
            .status-dot.warn { background: var(--warn); }
            .status-dot.danger { background: var(--danger); }

            .nav-center { display: flex; align-items: center; gap: 8px; }
            .safety-pill {
                display: inline-flex; align-items: center; gap: 8px;
                padding: 5px 12px; border-radius: 999px;
                font-size: 12px; font-weight: 600; letter-spacing: 0.01em;
                background: var(--surface-elevated); border: 1px solid var(--border);
                transition: background 0.2s, border-color 0.2s, color 0.2s;
            }
            .safety-pill.state-NORMAL { color: var(--safe); border-color: rgba(16,185,129,0.28); background: var(--safe-bg); }
            .safety-pill.state-POTENTIAL_DANGER { color: var(--warn); border-color: rgba(245,158,11,0.35); background: var(--warn-bg); }
            .safety-pill.state-HIGH_DANGER { color: #fff; border-color: var(--danger); background: var(--danger); }

            .nav-right { display: flex; align-items: center; gap: 8px; }
            .metric-inline {
                display: inline-flex; align-items: center; gap: 6px;
                padding: 5px 10px; border-radius: var(--radius-sm);
                background: var(--surface); border: 1px solid var(--border);
                font-size: 12px; color: var(--text-secondary);
            }
            .metric-inline strong { color: var(--text); font-weight: 600; }

            @media (max-width: 1080px) {
                .metric-hide-md { display: none; }
            }
            @media (max-width: 720px) {
                .nav { height: auto; padding: 10px 14px; flex-wrap: wrap; gap: 8px; }
                .nav-center { order: 3; width: 100%; justify-content: space-between; }
                .divider-v { display: none; }
            }

            /* === BUTTONS === */
            .btn {
                display: inline-flex; align-items: center; justify-content: center; gap: 6px;
                height: 32px; padding: 0 11px; border-radius: var(--radius-sm);
                border: 1px solid var(--border-strong); background: var(--surface-elevated);
                color: var(--text); font-size: 12px; font-weight: 500; font-family: inherit;
                cursor: pointer; transition: background 0.15s, border-color 0.15s, color 0.15s;
                text-decoration: none; white-space: nowrap;
            }
            .btn:hover { background: var(--surface-hover); border-color: rgba(255,255,255,0.24); }
            .btn-ghost { background: transparent; border-color: var(--border); color: var(--text-secondary); }
            .btn-ghost:hover { color: var(--text); background: var(--surface-elevated); }
            .btn-active { background: #f3f4f6; color: #0a0b0e; border-color: #f3f4f6; font-weight: 600; }
            .btn-active:hover { background: #e5e7eb; border-color: #e5e7eb; }
            .btn-warn { background: var(--warn-bg); border-color: rgba(245,158,11,0.45); color: #fbbf24; }
            .btn-sos { background: var(--danger); border-color: var(--danger); color: #fff; font-weight: 600; }
            .btn-sos:hover { background: #dc2626; border-color: #dc2626; }
            .btn-safe { background: var(--safe); border-color: var(--safe); color: #052e16; font-weight: 700; }
            .btn-icon { width: 30px; height: 28px; padding: 0; }

            /* === MAIN GRID === */
            .shell {
                max-width: 1520px; margin: 0 auto; padding: 18px 20px 28px;
                display: grid; grid-template-columns: minmax(0, 1fr) 372px; gap: 18px;
                align-items: start;
            }
            @media (max-width: 1120px) {
                .shell { grid-template-columns: 1fr; padding: 14px; gap: 14px; }
            }

            /* === SURFACES === */
            .surface {
                background: var(--surface);
                border: 1px solid var(--border);
                border-radius: var(--radius);
                overflow: hidden;
            }
            .surface + .surface { margin-top: 16px; }
            .surface-head {
                padding: 12px 16px;
                border-bottom: 1px solid var(--border);
                display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 10px;
            }
            .surface-title {
                font-size: 13px; font-weight: 600; color: var(--text);
                display: flex; align-items: center; gap: 8px;
            }
            .surface-sub { font-size: 12px; color: var(--text-muted); }
            .surface-body { padding: 14px 16px; }

            /* === SEGMENTED CONTROL === */
            .seg {
                display: inline-flex; padding: 2px; border-radius: 8px;
                background: var(--bg); border: 1px solid var(--border);
            }
            .seg-btn {
                border: none; background: transparent; color: var(--text-secondary);
                padding: 4px 10px; border-radius: 6px; font-size: 12px; font-weight: 500;
                cursor: pointer; font-family: inherit; transition: all 0.15s;
            }
            .seg-btn:hover { color: var(--text); }
            .seg-btn.active { background: var(--surface-hover); color: #fff; font-weight: 600; }

            /* === CAMERA MATRIX === */
            .cam-grid { display: grid; gap: 12px; }
            .cam-grid.layout-hero { grid-template-columns: repeat(2, minmax(0, 1fr)); }
            .cam-grid.layout-hero .cam-tile[data-cam="FRONT"] { grid-column: span 2; }
            .cam-grid.layout-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
            .cam-grid.layout-single { grid-template-columns: 1fr; }
            .cam-grid.layout-single .cam-tile { display: none; }
            .cam-grid.layout-single .cam-tile.focused { display: block; }

            @media (max-width: 760px) {
                .cam-grid.layout-hero, .cam-grid.layout-grid { grid-template-columns: 1fr !important; }
                .cam-grid.layout-hero .cam-tile[data-cam="FRONT"] { grid-column: span 1 !important; }
            }

            .cam-tile {
                background: #07080a;
                border: 1.5px solid var(--border);
                border-radius: 10px; overflow: hidden;
                transition: border-color 0.2s;
            }
            .cam-tile.risk-POTENTIAL_DANGER { border-color: var(--warn); }
            .cam-tile.risk-HIGH_DANGER { border-color: var(--danger); }

            .cam-bar {
                height: 36px; padding: 0 10px 0 12px;
                background: var(--surface-elevated);
                border-bottom: 1px solid var(--border);
                display: flex; align-items: center; justify-content: space-between; gap: 8px;
            }
            .cam-label {
                display: flex; align-items: center; gap: 8px;
                font-size: 12px; font-weight: 600; color: var(--text);
            }
            .cam-angle { font-family: var(--mono); font-size: 11px; color: var(--text-muted); font-weight: 500; }
            .cam-tools { display: flex; align-items: center; gap: 6px; }
            .cam-fps { font-family: var(--mono); font-size: 11px; color: var(--text-muted); }

            .cam-frame { width: 100%; aspect-ratio: 3 / 2; background: #040507; cursor: pointer; position: relative; }
            .cam-grid.layout-hero .cam-tile[data-cam="FRONT"] .cam-frame { aspect-ratio: 16 / 9; max-height: 440px; }
            .cam-frame img { width: 100%; height: 100%; object-fit: cover; display: block; }

            /* === TAGS === */
            .tag {
                display: inline-flex; align-items: center; gap: 5px;
                padding: 2px 8px; border-radius: 6px;
                font-size: 11px; font-weight: 600; white-space: nowrap;
            }
            .tag-NORMAL { background: var(--safe-bg); color: var(--safe); }
            .tag-POTENTIAL_DANGER { background: var(--warn-bg); color: var(--warn); }
            .tag-HIGH_DANGER { background: var(--danger-bg); color: #f87171; border: 1px solid rgba(239,68,68,0.35); }
            .tag-muted { background: rgba(255,255,255,0.06); color: var(--text-secondary); }

            /* === ALERT BAR & OBJECT TABLE === */
            .voice-bar {
                display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 10px;
                padding: 10px 12px; margin-bottom: 12px; border-radius: var(--radius-sm);
                background: var(--surface-elevated); border: 1px solid var(--border);
            }
            .voice-msg { display: flex; align-items: center; gap: 10px; min-width: 0; }
            .voice-msg span { font-size: 13px; color: var(--text); font-weight: 500; }

            .data-table { width: 100%; border-collapse: collapse; }
            .data-table th {
                text-align: left; font-size: 11px; font-weight: 600; color: var(--text-muted);
                text-transform: uppercase; letter-spacing: 0.04em;
                padding: 8px 10px; border-bottom: 1px solid var(--border);
            }
            .data-table td {
                padding: 10px; border-bottom: 1px solid var(--border);
                font-size: 13px; vertical-align: middle;
            }
            .data-table tr:last-child td { border-bottom: none; }
            .range-track { width: 72px; height: 3px; background: rgba(255,255,255,0.09); border-radius: 99px; margin-top: 4px; overflow: hidden; }
            .range-fill { height: 100%; border-radius: 99px; }

            @media (max-width: 680px) {
                .hide-sm { display: none; }
            }

            /* === RADAR 360 === */
            .radar-stage { display: flex; flex-direction: column; align-items: center; }
            #radarCanvas {
                width: 100%; max-width: 286px; aspect-ratio: 1 / 1; height: auto;
                border-radius: 50%; background: #0c0e13;
                border: 1px solid var(--border-strong);
            }
            .radar-summary {
                width: 100%; display: grid; grid-template-columns: repeat(3, 1fr); gap: 8px; margin-top: 14px;
            }
            .stat-cell {
                background: var(--surface-elevated); border: 1px solid var(--border);
                border-radius: var(--radius-sm); padding: 9px 10px; text-align: center;
            }
            .stat-cell .val { font-family: var(--mono); font-size: 18px; font-weight: 600; }
            .stat-cell .lbl { font-size: 11px; color: var(--text-muted); margin-top: 2px; }

            /* === SIDEBAR TABS & KV === */
            .tab-panel { display: none; }
            .tab-panel.active { display: block; }
            .kv-list { display: flex; flex-direction: column; gap: 8px; }
            .kv-row {
                display: flex; align-items: baseline; justify-content: space-between; gap: 12px;
                padding: 8px 10px; border-radius: var(--radius-sm);
                background: var(--surface-elevated); border: 1px solid var(--border);
                font-size: 12px;
            }
            .kv-row .k { color: var(--text-muted); flex-shrink: 0; }
            .kv-row .v { color: var(--text); font-weight: 600; text-align: right; word-break: break-word; }

            .note-box {
                margin-top: 8px; padding: 9px 11px; border-radius: var(--radius-sm);
                background: rgba(255,255,255,0.03); border: 1px solid var(--border);
                font-size: 12px; color: var(--text-secondary); line-height: 1.45;
            }
            .field-input {
                width: 100%; height: 32px; padding: 0 10px;
                border-radius: var(--radius-sm); border: 1px solid var(--border-strong);
                background: var(--bg); color: var(--text); font-size: 12px; font-family: inherit;
                outline: none;
            }
            .field-input:focus { border-color: #38bdf8; }
            .wp-item {
                display: flex; align-items: center; justify-content: space-between; gap: 8px;
                padding: 8px 10px; border-radius: var(--radius-sm);
                background: var(--surface-elevated); border: 1px solid var(--border);
                margin-bottom: 6px;
            }
            .wp-item.wp-active {
                border-color: var(--safe); background: rgba(16, 185, 129, 0.10);
            }
            .nav-banner {
                padding: 10px 12px; border-radius: var(--radius-sm);
                background: var(--surface-elevated); border: 1px solid var(--border-strong);
                margin-top: 10px;
            }
            .nav-banner.active {
                border-color: var(--safe); background: rgba(16, 185, 129, 0.10);
            }
            .check-row {
                display: flex; align-items: center; gap: 8px; font-size: 12px; color: var(--text-secondary);
                cursor: pointer; user-select: none;
            }

            .haptic-pad {
                display: grid; grid-template-columns: repeat(3, 1fr); gap: 6px;
                max-width: 220px; margin: 12px auto 4px;
            }
            .haptic-pad .btn { height: 34px; font-size: 11px; }
            .haptic-center {
                display: flex; align-items: center; justify-content: center;
                font-family: var(--mono); font-size: 10px; color: var(--text-muted);
                border: 1px dashed var(--border-strong); border-radius: var(--radius-sm);
            }

            .log-list {
                background: var(--bg); border: 1px solid var(--border); border-radius: var(--radius-sm);
                padding: 8px 10px; height: 170px; overflow-y: auto;
                font-family: var(--mono); font-size: 11px; color: var(--text-secondary);
            }
            .log-entry { padding: 4px 0; border-bottom: 1px solid rgba(255,255,255,0.04); }
            .log-entry:first-child { color: var(--text); }

            /* === SOS MODAL === */
            #sosModal {
                display: none; position: fixed; inset: 0; z-index: 9999;
                background: rgba(5, 6, 8, 0.88); backdrop-filter: blur(12px);
                align-items: center; justify-content: center; padding: 16px;
            }
            #sosModal.show { display: flex; }
            .sos-dialog {
                width: 100%; max-width: 440px;
                background: #140c0d; border: 1.5px solid var(--danger);
                border-radius: 14px; overflow: hidden;
                box-shadow: 0 24px 60px rgba(0, 0, 0, 0.65);
            }
            .sos-dialog-head {
                background: var(--danger); color: #fff;
                padding: 14px 18px; display: flex; align-items: center; gap: 10px;
                font-weight: 700; font-size: 14px; letter-spacing: 0.02em;
            }
            .sos-dialog-body { padding: 18px; display: flex; flex-direction: column; gap: 12px; }
        </style>
    </head>
    <body>
        <!-- SOS MODAL -->
        <div id="sosModal">
            <div class="sos-dialog">
                <div class="sos-dialog-head">
                    <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2"><path d="M10.29 3.86 1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0z"/><line x1="12" y1="9" x2="12" y2="13"/><line x1="12" y1="17" x2="12.01" y2="17"/></svg>
                    <span>CẢNH BÁO KHẨN CẤP SOS</span>
                </div>
                <div class="sos-dialog-body">
                    <div id="sosMeta" style="font-size:12px; color:#fca5a5;"></div>
                    <div class="kv-list">
                        <div class="kv-row">
                            <span class="k">Vị trí hiện tại</span>
                            <span class="v mono" id="sosGps">--</span>
                        </div>
                        <div class="kv-row">
                            <span class="k">Nguồn định vị</span>
                            <span class="v" id="sosGpsSub">--</span>
                        </div>
                        <div class="kv-row">
                            <span class="k">Mức pin</span>
                            <span class="v mono" id="sosBat">--</span>
                        </div>
                        <div class="kv-row">
                            <span class="k">Trạng thái kết nối</span>
                            <span class="v" id="sosNet">--</span>
                        </div>
                    </div>
                    <div style="display:flex; flex-direction:column; gap:8px; margin-top:4px;">
                        <a id="sosMapBtn" href="#" target="_blank" class="btn btn-active" style="height:38px;">Mở vị trí trên Google Maps</a>
                        <button class="btn btn-safe" style="height:38px;" onclick="stopSOS()">Xác nhận &amp; Tắt báo động SOS</button>
                        <button class="btn btn-ghost" onclick="dismissSosModal()">Ẩn thông báo</button>
                    </div>
                </div>
            </div>
        </div>

        <!-- TOP NAVIGATION -->
        <nav class="nav">
            <div class="nav-left">
                <div class="logo">
                    <span class="logo-mark">H360</span>
                    <span>HELMET 360</span>
                </div>
                <div class="divider-v"></div>
                <div class="link-state">
                    <span class="status-dot warn" id="sseDot"></span>
                    <span id="sseTxt">Đang kết nối</span>
                </div>
            </div>

            <div class="nav-center">
                <div class="safety-pill state-NORMAL" id="topRiskPill">
                    <span class="status-dot ok" id="topRiskDot"></span>
                    <span id="topRiskText">Bình thường</span>
                </div>
            </div>

            <div class="nav-right">
                <div class="metric-inline metric-hide-md" title="Mức pin">
                    <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><rect x="2" y="7" width="18" height="10" rx="2"/><line x1="22" y1="11" x2="22" y2="13"/></svg>
                    <strong class="mono" id="topBat">--%</strong>
                </div>
                <div class="metric-inline metric-hide-md" title="Tín hiệu Wi-Fi">
                    <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><path d="M5 12.55a11 11 0 0 1 14.08 0"/><path d="M8.53 16.11a6 6 0 0 1 6.95 0"/><line x1="12" y1="20" x2="12.01" y2="20"/></svg>
                    <strong class="mono" id="topWifi">--%</strong>
                </div>
                <div class="metric-inline metric-hide-md" title="Nhiệt độ Pi 4">
                    <strong class="mono" id="topTemp">--°C</strong>
                </div>
                <button class="btn" id="btnGlobalMute" onclick="toggleGlobalMute()" title="Tắt hoặc bật thông báo AI (SOS luôn bật)">
                    <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><path d="M18 8A6 6 0 0 0 6 8c0 7-3 9-3 9h18s-3-2-3-9"/><path d="M13.73 21a2 2 0 0 1-3.46 0"/></svg>
                    <span id="globalMuteTxt">Cảnh báo: Bật</span>
                </button>
                <button class="btn btn-ghost" id="btnSound" onclick="enableAudio()" title="Bật âm thanh cảnh báo trên điện thoại">
                    <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><polygon points="11 5 6 9 2 9 2 15 6 15 11 19 11 5"/><path d="M15.54 8.46a5 5 0 0 1 0 7.07"/></svg>
                    <span id="soundTxt">Âm thanh App</span>
                </button>
                <button class="btn btn-sos" id="btnTopSos" onclick="triggerSOS()">SOS</button>
                <button class="btn btn-safe" id="btnTopStopSos" style="display:none;" onclick="stopSOS()">Tắt SOS</button>
            </div>
        </nav>

        <!-- MAIN WORKSPACE -->
        <div class="shell">
            <!-- LEFT: CAMERAS + LIVE TELEMETRY -->
            <div>
                <!-- MULTI-CONTEXT MODE SWITCHER (TÍNH MỚI 1) -->
                <section class="surface" style="margin-bottom:14px;">
                    <div class="surface-head" style="gap:10px; flex-wrap:wrap;">
                        <div class="surface-title">
                            <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="#38bdf8" stroke-width="1.8"><polygon points="12 2 2 7 12 12 22 7 12 2"/><polyline points="2 17 12 22 22 17"/><polyline points="2 12 12 17 22 12"/></svg>
                            <span>Nhận diện Đa ngữ cảnh</span>
                            <span class="surface-sub" id="ctxModeDesc" style="margin-left:4px;">Giao thông 360° & Vạch kẻ đường</span>
                        </div>
                        <div class="seg" id="ctxModeSeg">
                            <button class="seg-btn active" data-mode="TRAFFIC_OUTDOOR" onclick="setContextMode('TRAFFIC_OUTDOOR')">1. Giao thông</button>
                            <button class="seg-btn" data-mode="INDOOR_DAILY" onclick="setContextMode('INDOOR_DAILY')">2. Đồ thiết yếu</button>
                            <button class="seg-btn" data-mode="CURRENCY_VN" onclick="setContextMode('CURRENCY_VN')">3. Tiền VN</button>
                            <button class="seg-btn" data-mode="CLOTHING_COLOR" onclick="setContextMode('CLOTHING_COLOR')">4. Trang phục</button>
                        </div>
                    </div>
                    <div class="surface-body" style="padding:10px 14px; display:flex; align-items:center; justify-content:space-between; gap:12px; flex-wrap:wrap;">
                        <div style="display:flex; align-items:center; gap:10px;">
                            <span id="ctxColorSwatch" style="display:none; width:22px; height:22px; border-radius:6px; border:1px solid rgba(255,255,255,0.35); background:#6b7280;"></span>
                            <div>
                                <div style="font-size:13px; font-weight:600; color:var(--text);" id="ctxPrimaryResult">Mặt đường bình thường</div>
                                <div style="font-size:11px; color:var(--text-secondary);" id="ctxSubResult">Nút Chế độ (Pin 36): 1 lần = Đổi Mode, Giữ = Mode 1 · Nút GPS/SOS (Pin 22): 1 lần = Dẫn đường / Đổi vị trí GPS, 2 lần = SOS, Giữ = Tắt báo giả</div>
                            </div>
                        </div>
                        <span class="tag tag-NORMAL mono" id="ctxBadge">MODE 1</span>
                    </div>
                </section>

                <section class="surface">
                    <div class="surface-head">
                        <div class="surface-title">
                            <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><path d="M23 7l-7 5 7 5V7z"/><rect x="1" y="5" width="15" height="14" rx="2"/></svg>
                            <span>Hệ thống Camera 360°</span>
                            <span class="surface-sub mono" id="fpsSummary">6.0 FPS</span>
                        </div>
                        <div style="display:flex; align-items:center; gap:8px; flex-wrap:wrap;">
                            <div class="seg" id="layoutSeg">
                                <button class="seg-btn active" onclick="setLayout('hero', null, this)">Toàn cảnh</button>
                                <button class="seg-btn" onclick="setLayout('grid', null, this)">Lưới</button>
                                <button class="seg-btn" onclick="setLayout('single', 'FRONT', this)">0°</button>
                                <button class="seg-btn" onclick="setLayout('single', 'REAR_RIGHT', this)">120°</button>
                                <button class="seg-btn" onclick="setLayout('single', 'REAR_LEFT', this)">240°</button>
                            </div>
                            <button class="btn btn-ghost btn-icon" onclick="rescanCameras()" title="Quét lại cổng camera USB">
                                <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><polyline points="23 4 23 10 17 10"/><path d="M20.49 15a9 9 0 1 1-2.12-9.36L23 10"/></svg>
                            </button>
                        </div>
                    </div>
                    <div class="surface-body">
                        <div class="cam-grid layout-hero" id="camGrid">
                            <!-- FRONT 0° -->
                            <div class="cam-tile" id="cardFRONT" data-cam="FRONT">
                                <div class="cam-bar">
                                    <div class="cam-label">
                                        <span class="status-dot ok" id="dotFRONT"></span>
                                        <span>Cam Trước</span>
                                        <span class="cam-angle">0°</span>
                                    </div>
                                    <div class="cam-tools">
                                        <span class="cam-fps" id="metaFRONT">--</span>
                                        <span class="tag tag-NORMAL" id="riskFRONT">An toàn</span>
                                        <button class="btn btn-ghost" style="height:24px; padding:0 7px; font-size:11px;" id="muteFRONT" onclick="toggleCamMute('FRONT')" title="Tắt cảnh báo riêng camera này">Bật</button>
                                    </div>
                                </div>
                                <div class="cam-frame" onclick="toggleFocus('FRONT')">
                                    <img src="/video_feed/FRONT" alt="Camera Trước">
                                </div>
                            </div>

                            <!-- REAR RIGHT 120° -->
                            <div class="cam-tile" id="cardREAR_RIGHT" data-cam="REAR_RIGHT">
                                <div class="cam-bar">
                                    <div class="cam-label">
                                        <span class="status-dot ok" id="dotREAR_RIGHT"></span>
                                        <span>Sau Phải</span>
                                        <span class="cam-angle">120°</span>
                                    </div>
                                    <div class="cam-tools">
                                        <span class="cam-fps" id="metaREAR_RIGHT">--</span>
                                        <span class="tag tag-NORMAL" id="riskREAR_RIGHT">An toàn</span>
                                        <button class="btn btn-ghost" style="height:24px; padding:0 7px; font-size:11px;" id="muteREAR_RIGHT" onclick="toggleCamMute('REAR_RIGHT')" title="Tắt cảnh báo riêng camera này">Bật</button>
                                    </div>
                                </div>
                                <div class="cam-frame" onclick="toggleFocus('REAR_RIGHT')">
                                    <img src="/video_feed/REAR_RIGHT" alt="Camera Sau Phải">
                                </div>
                            </div>

                            <!-- REAR LEFT 240° -->
                            <div class="cam-tile" id="cardREAR_LEFT" data-cam="REAR_LEFT">
                                <div class="cam-bar">
                                    <div class="cam-label">
                                        <span class="status-dot ok" id="dotREAR_LEFT"></span>
                                        <span>Sau Trái</span>
                                        <span class="cam-angle">240°</span>
                                    </div>
                                    <div class="cam-tools">
                                        <span class="cam-fps" id="metaREAR_LEFT">--</span>
                                        <span class="tag tag-NORMAL" id="riskREAR_LEFT">An toàn</span>
                                        <button class="btn btn-ghost" style="height:24px; padding:0 7px; font-size:11px;" id="muteREAR_LEFT" onclick="toggleCamMute('REAR_LEFT')" title="Tắt cảnh báo riêng camera này">Bật</button>
                                    </div>
                                </div>
                                <div class="cam-frame" onclick="toggleFocus('REAR_LEFT')">
                                    <img src="/video_feed/REAR_LEFT" alt="Camera Sau Trái">
                                </div>
                            </div>
                        </div>
                    </div>
                </section>

                <!-- OBJECT TELEMETRY -->
                <section class="surface">
                    <div class="surface-head">
                        <div class="surface-title">
                            <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><circle cx="12" cy="12" r="10"/><line x1="22" y1="12" x2="18" y2="12"/><line x1="6" y1="12" x2="2" y2="12"/><line x1="12" y1="6" x2="12" y2="2"/><line x1="12" y1="22" x2="12" y2="18"/></svg>
                            <span>Phân tích đối tượng xung quanh</span>
                        </div>
                        <span class="surface-sub mono" id="objCount">0 đối tượng</span>
                    </div>
                    <div class="surface-body">
                        <div class="voice-bar">
                            <div class="voice-msg">
                                <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="#9ca3af" stroke-width="1.8"><polygon points="11 5 6 9 2 9 2 15 6 15 11 19 11 5"/><path d="M19.07 4.93a10 10 0 0 1 0 14.14"/></svg>
                                <span id="voiceText">Không gian thông thoáng — Hệ thống giữ im lặng</span>
                            </div>
                            <button class="btn btn-warn" style="height:28px; font-size:11px;" onclick="dismissFalseAlarm()">
                                Bỏ qua báo giả (30s)
                            </button>
                        </div>

                        <div style="overflow-x:auto;">
                            <table class="data-table">
                                <thead>
                                    <tr>
                                        <th>Đối tượng</th>
                                        <th>Vị trí</th>
                                        <th>Khoảng cách</th>
                                        <th class="hide-sm">Chuyển động</th>
                                        <th style="text-align:right;">Mức độ</th>
                                    </tr>
                                </thead>
                                <tbody id="objectTbody">
                                    <tr><td colspan="5" style="text-align:center; color:var(--text-muted); padding:20px;">Không có đối tượng nguy hiểm trong phạm vi quét</td></tr>
                                </tbody>
                            </table>
                        </div>
                    </div>
                </section>
            </div>

            <!-- RIGHT: POLAR RADAR + TABBED INSTRUMENT PANEL -->
            <div>
                <section class="surface">
                    <div class="surface-head">
                        <div class="surface-title">
                            <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><circle cx="12" cy="12" r="9"/><circle cx="12" cy="12" r="4"/><line x1="12" y1="3" x2="12" y2="12"/></svg>
                            <span>Bản đồ cự ly 360°</span>
                        </div>
                        <span class="surface-sub mono">Phạm vi 8m</span>
                    </div>
                    <div class="surface-body">
                        <div class="radar-stage">
                            <canvas id="radarCanvas" width="300" height="300"></canvas>
                            <div class="radar-summary">
                                <div class="stat-cell">
                                    <div class="val" style="color:var(--safe);" id="cntNormal">0</div>
                                    <div class="lbl">Bình thường</div>
                                </div>
                                <div class="stat-cell">
                                    <div class="val" style="color:var(--warn);" id="cntPot">0</div>
                                    <div class="lbl">Cảnh báo</div>
                                </div>
                                <div class="stat-cell">
                                    <div class="val" style="color:var(--danger);" id="cntHigh">0</div>
                                    <div class="lbl">Nguy hiểm cao</div>
                                </div>
                            </div>
                        </div>
                    </div>
                </section>

                <!-- COMPACT TABBED INSTRUMENT PANEL (Định vị | Gmail | Phần cứng | Nhật ký) -->
                <section class="surface">
                    <div class="surface-head">
                        <div class="seg" style="width:100%; display:grid; grid-template-columns:repeat(4,1fr);">
                            <button class="seg-btn active" onclick="switchSideTab('gps', this)">Định vị</button>
                            <button class="seg-btn" onclick="switchSideTab('gmail', this)">Gmail</button>
                            <button class="seg-btn" onclick="switchSideTab('hw', this)">Phần cứng</button>
                            <button class="seg-btn" onclick="switchSideTab('log', this)">Nhật ký</button>
                        </div>
                    </div>
                    <div class="surface-body">
                        <!-- TAB 1: GPS NEO-6M LOCATION & MULTI-WAYPOINT NAVIGATION -->
                        <div class="tab-panel active" id="tab-gps">
                            <div class="kv-list">
                                <div class="kv-row">
                                    <span class="k">Tọa độ</span>
                                    <span class="v mono" id="gpsCoords">Đang xác định...</span>
                                </div>
                                <div class="kv-row">
                                    <span class="k">Nguồn vị trí</span>
                                    <span class="v" id="gpsSource">--</span>
                                </div>
                                <div class="kv-row">
                                    <span class="k">Module NEO-6M</span>
                                    <span class="v mono" id="gpsNmea">0 NMEA · 0 sat</span>
                                </div>
                                <div class="kv-row">
                                    <span class="k">Chân UART (Pin 8 / 10)</span>
                                    <span class="v mono" id="gpsPins" style="font-size:11px;">--</span>
                                </div>
                            </div>
                            <div class="note-box" id="gpsDiag">Đang kiểm tra kết nối GPS NEO-6M...</div>
                            <div style="display:grid; grid-template-columns:1fr 1fr; gap:8px; margin-top:10px;">
                                <a id="gpsMapLink" href="#" target="_blank" class="btn btn-active">Mở Google Maps</a>
                                <button class="btn" onclick="reprobeGPS()">Dò lại GPS</button>
                            </div>

                            <!-- GPS WAYPOINT NAVIGATION CONTROL -->
                            <div class="nav-banner" id="navBanner">
                                <div style="display:flex; align-items:center; justify-content:space-between; gap:8px; margin-bottom:6px;">
                                    <span style="font-size:12px; font-weight:700; color:var(--text);">🧭 Dẫn đường GPS (Nút GPS 1 lần)</span>
                                    <span class="tag tag-muted mono" id="navBadge">TẮT</span>
                                </div>
                                <div style="font-size:13px; font-weight:600; color:var(--text);" id="navTargetTitle">Chưa chọn điểm đến</div>
                                <div style="font-size:12px; color:var(--text-secondary); margin-top:3px;" id="navInstruction">Nhấn nút GPS trên mũ 1 lần (hoặc chọn bên dưới) để bắt đầu dẫn đường.</div>
                                <div style="display:flex; gap:6px; margin-top:8px; flex-wrap:wrap;">
                                    <button class="btn btn-active" style="flex:1; height:30px;" onclick="gpsNavNext()">Chuyển vị trí (Nút GPS)</button>
                                    <button class="btn btn-ghost" style="height:30px;" onclick="gpsNavStop()">Dừng</button>
                                    <a id="navDirLink" href="#" target="_blank" class="btn btn-ghost" style="height:30px; display:none;">Chỉ đường</a>
                                </div>
                            </div>

                            <!-- SAVED WAYPOINTS MANAGEMENT -->
                            <div style="margin-top:12px;">
                                <div style="display:flex; align-items:center; justify-content:space-between; margin-bottom:6px;">
                                    <span style="font-size:11px; color:var(--text-muted); text-transform:uppercase; letter-spacing:0.04em; font-weight:600;">Danh sách vị trí dẫn đường</span>
                                    <span class="mono" style="font-size:11px; color:var(--text-secondary);" id="wpCountBadge">0 vị trí</span>
                                </div>
                                <div id="wpListBox" style="max-height:190px; overflow-y:auto; margin-bottom:10px;">
                                    <div style="font-size:12px; color:var(--text-muted); text-align:center; padding:10px;">Chưa có vị trí nào. Thêm vị trí bên dưới.</div>
                                </div>

                                <div style="padding:10px; border-radius:var(--radius-sm); background:rgba(255,255,255,0.025); border:1px solid var(--border); display:flex; flex-direction:column; gap:7px;">
                                    <div style="font-size:11px; font-weight:600; color:var(--text-secondary);">Thêm vị trí mới (không giới hạn số lượng)</div>
                                    <input class="field-input" id="wpName" type="text" placeholder="Tên vị trí (vd: Nhà riêng, Trường học, Bệnh viện...)">
                                    <input class="field-input mono" id="wpCoord" type="text" placeholder="Tọa độ (21.0285, 105.8542) hoặc dán link Google Maps">
                                    <div style="display:grid; grid-template-columns:1fr 1fr; gap:6px;">
                                        <button class="btn btn-active" onclick="addWaypoint()">+ Thêm vị trí</button>
                                        <button class="btn" onclick="fillCurrentGPS()" title="Lấy tọa độ GPS hiện tại của Pi hoặc điện thoại">Lấy GPS hiện tại</button>
                                    </div>
                                </div>
                            </div>
                        </div>

                        <!-- TAB 2: GMAIL ALERT (GPS + 3 CAMERAS) -->
                        <div class="tab-panel" id="tab-gmail">
                            <div style="display:flex; align-items:center; justify-content:space-between; margin-bottom:10px;">
                                <span style="font-size:12px; font-weight:700;">📧 Cảnh báo qua Gmail (GPS + 3 Cam)</span>
                                <span class="tag tag-muted" id="mailStatusTag">Chưa cấu hình</span>
                            </div>
                            <div style="display:flex; flex-direction:column; gap:8px;">
                                <div>
                                    <div style="font-size:11px; color:var(--text-muted); margin-bottom:3px;">Gmail nhận cảnh báo (nhiều địa chỉ cách nhau bằng dấu phẩy)</div>
                                    <input class="field-input mono" id="mailTo" type="text" value="anhduiongktvn@gmail.com, trandat09062003@gmail.com" placeholder="anhduiongktvn@gmail.com, trandat09062003@gmail.com">
                                </div>
                                <div>
                                    <div style="font-size:11px; color:var(--text-muted); margin-bottom:3px;">Gmail gửi (SMTP)</div>
                                    <input class="field-input mono" id="mailUser" type="email" placeholder="your_gmail@gmail.com">
                                </div>
                                <div>
                                    <div style="font-size:11px; color:var(--text-muted); margin-bottom:3px;">Mật khẩu ứng dụng Gmail (16 ký tự App Password)</div>
                                    <input class="field-input mono" id="mailPass" type="password" placeholder="Nhập 16 ký tự App Password (để trống nếu giữ nguyên)">
                                </div>
                                <label class="check-row">
                                    <input type="checkbox" id="mailOnSos" checked>
                                    <span>Tự động gửi Gmail khi kích hoạt SOS (kèm GPS + 3 ảnh Cam)</span>
                                </label>
                                <label class="check-row">
                                    <input type="checkbox" id="mailOnDanger" checked>
                                    <span>Tự động gửi khi Nguy hiểm cao (giãn cách 60s chống spam)</span>
                                </label>
                                <div style="display:grid; grid-template-columns:1fr 1fr; gap:8px; margin-top:2px;">
                                    <button class="btn btn-active" onclick="saveEmailConfig()">Lưu cấu hình</button>
                                    <button class="btn btn-warn" id="btnTestMail" onclick="sendTestEmail()">Gửi ngay (GPS+3Cam)</button>
                                </div>
                            </div>
                            <div class="note-box" id="mailDiag">Chưa gửi email nào.</div>
                        </div>

                        <!-- TAB 2: HARDWARE (BATTERY + WIFI + HAPTIC) -->
                        <div class="tab-panel" id="tab-hw">
                            <div id="sosActiveNotice" style="display:none; padding:9px 11px; border-radius:8px; background:var(--danger-bg); border:1px solid var(--danger); color:#fecaca; font-size:12px; font-weight:600; margin-bottom:10px;">
                                Đang phát báo động SOS. Nhấn nút vật lý 2 lần hoặc nhấn Tắt SOS để dừng.
                            </div>
                            <div class="kv-list">
                                <div class="kv-row">
                                    <span class="k">Nguồn Pin</span>
                                    <span class="v mono" id="hwBat">--</span>
                                </div>
                                <div class="kv-row">
                                    <span class="k">Mạng Wi-Fi</span>
                                    <span class="v" id="hwNet">--</span>
                                </div>
                                <div class="kv-row">
                                    <span class="k">Địa chỉ IP / Sóng</span>
                                    <span class="v mono" id="hwIp">--</span>
                                </div>
                                <div class="kv-row">
                                    <span class="k">CPU / Nhiệt độ</span>
                                    <span class="v mono" id="hwCpu">--</span>
                                </div>
                            </div>
                            <div style="margin-top:12px; font-size:11px; color:var(--text-muted); text-transform:uppercase; letter-spacing:0.04em; text-align:center;">
                                Kiểm tra động cơ rung (Haptic)
                            </div>
                            <div class="haptic-pad">
                                <div></div>
                                <button class="btn" onclick="testVibe('FRONT')">Trước</button>
                                <div></div>
                                <button class="btn" onclick="testVibe('LEFT')">Trái</button>
                                <div class="haptic-center">H360</div>
                                <button class="btn" onclick="testVibe('RIGHT')">Phải</button>
                                <div></div>
                                <button class="btn" onclick="testVibe('REAR')">Sau</button>
                                <div></div>
                            </div>
                            <button class="btn btn-ghost" style="width:100%; margin-top:12px;" onclick="resetBattery()">Đặt lại mốc pin 100% (sau khi sạc)</button>
                        </div>

                        <!-- TAB 3: EVENT & SOS LOG -->
                        <div class="tab-panel" id="tab-log">
                            <div style="font-size:11px; color:var(--text-muted); text-transform:uppercase; letter-spacing:0.04em; margin-bottom:6px;">
                                Lịch sử sự kiện SOS
                            </div>
                            <div id="sosHistoryBox" style="margin-bottom:12px; font-size:12px; color:var(--text-muted);">
                                Chưa ghi nhận sự kiện SOS.
                            </div>
                            <div style="font-size:11px; color:var(--text-muted); text-transform:uppercase; letter-spacing:0.04em; margin-bottom:6px;">
                                Nhật ký hệ thống
                            </div>
                            <div class="log-list" id="logFeed">
                                <div class="log-entry">Đang chờ dữ liệu thời gian thực...</div>
                            </div>
                        </div>
                    </div>
                </section>
            </div>
        </div>

        <script>
            let audioEnabled = false, audioCtx = null, sirenTimer = null;
            let lastSosId = 0, dismissedSosId = 0;
            let latestScene = {}, latestHaptic = {}, latestGps = {};
            let mailFormInitialized = false, lastWpSignature = '';
            let currentLayout = 'hero', focusedCam = null;
            let sweepDeg = 0;

            function setLayout(mode, cam, btn) {
                currentLayout = mode;
                focusedCam = cam;
                const grid = document.getElementById('camGrid');
                grid.className = 'cam-grid layout-' + mode;
                document.querySelectorAll('.cam-tile').forEach(el => {
                    el.classList.toggle('focused', cam && el.dataset.cam === cam);
                });
                if (btn) {
                    document.querySelectorAll('#layoutSeg .seg-btn').forEach(b => b.classList.remove('active'));
                    btn.classList.add('active');
                }
            }

            function toggleFocus(cam) {
                if (currentLayout === 'single' && focusedCam === cam) {
                    setLayout('hero', null, document.querySelector('#layoutSeg .seg-btn'));
                } else {
                    setLayout('single', cam, null);
                }
            }

            function switchSideTab(id, btn) {
                document.querySelectorAll('.tab-panel').forEach(p => p.classList.remove('active'));
                document.getElementById('tab-' + id).classList.add('active');
                btn.parentElement.querySelectorAll('.seg-btn').forEach(b => b.classList.remove('active'));
                btn.classList.add('active');
            }

            function enableAudio() {
                audioEnabled = true;
                try {
                    const AC = window.AudioContext || window.webkitAudioContext;
                    if (!audioCtx && AC) audioCtx = new AC();
                    if (audioCtx && audioCtx.state === 'suspended') audioCtx.resume();
                } catch (e) {}
                if ('Notification' in window && Notification.permission !== 'granted') {
                    Notification.requestPermission();
                }
                const btn = document.getElementById('btnSound');
                btn.className = 'btn btn-active';
                document.getElementById('soundTxt').innerText = 'Âm thanh: Bật';
                playTone(840, 0.08);
            }

            function playTone(freq, dur) {
                if (!audioEnabled || !audioCtx) return;
                try {
                    const osc = audioCtx.createOscillator(), gain = audioCtx.createGain();
                    osc.type = 'sine'; osc.frequency.value = freq; gain.gain.value = 0.12;
                    osc.connect(gain); gain.connect(audioCtx.destination);
                    osc.start(); osc.stop(audioCtx.currentTime + dur);
                } catch (e) {}
            }

            function startSiren() {
                if (navigator.vibrate) navigator.vibrate([350, 150, 350, 150, 450]);
                if (sirenTimer) return;
                let hi = true;
                sirenTimer = setInterval(() => { playTone(hi ? 920 : 680, 0.22); hi = !hi; }, 380);
            }
            function stopSiren() {
                if (sirenTimer) { clearInterval(sirenTimer); sirenTimer = null; }
                if (navigator.vibrate) navigator.vibrate(0);
            }

            function showSosModal(p) {
                if (!p) return;
                const g = p.gps || {}, b = p.battery || {}, c = p.connectivity || {};
                document.getElementById('sosMeta').innerText = `Kích hoạt từ ${p.source} lúc ${p.time_str}`;
                document.getElementById('sosGps').innerText = (g.has_location && g.lat != null) ? `${g.lat}, ${g.lon}` : 'Chưa có tọa độ';
                document.getElementById('sosGpsSub').innerText = g.location_source_vn || '--';
                document.getElementById('sosBat').innerText = `${b.percent ?? '--'}% (${b.voltage_v ?? '--'}V)`;
                document.getElementById('sosNet').innerText = `${c.overall_vn || '--'} (${c.signal_pct ?? 0}%)`;
                document.getElementById('sosMapBtn').href = p.maps_url || '#';
                document.getElementById('sosModal').classList.add('show');
                startSiren();
                if ('Notification' in window && Notification.permission === 'granted') {
                    try {
                        new Notification('Cảnh báo SOS — HELMET 360', {
                            body: `Vị trí: ${g.lat}, ${g.lon} · Pin: ${b.percent}% · ${c.overall_vn}`,
                            requireInteraction: true
                        });
                    } catch (e) {}
                }
            }
            function dismissSosModal() {
                if (lastSosId) dismissedSosId = lastSosId;
                document.getElementById('sosModal').classList.remove('show');
                stopSiren();
            }

            function pushLog(msg) {
                if (!msg) return;
                const box = document.getElementById('logFeed');
                if (!box.firstChild || box.firstChild.innerText !== msg) {
                    const div = document.createElement('div');
                    div.className = 'log-entry';
                    div.innerText = msg;
                    box.prepend(div);
                    while (box.children.length > 30) box.removeChild(box.lastChild);
                }
            }

            // Minimalist precision polar radar
            function drawRadar() {
                const canvas = document.getElementById('radarCanvas');
                if (canvas) {
                    const ctx = canvas.getContext('2d');
                    const W = canvas.width, H = canvas.height, cx = W / 2, cy = H / 2, R = W * 0.42;
                    ctx.clearRect(0, 0, W, H);

                    // Concentric distance rings
                    const maxR = 8.0;
                    ctx.lineWidth = 1;
                    [2, 4, 6, 8].forEach(m => {
                        const r = (m / maxR) * R;
                        ctx.beginPath(); ctx.arc(cx, cy, r, 0, Math.PI * 2);
                        ctx.strokeStyle = 'rgba(255,255,255,0.08)'; ctx.stroke();
                        ctx.fillStyle = 'rgba(156,163,175,0.55)';
                        ctx.font = '10px JetBrains Mono, monospace';
                        ctx.fillText(m + 'm', cx + 4, cy - r + 11);
                    });

                    // Subtle sweep beam
                    sweepDeg = (sweepDeg + 1.6) % 360;
                    const sw = (sweepDeg - 90) * Math.PI / 180;
                    ctx.beginPath(); ctx.moveTo(cx, cy); ctx.arc(cx, cy, R, sw - 0.28, sw); ctx.closePath();
                    ctx.fillStyle = 'rgba(255,255,255,0.04)'; ctx.fill();

                    // 8 sector risk shading
                    const order = ['FRONT','FRONT_RIGHT','RIGHT','REAR_RIGHT','REAR','REAR_LEFT','LEFT','FRONT_LEFT'];
                    const sectors = (latestScene && latestScene.sectors) || {};
                    order.forEach((sec, idx) => {
                        const a1 = (idx * 45 - 22.5 - 90) * Math.PI / 180;
                        const a2 = (idx * 45 + 22.5 - 90) * Math.PI / 180;
                        const info = sectors[sec];
                        if (info && info.risk_level && info.risk_level !== 'NORMAL') {
                            ctx.beginPath(); ctx.moveTo(cx, cy); ctx.arc(cx, cy, R, a1, a2); ctx.closePath();
                            ctx.fillStyle = info.risk_level === 'HIGH_DANGER'
                                ? 'rgba(239, 68, 68, 0.22)' : 'rgba(245, 158, 11, 0.15)';
                            ctx.fill();
                        }
                        ctx.beginPath(); ctx.moveTo(cx, cy);
                        ctx.lineTo(cx + Math.cos(a1) * R, cy + Math.sin(a1) * R);
                        ctx.strokeStyle = 'rgba(255,255,255,0.05)'; ctx.stroke();
                    });

                    // Cardinal markers
                    ctx.fillStyle = '#9ca3af'; ctx.font = '600 10px JetBrains Mono, monospace'; ctx.textAlign = 'center';
                    ctx.fillText('0°', cx, 14); ctx.fillText('180°', cx, H - 5);
                    ctx.textAlign = 'right'; ctx.fillText('90°', W - 5, cy + 4);
                    ctx.textAlign = 'left'; ctx.fillText('270°', 5, cy + 4);
                    ctx.textAlign = 'center';

                    // Center helmet marker
                    const hOn = latestHaptic && (latestHaptic.FRONT || latestHaptic.RIGHT || latestHaptic.REAR || latestHaptic.LEFT);
                    ctx.beginPath(); ctx.arc(cx, cy, 10, 0, Math.PI * 2);
                    ctx.fillStyle = hOn ? '#ef4444' : '#181b22'; ctx.fill();
                    ctx.strokeStyle = hOn ? '#fff' : '#e5e7eb'; ctx.lineWidth = 1.6; ctx.stroke();

                    // Targets
                    const objs = (latestScene && latestScene.objects) || [];
                    objs.forEach(o => {
                        const d = Math.min(maxR, Math.max(0.5, o.distance_m || 4.0));
                        const r = (d / maxR) * R;
                        const rad = ((o.azimuth_deg || 0) - 90) * Math.PI / 180;
                        const px = cx + Math.cos(rad) * r, py = cy + Math.sin(rad) * r;
                        const col = o.risk_level === 'HIGH_DANGER' ? '#ef4444' : (o.risk_level === 'POTENTIAL_DANGER' ? '#f59e0b' : '#10b981');
                        const dr = o.risk_level === 'HIGH_DANGER' ? 6.5 : (o.risk_level === 'POTENTIAL_DANGER' ? 5.5 : 4);

                        if (o.movement_state === 'APPROACHING') {
                            ctx.beginPath(); ctx.moveTo(px, py);
                            ctx.lineTo(px + (cx - px) * 0.28, py + (cy - py) * 0.28);
                            ctx.strokeStyle = col; ctx.lineWidth = 1.8; ctx.stroke();
                        }
                        ctx.beginPath(); ctx.arc(px, py, dr, 0, Math.PI * 2);
                        ctx.fillStyle = col; ctx.fill();
                        ctx.strokeStyle = '#0a0b0e'; ctx.lineWidth = 1.5; ctx.stroke();

                        ctx.fillStyle = '#f3f4f6'; ctx.font = '500 10px Inter, sans-serif';
                        ctx.fillText(`${o.vn_label} ${o.distance_m}m`, px, py - dr - 5);
                    });
                }
                requestAnimationFrame(drawRadar);
            }
            requestAnimationFrame(drawRadar);

            function renderStatus(data) {
                if (!data) return;
                const scene = data.scene_360 || {};
                latestScene = scene;
                latestHaptic = data.haptic || {};

                // Top Risk Indicator
                const lvl = scene.overall_risk_level || 'NORMAL';
                document.getElementById('topRiskPill').className = 'safety-pill state-' + lvl;
                document.getElementById('topRiskDot').className = 'status-dot ' + (lvl === 'HIGH_DANGER' ? 'danger' : (lvl === 'POTENTIAL_DANGER' ? 'warn' : 'ok'));
                document.getElementById('topRiskText').innerText = scene.overall_risk_label_vn || 'Bình thường';

                // Counters
                const cnts = scene.counts || {};
                document.getElementById('cntNormal').innerText = cnts.NORMAL || 0;
                document.getElementById('cntPot').innerText = cnts.POTENTIAL_DANGER || 0;
                document.getElementById('cntHigh').innerText = cnts.HIGH_DANGER || 0;

                // Alert control & camera headers
                const cams = data.cameras || {};
                const camRisks = scene.cam_risks || {};
                const ac = data.alert_control || { global_muted: false, muted_cameras: [], snoozed_sec: {} };
                const mutedSet = new Set(ac.muted_cameras || []);
                const snzMap = ac.snoozed_sec || {};

                const gBtn = document.getElementById('btnGlobalMute');
                const gTxt = document.getElementById('globalMuteTxt');
                if (ac.global_muted) {
                    gBtn.className = 'btn btn-warn';
                    gTxt.innerText = 'Cảnh báo: Tắt';
                } else {
                    gBtn.className = 'btn';
                    gTxt.innerText = 'Cảnh báo: Bật';
                }

                const tierMap = { 'NORMAL': 'An toàn', 'POTENTIAL_DANGER': 'Cảnh báo', 'HIGH_DANGER': 'Nguy hiểm cao' };
                ['FRONT', 'REAR_RIGHT', 'REAR_LEFT'].forEach(k => {
                    const tile = document.getElementById('card' + k);
                    const dot = document.getElementById('dot' + k);
                    const meta = document.getElementById('meta' + k);
                    const rTag = document.getElementById('risk' + k);
                    const mBtn = document.getElementById('mute' + k);
                    const ci = cams[k];
                    const rl = camRisks[k] || 'NORMAL';
                    const isMuted = ac.global_muted || mutedSet.has(k);
                    const snz = snzMap[k] || 0;

                    if (tile) tile.className = 'cam-tile risk-' + (isMuted || snz > 0 ? 'NORMAL' : rl) + (focusedCam === k ? ' focused' : '');
                    if (dot) dot.className = 'status-dot ' + (ci && ci.connected ? (rl === 'HIGH_DANGER' && !isMuted ? 'danger' : 'ok') : 'warn');
                    if (meta) meta.innerText = ci && ci.connected ? `${ci.fps} fps` : 'Offline';
                    if (rTag) { rTag.className = 'tag tag-' + rl; rTag.innerText = tierMap[rl] || 'An toàn'; }
                    if (mBtn) {
                        if (mutedSet.has(k)) { mBtn.className = 'btn btn-warn'; mBtn.innerText = 'Đã tắt'; }
                        else if (snz > 0) { mBtn.className = 'btn btn-ghost'; mBtn.innerText = `Tạm nghỉ ${snz}s`; }
                        else { mBtn.className = 'btn btn-ghost'; mBtn.innerText = 'Bật'; }
                    }
                });

                // Object table
                const objs = scene.objects || [];
                document.getElementById('objCount').innerText = `${objs.length} đối tượng`;
                const tbody = document.getElementById('objectTbody');
                if (objs.length === 0) {
                    tbody.innerHTML = '<tr><td colspan="5" style="text-align:center; color:var(--text-muted); padding:20px;">Không có đối tượng nguy hiểm trong phạm vi quét</td></tr>';
                } else {
                    tbody.innerHTML = objs.map(o => {
                        const pct = Math.max(8, Math.min(100, Math.round((1 - Math.min(o.distance_m, 8) / 8) * 100)));
                        const col = o.risk_level === 'HIGH_DANGER' ? '#ef4444' : (o.risk_level === 'POTENTIAL_DANGER' ? '#f59e0b' : '#10b981');
                        const conf = Math.round((o.confidence || 0) * 100);
                        const subMeta = o.is_identified === false ? `Chưa định danh rõ · #${o.track_id}` : `${conf}% · #${o.track_id}`;
                        const spd = Math.abs(o.approaching_speed_mps || 0) >= 0.3
                            ? ` · ${o.approaching_speed_mps > 0 ? '+' : ''}${o.approaching_speed_mps} m/s` : '';
                        const ttc = (o.ttc_sec && o.ttc_sec <= 6.0) ? ` · TTC ${o.ttc_sec}s` : '';
                        return `<tr>
                            <td><div style="font-weight:600;">${o.vn_label}</div><div class="mono" style="font-size:11px; color:var(--text-muted);">${subMeta}</div></td>
                            <td><div>${o.sector_vn}</div><div class="mono" style="font-size:11px; color:var(--text-muted);">${Math.round(o.azimuth_deg)}°</div></td>
                            <td><div class="mono" style="font-weight:600;">${o.distance_m} m</div><div class="range-track"><div class="range-fill" style="width:${pct}%; background:${col};"></div></div></td>
                            <td class="hide-sm" style="color:var(--text-secondary); font-size:12px;">${o.movement_vn}<span class="mono">${spd}${ttc}</span></td>
                            <td style="text-align:right;"><span class="tag tag-${o.risk_level}">${o.risk_label_vn}</span></td>
                        </tr>`;
                    }).join('');
                }

                if (data.voice && data.voice.text) document.getElementById('voiceText').innerText = data.voice.text;

                // Telemetry bar + Hardware tab
                if (data.battery) {
                    const b = data.battery;
                    document.getElementById('topBat').innerText = `${b.percent}%`;
                    document.getElementById('hwBat').innerText = `${b.percent}% · ${b.voltage_v}V (${b.status_vn})`;
                }
                if (data.connectivity) {
                    const c = data.connectivity;
                    document.getElementById('topWifi').innerText = `${c.signal_pct}%`;
                    document.getElementById('hwNet').innerText = c.overall_vn || '--';
                    document.getElementById('hwIp').innerText = `${c.ip} · ${c.signal_pct}% (${c.cameras_online}/${c.cameras_total} cam)`;
                }
                document.getElementById('topTemp').innerText = `${data.cpu_temp || '--'}°C`;
                document.getElementById('hwCpu').innerText = `${data.cpu_usage || '--'}% · ${data.cpu_temp || '--'}°C`;
                if (data.fps) document.getElementById('fpsSummary').innerText = `${data.fps.toFixed(1)} FPS`;

                // GPS NEO-6M Location tab
                if (data.gps) {
                    const g = data.gps;
                    latestGps = g;
                    const cEl = document.getElementById('gpsCoords');
                    if (g.has_location && g.lat != null) {
                        cEl.innerText = `${g.lat}, ${g.lon}`;
                        cEl.style.color = g.has_fix ? 'var(--safe)' : 'var(--text)';
                    } else {
                        cEl.innerText = 'Chưa có tọa độ';
                        cEl.style.color = 'var(--text-muted)';
                    }
                    document.getElementById('gpsSource').innerText = g.location_source_vn || '--';
                    document.getElementById('gpsNmea').innerText = `${g.nmea_count} NMEA · ${g.satellites} vệ tinh`;
                    document.getElementById('gpsPins').innerText = `P8:${g.pin14_edges} · P10:${g.pin15_edges} (#${g.probe_cycle})`;
                    document.getElementById('gpsDiag').innerText = g.diagnosis_vi || '--';
                    const mLink = document.getElementById('gpsMapLink');
                    if (g.has_location && g.maps_url) {
                        mLink.href = g.maps_url;
                        mLink.style.opacity = '1';
                        mLink.style.pointerEvents = 'auto';
                    } else {
                        mLink.href = '#';
                        mLink.style.opacity = '0.45';
                        mLink.style.pointerEvents = 'none';
                    }
                }

                // GPS Waypoint Navigation
                if (data.gps_nav) {
                    renderGpsNav(data.gps_nav);
                }

                // Gmail Alert status
                if (data.email_alert) {
                    renderEmailStatus(data.email_alert);
                }

                // SOS state & history
                const active = !!data.sos_active;
                document.getElementById('sosActiveNotice').style.display = active ? 'block' : 'none';
                document.getElementById('btnTopSos').style.display = active ? 'none' : 'inline-flex';
                document.getElementById('btnTopStopSos').style.display = active ? 'inline-flex' : 'none';
                if (active && data.latest_sos) {
                    lastSosId = data.latest_sos.event_id || 1;
                    if (dismissedSosId !== lastSosId) showSosModal(data.latest_sos);
                } else if (!active) {
                    document.getElementById('sosModal').classList.remove('show');
                    stopSiren();
                }

                const hBox = document.getElementById('sosHistoryBox');
                if (data.sos_history && data.sos_history.length > 0) {
                    hBox.innerHTML = data.sos_history.slice(0, 5).map(ev => {
                        const g = ev.gps || {}, b = ev.battery || {}, c = ev.connectivity || {};
                        return `<div class="kv-row" style="flex-direction:column; align-items:stretch; gap:4px; margin-bottom:6px; border-color:rgba(239,68,68,0.35);">
                            <div style="display:flex; justify-content:space-between; font-weight:600; color:#f87171;">
                                <span>SOS #${ev.event_id} (${ev.source})</span><span class="mono">${ev.time_str}</span>
                            </div>
                            <div style="font-size:11px; color:var(--text-secondary);">
                                Vị trí: <a href="${ev.maps_url || '#'}" target="_blank" style="color:#f3f4f6;">${g.lat ?? '--'}, ${g.lon ?? '--'}</a> · Pin ${b.percent ?? '--'}% · ${c.overall_vn || '--'}
                            </div>
                        </div>`;
                    }).join('');
                } else {
                    hBox.innerText = 'Chưa ghi nhận sự kiện SOS.';
                }

                if (data.context && data.context.mode) {
                    const ctx = data.context;
                    const m = ctx.mode;
                    const mid = m.id || 'TRAFFIC_OUTDOOR';
                    document.querySelectorAll('#ctxModeSeg .seg-btn').forEach(b => {
                        b.classList.toggle('active', b.dataset.mode === mid);
                    });
                    document.getElementById('ctxModeDesc').innerText = m.name_vn || '';
                    const badge = document.getElementById('ctxBadge');
                    const swatch = document.getElementById('ctxColorSwatch');
                    const pRes = document.getElementById('ctxPrimaryResult');
                    const sRes = document.getElementById('ctxSubResult');

                    swatch.style.display = 'none';
                    badge.className = 'tag tag-NORMAL mono';
                    badge.innerText = 'MODE ' + (m.index || 1);

                    if (mid === 'TRAFFIC_OUTDOOR') {
                        const road = ctx.road || {};
                        const roadway = road.roadway || {};
                        const lane = road.lane_alignment || {};
                        const laneGeom = road.lane || {};
                        pRes.innerText = road.summary_vn || 'Mặt đường bình thường';
                        const rwTxt = roadway.detected ? `Lòng đường thoáng ${Math.round(roadway.free_ahead_pct || 0)}%` : 'Đang quét lòng đường';
                        const lnTxt = laneGeom.detected ? `Làn: ${laneGeom.left_detected ? 'Trái ' : ''}${laneGeom.right_detected ? 'Phải' : ''} (${Math.round((laneGeom.confidence || 0)*100)}%)` : 'Chưa thấy vạch làn';
                        sRes.innerText = lane.alert_text || `${rwTxt} · ${lnTxt} · Quét 360° người, xe, hố, thềm`;
                        if (lane.drift_alert) {
                            badge.className = 'tag tag-HIGH_DANGER mono';
                            badge.innerText = lane.state === 'MID_ROAD' ? 'GIỮA ĐƯỜNG!' : 'LỆCH TRÁI!';
                        } else if (road.crosswalk && road.crosswalk.detected) {
                            badge.className = 'tag tag-POTENTIAL_DANGER mono';
                            badge.innerText = 'VẠCH ĐƯỜNG';
                        } else if (lane.hugging_right) {
                            badge.className = 'tag tag-NORMAL mono';
                            badge.innerText = 'LỀ PHẢI OK';
                        }
                    } else if (mid === 'INDOOR_DAILY') {
                        const items = ctx.indoor_items || [];
                        if (items.length > 0) {
                            const top = items[0];
                            pRes.innerText = `${top.vn_label} — ${top.sector_vn} (${top.distance_m}m · ${Math.round((top.confidence || 0)*100)}%)`;
                            sRes.innerText = items.slice(0, 5).map(x => `${x.vn_label} ${x.distance_m}m`).join(' · ');
                        } else {
                            pRes.innerText = 'Đang quét đồ dùng hàng ngày phía trước...';
                            sRes.innerText = 'Chai nước, cốc, bát đũa, điện thoại, laptop, sách, kính, ghế, bàn, cửa, đèn, quạt...';
                        }
                    } else if (mid === 'CURRENCY_VN') {
                        const cur = ctx.currency || {};
                        pRes.innerText = cur.display || 'Đưa tờ tiền vào khung giữa';
                        const ms = cur.inference_ms ? `${cur.inference_ms}ms` : '--';
                        sRes.innerText = cur.detected
                            ? `Độ tin cậy ${Math.round((cur.confidence || 0) * 100)}% · Màu: ${cur.color_verified ? 'Khớp' : 'Kiểm tra'} · Phiếu ${cur.votes || '1/1'} · ${ms}`
                            : `${cur.lighting_vn || 'Ánh sáng tốt'} · Hỗ trợ đủ 9 mệnh giá 1k – 500k`;
                        if (cur.confirmed) {
                            badge.className = 'tag tag-NORMAL mono';
                            badge.innerText = cur.display;
                        }
                    } else if (mid === 'CLOTHING_COLOR') {
                        const col = ctx.color || {};
                        swatch.style.display = 'inline-block';
                        swatch.style.background = col.primary_hex || '#6b7280';
                        const pat = col.pattern_vn ? ` (${col.pattern_vn})` : '';
                        pRes.innerText = (col.primary_name_vn || 'Đưa quần áo trước mũ') + pat;
                        sRes.innerText = col.secondary_name_vn
                            ? `Phụ: ${col.secondary_name_vn} · ${col.speech_vn || ''}`
                            : (col.speech_vn || 'Nhận diện trang phục + 17 màu CIELAB + màu phối & họa tiết');
                    }
                }

                if (data.recent_log) pushLog(data.recent_log);
            }

            function connectSSE() {
                const dot = document.getElementById('sseDot'), txt = document.getElementById('sseTxt');
                const es = new EventSource('/api/events');
                es.onopen = () => { dot.className = 'status-dot ok'; txt.innerText = 'Trực tuyến'; };
                es.onmessage = (evt) => {
                    try {
                        const m = JSON.parse(evt.data);
                        if (m.type === 'STATUS') renderStatus(m.data);
                        else if (m.type === 'SOS_TRIGGERED') {
                            lastSosId = m.data.event_id || Date.now();
                            dismissedSosId = 0;
                            showSosModal(m.data);
                            pushLog(`[SOS] ${m.data.source} · ${m.data.gps.lat}, ${m.data.gps.lon} · Pin ${m.data.battery.percent}%`);
                        } else if (m.type === 'SOS_STOPPED') {
                            document.getElementById('sosModal').classList.remove('show');
                            stopSiren();
                            pushLog(`[SOS] Đã dừng báo động (${m.data.source})`);
                        } else if (m.type === 'GPS_NAV_CHANGED') {
                            renderGpsNav(m.data);
                            if (m.data && m.data.instruction_vn) pushLog(`[GPS DẪN ĐƯỜNG] ${m.data.instruction_vn}`);
                        } else if (m.type === 'HIGH_DANGER') {
                            const o = m.data.object || {};
                            pushLog(`[NGUY HIỂM CAO] ${o.vn_label} · ${o.sector_vn} · ${o.distance_m}m`);
                            if (audioEnabled) {
                                playTone(1040, 0.12);
                                setTimeout(() => playTone(1040, 0.12), 180);
                                if (navigator.vibrate) navigator.vibrate([150, 70, 150]);
                            }
                        }
                    } catch (e) {}
                };
                es.onerror = () => {
                    dot.className = 'status-dot danger'; txt.innerText = 'Mất kết nối';
                    es.close();
                    setTimeout(connectSSE, 2000);
                };
            }
            connectSSE();

            function testVibe(dir) { fetch('/api/test_vibrate?dir=' + dir, { method: 'POST' }); }
            function triggerSOS() { if (confirm('Kích hoạt cảnh báo khẩn cấp SOS ngay?')) fetch('/api/trigger_sos', { method: 'POST' }); }
            function stopSOS() { fetch('/api/stop_sos', { method: 'POST' }); }
            function rescanCameras() { fetch('/api/rescan_cameras', { method: 'POST' }).then(() => pushLog('[CAMERA] Đang quét lại cổng USB...')); }
            function reprobeGPS() { fetch('/api/gps/probe', { method: 'POST' }).then(() => pushLog('[ĐỊNH VỊ] Đang kiểm tra lại GPS NEO-6M...')); }
            function resetBattery() { fetch('/api/battery/reset', { method: 'POST' }).then(() => pushLog('[PIN] Đã đặt lại mốc pin 100%.')); }
            function toggleGlobalMute() {
                fetch('/api/alerts/toggle_global', { method: 'POST' })
                    .then(r => r.json())
                    .then(d => pushLog(d.global_muted ? '[CẢNH BÁO] Đã tắt thông báo AI (SOS vẫn bật).' : '[CẢNH BÁO] Đã bật lại thông báo AI.'));
            }
            function toggleCamMute(cam) {
                fetch('/api/alerts/toggle_camera?cam=' + cam, { method: 'POST' })
                    .then(r => r.json())
                    .then(d => pushLog(d.muted ? `[CẢNH BÁO] Đã tắt riêng camera ${cam}.` : `[CẢNH BÁO] Đã bật lại camera ${cam}.`));
            }
            function setContextMode(modeId) {
                fetch('/api/mode?mode=' + encodeURIComponent(modeId), { method: 'POST' })
                    .then(r => r.json())
                    .then(d => {
                        if (d.mode && d.mode.name_vn) {
                            pushLog(`[NGỮ CẢNH] Chuyển sang Chế độ ${d.mode.index}: ${d.mode.name_vn}`);
                        }
                    });
            }
            function dismissFalseAlarm() {
                fetch('/api/alerts/dismiss?sec=30', { method: 'POST' })
                    .then(r => r.json())
                    .then(d => pushLog(`[BỎ QUA] Đã dừng cảnh báo & tạm nghỉ 30s (${(d.snoozed || []).join(', ')}).`));
            }

            function escHtml(s) {
                return String(s == null ? '' : s)
                    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
                    .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
            }

            function renderGpsNav(nav) {
                const banner = document.getElementById('navBanner');
                const badge = document.getElementById('navBadge');
                const title = document.getElementById('navTargetTitle');
                const instr = document.getElementById('navInstruction');
                const dirLink = document.getElementById('navDirLink');
                const wps = nav.waypoints || [];

                document.getElementById('wpCountBadge').innerText = `${wps.length} vị trí`;

                if (nav.active && nav.target) {
                    banner.className = 'nav-banner active';
                    badge.className = 'tag tag-NORMAL mono';
                    badge.innerText = nav.arrived ? 'ĐÃ ĐẾN' : `${nav.current_number}/${nav.total_waypoints}`;
                    const distTxt = nav.distance_vn && nav.distance_vn !== '--' ? ` · ${nav.distance_vn}` : '';
                    const etaTxt = nav.eta_min ? ` (~${nav.eta_min} phút)` : '';
                    title.innerText = `#${nav.current_number} ${nav.target.name}${distTxt}${etaTxt}`;
                    instr.innerText = nav.instruction_vn || '';
                    if (nav.directions_url) {
                        dirLink.href = nav.directions_url;
                        dirLink.style.display = 'inline-flex';
                    } else {
                        dirLink.style.display = 'none';
                    }
                } else {
                    banner.className = 'nav-banner';
                    badge.className = 'tag tag-muted mono';
                    badge.innerText = 'TẮT';
                    title.innerText = wps.length > 0 ? 'Sẵn sàng dẫn đường' : 'Chưa có vị trí nào';
                    instr.innerText = wps.length > 0
                        ? 'Nhấn nút GPS 1 lần để bắt đầu dẫn đường, nhấn thêm 1 lần để chuyển sang vị trí kế tiếp.'
                        : 'Hãy thêm 1 hoặc nhiều vị trí bên dưới rồi nhấn nút GPS.';
                    dirLink.style.display = 'none';
                }

                const sig = JSON.stringify({ cur: nav.active ? nav.current_index : -1, wps });
                if (sig !== lastWpSignature) {
                    lastWpSignature = sig;
                    const box = document.getElementById('wpListBox');
                    if (wps.length === 0) {
                        box.innerHTML = '<div style="font-size:12px; color:var(--text-muted); text-align:center; padding:10px;">Chưa có vị trí nào. Thêm vị trí bên dưới.</div>';
                    } else {
                        box.innerHTML = wps.map((w, idx) => {
                            const isCur = nav.active && nav.current_index === idx;
                            return `<div class="wp-item ${isCur ? 'wp-active' : ''}">
                                <div style="min-width:0; flex:1;">
                                    <div style="font-size:12px; font-weight:600; color:var(--text); white-space:nowrap; overflow:hidden; text-overflow:ellipsis;">
                                        <span class="mono" style="color:${isCur ? 'var(--safe)' : 'var(--text-muted)'};">#${idx + 1}</span> ${escHtml(w.name)}
                                    </div>
                                    <div class="mono" style="font-size:10.5px; color:var(--text-muted);">${w.lat}, ${w.lon}</div>
                                </div>
                                <div style="display:flex; gap:4px; flex-shrink:0;">
                                    <button class="btn ${isCur ? 'btn-safe' : 'btn-ghost'}" style="height:26px; padding:0 8px; font-size:11px;" onclick="gpsNavSelect('${escHtml(w.id)}')">${isCur ? 'Đang đi' : 'Dẫn'}</button>
                                    <button class="btn btn-ghost" style="height:26px; padding:0 7px; font-size:11px; color:#f87171;" onclick="deleteWaypoint('${escHtml(w.id)}')" title="Xóa vị trí">✕</button>
                                </div>
                            </div>`;
                        }).join('');
                    }
                }
            }

            function addWaypoint() {
                const name = document.getElementById('wpName').value.trim();
                const coord = document.getElementById('wpCoord').value.trim();
                if (!coord) { alert('Vui lòng nhập tọa độ (lat, lon) hoặc dán đường link Google Maps!'); return; }
                fetch('/api/gps/waypoints', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ name, coords_or_url: coord })
                }).then(r => r.json()).then(d => {
                    if (d.status === 'ok') {
                        document.getElementById('wpName').value = '';
                        document.getElementById('wpCoord').value = '';
                        if (d.gps_nav) renderGpsNav(d.gps_nav);
                        pushLog(`[GPS DẪN ĐƯỜNG] Đã thêm vị trí: ${d.waypoint.name}`);
                    } else {
                        alert(d.error || 'Không thể phân tích tọa độ. Ví dụ hợp lệ: 21.0285, 105.8542');
                    }
                });
            }

            function fillCurrentGPS() {
                if (latestGps && latestGps.has_location && latestGps.lat != null) {
                    document.getElementById('wpCoord').value = `${latestGps.lat}, ${latestGps.lon}`;
                    return;
                }
                if (navigator.geolocation) {
                    navigator.geolocation.getCurrentPosition(
                        pos => {
                            document.getElementById('wpCoord').value = `${pos.coords.latitude.toFixed(6)}, ${pos.coords.longitude.toFixed(6)}`;
                        },
                        () => alert('GPS trên mũ chưa khóa vệ tinh và trình duyệt không lấy được vị trí. Bạn có thể dán link Google Maps hoặc nhập tọa độ lat, lon trực tiếp.')
                    );
                } else {
                    alert('GPS trên mũ chưa khóa vệ tinh. Hãy dán link Google Maps hoặc nhập tọa độ lat, lon.');
                }
            }

            function deleteWaypoint(id) {
                fetch('/api/gps/waypoints/' + encodeURIComponent(id), { method: 'DELETE' })
                    .then(r => r.json())
                    .then(d => { if (d.gps_nav) renderGpsNav(d.gps_nav); });
            }
            function gpsNavNext() {
                fetch('/api/gps/nav/next', { method: 'POST' })
                    .then(r => r.json())
                    .then(d => { if (d.gps_nav) renderGpsNav(d.gps_nav); });
            }
            function gpsNavSelect(id) {
                fetch('/api/gps/nav/select?id=' + encodeURIComponent(id), { method: 'POST' })
                    .then(r => r.json())
                    .then(d => { if (d.gps_nav) renderGpsNav(d.gps_nav); });
            }
            function gpsNavStop() {
                fetch('/api/gps/nav/stop', { method: 'POST' })
                    .then(r => r.json())
                    .then(d => { if (d.gps_nav) renderGpsNav(d.gps_nav); });
            }

            function renderEmailStatus(m) {
                const tag = document.getElementById('mailStatusTag');
                if (m.sending) {
                    tag.className = 'tag tag-POTENTIAL_DANGER';
                    tag.innerText = 'Đang gửi...';
                } else if (m.configured) {
                    tag.className = 'tag tag-NORMAL';
                    tag.innerText = `Sẵn sàng (${m.sent_count || 0} đã gửi)`;
                } else {
                    tag.className = 'tag tag-POTENTIAL_DANGER';
                    tag.innerText = 'Cần App Password';
                }
                document.getElementById('mailDiag').innerText = m.last_status_vn || '--';
                if (!mailFormInitialized) {
                    mailFormInitialized = true;
                    if (m.to_email) document.getElementById('mailTo').value = m.to_email;
                    if (m.smtp_user) document.getElementById('mailUser').value = m.smtp_user;
                    document.getElementById('mailOnSos').checked = !!m.send_on_sos;
                    document.getElementById('mailOnDanger').checked = !!m.send_on_high_danger;
                }
            }

            function saveEmailConfig() {
                const body = {
                    to_email: document.getElementById('mailTo').value.trim(),
                    smtp_user: document.getElementById('mailUser').value.trim(),
                    smtp_pass: document.getElementById('mailPass').value.trim(),
                    send_on_sos: document.getElementById('mailOnSos').checked,
                    send_on_high_danger: document.getElementById('mailOnDanger').checked,
                    enabled: true
                };
                fetch('/api/email/config', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify(body)
                }).then(r => r.json()).then(d => {
                    document.getElementById('mailPass').value = '';
                    if (d.email_alert) renderEmailStatus(d.email_alert);
                    pushLog('[GMAIL] Đã lưu cấu hình gửi cảnh báo Gmail.');
                });
            }

            function sendTestEmail() {
                const btn = document.getElementById('btnTestMail');
                btn.disabled = true;
                btn.innerText = 'Đang gửi...';
                fetch('/api/email/send_now', { method: 'POST' })
                    .then(r => r.json())
                    .then(d => {
                        if (d.email_alert) renderEmailStatus(d.email_alert);
                        if (!d.ok) alert(d.message || 'Gửi Gmail thất bại.');
                        else pushLog('[GMAIL] ' + d.message);
                    })
                    .finally(() => {
                        btn.disabled = false;
                        btn.innerText = 'Gửi ngay (GPS+3Cam)';
                    });
            }
        </script>
    </body>
    </html>
    """

    @app.route('/')
    @app.route('/app')
    def index():
        return render_template_string(HTML_TEMPLATE)

    @app.route('/manifest.json')
    def manifest():
        return jsonify({
            "name": "HELMET 360 Safety Console",
            "short_name": "HELMET 360",
            "start_url": "/app",
            "display": "standalone",
            "background_color": "#0a0b0e",
            "theme_color": "#0a0b0e",
            "description": "Hệ thống giám sát không gian 360°, định vị và cảnh báo khẩn cấp SOS"
        })

    def _stream_single_camera(cam_dir: str):
        last_bytes = None
        while True:
            try:
                cam_jpegs = state_holder.get('cam_jpegs', {})
                frame_bytes = cam_jpegs.get(cam_dir)
                if frame_bytes is None:
                    raw = camera_mgr.get_frame(cam_dir)
                    if raw is not None:
                        ret, jpg = cv2.imencode('.jpg', raw, [cv2.IMWRITE_JPEG_QUALITY, 72])
                        if ret:
                            frame_bytes = jpg.tobytes()

                if frame_bytes is not None and frame_bytes is not last_bytes:
                    last_bytes = frame_bytes
                    yield (b'--frame\r\n'
                           b'Content-Type: image/jpeg\r\n\r\n' + frame_bytes + b'\r\n')
            except Exception:
                time.sleep(0.15)
            time.sleep(0.10)

    @app.route('/video_feed/<cam_dir>')
    def video_feed_cam(cam_dir):
        return Response(_stream_single_camera(cam_dir.upper()),
                        mimetype='multipart/x-mixed-replace; boundary=frame')

    def generate_video_stream():
        last_bytes = None
        while True:
            try:
                frame_bytes = state_holder.get('quad_jpeg')
                if frame_bytes is None:
                    frame = state_holder.get('quad_frame')
                    if frame is None:
                        frame = camera_mgr.get_triple_view()
                    ret, jpeg = cv2.imencode('.jpg', frame, [cv2.IMWRITE_JPEG_QUALITY, 65])
                    if ret:
                        frame_bytes = jpeg.tobytes()
                if frame_bytes is not None and frame_bytes is not last_bytes:
                    last_bytes = frame_bytes
                    yield (b'--frame\r\n'
                           b'Content-Type: image/jpeg\r\n\r\n' + frame_bytes + b'\r\n')
            except Exception:
                time.sleep(0.15)
            time.sleep(0.12)

    @app.route('/video_feed')
    def video_feed():
        return Response(generate_video_stream(),
                        mimetype='multipart/x-mixed-replace; boundary=frame')

    @app.route('/api/events')
    def sse_events():
        def _event_stream():
            q = sos_mgr.register_event_listener()
            try:
                init_msg = json.dumps({'type': 'STATUS', 'data': _build_full_status()}, ensure_ascii=False)
                yield f"data: {init_msg}\n\n"
                last_status_push = time.time()

                while True:
                    try:
                        ev = q.get(timeout=0.75)
                        yield f"data: {json.dumps(ev, ensure_ascii=False)}\n\n"
                    except queue.Empty:
                        pass

                    now = time.time()
                    if now - last_status_push >= 0.85:
                        last_status_push = now
                        st_msg = json.dumps({'type': 'STATUS', 'data': _build_full_status()}, ensure_ascii=False)
                        yield f"data: {st_msg}\n\n"
            except GeneratorExit:
                pass
            finally:
                sos_mgr.unregister_event_listener(q)

        return Response(
            stream_with_context(_event_stream()),
            mimetype='text/event-stream',
            headers={
                'Cache-Control': 'no-cache',
                'X-Accel-Buffering': 'no',
                'Connection': 'keep-alive'
            }
        )

    @app.route('/api/status')
    def get_status():
        return jsonify(_build_full_status())

    @app.route('/api/sos/history')
    def get_sos_history():
        return jsonify({
            'sos_active': sos_mgr.is_sos_active,
            'latest_sos': sos_mgr.latest_sos_event,
            'history': sos_mgr.sos_history
        })

    @app.route('/api/test_vibrate', methods=['POST'])
    def test_vibrate():
        direction = request.args.get('dir', 'FRONT')
        haptic_ctrl.vibrate(direction, pattern="warning")
        return jsonify({'status': 'ok', 'direction': direction})

    @app.route('/api/trigger_sos', methods=['POST'])
    def test_sos():
        sos_mgr.trigger_sos(source="APP_DIEN_THOAI")
        return jsonify({'status': 'sos_activated', 'event': sos_mgr.latest_sos_event})

    @app.route('/api/stop_sos', methods=['POST'])
    def stop_sos():
        sos_mgr.stop_sos(source="APP_DIEN_THOAI")
        return jsonify({'status': 'sos_stopped'})

    @app.route('/api/gps/probe', methods=['POST'])
    def reprobe_gps():
        sos_mgr.force_gps_reprobe()
        state_holder['latest_log'] = "[ĐỊNH VỊ] Đang kiểm tra lại GPS NEO-6M..."
        return jsonify({'status': 'probing', 'gps': sos_mgr.get_gps_status()})

    @app.route('/api/battery/reset', methods=['POST'])
    def reset_battery():
        if system_monitor is not None:
            system_monitor.reset_battery_full(100.0)
        return jsonify({'status': 'ok', 'battery': system_monitor.get_battery_status() if system_monitor else None})

    @app.route('/api/rescan_cameras', methods=['POST'])
    def rescan_cameras():
        if hasattr(camera_mgr, 'reset_unresponsive_devices'):
            camera_mgr.reset_unresponsive_devices()
        state_holder['latest_log'] = "[CAMERA] Đang quét lại 3 cổng Camera USB."
        return jsonify({'status': 'rescanning'})

    @app.route('/api/alerts/toggle_global', methods=['POST'])
    def toggle_global_alerts():
        ac = state_holder.setdefault('alert_control', {'global_muted': False, 'muted_cameras': [], 'snoozed_until': {}})
        ac['global_muted'] = not bool(ac.get('global_muted', False))
        if ac['global_muted']:
            if voice_alert is not None and hasattr(voice_alert, '_terminate_active_audio'):
                voice_alert._terminate_active_audio()
            if not sos_mgr.is_sos_active:
                haptic_ctrl.stop_all()
            state_holder['latest_log'] = "[CẢNH BÁO] Đã tắt thông báo AI toàn hệ thống (SOS vẫn bật)."
        else:
            state_holder['latest_log'] = "[CẢNH BÁO] Đã bật lại thông báo AI 360°."
        return jsonify({'status': 'ok', 'global_muted': ac['global_muted']})

    @app.route('/api/alerts/toggle_camera', methods=['POST'])
    def toggle_camera_alert():
        cam = request.args.get('cam', '').upper()
        ac = state_holder.setdefault('alert_control', {'global_muted': False, 'muted_cameras': [], 'snoozed_until': {}})
        muted = list(ac.get('muted_cameras', []))
        if cam in muted:
            muted.remove(cam)
            is_muted = False
            ac.get('snoozed_until', {}).pop(cam, None)
            state_holder['latest_log'] = f"[CẢNH BÁO] Đã bật lại cảnh báo camera {cam}."
        else:
            if cam:
                muted.append(cam)
            is_muted = True
            if voice_alert is not None and hasattr(voice_alert, '_terminate_active_audio'):
                voice_alert._terminate_active_audio()
            if not sos_mgr.is_sos_active:
                haptic_ctrl.stop_all()
            state_holder['latest_log'] = f"[CẢNH BÁO] Đã tắt riêng cảnh báo camera {cam}."
        ac['muted_cameras'] = muted
        return jsonify({'status': 'ok', 'cam': cam, 'muted': is_muted, 'muted_cameras': muted})

    @app.route('/api/mode', methods=['GET', 'POST'])
    def api_context_mode():
        if context_mgr is None:
            return jsonify({'status': 'unsupported'}), 400
        if request.method == 'POST':
            mode_val = request.args.get('mode')
            if not mode_val and request.is_json:
                mode_val = (request.get_json(silent=True) or {}).get('mode')
            if not mode_val:
                info = context_mgr.cycle_mode(source="WEB_APP")
            else:
                info = context_mgr.set_mode(mode_val, source="WEB_APP")
            return jsonify({'status': 'ok', 'mode': info})
        return jsonify({'status': 'ok', 'mode': context_mgr.to_dict()})

    @app.route('/api/mode/cycle', methods=['POST'])
    def api_cycle_mode():
        if context_mgr is None:
            return jsonify({'status': 'unsupported'}), 400
        info = context_mgr.cycle_mode(source="WEB_APP")
        return jsonify({'status': 'ok', 'mode': info})

    @app.route('/api/alerts/dismiss', methods=['POST'])
    def dismiss_alert():
        sec = int(request.args.get('sec', 30))
        cam_param = request.args.get('cam', '').upper()
        ac = state_holder.setdefault('alert_control', {'global_muted': False, 'muted_cameras': [], 'snoozed_until': {}})
        snoozed = ac.setdefault('snoozed_until', {})
        now_t = time.time()

        targets = []
        if cam_param:
            targets = [cam_param]
        else:
            cam_risks = state_holder.get('scene_360', {}).get('cam_risks', {})
            targets = [c for c, lvl in cam_risks.items() if lvl != 'NORMAL']
            if not targets:
                targets = ['FRONT', 'REAR_RIGHT', 'REAR_LEFT']

        for c in targets:
            snoozed[c] = now_t + sec

        if voice_alert is not None and hasattr(voice_alert, '_terminate_active_audio'):
            voice_alert._terminate_active_audio()
        if not sos_mgr.is_sos_active:
            haptic_ctrl.stop_all()

        state_holder['latest_log'] = f"[BỎ QUA] Đã dừng cảnh báo & tạm nghỉ {sec}s ({', '.join(targets)})."
        return jsonify({'status': 'dismissed', 'snoozed': targets, 'seconds': sec})

    # ==========================================================================
    # API DẪN ĐƯỜNG GPS ĐA ĐIỂM ĐẾN (QUẢN LÝ VỊ TRÍ & CHUYỂN HƯỚNG DẪN)
    # ==========================================================================
    @app.route('/api/gps/nav', methods=['GET'])
    def api_gps_nav_status():
        if gps_nav is None:
            return jsonify({'status': 'unsupported'}), 400
        return jsonify({'status': 'ok', 'gps_nav': gps_nav.get_status(sos_mgr.get_gps_status())})

    @app.route('/api/gps/waypoints', methods=['GET', 'POST'])
    def api_gps_waypoints():
        if gps_nav is None:
            return jsonify({'status': 'unsupported'}), 400
        if request.method == 'GET':
            return jsonify({'status': 'ok', 'waypoints': gps_nav.list_waypoints()})

        body = request.get_json(silent=True) or {}
        name = body.get('name') or request.args.get('name') or ''
        note = body.get('note') or ''
        lat = body.get('lat')
        lon = body.get('lon')
        raw_coord = body.get('coords_or_url') or body.get('url') or body.get('coords') or ''

        if (lat is None or lon is None) and raw_coord:
            lat, lon = parse_lat_lon_text(str(raw_coord))

        if lat is None or lon is None:
            return jsonify({'status': 'error', 'error': 'Không nhận diện được tọa độ. Nhập dạng "21.0285, 105.8542" hoặc dán link Google Maps.'}), 400

        try:
            wp = gps_nav.add_waypoint(name=name, lat=float(lat), lon=float(lon), note=note)
            return jsonify({'status': 'ok', 'waypoint': wp, 'gps_nav': gps_nav.get_status(sos_mgr.get_gps_status())})
        except Exception as e:
            return jsonify({'status': 'error', 'error': str(e)}), 400

    @app.route('/api/gps/waypoints/<wp_id>', methods=['PUT', 'DELETE'])
    def api_gps_waypoint_item(wp_id):
        if gps_nav is None:
            return jsonify({'status': 'unsupported'}), 400
        if request.method == 'DELETE':
            ok = gps_nav.delete_waypoint(wp_id)
            return jsonify({'status': 'ok' if ok else 'not_found', 'gps_nav': gps_nav.get_status(sos_mgr.get_gps_status())})

        body = request.get_json(silent=True) or {}
        lat = body.get('lat')
        lon = body.get('lon')
        if (lat is None or lon is None) and body.get('coords_or_url'):
            lat, lon = parse_lat_lon_text(str(body['coords_or_url']))
        try:
            wp = gps_nav.update_waypoint(wp_id, name=body.get('name'), lat=lat, lon=lon, note=body.get('note'))
            if wp is None:
                return jsonify({'status': 'not_found'}), 404
            return jsonify({'status': 'ok', 'waypoint': wp, 'gps_nav': gps_nav.get_status(sos_mgr.get_gps_status())})
        except Exception as e:
            return jsonify({'status': 'error', 'error': str(e)}), 400

    @app.route('/api/gps/waypoints/save_current', methods=['POST'])
    def api_gps_save_current():
        if gps_nav is None:
            return jsonify({'status': 'unsupported'}), 400
        gps_st = sos_mgr.get_gps_status()
        if not gps_st.get('has_location') or gps_st.get('lat') is None:
            return jsonify({'status': 'error', 'error': 'GPS trên mũ chưa có tọa độ hiện tại.'}), 400
        body = request.get_json(silent=True) or {}
        name = body.get('name') or request.args.get('name') or ''
        wp = gps_nav.add_waypoint(name=name, lat=gps_st['lat'], lon=gps_st['lon'], note='Lưu từ GPS hiện tại')
        return jsonify({'status': 'ok', 'waypoint': wp, 'gps_nav': gps_nav.get_status(gps_st)})

    @app.route('/api/gps/nav/next', methods=['POST'])
    def api_gps_nav_next():
        if gps_nav is None:
            return jsonify({'status': 'unsupported'}), 400
        st = gps_nav.on_button_press(source="WEB_APP")
        return jsonify({'status': 'ok', 'gps_nav': st})

    @app.route('/api/gps/nav/select', methods=['POST'])
    def api_gps_nav_select():
        if gps_nav is None:
            return jsonify({'status': 'unsupported'}), 400
        wp_id = request.args.get('id') or (request.get_json(silent=True) or {}).get('id')
        st = gps_nav.select_waypoint(wp_id, source="WEB_APP")
        if st is None:
            return jsonify({'status': 'not_found'}), 404
        return jsonify({'status': 'ok', 'gps_nav': st})

    @app.route('/api/gps/nav/stop', methods=['POST'])
    def api_gps_nav_stop():
        if gps_nav is None:
            return jsonify({'status': 'unsupported'}), 400
        st = gps_nav.stop_navigation(source="WEB_APP")
        return jsonify({'status': 'ok', 'gps_nav': st})

    # ==========================================================================
    # API CẤU HÌNH & GỬI CẢNH BÁO QUA GMAIL (KÈM GPS + ẢNH 3 CAMERA)
    # ==========================================================================
    @app.route('/api/email/config', methods=['GET', 'POST'])
    def api_email_config():
        if email_alert is None:
            return jsonify({'status': 'unsupported'}), 400
        if request.method == 'POST':
            body = request.get_json(silent=True) or {}
            st = email_alert.update_config(body)
            return jsonify({'status': 'ok', 'email_alert': st})
        return jsonify({'status': 'ok', 'email_alert': email_alert.get_status()})

    @app.route('/api/email/send_now', methods=['POST'])
    def api_email_send_now():
        if email_alert is None:
            return jsonify({'status': 'unsupported'}), 400
        ok, msg = email_alert.send_alert_sync(
            event_type='MANUAL',
            title='Báo cáo GPS & 3 Camera tức thời từ Web Dashboard',
            summary='Người dùng yêu cầu gửi ngay vị trí GPS, ảnh chụp 3 camera hiện tại và thông số mũ Smart Helmet 360°.',
        )
        return jsonify({'ok': ok, 'message': msg, 'email_alert': email_alert.get_status()})

    return app
