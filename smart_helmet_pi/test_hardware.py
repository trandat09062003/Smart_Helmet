#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
================================================================================
SMART HELMET 360° - KỊCH BẢN KIỂM TRA PHẦN CỨNG TOÀN DIỆN (HARDWARE DIAGNOSTIC)
Chạy trực tiếp trên Raspberry Pi 4 để test nhanh các chân nối:
  1. PIN 11 (GPIO 17): Cụm 4 Động cơ rung mắc song song (Transistor 2N2222)
  2. PIN 18 (GPIO 24): Còi Buzzer Active 5V (Transistor S8050)
  3. PIN 22 (GPIO 25): Nút bấm khẩn cấp SOS (PULL_UP nội)
  4. PIN 8 & 10 (UART0): Module GPS NEO-6M + TỰ ĐỘNG ĐẢO CHÂN TX/RX LIÊN TỤC TÌM NMEA
================================================================================
"""
import sys
import os
import mmap
import struct
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import config

print("=" * 72)
print("     CÔNG CỤ KIỂM TRA PHẦN CỨNG MŨ BẢO HIỂM THÔNG MINH (PI 4)     ")
print("=" * 72)

try:
    import RPi.GPIO as GPIO
    GPIO_OK = True
except ImportError:
    GPIO_OK = False
    print(" [CẢNH BÁO] Không tìm thấy thư viện RPi.GPIO. Bạn đang chạy trên PC?")

def _set_buzzer(on: bool):
    active_high = getattr(config, 'BUZZER_ACTIVE_HIGH', False)
    if active_high:
        GPIO.setup(config.PIN_BUZZER, GPIO.OUT)
        GPIO.output(config.PIN_BUZZER, GPIO.HIGH if on else GPIO.LOW)
    else:
        if on:
            GPIO.setup(config.PIN_BUZZER, GPIO.OUT, initial=GPIO.LOW)
            GPIO.output(config.PIN_BUZZER, GPIO.LOW)
        else:
            GPIO.setup(config.PIN_BUZZER, GPIO.IN, pull_up_down=GPIO.PUD_OFF)

def setup_gpio():
    if not GPIO_OK:
        return
    GPIO.setmode(GPIO.BCM)
    GPIO.setwarnings(False)
    GPIO.setup(config.PIN_MOTOR_PARALLEL, GPIO.OUT, initial=GPIO.LOW)
    _set_buzzer(False)
    GPIO.setup(config.PIN_BUTTON_SOS, GPIO.IN, pull_up_down=GPIO.PUD_UP)

def test_motor():
    print("\n>>> [1/4] ĐANG TEST CỤM 4 MOTOR RUNG SONG SONG (PIN 11 / GPIO 17)...")
    if not GPIO_OK:
        print("    [MÔ PHỎNG] Bật GPIO 17 -> Rung 4 motor trong 1.2 giây...")
        time.sleep(1.2)
        return
    GPIO.output(config.PIN_MOTOR_PARALLEL, GPIO.HIGH)
    time.sleep(1.2)
    GPIO.output(config.PIN_MOTOR_PARALLEL, GPIO.LOW)
    print("    -> Hoàn tất test motor.")

def test_buzzer():
    print("\n>>> [2/4] ĐANG TEST CÒI ACTIVE BUZZER 5V (PIN 18 / GPIO 24)...")
    if not GPIO_OK:
        print("    [MÔ PHỎNG] Kêu 3 tiếng bíp ngắn...")
        time.sleep(0.8)
        return
    for _ in range(3):
        _set_buzzer(True)
        time.sleep(0.18)
        _set_buzzer(False)
        time.sleep(0.12)
    print("    -> Hoàn tất test còi.")

def test_sos():
    print("\n>>> [3/4] ĐANG TEST NÚT BẤM KHẨN CẤP SOS (PIN 22 / GPIO 25)...")
    print("    1. NHẤN 1 LẦN để BẬT báo động còi hú và rung liên tục.")
    print("    2. NHẤN 2 LẦN LIÊN TIẾP để TẮT báo động.")
    start_t = time.time()
    pressed = False

    while time.time() - start_t < 15.0:
        if GPIO_OK and GPIO.input(config.PIN_BUTTON_SOS) == GPIO.LOW:
            pressed = True
            print("\n    [BẮT ĐẦU BÁO ĐỘNG] -> ĐÃ NHẬN 1 LẦN NHẤN! BẬT CÒI VÀ MOTOR RUNG!")
            while GPIO.input(config.PIN_BUTTON_SOS) == GPIO.LOW:
                time.sleep(0.05)
            time.sleep(0.2)

            alarm_active = True
            press_count = 0
            first_press_t = 0
            last_s = GPIO.HIGH

            print("    -> BÁO ĐỘNG ĐANG KÊU! Hãy NHẤN 2 LẦN nút SOS để TẮT...")
            while alarm_active:
                for state_on, steps in ((True, 8), (False, 3)):
                    GPIO.output(config.PIN_MOTOR_PARALLEL, GPIO.HIGH if state_on else GPIO.LOW)
                    _set_buzzer(state_on)
                    for _ in range(steps):
                        cur_s = GPIO.input(config.PIN_BUTTON_SOS)
                        if last_s == GPIO.HIGH and cur_s == GPIO.LOW:
                            now = time.time()
                            if press_count == 0:
                                press_count = 1
                                first_press_t = now
                                print("\n    [LẦN 1/2] Nhấn thêm 1 lần nữa để tắt...")
                            elif press_count == 1 and (now - first_press_t <= 1.8):
                                print("\n    [LẦN 2/2] TẮT BÁO ĐỘNG THÀNH CÔNG!")
                                alarm_active = False
                                break
                            while GPIO.input(config.PIN_BUTTON_SOS) == GPIO.LOW:
                                time.sleep(0.04)
                        last_s = cur_s
                        time.sleep(0.05)
                    if not alarm_active:
                        break
                if press_count == 1 and (time.time() - first_press_t > 1.8):
                    press_count = 0
                    first_press_t = 0

            GPIO.output(config.PIN_MOTOR_PARALLEL, GPIO.LOW)
            _set_buzzer(False)
            break
        time.sleep(0.05)
        sys.stdout.write(".")
        sys.stdout.flush()

    if not pressed:
        print("\n    [HẾT GIỜ] Không phát hiện bấm nút SOS trong 15 giây.")


def _soft_uart_decode_pin(mem, gpio_pin: int, baud: int = 9600, duration_sec: float = 2.5):
    """Giải mã Software UART RX (8N1) trực tiếp trên 1 chân GPIO bất kỳ (hỗ trợ đảo RX sang GPIO 14)"""
    bit_ns = int(1_000_000_000 / baud)
    half_bit_ns = bit_ns // 2
    mask = 1 << gpio_pin
    end_t = time.time() + duration_sec
    buf = bytearray()
    lines = []

    while time.time() < end_t:
        deadline = time.perf_counter_ns() + 200_000_000
        saw = False
        while time.perf_counter_ns() < deadline:
            if (struct.unpack_from("<I", mem, 0x34)[0] & mask) != 0:
                break
        while time.perf_counter_ns() < deadline:
            if (struct.unpack_from("<I", mem, 0x34)[0] & mask) == 0:
                t_start = time.perf_counter_ns()
                saw = True
                break
        if not saw:
            continue

        val = 0
        sample_t = t_start + bit_ns + half_bit_ns
        for i in range(8):
            while time.perf_counter_ns() < sample_t:
                pass
            if (struct.unpack_from("<I", mem, 0x34)[0] & mask) != 0:
                val |= (1 << i)
            sample_t += bit_ns
        while time.perf_counter_ns() < sample_t:
            pass
        if (struct.unpack_from("<I", mem, 0x34)[0] & mask) != 0:
            if val == 10:
                if buf:
                    s = buf.decode('ascii', errors='ignore').strip()
                    buf.clear()
                    if s.startswith('$GP') or s.startswith('$GN'):
                        lines.append(s)
                        if len(lines) >= 2:
                            break
            elif 32 <= val <= 126 and len(buf) < 120:
                buf.append(val)
    return lines


def test_gps(continuous_cycles: int = 3):
    print("\n>>> [4/4] KIỂM TRA CHUYÊN SÂU MODULE GPS NEO-6M (ĐẢO CHÂN TX/RX LIÊN TỤC TÌM NMEA)...")
    print("    (Lưu ý: Nếu smart_helmet.service đang chạy nền, nên dừng tạm bằng `./stop.sh` trước khi test!)")

    ports = []
    for p in [config.GPS_SERIAL_PORT, "/dev/serial0", "/dev/ttyS0", "/dev/ttyAMA0", "/dev/ttyUSB0", "/dev/ttyACM0"]:
        if os.path.exists(p) and all(os.path.realpath(x) != os.path.realpath(p) for x in ports):
            ports.append(p)
    print(f"    -> Các cổng Serial phát hiện được: {ports}")

    for cycle in range(1, continuous_cycles + 1):
        print(f"\n    --- VÒNG DÒ #{cycle}/{continuous_cycles} (Pha A: UART chuẩn Pin 10 RX <-> Pha B: Đảo chân Pin 8 RX) ---")

        # PHA A: UART phần cứng chuẩn (RX = GPIO 15 / Pin 10)
        try:
            import serial
            for port in ports:
                for baud in getattr(config, 'GPS_BAUDRATES', [9600, 38400, 115200, 4800]):
                    try:
                        with serial.Serial(port, baudrate=baud, timeout=0.6) as ser:
                            t0 = time.time()
                            raw_bytes = 0
                            while time.time() - t0 < (2.2 if baud == 9600 else 1.2):
                                raw = ser.readline()
                                raw_bytes += len(raw)
                                if raw:
                                    line = raw.decode('ascii', errors='replace').strip()
                                    if line.startswith('$GP') or line.startswith('$GN'):
                                        print(f"    [✅ THÀNH CÔNG - UART CHUẨN] {port} @ {baud} baud:")
                                        print(f"       NMEA: {line}")
                                        return True
                            if raw_bytes > 0:
                                print(f"    [!] Có {raw_bytes} byte thô trên {port} @ {baud} baud nhưng chưa khớp NMEA.")
                    except Exception as e:
                        print(f"    [LỖI] Không mở được {port} @ {baud}: {e}")
        except ImportError:
            print("    [CẢNH BÁO] Chưa cài pyserial.")

        # PHA B: Kiểm tra điện áp trực tiếp Pin 8 (GPIO 14) & Pin 10 (GPIO 15) + Đảo chân Software UART RX
        if os.path.exists("/dev/gpiomem"):
            fd = os.open("/dev/gpiomem", os.O_RDWR | os.O_SYNC)
            mem = mmap.mmap(fd, 4096, mmap.MAP_SHARED, mmap.PROT_READ | mmap.PROT_WRITE, offset=0)
            orig_gpfsel1 = struct.unpack_from("<I", mem, 0x04)[0]
            orig_pup0 = struct.unpack_from("<I", mem, 0xE4)[0]
            try:
                # Đặt GPIO 14 & 15 làm INPUT
                struct.pack_into("<I", mem, 0x04, orig_gpfsel1 & ~((0x7 << 12) | (0x7 << 15)))

                # Đo với Pull-Down để kiểm tra xem có chân TX nào đang cấp mức HIGH không
                struct.pack_into("<I", mem, 0xE4, (orig_pup0 & ~((0x3 << 28) | (0x3 << 30))) | (0x2 << 28) | (0x2 << 30))
                time.sleep(0.04)
                v_pd = struct.unpack_from("<I", mem, 0x34)[0]
                pd14, pd15 = (v_pd >> 14) & 1, (v_pd >> 15) & 1

                # Đo với Pull-Up và đếm xung trong 1.8s
                struct.pack_into("<I", mem, 0xE4, (orig_pup0 & ~((0x3 << 28) | (0x3 << 30))) | (0x1 << 28) | (0x1 << 30))
                time.sleep(0.02)
                t0 = time.monotonic()
                prev = struct.unpack_from("<I", mem, 0x34)[0]
                p14, p15 = (prev >> 14) & 1, (prev >> 15) & 1
                e14 = e15 = 0
                while time.monotonic() - t0 < 1.8:
                    v = struct.unpack_from("<I", mem, 0x34)[0]
                    b14, b15 = (v >> 14) & 1, (v >> 15) & 1
                    if b14 != p14: e14 += 1; p14 = b14
                    if b15 != p15: e15 += 1; p15 = b15

                print(f"    [ĐO CHÂN PIN 8  - GPIO14]: PullDown={pd14}, PullUp={p14}, Số xung={e14}")
                print(f"    [ĐO CHÂN PIN 10 - GPIO15]: PullDown={pd15}, PullUp={p15}, Số xung={e15}")

                if e14 >= 10:
                    print("    [⚡ PHÁT HIỆN ĐẢO CHÂN TX/RX!] Có xung UART trên Pin 8 (GPIO 14) -> Thử giải mã Software UART...")
                    for sw_baud in (9600, 38400):
                        lines = _soft_uart_decode_pin(mem, 14, baud=sw_baud, duration_sec=2.5)
                        if lines:
                            print(f"    [✅ THÀNH CÔNG - ĐÃ ĐẢO CHÂN RX SANG PIN 8 @ {sw_baud} BAUD!]")
                            for ln in lines:
                                print(f"       NMEA: {ln}")
                            print("    -> Khuyến nghị: Đảo chéo lại 2 dây Pin 8 <-> Pin 10 để chạy UART phần cứng ổn định nhất.")
                            return True
                elif pd14 == 0 and pd15 == 0 and p14 == 1 and p15 == 1:
                    print("    [❌ KẾT LUẬN ĐIỆN HỌC]: Cả Pin 8 (GPIO 14) & Pin 10 (GPIO 15) đều đang HỞ MẠCH (Floating - 0 xung)!")
                    print("       -> Module GPS chưa phát tín hiệu nào dù đã đảo TX/RX.")
                    print("       -> Kiểm tra ngay: (1) Đèn LED nguồn trên mạch GPS có sáng không? Cắm VCC GY-NEO6MV2 vào Pin 4 (+5V) thay vì 3.3V;")
                    print("                         (2) Dây GND GPS đã nối chung Pin 6/Pin 9 Pi chưa; (3) Kiểm tra dây Dupont TX/RX có đứt ngầm/lỏng không.")
            finally:
                struct.pack_into("<I", mem, 0xE4, orig_pup0)
                struct.pack_into("<I", mem, 0x04, orig_gpfsel1)
                mem.close()
                os.close(fd)

        if cycle < continuous_cycles:
            print("    -> Đang tiếp tục đảo dò vòng kế tiếp (bạn có thể thử đảo dây / chỉnh nguồn ngay lúc này)...")
            time.sleep(1.0)

    print("\n    [HẾT VÒNG DÒ] Chưa thu được bản tin NMEA hợp lệ.")
    return False


def main():
    if GPIO_OK:
        setup_gpio()

    if len(sys.argv) > 1 and sys.argv[1] == "--gps":
        test_gps(continuous_cycles=3)
        return

    while True:
        print("\n" + "-" * 54)
        print("CHỌN MỤC CẦN KIỂM TRA:")
        print("  1. Test Cụm 4 Động cơ rung // (GPIO 17 / Pin 11)")
        print("  2. Test Còi Buzzer (GPIO 24 / Pin 18)")
        print("  3. Test Nút bấm SOS (GPIO 25 / Pin 22)")
        print("  4. Test Module GPS NEO-6M (Tự động đảo TX/RX tìm NMEA)")
        print("  5. Chạy toàn bộ bài test tự động (1 -> 4)")
        print("  0. Thoát chương trình")
        print("-" * 54)

        choice = input("Nhập lựa chọn của bạn (0-5): ").strip()

        if choice == '1':
            test_motor()
        elif choice == '2':
            test_buzzer()
        elif choice == '3':
            test_sos()
        elif choice == '4':
            test_gps(continuous_cycles=5)
        elif choice == '5':
            test_motor()
            time.sleep(0.5)
            test_buzzer()
            time.sleep(0.5)
            test_sos()
            time.sleep(0.5)
            test_gps(continuous_cycles=3)
        elif choice == '0':
            break
        else:
            print("Lựa chọn không hợp lệ!")

    if GPIO_OK:
        GPIO.cleanup()
        print("[OK] Đã dọn dẹp GPIO.")

if __name__ == '__main__':
    try:
        main()
    except KeyboardInterrupt:
        print("\nĐã hủy bởi người dùng.")
        if GPIO_OK:
            GPIO.cleanup()
