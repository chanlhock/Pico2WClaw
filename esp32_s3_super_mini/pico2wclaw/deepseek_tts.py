#######################################################################################
# Python program for tiny MicroPython based Autonomous AI Agent in ESP32 S3 Super Mini
#
# Copyright (c) 2026 Bernard Chan
# chanlhock@gmail.com
#
# Date           Author          Notes
# 24/11/2026     Bernard Chan    Initial release
# 15/12/2026     Bernard Chan    Ported from RPi Pico 2 W to ESP32 S3 Super Mini
# 17/12/2026     Bernard Chan    Implemented Deekseek TTS for agent's LLM response
#
# Description: Cloud text-to-speech helper for Pico2WClaw on ESP32-S3.
#              This module is intentionally independent of agent.py so it can be
#              tested on its own.
#              It calls DeepSeek's /v1/tools/tts endpoint, receives 24 kHz 16-bit
#              mono PCM, and writes it directly to the MAX98357A on GPIO 5/6/7.
#
#              It has no Telegram or cron logic; `agent.py` decides when to call it,
#              for serial CLI and Telegram LLM replies.
#
# deepseek_tts.py is licensed under the GNU General Public License v3.0
# Permissions of this strong copyleft license are conditioned on making
# available complete source code of licensed works and modifications,
# which include larger works using a licensed work, under the same
# license. Copyright and license notices must be preserved. Contributors
# provide an express grant of patent rights.
#######################################################################################

import json
import socket
import ssl
from config import TTS_VOICE

try:
    from machine import I2S, Pin
except ImportError:
    # Allows host-side syntax/logic tests without an ESP32 build.
    I2S = None
    Pin = None


HOST = "api.deepseek.com"
PORT = 443
PATH = "/v1/tools/tts"
SAMPLE_RATE = 24000
CHUNK_SIZE = 1024
DEFAULT_VOICE = TTS_VOICE 	#"stella"
DEFAULT_MAX_CHARS = 2000


# Broad emoji/pictograph ranges. This intentionally removes symbols rather
# than trying to interpret them. CJK punctuation and CJK ideographs are NOT in
# these ranges, so Chinese text survives.
_EMOJI_RANGES = (
    (0x1F000, 0x1F0FF),
    (0x1F100, 0x1F1FF),
    (0x1F200, 0x1F2FF),
    (0x1F300, 0x1F5FF),
    (0x1F600, 0x1F64F),
    (0x1F680, 0x1F6FF),
    (0x1F700, 0x1F77F),
    (0x1F780, 0x1F7FF),
    (0x1F800, 0x1F8FF),
    (0x1F900, 0x1F9FF),
    (0x1FA00, 0x1FAFF),
    (0x2600, 0x27BF),
    (0x2B00, 0x2BFF),
    (0x2190, 0x21FF),
    (0x2300, 0x23FF),
    (0x25A0, 0x25FF),
    (0x2900, 0x297F),
)

_INVISIBLE = {
    0x00AD,
    0x200B,
    0x200C,
    0x200D,
    0x2060,
    0xFEFF,
    0xFE0E,
    0xFE0F,
}

_TAG_START = 0xE0020
_TAG_END = 0xE007F


def _is_emoji(ch):
    o = ord(ch)
    for start, end in _EMOJI_RANGES:
        if start <= o <= end:
            return True
    return False


def _strip_emoji_and_invisibles(text):
    out = []
    for ch in text:
        o = ord(ch)
        if o in _INVISIBLE:
            continue
        if _TAG_START <= o <= _TAG_END:
            continue
        if _is_emoji(ch):
            continue
        out.append(ch)
    return "".join(out)


def _replace_links(line):
    """Replace Markdown images/links with their visible text."""
    out = []
    i = 0
    n = len(line)
    while i < n:
        # Image: ![alt](url)
        if line[i] == "!" and i + 1 < n and line[i + 1] == "[":
            j = line.find("]", i + 2)
            if j != -1 and j + 1 < n and line[j + 1] == "(":
                k = line.find(")", j + 2)
                if k != -1:
                    alt = line[i + 2:j].strip()
                    if alt:
                        out.append(alt)
                    i = k + 1
                    continue
        # Link: [text](url)
        if line[i] == "[":
            j = line.find("]", i + 1)
            if j != -1 and j + 1 < n and line[j + 1] == "(":
                k = line.find(")", j + 2)
                if k != -1:
                    text = line[i + 1:j].strip()
                    if text:
                        out.append(text)
                    i = k + 1
                    continue
        out.append(line[i])
        i += 1
    return "".join(out)


