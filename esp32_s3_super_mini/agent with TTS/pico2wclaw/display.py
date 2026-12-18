#######################################################################################
# Python program for tiny MicroPython based Autonomous AI Agent in ESP32 S3 Super Mini
#
# Copyright (c) 2026 Bernard Chan
# chanlhock@gmail.com
#
# Date           Author          Notes
# 24/11/2026     Bernard Chan    Initial release
# 15/12/2026     Bernard Chan    Ported from RPi Pico 2 W to ESP32 S3 Super Mini
#
# Description: OLED + buzzer UI for the ESP32-S3 Super Mini.
#              OLED I2C is wired to GPIO8 (SDA) and GPIO9 (SCL), address 0x3C.
#              Integrates SSD1306 display and buzzer for status feedback.
#
# display.py is licensed under the GNU General Public License v3.0
# Permissions of this strong copyleft license are conditioned on making
# available complete source code of licensed works and modifications,
# which include larger works using a licensed work, under the same
# license. Copyright and license notices must be preserved. Contributors
# provide an express grant of patent rights.
#######################################################################################

import machine
import utime
import gc
import framebuf

# ---------------------------------------------------------------------------
# Hardware config (matches your existing ble.py wiring)
# ---------------------------------------------------------------------------
I2C_SDA = 8
I2C_SCL = 9
BUZZER_PIN = 10
OLED_WIDTH = 128
OLED_HEIGHT = 64

# ---------------------------------------------------------------------------
# Thread safety
# ---------------------------------------------------------------------------
# The Telegram worker thread and the main serial/cron thread can both touch the
# I2C bus. MicroPython I2C is not thread-safe, so serialize everything here.
try:
    import _thread
    _DISPLAY_LOCK = _thread.allocate_lock()
except Exception:
    class _DummyLock:
        def acquire(self):
            pass

        def release(self):
            pass

    _DISPLAY_LOCK = _DummyLock()

# ---------------------------------------------------------------------------
# Buzzer
# ---------------------------------------------------------------------------
_buzzer = None


def _init_buzzer():
    global _buzzer
    try:
        _buzzer = machine.PWM(machine.Pin(BUZZER_PIN))
        _buzzer.duty_u16(0)
    except Exception as e:
        print("[display] buzzer init failed:", e)
        _buzzer = None


def beep(freq=1000, duration=0.1):
    """Short single beep."""
    if _buzzer is None:
        return
    try:
        _buzzer.freq(freq)
        _buzzer.duty_u16(32768)
        utime.sleep(duration)
        _buzzer.duty_u16(0)
    except Exception:
        pass


def beep_success():
    """Ascending tone for success."""
    if _buzzer is None:
        return
    for f in (440, 660, 880):
        beep(f, 0.08)


def beep_error():
    """Descending tone for error."""
    if _buzzer is None:
        return
    for f in (880, 660, 440):
        beep(f, 0.1)


def beep_click():
    """Very short tick for UI feedback."""
    beep(2000, 0.03)


# ---------------------------------------------------------------------------
# Display
# ---------------------------------------------------------------------------
_oled = None
_i2c = None
_fail_count = 0
_disabled_until = 0


def _recover_i2c_bus():
    """Clock out a stuck I2C transaction and issue a STOP condition."""
    try:
        sda = machine.Pin(I2C_SDA, machine.Pin.IN, machine.Pin.PULL_UP)
        scl = machine.Pin(I2C_SCL, machine.Pin.OUT)
        for _ in range(9):
            scl.value(0)
            utime.sleep_us(5)
            scl.value(1)
            utime.sleep_us(5)
        sda = machine.Pin(I2C_SDA, machine.Pin.OUT)
        sda.value(0)
        utime.sleep_us(5)
        scl.value(1)
        utime.sleep_us(5)
        sda.value(1)
        utime.sleep_us(5)
    except Exception:
        pass


def _init_display_nolock():
    """Initialise the OLED. Caller must hold _DISPLAY_LOCK."""
    global _oled, _i2c
    try:
        _recover_i2c_bus()
        _i2c = machine.I2C(0, sda=machine.Pin(I2C_SDA), scl=machine.Pin(I2C_SCL), freq=100000)
        devices = _i2c.scan()
        addr = 0x3C if 0x3C in devices else (0x3D if 0x3D in devices else None)
        if addr is None:
            raise OSError("OLED not found on I2C bus: %s" % [hex(d) for d in devices])

        from ssd1306 import SSD1306_I2C

        _oled = SSD1306_I2C(OLED_WIDTH, OLED_HEIGHT, _i2c, addr=addr)
        _oled.fill(0)
        _oled.text("Pico2WClaw ESP32", 0, 0)
        _oled.show()
        return True
    except Exception as e:
        print("[display] OLED init failed:", e)
        _oled = None
        return False


def _init_display():
    """Thread-safe wrapper around _init_display_nolock()."""
    _DISPLAY_LOCK.acquire()
    try:
        return _init_display_nolock()
    finally:
        _DISPLAY_LOCK.release()


def _disable_display_nolock():
    global _oled
    _oled = None


# ---------------------------------------------------------------------------
# Display state (8 lines total: 4 top + 4 bottom)
# ---------------------------------------------------------------------------
_top_lines = ["", "", "", ""]
_bottom_lines = ["", "", "", ""]


