"""
SMART HELMET 360° - BỘ PHÁT GIỌNG NÓI TIẾNG VIỆT CHUYÊN NGHIỆP (KHÔNG ZOMBIE, NGẮT ƯU TIÊN TỨC THÌ)
- Tự động đẩy âm lượng ALSA Headphone lên 98% (+1.87 dB) ngay khi khởi động.
- Xuất WAV từ espeak-ng (-a 200 to tối đa, -s 142 rõ chữ) qua aplay -D default (fallback plughw:0,0),
  luôn giải phóng tiến trình trong finally: -> TUYỆT ĐỐI không treo/zombie aplay!
- Hỗ trợ ngắt ưu tiên tức thì: khi có SOS hoặc NGUY HIỂM CAO mới xuất hiện, lập tức ngắt câu thường cũ để phát ngay!
- Đồng bộ tuyệt đối với 3 mức cảnh báo:
  + NORMAL           : Im lặng hoàn toàn.
  + POTENTIAL_DANGER : Thông báo ngắn gọn (có lọc chống lặp).
  + HIGH_DANGER      : Phát ưu tiên to, rõ, không bị chặn bởi cooldown cũ.
"""
import os
import io
import wave
import time
import queue
import threading
import logging
import subprocess
import shutil
from collections import OrderedDict
import config

logger = logging.getLogger("VoiceAlert")

RISK_ORDER = {'NORMAL': 0, 'POTENTIAL_DANGER': 1, 'HIGH_DANGER': 2}