def _remove_inline_code(line):
    # Keep the code text but remove the backticks; TTS reads the identifier.
    return line.replace("`", "")


def _remove_html_tags(line):
    out = []
    i = 0
    n = len(line)
    in_tag = False
    while i < n:
        ch = line[i]
        if ch == "<":
            nxt = line[i + 1] if i + 1 < n else ""
            if nxt and (nxt.isalpha() or nxt in "/!?"):
                in_tag = True
                i += 1
                continue
        if in_tag:
            if ch == ">":
                in_tag = False
            i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _remove_urls(line):
    out = []
    i = 0
    n = len(line)
    while i < n:
        low = line[i:i + 8].lower()
        if low.startswith("http://") or low.startswith("https://"):
            j = i
            while j < n and not line[j].isspace():
                j += 1
            i = j
            continue
        if line[i:i + 4].lower() == "www.":
            j = i
            while j < n and not line[j].isspace():
                j += 1
            i = j
            continue
        out.append(line[i])
        i += 1
    return "".join(out)


def _strip_md_markers(line):
    line = line.replace("->", " to ").replace("=>", " to ")
    line = line.replace("**", "").replace("__", "").replace("~~", "")
    line = line.replace("*", "").replace("~", "").replace("_", " ")
    line = line.replace("#", " ")
    line = line.replace(">", " ")
    line = line.replace("\\", " ")
    return line


def _sanitize_markdown(text):
    out_lines = []
    in_code = False
    for raw_line in text.split("\n"):
        line = raw_line

        if line.lstrip().startswith("```"):
            in_code = not in_code
            continue
        if in_code:
            continue

        stripped = line.lstrip()
        if stripped.startswith("#"):
            hashes = 0
            while hashes < len(stripped) and stripped[hashes] == "#":
                hashes += 1
            if hashes <= 6 and (hashes == len(stripped) or stripped[hashes] in " \t"):
                line = line[hashes:].lstrip()

        line = _replace_links(line)
        line = _remove_inline_code(line)
        line = _remove_html_tags(line)
        line = _remove_urls(line)

        line = line.strip()
        if line.startswith("|") or line.endswith("|"):
            line = line.strip("|")

        compact = line.strip()
        if compact and set(compact) <= set("|-: "):
            out_lines.append("")
            continue

        if "|" in line:
            line = line.replace("|", ", ")

        line = _strip_md_markers(line)
        out_lines.append(line)

    return "\n".join(out_lines)


_SYMBOL_MAP = (
    ("&", " and "),
    ("%", " percent "),
    ("$", " dollars "),
    ("\u20ac", " euros "),
    ("\u00a3", " pounds "),
    ("+", " plus "),
    ("=", " equals "),
    ("\u00d7", " times "),
    ("\u00f7", " divided by "),
    ("\u00b0", " degrees "),
    ("\u03a9", " ohms "),
    ("\u00b1", " plus or minus "),
    ("\u2248", " approximately "),
    ("\u2260", " not equal to "),
    ("\u2264", " less than or equal to "),
    ("\u2265", " greater than or equal to "),
    ("\u00b5", " micro "),
    ("\u2022", " "),
    ("\u2026", " ... "),
)


def _replace_symbols(text):
    for old, new in _SYMBOL_MAP:
        text = text.replace(old, new)
    return text


def _normalize_punctuation(text):
    replacements = (
        ("\u201c", '"'),
        ("\u201d", '"'),
        ("\u2018", "'"),
        ("\u2019", "'"),
        ("\u2013", " "),
        ("\u2014", " "),
    )
    for old, new in replacements:
        text = text.replace(old, new)
    return text


def _collapse_whitespace(text):
    out = []
    prev_space = False
    for ch in text:
        if ch in "\r\n\t":
            ch = " "
        if ch == " ":
            if prev_space:
                continue
            prev_space = True
        else:
            prev_space = False
        out.append(ch)
    return "".join(out).strip()


def _truncate_text(text, max_chars):
    if max_chars <= 0:
        return ""
    if len(text) <= max_chars:
        return text
    cut = text[:max_chars]
    for i in range(len(cut) - 1, max(0, max_chars - 120), -1):
        if cut[i] in ".!?。！？":
            return cut[:i + 1].strip()
    return cut.rsplit(" ", 1)[0].strip()