def _render():
    """Render both regions. Retries/reinits OLED instead of crashing."""
    global _oled, _fail_count, _disabled_until
    _DISPLAY_LOCK.acquire()
    try:
        now = utime.ticks_ms()
        if _oled is None and utime.ticks_diff(now, _disabled_until) < 0:
            return

        if _oled is None:
            if not _init_display_nolock():
                _fail_count += 1
                if _fail_count >= 3:
                    _disabled_until = utime.ticks_ms() + 30000
                return

        for attempt in range(3):
            try:
                _oled.fill(0)
                y = 0
                for text in (_top_lines + _bottom_lines):
                    if text:
                        _oled.text(str(text)[:21], 0, y)
                    y += 8
                _oled.show()
                _fail_count = 0
                return
            except Exception as e:
                print("[display] render failed:", e)
                print("Recovering through attempt #:", attempt + 1)
                print("> ", end="")  # display back the prompt at serial cli
                _fail_count += 1
                if _fail_count >= 3:
                    _disable_display_nolock()
                    _disabled_until = utime.ticks_ms() + 30000
                    return
                if attempt < 2:
                    utime.sleep_ms(100)
                    _init_display_nolock()
    finally:
        _DISPLAY_LOCK.release()


def clear():
    _DISPLAY_LOCK.acquire()
    try:
        if _oled is None:
            return
        try:
            _oled.fill(0)
            _oled.show()
        except Exception as e:
            print("[display] clear failed:", e)
            _disable_display_nolock()
    finally:
        _DISPLAY_LOCK.release()


def show_text(line1="", line2="", line3="", line4=""):
    """Update the persistent top 4 lines and don't clear the bottom region."""
    global _top_lines, _bottom_lines
    _top_lines = [str(line1), str(line2), str(line3), str(line4)]
    #_bottom_lines = ["", "", "", ""]
    _render()


def show_bottom(line1="", line2="", line3="", line4=""):
    """Update only the transient bottom 4 lines."""
    global _bottom_lines
    _bottom_lines = [str(line1), str(line2), str(line3), str(line4)]
    _render()


def clear_bottom():
    """Clear the transient bottom 4 lines and restore the top region."""
    global _bottom_lines
    _bottom_lines = ["", "", "", ""]
    _render()


def show_status(state, detail=""):
    """Top line = title, bottom = state+detail (top region only)."""
    show_text("Pico2WClaw ESP32", state[:16], detail[:16], "")


def show_message(title, body):
    """Show a 2-line message and beep (top region)."""
    show_text(title[:21], body[:21], "", "")
    beep_click()


# ---------------------------------------------------------------------------
# Boot splash
# ---------------------------------------------------------------------------
_SPLASH_FRAMES = [
    "Pico2WClaw",
    " Booting",
    "  Booting.",
    "   Booting..",
    "    Booting...",
]

def boot_splash():
    _init_buzzer()
    display_ok = _init_display()
    if display_ok:
        gc.collect()
        # Display the Raspberry Pi logo on start-up
        LOGO = bytearray(b"\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00|?\x00\x01\x86@\x80\x01\x01\x80\x80\x01\x11\x88\x80\x01\x05\xa0\x80\x00\x83\xc1\x00\x00C\xe3\x00\x00~\xfc\x00\x00L'\x00\x00\x9c\x11\x00\x00\xbf\xfd\x00\x00\xe1\x87\x00\x01\xc1\x83\x80\x02A\x82@\x02A\x82@\x02\xc1\xc2@\x02\xf6>\xc0\x01\xfc=\x80\x01\x18\x18\x80\x01\x88\x10\x80\x00\x8c!\x00\x00\x87\xf1\x00\x00\x7f\xf6\x00\x008\x1c\x00\x00\x0c \x00\x00\x03\xc0\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00")
        fb = framebuf.FrameBuffer(LOGO, 32, 32, framebuf.MONO_HLSB)
        _oled.text("Booting", 8, 56)
        for i in range(-64, 128, 5):
            _oled.blit(fb, i, 16)
            if i < -32:
                _oled.text(".", 64, 56)
            if i >= -32 and i < 0:
                _oled.text(".", 72, 56)
            if i >= 0 and i < 32:
                _oled.text(".", 80, 56)
            if i >= 32 and i < 64:
                _oled.text(".", 88, 56)
            if i >= 64:
                _oled.text(".", 96, 56)
            _oled.show()
        fb = framebuf.FrameBuffer(LOGO, 32, 32, framebuf.MONO_HLSB)
        _oled.fill(0)

        # Blit the image from the framebuffer to the oled display
        _oled.blit(fb, 96, 8)
        beep(500, 0.05)
        gc.collect()
        
    else:
        beep_error()


# ---------------------------------------------------------------------------
# Agent UI helpers
# ---------------------------------------------------------------------------
_STATUS_LINES = {
    "ready": ("Ready", "awaiting input"),
    "thinking": ("Thinking", "calling LLM..."),
    "tool": ("Tool", "executing..."),
    "error": ("Error", "check serial"),
    "wifi_ok": ("WiFi", "connected"),
    "wifi_fail": ("WiFi", "FAILED"),
    "llm_ok": ("LLM", "response OK"),
    "llm_fail": ("LLM", "FAILED"),
}


def set_status(key, beep_type=None):
    line1, line2 = _STATUS_LINES.get(key, (key, ""))
    show_status(line1, line2)
    if beep_type == "success":
        beep_success()
    elif beep_type == "error":
        beep_error()
    elif beep_type == "click":
        beep_click()


def show_message(title, body):
    """Show a 2-line message and beep."""
    show_text(title[:21], body[:21])
    beep_click()


def deinit(self_only=False):
    """Tear down peripherals."""
    global _oled, _buzzer
    if _buzzer is not None:
        try:
            _buzzer.duty_u16(0)
            if self_only:
                _buzzer.deinit()
        except Exception:
            pass
    if not self_only:
        _oled = None
        _buzzer = None