class VoiceAlert:
    def __init__(self):
        self.speech_queue = queue.PriorityQueue(maxsize=6)
        self.last_spoken_time = {
            'FRONT': 0.0,
            'RIGHT': 0.0,
            'REAR':  0.0,
            'LEFT':  0.0,
            'GLOBAL': 0.0
        }
        self.last_zone_alert = {}
        self.last_context_spoken = {}
        self.last_alert_info = {
            'text': 'Hệ thống đang im lặng (không gian 360° bình thường).',
            'risk_level': 'NORMAL',
            'timestamp': 0.0
        }

        self._proc_lock = threading.Lock()
        self._active_procs = []
        self._current_priority = 99

        # Bộ nhớ đệm WAV trên RAM cho giọng Neural Piper TTS (phát tức thì 0ms các câu hay lặp lại!)
        self._piper_voice = None
        self._piper_syn_cls = None
        self._wav_cache = OrderedDict()
        self._wav_cache_max = 80
        self._wav_cache_lock = threading.Lock()

        self.aplay_path = shutil.which("aplay")
        self.engine_type = self._detect_engine()
        self._boost_alsa_volume()

        self.running = True
        self.worker_thread = threading.Thread(target=self._speech_worker, daemon=True)
        self.worker_thread.start()

        # Tạo sẵn cache nền cho các câu cố định (chế độ, mệnh giá tiền, SOS) sau 6s để phản hồi 0ms
        if self.engine_type == "piper":
            threading.Thread(target=self._prewarm_common_phrases, daemon=True).start()

    def _boost_alsa_volume(self):
        if shutil.which("amixer"):
            try:
                subprocess.run(
                    ["amixer", "-c", "0", "sset", "Headphone", "98%", "unmute"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=2.0
                )
                logger.info("Đã thiết lập âm lượng ALSA Headphone Card 0 lên 98% (to, rõ).")
            except Exception:
                pass

    def _detect_engine(self) -> str:
        # Ưu tiên số 1: Giọng nói Neural Tiếng Việt Offline (Piper TTS - giọng người thật tự nhiên, rõ ràng!)
        piper_model = getattr(
            config,
            'PIPER_VOICE_MODEL_PATH',
            os.path.join(os.path.dirname(__file__), 'models', 'piper', 'vi_VN-vais1000-medium.onnx')
        )
        if self.aplay_path and os.path.exists(piper_model):
            try:
                try:
                    from piper_tts import PiperVoice, SynthesisConfig
                except ImportError:
                    from piper import PiperVoice, SynthesisConfig
                self._piper_voice = PiperVoice.load(piper_model)
                self._piper_syn_cls = SynthesisConfig
                logger.info(f"Sử dụng giọng nói Tiếng Việt tự nhiên [Piper Neural TTS]: {os.path.basename(piper_model)}")
                return "piper"
            except Exception as e:
                logger.warning(f"Không thể nạp Piper Neural TTS ({e}), chuyển sang espeak-ng...")

        if shutil.which("espeak-ng"):
            logger.info("Sử dụng engine âm thanh [espeak-ng] chuẩn Linux.")
            return "espeak-ng"
        if shutil.which("espeak"):
            logger.info("Sử dụng engine âm thanh [espeak].")
            return "espeak"
        try:
            import pyttsx3
            return "pyttsx3"
        except Exception:
            pass
        logger.warning("Không tìm thấy engine TTS phần cứng. Sử dụng audio log mô phỏng.")
        return "log"

    def _synthesize_piper_wav(self, text: str, urgent: bool = False) -> bytes:
        cache_key = (text, bool(urgent))
        with self._wav_cache_lock:
            cached = self._wav_cache.get(cache_key)
            if cached is not None:
                self._wav_cache.move_to_end(cache_key)
                return cached

        length_scale = float(
            getattr(config, 'PIPER_LENGTH_SCALE_URGENT', 0.80)
            if urgent else getattr(config, 'PIPER_LENGTH_SCALE_NORMAL', 0.86)
        )
        vol_gain = float(getattr(config, 'PIPER_VOLUME_GAIN', 1.25))
        syn_cfg = self._piper_syn_cls(length_scale=length_scale, volume=vol_gain)

        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            self._piper_voice.synthesize_wav(text, wf, syn_config=syn_cfg)
        wav_bytes = buf.getvalue()

        with self._wav_cache_lock:
            self._wav_cache[cache_key] = wav_bytes
            if len(self._wav_cache) > self._wav_cache_max:
                self._wav_cache.popitem(last=False)
        return wav_bytes

    def _play_piper_safe(self, text: str, urgent: bool = False):
        """Phát giọng người thật Tiếng Việt từ Piper TTS trực tiếp qua stdin aplay (không tạo file rác, ngắt tức thì)"""
        aplay_proc = None
        try:
            wav_bytes = self._synthesize_piper_wav(text, urgent=urgent)
            if not wav_bytes or not self.aplay_path:
                return
            for dev in ("default", "plughw:0,0"):
                aplay_proc = subprocess.Popen(
                    [self.aplay_path, "-q", "-D", dev, "-"],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL
                )
                with self._proc_lock:
                    self._active_procs = [aplay_proc]
                try:
                    aplay_proc.communicate(input=wav_bytes, timeout=6.0)
                except subprocess.TimeoutExpired:
                    aplay_proc.kill()
                    aplay_proc.wait(timeout=0.5)
                    return
                rc = aplay_proc.returncode
                if rc == 0 or rc < 0 or rc in (143, 137):
                    return
        except Exception as e:
            logger.debug(f"Lỗi phát Piper TTS ({e}), dùng espeak-ng dự phòng...")
            if shutil.which("espeak-ng"):
                self._play_espeak_safe(text, "185" if urgent else "175")
        finally:
            if aplay_proc is not None:
                try:
                    if aplay_proc.poll() is None:
                        aplay_proc.kill()
                    aplay_proc.wait(timeout=0.5)
                except Exception:
                    pass
            with self._proc_lock:
                self._active_procs = []

    def _prewarm_common_phrases(self):
        """Tổng hợp sẵn các câu lặp lại nhiều (chế độ, mệnh giá tiền, SOS) vào RAM để đọc tức thì 0ms"""
        time.sleep(6.0)
        common = [
            ("Chế độ một: Giao thông ba trăm sáu mươi độ, lòng đường và làn đường.", True),
            ("Chế độ hai: Nhận diện đồ dùng hàng ngày trong nhà.", True),
            ("Chế độ ba: Nhận diện tiền tệ Việt Nam. Hãy giơ tờ tiền trước mặt.", True),
            ("Chế độ bốn: Nhận diện trang phục và màu sắc. Hướng mũ về phía quần áo.", True),
            ("Tờ một nghìn đồng.", True),
            ("Tờ hai nghìn đồng.", True),
            ("Tờ năm nghìn đồng.", True),
            ("Tờ mười nghìn đồng.", True),
            ("Tờ hai mươi nghìn đồng.", True),
            ("Tờ năm mươi nghìn đồng.", True),
            ("Tờ một trăm nghìn đồng.", True),
            ("Tờ hai trăm nghìn đồng.", True),
            ("Tờ năm trăm nghìn đồng.", True),
            ("Đã tắt báo động SOS.", True),
        ]
        for txt, urg in common:
            if not self.running:
                break
            try:
                self._synthesize_piper_wav(txt, urgent=urg)
                time.sleep(0.25)  # Nhường CPU cho AI
            except Exception:
                break

    def _terminate_active_audio(self):
        """Ngắt ngay âm thanh cũ đang phát (tránh trễ khi SOS hoặc NGUY HIỂM CAO xuất hiện)"""
        with self._proc_lock:
            procs = list(self._active_procs)
        for p in procs:
            try:
                if p.poll() is None:
                    p.terminate()
            except Exception:
                pass

    def _play_espeak_safe(self, text: str, speed: str):
        """Phát giọng nói qua espeak-ng + aplay an toàn tuyệt đối (không bao giờ để lại tiến trình zombie)"""
        tts_proc = None
        aplay_proc = None
        try:
            if self.aplay_path:
                # Ưu tiên thiết bị 'default' (chia sẻ mượt với PulseAudio/dmix), fallback 'plughw:0,0'
                for dev in ("default", "plughw:0,0"):
                    tts_proc = subprocess.Popen(
                        [self.engine_type, "-v", "vi", "-a", "200", "-s", speed, "-g", "2", "--stdout", text],
                        stdout=subprocess.PIPE,
                        stderr=subprocess.DEVNULL
                    )
                    aplay_proc = subprocess.Popen(
                        [self.aplay_path, "-q", "-D", dev],
                        stdin=tts_proc.stdout,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL
                    )
                    tts_proc.stdout.close()

                    with self._proc_lock:
                        self._active_procs = [tts_proc, aplay_proc]

                    rc = aplay_proc.wait(timeout=4.8)
                    try:
                        tts_proc.wait(timeout=1.0)
                    except Exception:
                        pass

                    if rc == 0:
                        return
                    # Nếu bị ngắt chủ động bởi ưu tiên cao hơn thì dừng luôn không thử thiết bị thứ 2
                    if rc < 0 or rc in (143, 137):
                        return
            else:
                env = dict(os.environ)
                env["ALSA_CARD"] = "0"
                tts_proc = subprocess.Popen(
                    [self.engine_type, "-v", "vi", "-a", "200", "-s", speed, "-g", "2", text],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    env=env
                )
                with self._proc_lock:
                    self._active_procs = [tts_proc]
                tts_proc.wait(timeout=4.8)
        except subprocess.TimeoutExpired:
            logger.debug("Timeout phát giọng nói, đang dọn tiến trình audio...")
        except Exception as e:
            logger.debug(f"Lỗi phát espeak/aplay: {e}")
        finally:
            for p in (aplay_proc, tts_proc):
                if p is not None:
                    try:
                        if p.poll() is None:
                            p.kill()
                        p.wait(timeout=0.5)
                    except Exception:
                        pass
            with self._proc_lock:
                self._active_procs = []

    def _speech_worker(self):
        pyttsx_engine = None
        if self.engine_type == "pyttsx3":
            try:
                import pyttsx3
                pyttsx_engine = pyttsx3.init()
                pyttsx_engine.setProperty('rate', 150)
            except Exception:
                self.engine_type = "log"

        while self.running:
            try:
                priority, enqueued_at, text = self.speech_queue.get(timeout=0.2)
                if not text:
                    self.speech_queue.task_done()
                    continue

                # Bỏ qua câu cũ quá 2.5s để giọng nói luôn khớp tức thời với khung hình hiện tại!
                if priority >= 1 and (time.time() - enqueued_at) > 2.5:
                    self.speech_queue.task_done()
                    continue

                self._current_priority = priority
                logger.info(f"PHÁT GIỌNG NÓI [P{priority}]: '{text}'")

                if self.engine_type == "piper":
                    self._play_piper_safe(text, urgent=(priority <= 1))
                elif self.engine_type in ["espeak-ng", "espeak"]:
                    # Tốc độ nói nhanh, gọn, rõ ràng hơn cho phản hồi thời gian thực
                    speed = "185" if priority <= 1 else "175"
                    self._play_espeak_safe(text, speed)
                elif self.engine_type == "pyttsx3" and pyttsx_engine:
                    try:
                        pyttsx_engine.say(text)
                        pyttsx_engine.runAndWait()
                    except Exception:
                        pass
                else:
                    time.sleep(0.3)

                self._current_priority = 99
                self.speech_queue.task_done()
            except queue.Empty:
                continue
            except Exception as e:
                self._current_priority = 99
                logger.error(f"Lỗi luồng phát giọng nói: {e}")

    def _drain_lower_priority(self, threshold_priority: int = 1):
        kept = []
        while True:
            try:
                item = self.speech_queue.get_nowait()
                if item[0] < threshold_priority:
                    kept.append(item)
                self.speech_queue.task_done()
            except queue.Empty:
                break
        for item in kept:
            try:
                self.speech_queue.put_nowait(item)
            except queue.Full:
                break

    def speak(self, text: str, force: bool = False, priority: int = 2, risk_level: str = 'NORMAL'):
        if force:
            priority = 0
            self._drain_lower_priority(threshold_priority=0)
            if self._current_priority > 0:
                self._terminate_active_audio()
        elif priority <= 1:
            self._drain_lower_priority(threshold_priority=1)
            # Nếu đang đọc câu cảnh báo thường (P2) mà có NGUY HIỂM CAO (P1) -> ngắt ngay câu P2!
            if self._current_priority >= 2:
                self._terminate_active_audio()
        elif self.speech_queue.full():
            return

        self.last_alert_info = {
            'text': text,
            'risk_level': risk_level,
            'timestamp': time.time()
        }

        try:
            self.speech_queue.put_nowait((priority, time.time(), text))
        except queue.Full:
            pass

    def _format_distance_vn(self, dist_m: float) -> str:
        if dist_m < 0.5:
            return "dưới nửa mét"
        if dist_m < 1.0:
            return f"không phẩy {int(round(dist_m * 10))} mét"
        whole = int(dist_m)
        tenth = int(round((dist_m - whole) * 10))
        if tenth == 10:
            whole += 1
            tenth = 0
        if tenth == 0 or whole >= 5:
            return f"{whole} mét"
        return f"{whole} phẩy {tenth} mét"

    def _format_speed_vn(self, speed_mps: float) -> str:
        s = abs(float(speed_mps))
        if s < 0.4:
            return ""
        whole = int(s)
        tenth = int(round((s - whole) * 10))
        if tenth == 10:
            whole += 1
            tenth = 0
        if tenth == 0:
            return f"tốc độ {whole} mét trên giây"
        return f"tốc độ {whole} phẩy {tenth} mét trên giây"

    def _compose_risk_message(self, obs) -> str:
        is_identified = bool(getattr(obs, 'is_identified', True)) and (getattr(obs, 'class_name', '') != 'obstacle')
        label = obs.vn_label
        pos = getattr(obs, 'sector_vn', None) or {
            'FRONT': 'phía trước', 'RIGHT': 'bên phải', 'LEFT': 'bên trái', 'REAR': 'phía sau'
        }.get(obs.direction, obs.direction)

        dist_m = getattr(obs, 'distance_m', 2.0)
        dist_str = self._format_distance_vn(dist_m)
        move = getattr(obs, 'movement_state', 'STATIONARY')
        speed = getattr(obs, 'approaching_speed_mps', 0.0)
        spd_str = self._format_speed_vn(speed)
        risk = getattr(obs, 'risk_level', 'NORMAL')
        act = "dừng lại!" if obs.direction == 'FRONT' else "tránh ngay!"

        # Chưa xác định chắc chắn loại đối tượng -> luôn nói 'vật thể đang chuyển động tới'
        if not is_identified:
            if risk == 'HIGH_DANGER':
                if dist_m <= 0.65:
                    return f"Nguy hiểm! Vật thể đang chuyển động tới sát {pos}, {dist_str}, {act}"
                if spd_str:
                    return f"Nguy hiểm! Vật thể đang chuyển động tới {pos}, {dist_str}, {spd_str}, {act}"
                return f"Nguy hiểm! Vật thể đang chuyển động tới {pos}, {dist_str}, {act}"
            if risk == 'POTENTIAL_DANGER':
                if spd_str:
                    return f"Chú ý, vật thể đang chuyển động tới {pos}, {dist_str}, {spd_str}."
                return f"Chú ý, vật thể đang chuyển động tới {pos}, {dist_str}."
            return ""

        # Đã xác định chính xác là Người / Ô tô / Xe máy / Xe đạp...
        if risk == 'HIGH_DANGER':
            if dist_m <= 0.65:
                if move == 'APPROACHING':
                    return f"Nguy hiểm! {label} đang chuyển động tới sát {pos}, {dist_str}, {act}"
                return f"Nguy hiểm! {label} sát {pos}, {dist_str}, {act}"
            if move == 'APPROACHING':
                if spd_str:
                    return f"Nguy hiểm! {label} đang chuyển động tới {pos}, {dist_str}, {spd_str}, {act}"
                return f"Nguy hiểm! {label} đang chuyển động tới {pos}, {dist_str}, {act}"
            return f"Nguy hiểm! {label} {pos}, {dist_str}, {'dừng lại!' if obs.direction == 'FRONT' else 'chú ý!'}"

        if risk == 'POTENTIAL_DANGER':
            if move == 'APPROACHING':
                if spd_str:
                    return f"Chú ý, {label} đang chuyển động tới {pos}, {dist_str}, {spd_str}."
                return f"Chú ý, {label} đang chuyển động tới {pos}, {dist_str}."
            if move in ('CROSSING_LEFT', 'CROSSING_RIGHT'):
                return f"Chú ý, {label} cắt ngang {pos}, {dist_str}."
            return f"Chú ý, {label} ở {pos}, {dist_str}."

        return ""

    def evaluate_and_alert(self, direction: str, obstacles: list):
        """
        Đánh giá đồng bộ 100% theo 3 mức nguy hiểm:
        - NORMAL: Im lặng.
        - POTENTIAL_DANGER: Cooldown chuẩn chống lặp.
        - HIGH_DANGER: Đảm bảo phát ngay khi xuất hiện và nhắc rõ ràng mỗi 2.4 giây!
        """
        if not obstacles:
            return

        actionable = [o for o in obstacles if getattr(o, 'risk_level', 'NORMAL') != 'NORMAL']
        if not actionable:
            return

        actionable.sort(key=lambda o: (RISK_ORDER.get(o.risk_level, 0), getattr(o, 'risk_score', 0)), reverse=True)
        top = actionable[0]

        now = time.time()
        sector_key = getattr(top, 'sector_8', direction)
        prev_risk, prev_cls, prev_t = self.last_zone_alert.get(sector_key, ('NORMAL', '', 0.0))

        is_high = (top.risk_level == 'HIGH_DANGER')
        escalated = is_high and (prev_risk != 'HIGH_DANGER')

        high_cd = float(getattr(config, 'VOICE_COOLDOWN_HIGH_SECONDS', 2.8))
        pot_cd = float(getattr(config, 'VOICE_COOLDOWN_SECONDS', 5.0))
        global_cd = float(getattr(config, 'VOICE_GLOBAL_COOLDOWN_SECONDS', 2.5))
        esc_bypass = float(getattr(config, 'VOICE_ESCALATION_BYPASS_SEC', 0.8))

        if is_high:
            if escalated:
                if (now - self.last_spoken_time['GLOBAL']) < esc_bypass:
                    return
            else:
                if (now - self.last_spoken_time['GLOBAL']) < high_cd:
                    return
        else:
            if (now - self.last_spoken_time.get(direction, 0.0)) < pot_cd:
                return
            if (now - self.last_spoken_time['GLOBAL']) < global_cd:
                return
            if prev_cls == top.class_name and (now - prev_t) < 6.5 and not getattr(top, 'is_approaching', False):
                return

        msg = self._compose_risk_message(top)
        if msg:
            self.last_spoken_time[direction] = now
            self.last_spoken_time['GLOBAL'] = now
            self.last_zone_alert[sector_key] = (top.risk_level, top.class_name, now)
            self.speak(msg, priority=(1 if is_high else 2), risk_level=top.risk_level)

    def speak_context_info(self, text: str, category: str = "CONTEXT", cooldown_sec: float = 4.0, force: bool = False):
        """Phát thông tin ngữ cảnh (vạch đường, đồ thiết yếu, mệnh giá tiền, màu trang phục) có kiểm soát cooldown"""
        if not text:
            return
        now = time.time()
        last_txt, last_t = self.last_context_spoken.get(category, ("", 0.0))
        if not force:
            if text == last_txt and (now - last_t) < cooldown_sec:
                return
            if (now - self.last_spoken_time.get('GLOBAL', 0.0)) < 1.8:
                return
        self.last_context_spoken[category] = (text, now)
        self.last_spoken_time['GLOBAL'] = now
        self.speak(text, force=force, priority=(1 if force else 2), risk_level='NORMAL')

    def get_last_alert(self) -> dict:
        return dict(self.last_alert_info)

    def stop(self):
        self.running = False
        self._terminate_active_audio()
