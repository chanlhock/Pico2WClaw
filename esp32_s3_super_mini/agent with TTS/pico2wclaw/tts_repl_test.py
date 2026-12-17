"""
Standalone REPL test for deepseek_tts.py.

Copy both deepseek_tts.py and this file to the ESP32-S3, then run this file
from Thonny or the serial REPL. It does not touch agent.py or Telegram.

Expected output: SANITIZE_PASS lines, then SPEAK_RESULT True for each voice,
then DONE PASS.
"""

import time

import config
from deepseek_tts import DeepSeekTTS, sanitize_text


def check(name, text, expected_empty=False):
    got = sanitize_text(text, 2000)
    print("SANITIZE", name, "=>", repr(got))
    if expected_empty:
        ok = got == ""
    else:
        ok = len(got) > 0 and all(ch not in got for ch in ["*", "`", "\U0001F600"])
    print("SANITIZE_PASS", name, ok)
    return ok


def connect_wifi():
    import network

    wlan = network.WLAN(network.STA_IF)
    wlan.active(True)
    wlan.config(pm=wlan.PM_NONE)
    if not wlan.isconnected():
        print("Connecting WiFi...")
        wlan.connect(config.WIFI_SSID, config.WIFI_PASSWORD)
        while not wlan.isconnected():
            time.sleep(0.2)
    print("WiFi IP:", wlan.ifconfig()[0])


def main():
    ok = True
    ok = check("markdown emoji link",
               "Hello! \U0001F600 **bold** and `code` https://example.com", False) and ok
    ok = check("chinese simplified", "你好。这是中文语音测试 \U0001F60A", False) and ok
    ok = check("table", "| A | B |\n|---|---|\n| 1 | 2 |", False) and ok
    ok = check("code fence", "Before\n```\nprint(1)\n```\nAfter", False) and ok
    ok = check("emoji only", "\U0001F600\U0001F389", True) and ok

    long_text = "This is a test. " * 400
    truncated = sanitize_text(long_text, 100)
    print("TRUNCATE_LEN", len(truncated), "<=100", len(truncated) <= 100)
    ok = ok and len(truncated) <= 100

    connect_wifi()
    tts = DeepSeekTTS()

    tests = [
        ("english", "Hello. This is a serial TTS test."),
        ("chinese simplified", "你好。这是中文语音测试。"),
        ("chinese traditional", "這是一個傳統中文測試。"),
        ("markdown", "Hello! \U0001F600 **bold** and `code` https://example.com"),
    ]
    for name, text in tests:
        print("SPEAK", name)
        result = tts.speak(text)
        print("SPEAK_RESULT", name, result)
        ok = ok and result
        time.sleep(0.3)

    tts.close()
    print("DONE", "PASS" if ok else "CHECK_FAILURES")


if __name__ == "__main__":
    main()