def sanitize_text(text, max_chars=DEFAULT_MAX_CHARS):
    """Return text that is safe to send to DeepSeek TTS."""
    if text is None:
        return ""
    text = str(text)
    text = _strip_emoji_and_invisibles(text)
    text = _sanitize_markdown(text)
    text = _replace_symbols(text)
    text = _normalize_punctuation(text)
    text = _collapse_whitespace(text)
    text = _truncate_text(text, max_chars)
    text = text.replace("[", " ").replace("]", " ").replace("`", " ")
    text = _collapse_whitespace(text)
    return text.strip()


def _create_i2s():
    if I2S is None or Pin is None:
        raise RuntimeError("I2S hardware is not available")
    return I2S(
        0,
        sck=Pin(5),
        ws=Pin(6),
        sd=Pin(7),
        mode=I2S.TX,
        bits=16,
        format=I2S.MONO,
        rate=SAMPLE_RATE,
        # 64 KB = ~1.37 s of 24 kHz/16-bit mono audio. The Chinese test
        # contains a ~540 ms mid-sentence pause; 4 KB (~85 ms) underruns and
        # makes the MAX98357A emit noise while the buffer drains.
        ibuf=65536,
    )


class DeepSeekTTS:
    def __init__(self, api_key=None, voice_id=None, i2s=None,
                 max_chars=DEFAULT_MAX_CHARS, timeout=30):
        cfg = None
        if api_key is None:
            try:
                import config
                cfg = config
            except ImportError:
                cfg = None
            api_key = getattr(cfg, "LLM_API_KEY", None) if cfg else None
        if not api_key:
            raise ValueError("DeepSeek TTS API key is not set")

        self.api_key = api_key
        self.voice_id = voice_id or DEFAULT_VOICE
        self.max_chars = max_chars
        self.timeout = timeout
        self.sock = None
        self.addr = None
        self._owns_i2s = i2s is None

        if i2s is not None:
            self.i2s = i2s
        else:
            self.i2s = _create_i2s()

        self._rx = bytearray(CHUNK_SIZE)
        self._rx_mv = memoryview(self._rx)
        self._audio_started = False

    def _connect(self):
        if self.addr is None:
            self.addr = socket.getaddrinfo(HOST, PORT)[0][-1]
        raw_sock = socket.socket()
        raw_sock.settimeout(self.timeout)
        raw_sock.connect(self.addr)
        self.sock = ssl.wrap_socket(raw_sock, server_hostname=HOST)

    def _close_http(self):
        """Close only the HTTP socket; the I2S output stays usable."""
        if self.sock is not None:
            try:
                self.sock.close()
            except Exception:
                pass
            self.sock = None

    def _build_request(self, text):
        body = {
            "text": text,
            "voice_id": self.voice_id,
            "format": "pcm",
        }
        body_bytes = json.dumps(body).encode("utf-8")
        headers = (
            "POST " + PATH + " HTTP/1.1\r\n"
            "Host: " + HOST + "\r\n"
            "Authorization: Bearer " + self.api_key + "\r\n"
            "Content-Type: application/json\r\n"
            "Accept: audio/pcm\r\n"
            "Accept-Encoding: identity\r\n"
            "Content-Length: " + str(len(body_bytes)) + "\r\n"
            "Connection: keep-alive\r\n"
            "\r\n"
        )
        return headers.encode("utf-8") + body_bytes

    def _pipe_bytes(self, remaining, sink=None):
        while remaining > 0:
            to_read = CHUNK_SIZE if remaining >= CHUNK_SIZE else remaining
            n = self.sock.readinto(self._rx_mv[:to_read])
            if not n:
                print("TTS: stream ended early")
                return False
            if sink is None:
                if not self._audio_started:
                    self._audio_started = True
                self.i2s.write(self._rx_mv[:n])
            else:
                sink.extend(self._rx_mv[:n])
            remaining -= n
        return True

    def _read_chunked(self, sink=None):
        while True:
            size_line = self.sock.readline()
            if not size_line:
                print("TTS: chunked stream ended early")
                self._close_http()
                return False
            size_line = size_line.strip()
            if not size_line:
                continue
            size_part = size_line.split(b";", 1)[0]
            try:
                chunk_len = int(size_part, 16)
            except ValueError:
                print("TTS: bad chunk size")
                self._close_http()
                return False
            if chunk_len == 0:
                while True:
                    trailer = self.sock.readline()
                    if not trailer or trailer == b"\r\n":
                        break
                return True
            if not self._pipe_bytes(chunk_len, sink):
                print("TTS: chunked stream failed")
                self._close_http()
                return False

    def _read_and_play(self, sink=None):
        status_line = self.sock.readline()
        if not status_line:
            print("TTS: connection closed before response")
            self._close_http()
            return False
        parts = status_line.split()
        if len(parts) < 2:
            print("TTS: malformed status line", repr(status_line[:80]))
            self._close_http()
            return False
        try:
            status = int(parts[1])
        except ValueError:
            print("TTS: non-numeric status line", repr(status_line[:80]))
            self._close_http()
            return False
        if status != 200:
            print("TTS: HTTP", status)
            self._close_http()
            return False

        is_chunked = False
        content_length = -1
        content_type = b""

        while True:
            line = self.sock.readline()
            if not line or line == b"\r\n":
                break
            lower = line.lower()
            if b"transfer-encoding:" in lower and b"chunked" in lower:
                is_chunked = True
            elif b"content-length:" in lower:
                try:
                    content_length = int(line.split(b":", 1)[1].strip())
                except ValueError:
                    content_length = -1
            elif b"content-type:" in lower:
                content_type = line.split(b":", 1)[1].strip().lower()

        if b"audio/pcm" not in content_type:
            print("TTS: unexpected content-type", content_type[:80])
            self._close_http()
            return False

        if is_chunked:
            return self._read_chunked(sink)
        if content_length > 0:
            if not self._pipe_bytes(content_length, sink):
                print("TTS: stream ended early")
                self._close_http()
                return False
            return True
        else:
            print("TTS: no content length or chunking")
            self._close_http()
            return False

    def speak(self, text):
        safe = sanitize_text(text, self.max_chars)
        if not safe:
            print("TTS: nothing to speak after sanitising")
            return False

        #print("TTS:", len(safe), "chars")
        if self.i2s is None and self._owns_i2s:
            self.i2s = _create_i2s()
        try:
            if self.sock is None:
                self._connect()

            request = self._build_request(safe)
            try:
                self.sock.write(request)
            except OSError:
                self._close_http()
                self._connect()
                self.sock.write(request)

            self._audio_started = False
            if not self._read_and_play():
                if self._audio_started:
                    print("TTS: audio started before playback failure; not retrying")
                    self._close_http()
                    return False
                print("TTS: playback failed before audio; retrying once with a fresh connection")
                self._close_http()
                self._connect()
                try:
                    self.sock.write(request)
                except OSError:
                    print("TTS: retry send failed")
                    self._close_http()
                    return False
                if not self._read_and_play():
                    print("TTS: playback failed after retry")
                    return False
                print("TTS: retry succeeded")
                return True
            self._close_http()
            return True
        except Exception as e:
            print("TTS error:", e)
            self.close()
            return False

    def fetch_pcm(self, text):
        """Download a full TTS response and return PCM bytes (no playback).

        Used by tts_buffer_test.py to separate streaming/GC problems from
        I2S/hardware problems.
        """
        safe = sanitize_text(text, self.max_chars)
        if not safe:
            print("TTS: nothing to speak after sanitising")
            return b""
        print("TTS:", len(safe), "chars")
        if self.sock is None:
            self._connect()
        request = self._build_request(safe)
        try:
            self.sock.write(request)
        except OSError:
            self.close()
            self._connect()
            self.sock.write(request)
        buf = bytearray()
        if not self._read_and_play(sink=buf):
            print("TTS: fetch failed")
            return b""
        return bytes(buf)

    def play_pcm(self, pcm):
        """Play raw 24 kHz/16-bit mono PCM already stored in memory."""
        if not pcm:
            return False
        if self.i2s is None and self._owns_i2s:
            self.i2s = _create_i2s()
        if self.i2s is None:
            print("TTS: no I2S output")
            return False
        mv = memoryview(pcm)
        for i in range(0, len(pcm), CHUNK_SIZE):
            self.i2s.write(mv[i:i + CHUNK_SIZE])
        return True

    def close(self):
        if self.sock is not None:
            try:
                self.sock.close()
            except Exception:
                pass
            self.sock = None
        if self._owns_i2s and self.i2s is not None:
            try:
                self.i2s.deinit()
            except Exception:
                pass
            self.i2s = None