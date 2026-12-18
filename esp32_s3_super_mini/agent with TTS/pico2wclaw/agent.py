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
# Description: Core agent loop for Pico2WClaw.
#              Implements a simplified OpenClaw-style agent:
#                    prompt → LLM → tools → answer.
#
# agent.py is licensed under the GNU General Public License v3.0
# Permissions of this strong copyleft license are conditioned on making
# available complete source code of licensed works and modifications,
# which include larger works using a licensed work, under the same
# license. Copyright and license notices must be preserved. Contributors
# provide an express grant of patent rights.
#######################################################################################

import json
import sys
import time
from machine import Pin, freq
import os
import machine

import config
from pico_memory import Memory
from tools import get_tool_defs, call_tool
from display import set_status, show_message, beep_success, beep_error
import gc

class Agent:
    def __init__(self):
        self.memory = Memory()
        self.history = []  # in-memory conversation history
        self.running = False
        self._telegram_offset = 0
        # Persist offset across reboots so stale updates (e.g. /exit) are
        # not re-processed after a restart.
        try:
            with open("/telegram_offset.txt", "r") as f:
                self._telegram_offset = int(f.read().strip() or 0)
        except Exception:
            self._telegram_offset = 0
        self._telegram_due = False
        self._prompt_printed = True  # shared with telegram_loop for prompt restore
        self._skill_instrs = []
        self._skill_namespaces = {}
        self._using_fallback = False
        # Shutdown coordination (used by /exit)
        self._telegram_running = True
        self._telegram_alive = False
        self._tg_timer = None
        try:
            from skills_loader import load_skills, get_skill_namespaces
            _extra_tools, self._skill_instrs = load_skills()
            if _extra_tools:
                from tools import merge_skill_tools
                merge_skill_tools(_extra_tools)
            self._skill_namespaces = get_skill_namespaces()
        except Exception as e:
            print("[skills] init failed:", e)

        # Cron scheduler (interval-based monitoring -> Telegram)
        self.cron = None
        self._cron_last_tick = time.ticks_ms()
        try:
            from pico_cron import CronStore, set_store
            self.cron = CronStore(self)
            set_store(self.cron)
        except Exception as e:
            print("[cron] init failed:", e)

        # WiFi recovery state (non-blocking reconnect in main loop)
        self._wifi_state = "unknown"  # unknown / connected / connecting / cooldown
        self._wifi_connect_started_ms = 0
        self._wifi_cooldown_until_ms = 0
        self._wifi_down_since_ms = 0

        # Serial CLI and Telegram TTS (best-effort; text is always sent/printed)
        self.tts_enabled = getattr(config, "TTS_ENABLED", True)
        self._tts = None          # lazy DeepSeekTTS instance
        self._tts_failed = False
        try:
            import _thread
            self._tts_lock = _thread.allocate_lock()
        except Exception:
            self._tts_lock = None

    # ------------------------------------------------------------------
    # WiFi recovery (non-blocking)
    # ------------------------------------------------------------------
    def _wlan(self):
        try:
            import network
            return network.WLAN(network.STA_IF)
        except Exception:
            return None

    def wifi_connected(self):
        wlan = self._wlan()
        try:
            return bool(wlan is not None and wlan.isconnected())
        except Exception:
            return False

    def ensure_wifi(self):
        """Non-blocking WiFi health check / reconnect. Returns True if connected."""
        if not getattr(config, "WIFI_RECONNECT_ENABLED", True):
            return self.wifi_connected()
        wlan = self._wlan()
        if wlan is None:
            return False
        now = time.ticks_ms()
        try:
            if wlan.isconnected():
                if self._wifi_state not in ("connected", "unknown"):
                    print("[wifi] reconnected:", wlan.ifconfig())
                    self._prompt_printed = False
                    try:
                        set_status("wifi_ok", beep_type="success")
                    except Exception:
                        pass
                self._wifi_state = "connected"
                self._wifi_down_since_ms = 0
                return True
        except Exception:
            pass

        # Track how long WiFi has been down
        if self._wifi_down_since_ms == 0:
            self._wifi_down_since_ms = now

        # Cooldown between attempts
        if self._wifi_state == "cooldown":
            if time.ticks_diff(now, self._wifi_cooldown_until_ms) < 0:
                return False
            self._wifi_state = "idle"

        # If already connecting, poll status without re-calling connect()
        if self._wifi_state == "connecting":
            try:
                # Give up if attempt has taken too long
                if time.ticks_diff(now, self._wifi_connect_started_ms) > 8000:
                    print("[wifi] connect attempt timed out")
                    self._prompt_printed = False
                    self._wifi_state = "cooldown"
                    self._wifi_cooldown_until_ms = now + getattr(config, "WIFI_RECONNECT_COOLDOWN_MS", 10000)
                    return False
            except Exception:
                pass
            return False

        # Start a new connection attempt
        try:
            try:
                wlan.active(True)
            except Exception:
                pass
            wlan.connect(config.WIFI_SSID, config.WIFI_PASSWORD)
            self._wifi_state = "connecting"
            self._wifi_connect_started_ms = now
            print("[wifi] reconnecting...")
            self._prompt_printed = False
            try:
                set_status("wifi_fail", beep_type="error")
            except Exception:
                pass
        except Exception as e:
            print("[wifi] reconnect error:", e)
            self._wifi_state = "cooldown"
            self._wifi_cooldown_until_ms = now + getattr(config, "WIFI_RECONNECT_COOLDOWN_MS", 10000)
        return False

    def wifi_maybe_soft_reset(self):
        threshold = getattr(config, "WIFI_AUTO_SOFT_RESET_MS", 0) or 0
        if threshold <= 0 or self._wifi_down_since_ms == 0:
            return
        now = time.ticks_ms()
        if time.ticks_diff(now, self._wifi_down_since_ms) >= threshold:
            print("[wifi] down too long; soft resetting")
            try:
                import machine
                machine.soft_reset()
            except Exception:
                pass

    # ------------------------------------------------------------------
    # LLM API client (OpenAI-compatible)
    # ------------------------------------------------------------------
    def _sanitize_text(self, value):
        """Remove/replace Unicode code points that break JSON/UTF-8 payloads."""
        if not isinstance(value, str):
            return value
        out = []
        for ch in value:
            cp = ord(ch)
            if 0xD800 <= cp <= 0xDFFF:          # lone surrogates
                out.append("\ufffd")
            elif cp > 0x10FFFF:                  # invalid code points
                out.append("\ufffd")
            else:
                out.append(ch)
        return "".join(out)

    def _call_llm(self, messages, tools=None, stream=False, base_url=None, api_key=None, model=None):
        import urequests

        if not self.ensure_wifi():
            return {"choices": [{"message": {"content": "Error: WiFi is disconnected; cannot reach LLM."}}]}
        base_url = (base_url or getattr(config, "LLM_BASE_URL", "")).rstrip("/")
        api_key = api_key if api_key is not None else getattr(config, "LLM_API_KEY", "")
        model = model or getattr(config, "LLM_MODEL", "")
        url = base_url + "/chat/completions"
        headers = {
            "Content-Type": "application/json",
            "Authorization": "Bearer " + api_key,
        }
        # Sanitize message text so invalid Unicode cannot break the JSON request
        clean_messages = []
        for m in (messages or []):
            nm = dict(m) if isinstance(m, dict) else m
            if isinstance(nm, dict) and isinstance(nm.get("content"), str):
                nm["content"] = self._sanitize_text(nm["content"])
            clean_messages.append(nm)

        payload = {
            "model": model,
            "messages": clean_messages,
            "max_tokens": config.MAX_RESPONSE_TOKENS,
            "temperature": 0.7,
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"

        print("[agent] LLM request ->", url)
        try:
            resp = urequests.post(url, headers=headers, json=payload, timeout=30)
            try:
                data = resp.json()
            except Exception:
                data = {"choices": [{"message": {"content": f"LLM error: HTTP {resp.status_code} — {resp.text[:200]}"}}]}
            resp.close()
            return data
        except Exception as e:
            print("[agent] LLM error:", e)
            if "YOUR_API_KEY" in config.LLM_API_KEY:
                return {"choices": [{"message": {"content": "Error: LLM_API_KEY is not set in config.py. Edit config.py and add your real API key."}}]}
            return None

    # ------------------------------------------------------------------
    # Memory-augmented context builder
    # ------------------------------------------------------------------
    def _build_messages(self, user_message):
        # 1. System prompt
        skill_block = ""
        if self._skill_instrs:
            skill_block = "\n\n[Loaded skills]\n" + "\n".join(self._skill_instrs)
        system = {
            "role": "system",
            "content": config.SYSTEM_PROMPT
            + "\n\nAvailable tools: "
            + ", ".join(get_tool_defs()[t]["function"]["name"] for t in range(len(get_tool_defs())))
            + skill_block
            + "\nUse tools when the user asks to interact with hardware, sensors, or code.",
        }

        # 2. Memory snippets
        snippets = self.memory.search(
            user_message,
            max_results=config.MEMORY_MAX_SNIPPETS,
            max_chars=config.MEMORY_MAX_CHARS,
        )
        memory_block = ""
        if snippets:
            memory_block = "\n\n[Relevant memory]\n" + "\n".join(snippets)

        # 3. Recent history
        recent = self.history[-10:] if len(self.history) > 10 else self.history[:]

        messages = [system]
        for turn in recent:
            messages.append(turn)
        messages.append(
            {"role": "user", "content": user_message + memory_block}
        )
        return messages

    def _provider_name(self):
        url = (getattr(config, "LLM_BASE_URL", "") or "").lower()
        if "deepseek" in url:
            return "DeepSeek"
        if "api.openai.com" in url:
            return "OpenAI"
        if "generativelanguage.googleapis.com" in url:
            return "Google Gemini"
        if "groq.com" in url:
            return "Groq"
        if "openrouter.ai" in url:
            return "OpenRouter"
        if "together" in url:
            return "Together AI"
        if "11434" in url or "localhost" in url or "127.0.0.1" in url:
            return "Ollama (local)"
        # Fallback: host only
        try:
            host = url.split("//", 1)[-1].split("/", 1)[0]
        except Exception:
            host = url
        return "OpenAI-compatible ({0})".format(host or "unknown")

    def _llm_info(self):
        active = "Gemini fallback" if getattr(self, "_using_fallback", False) else "DeepSeek primary"
        return (
            "Provider: {0}\nModel: {1}\nEndpoint: {2}\nActive: {3}".format(
                self._provider_name(),
                getattr(config, "LLM_MODEL", "?"),
                getattr(config, "LLM_BASE_URL", "?"),
                active,
            )
        )
    def _call_llm_with_fallback(self, messages, tools=None, stream=False):
        primary_ok = False
        try:
            data = self._call_llm(messages, tools=tools, stream=stream)
            if data and "choices" in data and data.get("choices"):
                primary_ok = True
                self._using_fallback = False
                return data
        except Exception as e:
            print("[llm] DeepSeek request failed:", e)

        if not primary_ok and getattr(config, "LLM_FALLBACK_ENABLED", False):
            print("[llm] DeepSeek unavailable -> using Gemini fallback")
            self._using_fallback = True
            try:
                return self._call_llm(
                    messages,
                    tools=tools,
                    stream=stream,
                    base_url=getattr(config, "LLM_FALLBACK_BASE_URL", ""),
                    api_key=getattr(config, "LLM_FALLBACK_API_KEY", ""),
                    model=getattr(config, "LLM_FALLBACK_MODEL", ""),
                )
            except Exception as e:
                print("[llm] Gemini fallback failed:", e)
                self._using_fallback = False
                return {"choices": [{"message": {"content": "Error: both primary and fallback LLMs are unavailable."}}]}
        self._using_fallback = False
        return data if data is not None else {"choices": [{"message": {"content": "Error: LLM returned no response."}}]}

    # ------------------------------------------------------------------
    # Single agent turn (handles recursive tool calling)
    # ------------------------------------------------------------------
    def run_turn(self, user_message, source="serial"):
        print(f"[agent] turn from {source}: {user_message[:60]}...")
        self.memory.add("user", user_message)
        self.history.append({"role": "user", "content": user_message})
        set_status("thinking")

        tools = get_tool_defs()
        messages = self._build_messages(user_message)

        rounds = 0
        final_answer = ""

        while rounds < config.TOOL_CALL_MAX_ROUNDS:
            rounds += 1
            data = self._call_llm_with_fallback(messages, tools=tools)
            if not data or "choices" not in data:
                final_answer = "Error: no response from LLM."
                set_status("llm_fail", beep_type="error")
                break

            choice = data["choices"][0]
            msg = choice.get("message", {})
            role = msg.get("role", "assistant")
            content = msg.get("content") or ""
            tool_calls = msg.get("tool_calls") or []

            # Record assistant message
            assistant_msg = {"role": role, "content": content}
            if tool_calls:
                assistant_msg["tool_calls"] = tool_calls
            messages.append(assistant_msg)

            if not tool_calls:
                # Final answer
                final_answer = content or "(no content)"
                # If the model returned nothing, retry once before giving up
                if not content and rounds == 1:
                    messages.append({"role": "user", "content": "(Please provide a concise answer.)"})
                    continue
                beep_success()
                set_status("llm_ok")
                break

            # Execute each tool call
            for tc in tool_calls:
                fn = tc.get("function", {})
                name = fn.get("name", "")
                args_raw = fn.get("arguments", "{}")
                try:
                    args = json.loads(args_raw)
                except Exception:
                    args = {}

                set_status("tool")
                print(f"[agent] tool call: {name}({args})")
                result = call_tool(name, args)
                print(f"[agent] tool result: {result[:80]}...")

                tool_msg = {
                    "role": "tool",
                    "tool_call_id": tc.get("id", ""),
                    "content": result,
                }
                messages.append(tool_msg)

        # If the model kept emitting tool calls, ask once more with tools
        # disabled so the results can be turned into a final answer.
        if final_answer in ("", "(no content)"):
            print("[agent] tool rounds exhausted; synthesizing final answer without tools")
            messages.append({
                "role": "user",
                "content": "Do not call any tools. Use the tool results above and give the final answer now.",
            })
            data = self._call_llm_with_fallback(messages, tools=None)
            if data and "choices" in data and data.get("choices"):
                msg = data["choices"][0].get("message", {})
                content = msg.get("content") or ""
                tool_calls = msg.get("tool_calls") or []
                if content and not tool_calls:
                    final_answer = content
            if final_answer in ("", "(no content)"):
                final_answer = "Done, but I couldn't formulate a reply."

        # Persist and return
        self.memory.add("assistant", final_answer)
        self.history.append({"role": "assistant", "content": final_answer})
        self.memory.save()
        set_status("ready", beep_type="click")
        return final_answer

    def stop(self):
        """Signal the agent (main loop + Telegram worker) to stop."""
        self.running = False
        self._telegram_running = False
        t = getattr(self, "_tg_timer", None)
        if t is not None:
            try:
                t.deinit()
            except Exception:
                pass

#     def disable_watchdog(self):
#         """Disable the hardware watchdog and update config.py on the device."""
#         import config as _cfg
#         try:
#             with open("/config.py", "r") as f:
#                 lines = f.readlines()
#             new_lines = []
#             for line in lines:
#                 if line.startswith("WATCHDOG_ENABLED"):
#                     new_lines.append("WATCHDOG_ENABLED = False\n")
#                 else:
#                     new_lines.append(line)
#             with open("/config.py", "w") as f:
#                 f.writelines(new_lines)
#         except Exception as e:
#             print("[wdt] config update error:", e)
#         config.WATCHDOG_ENABLED = False
#         if getattr(config, "WDT", None) is not None:
#             try:
#                 config.WDT.deinit()
#             except Exception:
#                 pass
#             config.WDT = None
#         if getattr(config, "_wdt_timer", None) is not None:
#             try:
#                 config._wdt_timer.deinit()
#             except Exception:
#                 pass
#             config._wdt_timer = None
#         print("[wdt] watchdog disabled via /exit")


    def disable_watchdog(self):
        """Safely set WATCHDOG_ENABLED = False and reboot cleanly."""
        import os
        import machine
        import config as _cfg

        # 1. Feed the WDT so it doesn't fire while writing to flash
        if getattr(_cfg, "WDT", None) is not None:
            try:
                _cfg.WDT.feed()
            except Exception:
                pass

        # 2. Atomically update config.py using a temporary file
        try:
            with open("/config.py", "r") as f:
                lines = f.readlines()

            new_lines = [
                "WATCHDOG_ENABLED = False\n" if line.startswith("WATCHDOG_ENABLED") else line
                for line in lines
            ]

            with open("/config.tmp", "w") as f:
                f.write("".join(new_lines))
                f.flush()

            os.rename("/config.tmp", "/config.py")
        except Exception as e:
            print("[wdt] config update error:", e)
            return  # Abort reboot if config failed to save

        print("[wdt] config updated; rebooting to apply...")


    def wdt_status_text(self):
        """Return string describing WDT state and log contents."""
        enabled = config.WATCHDOG_ENABLED
        lines = ["WDT enabled: {}".format(enabled)]
        try:
            with open("/wdt.log", "r") as f:
                log_lines = f.readlines()
        except Exception:
            log_lines = []
        if log_lines:
            lines.append("Latest reset: {}".format(log_lines[-1].strip()))
            lines.append("Recent resets (up to 5):")
            for line in reversed(log_lines[-5:]):
                lines.append("  " + line.strip())
        else:
            lines.append("No WDT reset events recorded.")
        return "\n".join(lines)

    def wdt_status(self):
        """Print WDT status to serial."""
        print(self.wdt_status_text())

    # ------------------------------------------------------------------
    # Serial REPL loop (short-blocking input — input() blocks the main
    # thread and prevents hardware timer callbacks from firing on time,
    # which stretches LED blink periods and causes spikes.)
    # ------------------------------------------------------------------
    def serial_loop(self):
        print("=" * 90)
        print(f"  {config.AGENT_NAME} ready.")
        print("  Type a message and press Enter.")
        print("  Commands: /info, /memory, /clear, /tools, /help, /cron, /model, /exit, /wdt, /wifi,")
        print("            /skills, /skill_read <name>")
        print("  Press CTRL-C to break program")
        print("=" * 90)
        self.running = True

        # Use a short blocking timeout. Zero-timeout reads are unreliable
        # on some MicroPython builds and can return None for real
        # keystrokes/newlines. A 20 ms timeout keeps the loop responsive
        # enough for timer callbacks to stay on schedule.
        # Non-blocking stdin wait so the main loop (cron tick, Telegram
        # fallback) keeps running even when no key is pressed. MicroPython's
        # sys.stdin.settimeout() is not reliably honored on all ports, which
        # previously starved the loop and prevented cron from firing on idle.
        _stdin_poller = None
        try:
            import uselect
            _stdin_poller = uselect.poll()
            _stdin_poller.register(sys.stdin, uselect.POLLIN)
        except Exception:
            _stdin_poller = None

        _line = ""
        print("> ", end="")
        _last_char_ms = time.ticks_ms()
        while self.running:
            # WiFi health check / non-blocking reconnect
            try:
                self.ensure_wifi()
                self.wifi_maybe_soft_reset()
            except Exception:
                pass

            # Cron tick (main thread only; gated to avoid per-iteration cost)
            try:
                import config as _cfg
                if self.cron is not None and getattr(_cfg, "CRON_ENABLED", False):
                    now_ms = time.ticks_ms()
                    if time.ticks_diff(now_ms, self._cron_last_tick) >= getattr(_cfg, "CRON_TICK_MS", 1000):
                        self._cron_last_tick = now_ms
                        self.cron.tick(now_ms)
            except Exception as e:
                print("[cron] tick error:", e)

            # Telegram check (timer fallback path)
            if self._telegram_due:
                self._telegram_due = False
                self._prompt_printed = False
                try:
                    self.telegram_loop()
                except Exception as e:
                    print("[agent] telegram loop error:", e)

            # If Telegram output ran and the user isn't typing, restore the prompt.
            if not _line and not self._prompt_printed:
                print("> ", end="")
                self._prompt_printed = True

            # Short-blocking character read
            ch = None
            try:
                if _stdin_poller is not None:
                    if _stdin_poller.poll(50):
                        ch = sys.stdin.read(1)
                        if ch == "":
                            ch = None
                else:
                    # Fallback for builds without uselect (status quo).
                    try:
                        sys.stdin.settimeout(0.02)
                    except AttributeError:
                        try:
                            sys.stdin.buffer.settimeout(0.02)
                        except Exception:
                            pass
                    ch = sys.stdin.read(1)
                    if ch == "":
                        ch = None
            except (EOFError, OSError):
                ch = None
            except Exception:
                ch = None

            if ch is None:
                # No character this pass. If the user stopped typing and
                # we have an unfinished line, process it so we don't hang
                # waiting for a newline that this build may never deliver.
                if _line and time.ticks_diff(time.ticks_ms(), _last_char_ms) > 300:
                    user_input = _line.strip()
                    _line = ""
                    self._process_serial_input(user_input)
                    print("> ", end="")
                    self._prompt_printed = True
                time.sleep_ms(5)
                continue

            _last_char_ms = time.ticks_ms()

            if ch in ("\r", "\n"):
                print()
                user_input = _line.strip()
                _line = ""
                if not user_input:
                    print("> ", end="")
                    self._prompt_printed = True
                    continue
                self._process_serial_input(user_input)
                print("> ", end="")
                self._prompt_printed = True

            elif ch == "\x08" or ch == "\x7f":  # backspace
                if _line:
                    _line = _line[:-1]
                    print("\b \b", end="")
            elif ch == "\x03":  # Ctrl+C
                print("\n[agent] shutting down.")
                self.running = False
                break
            else:
                _line += ch
                self._prompt_printed = False
                print(ch, end="")

    # ------------------------------------------------------------------
    # Serial CLI TTS
    # ------------------------------------------------------------------
    def _tts_get(self):
        """Return an initialized TTS object, or None if unavailable."""
        if not self.tts_enabled or self._tts_failed:
            return None
        if self._tts is not None:
            return self._tts
        try:
            gc.collect()
            import deepseek_tts
            self._tts = deepseek_tts.DeepSeekTTS(
                voice_id=getattr(config, "TTS_VOICE", None),
                max_chars=getattr(config, "TTS_MAX_CHARS", 2000),
                timeout=getattr(config, "TTS_TIMEOUT", 20),
            )
            print("[tts] ready")
        except Exception as e:
            print("[tts] unavailable:", e)
            self._tts = None
            self._tts_failed = True
        return self._tts

    def _speak_serial_reply(self, reply):
        """Speak the LLM answer on serial; the text reply is printed first."""
        if not self.tts_enabled:
            return
        text = (reply or "").strip()
        if len(text) < 2:
            return
        low = text.lower()
        if low.startswith(("error:", "(no content)", "no response")):
            return

        lock_owned = False
        if self._tts_lock is not None:
            self._tts_lock.acquire()
            lock_owned = True
        try:
            tts = self._tts_get()
            if tts is None:
                return
            print("[tts] speaking reply...")
            if not tts.speak(text):
                print("[tts] playback failed; serial reply stays text-only")
                self._tts_failed = True
                self._tts = None
                try:
                    tts.close()
                except Exception:
                    pass
        finally:
            if lock_owned:
                try:
                    self._tts_lock.release()
                except Exception:
                    pass

    def _speak_telegram_reply(self, reply):
        """Speak an LLM reply after its text has been sent to Telegram."""
        if not self.tts_enabled:
            return
        text = (reply or "").strip()
        if len(text) < 2:
            return
        low = text.lower()
        if low.startswith(("error:", "(no content)", "no response")):
            return

        lock_owned = False
        if self._tts_lock is not None:
            # Serial and Telegram share one speaker; wait for any in-progress
            # serial reply rather than cutting it off or starting a second.
            self._tts_lock.acquire()
            lock_owned = True
        try:
            tts = self._tts_get()
            if tts is None:
                return
            print("[tts] speaking Telegram reply...")
            if not tts.speak(text):
                print("[tts] playback failed; Telegram reply stays text-only")
                self._tts_failed = True
                self._tts = None
                try:
                    tts.close()
                except Exception:
                    pass
        finally:
            if lock_owned:
                try:
                    self._tts_lock.release()
                except Exception:
                    pass

    def _tts_toggle(self, arg):
        arg = (arg or "").strip().lower()
        if arg in ("on", "1", "enable", "enabled"):
            self.tts_enabled = True
            self._tts_failed = False
            if self._tts is not None:
                try:
                    self._tts.close()
                except Exception:
                    pass
                self._tts = None
            print("[tts] enabled — the next reply will be spoken")
        elif arg in ("off", "0", "disable", "disabled"):
            self.tts_enabled = False
            if self._tts is not None:
                try:
                    self._tts.close()
                except Exception:
                    pass
                self._tts = None
            print("[tts] disabled — replies will be text-only")
        elif arg in ("status", ""):
            print("[tts] enabled:", self.tts_enabled,
                  "| initialized:", self._tts is not None,
                  "| unavailable/failed:", self._tts_failed)
        else:
            print("Usage: /tts on|off|status")

    def _process_serial_input(self, user_input):
        """Process a completed serial CLI command."""
        try:
            if user_input == "/info":
                from tools import device_info
                print(device_info())
                return
            if user_input == "/help":
                print(
                    "Commands:\n"
                    "  /info   - hardware info (CPU, RAM, flash, temp, WiFi, MicroPython)\n"
                    "  /tools  - list available tools\n"
                    "  /memory - search memory\n"
                    "  /clear  - wipe history and memory\n"
                    "  /skills - list loaded skills\n"
                    "  /skill_read <name> - read a skill's instructions\n"
                    "  /cron   - manage cron jobs (list/add/del/on/off)\n"
                    "  /exit   - stop the agent\n"
                    "  /wdt   - show WDT status and watchdog reset log\n"
                    "  /model  - show LLM provider and model\n"
                    "  /wifi   - check/reconnect WiFi\n"
                    "  /tts on|off|status - speak serial replies (default on)\n"
                    "  /help   - show this help\n"
                    "Or type a question/request and press Enter to chat with the agent."
                )
                return
            if user_input == "/wdt":
                self.wdt_status()
                return
            if user_input == "/exit":
                self.disable_watchdog()
                print("[agent] stopping...")
                self.stop()
                return
            if user_input == "/model":
                print(self._llm_info())
                return
            if user_input == "/wifi":
                ok = self.ensure_wifi()
                print("[wifi]", "connected" if ok else "disconnected/reconnecting")
                return
            if user_input == "/tts" or user_input.startswith("/tts "):
                self._tts_toggle(user_input[5:].strip())
                return
            if user_input == "/skills":
                names = sorted(self._skill_namespaces.keys())
                if not names:
                    print("No skills loaded.")
                    return
                for name in names:
                    ns = self._skill_namespaces[name]
                    instr = ns.get("SKILL_INSTR", "(no instructions)")
                    tools = ns.get("TOOLS", {})
                    tool_names = ", ".join(tools.keys()) if tools else "no tools"
                    print("- {0}: {1} (tools: {2})".format(name, instr, tool_names))
                return
            if user_input.startswith("/skill_read "):
                name = user_input[len("/skill_read "):].strip()
                ns = self._skill_namespaces.get(name)
                if not ns:
                    print("Skill '{0}' not found.".format(name))
                    return
                instr = ns.get("SKILL_INSTR", "(no instructions)")
                print("[{0}]\n{1}".format(name, instr))
                return
            if user_input == "/memory":
                for s in self.memory.search(user_input, max_results=10):
                    print("  -", s[:100])
                return
            if user_input == "/clear":
                self.history = []
                self.memory.documents = []
                self.memory.save()
                print("History and memory cleared.")
                return
            if user_input == "/tools":
                for t in get_tool_defs():
                    print(
                        f"  {t['function']['name']}: {t['function']['description']}"
                    )
                return
            if user_input == "/cron" or user_input == "/cron list":
                if self.cron is None:
                    print("Cron unavailable.")
                    return
                jobs = self.cron.list_jobs()
                if not jobs:
                    print("No cron jobs.")
                    return
                for j in jobs:
                    print("  #{0} {1} pin={2} every {3}ms chat={4} {5}".format(
                        j["id"], j["type"], j["pin"], j["interval_ms"],
                        j["chat_id"], "ON" if j["enabled"] else "OFF"))
                return
            if user_input.startswith("/cron add "):
                if self.cron is None:
                    print("Cron unavailable.")
                    return
                parts = user_input[len("/cron add "):].split()
                if len(parts) < 3:
                    print("Usage: /cron add <gpio|adc> <pin> <interval_ms> [chat_id] [message...]")
                    return
                jtype = parts[0]
                try:
                    pin = int(parts[1])
                    interval = int(parts[2])
                except ValueError:
                    print("pin and interval must be integers")
                    return
                chat_id = None
                msg_parts = parts[3:]
                if msg_parts:
                    try:
                        chat_id = int(msg_parts[0])
                        msg_parts = msg_parts[1:]
                    except ValueError:
                        pass
                template = " ".join(msg_parts) if msg_parts else "{value}"
                jid = self.cron.add_job(jtype, pin, interval, chat_id, template)
                print("Added cron job #{0}".format(jid))
                return
            if user_input.startswith("/cron del "):
                if self.cron is None:
                    print("Cron unavailable.")
                    return
                try:
                    jid = int(user_input[len("/cron del "):].strip())
                except ValueError:
                    print("Usage: /cron del <id>")
                    return
                if self.cron.remove_job(jid):
                    print("Removed job #{0}".format(jid))
                else:
                    print("Job #{0} not found.".format(jid))
                return
            if user_input.startswith("/cron on ") or user_input.startswith("/cron off "):
                if self.cron is None:
                    print("Cron unavailable.")
                    return
                on = user_input.startswith("/cron on ")
                try:
                    tail = user_input[9:].strip() if on else user_input[10:].strip()
                    jid = int(tail)
                except ValueError:
                    print("Usage: /cron on|off <id>")
                    return
                if self.cron.set_enabled(jid, on):
                    print("Job #{0} {1}".format(jid, "enabled" if on else "disabled"))
                else:
                    print("Job #{0} not found.".format(jid))
                return
        except Exception as e:
            import sys as _sys
            _sys.print_exception(e)
            return

        reply = self.run_turn(user_input, source="serial")
        print(f"\n{config.AGENT_NAME}: {reply}\n")
        self._speak_serial_reply(reply)

    # ------------------------------------------------------------------
    # Telegram Bot polling loop (optional)
    # ------------------------------------------------------------------
    def telegram_send(self, chat_id, text):
        """Send a text message to a Telegram chat."""
        if not text or not str(text).strip():
            print("[telegram] empty reply suppressed")
            return False
        import urequests
        gc.collect()  # added garbage collection chanlhock
        url = "https://api.telegram.org/bot%s/sendMessage" % config.TELEGRAM_BOT_TOKEN
        payload = {"chat_id": chat_id, "text": text}
        try:
            resp = urequests.post(url, json=payload, timeout=30)  # increase from 15 to 30 chanlhock
            if resp.status_code != 200:
                print("[telegram] send failed:", resp.status_code, resp.text[:200])
                resp.close()
                gc.collect()
                return False
            resp.close()
            gc.collect()
            return True
        except Exception as e:
            print("[telegram] send error:", e)
            gc.collect()  # added garbage collection chanlhock
            return False

    def telegram_loop(self):
        """Poll Telegram for new messages and process them."""
        if not config.TELEGRAM_BOT_TOKEN:
            return
        if not self.wifi_connected():
            return False
        import urequests
        url = "https://api.telegram.org/bot%s/getUpdates?offset=%s&timeout=5" % (
            config.TELEGRAM_BOT_TOKEN, self._telegram_offset
        )
        try:
            resp = urequests.get(url, timeout=2)
            try:
                data = resp.json()
            except Exception:
                data = {}
            resp.close()
        except Exception as e:
            # Suppress expected network timeout noise; show other errors
            try:
                import errno
                if isinstance(e, OSError) and e.args and e.args[0] in (errno.ETIMEDOUT, errno.ECONNRESET, errno.EHOSTUNREACH):
                    return
            except Exception:
                pass
            print("[telegram] poll error:", e)
            self._prompt_printed = False
            return

        updates = data.get("result", [])
        processed_any = False
        for upd in updates:
            upd_id = upd.get("update_id", 0)
            if upd_id:
                self._telegram_offset = upd_id + 1
                try:
                    with open("/telegram_offset.txt", "w") as f:
                        f.write(str(self._telegram_offset))
                except Exception:
                    pass
            msg = upd.get("message") or upd.get("channel_post")
            if not msg:
                continue
            chat_id = msg.get("chat", {}).get("id")
            text = msg.get("text", "")
            if not text or not chat_id:
                continue
            if config.TELEGRAM_ALLOWED_USERS and chat_id not in config.TELEGRAM_ALLOWED_USERS:
                print("[telegram] ignored unauthorized chat:", chat_id)
                continue

            print("[telegram] message from", chat_id, ":", text[:60])
            processed_any = True
            speak_reply = False
            try:
                if text == "/info":
                    from tools import device_info
                    reply = device_info()
                elif text == "/help":
                    reply = (
                        "Commands:\n"
                        "  /info   - hardware info (CPU, RAM, flash, temp, WiFi, MicroPython)\n"
                        "  /tools  - list available tools\n"
                        "  /memory - search memory\n"
                        "  /clear  - wipe history and memory\n"
                        "  /skills - list loaded skills\n"
                        "  /skill_read <name> - read a skill's instructions\n"
                        "  /cron   - manage cron jobs (list/add/del/on/off)\n"
                        "  /exit   - stop the agent\n"
                        "  /wdt   - show WDT status and watchdog reset log\n"
                        "  /model  - show LLM provider and model\n"
                        "  /wifi   - check/reconnect WiFi\n"
                        "  /help   - show this help\n"
                        "Or send a question/request and I'll process it."
                    )
                elif text == "/tools":
                    from tools import get_tool_defs
                    lines = []
                    for t in get_tool_defs():
                        lines.append(f"{t['function']['name']}: {t['function']['description']}")
                    reply = "\n".join(lines)
                elif text == "/cron" or text == "/cron list":
                    if self.cron is None:
                        reply = "Cron unavailable."
                    else:
                        jobs = self.cron.list_jobs()
                        if not jobs:
                            reply = "No cron jobs."
                        else:
                            lines = []
                            for j in jobs:
                                lines.append("#{0} {1} pin={2} every {3}ms chat={4} {5}".format(
                                    j["id"], j["type"], j["pin"], j["interval_ms"],
                                    j["chat_id"], "ON" if j["enabled"] else "OFF"))
                            reply = "\n".join(lines)
                elif text.startswith("/cron add "):
                    if self.cron is None:
                        reply = "Cron unavailable."
                    else:
                        parts = text[len("/cron add "):].split()
                        if len(parts) < 3:
                            reply = "Usage: /cron add <gpio|adc> <pin> <interval_ms> [chat_id] [message...]"
                        else:
                            try:
                                pin = int(parts[1])
                                interval = int(parts[2])
                            except ValueError:
                                reply = "pin and interval must be integers"
                                parts = []
                            if parts:
                                jtype = parts[0]
                                chat_id = None
                                msg_parts = parts[3:]
                                if msg_parts:
                                    try:
                                        chat_id = int(msg_parts[0])
                                        msg_parts = msg_parts[1:]
                                    except ValueError:
                                        pass
                                template = " ".join(msg_parts) if msg_parts else "{value}"
                                jid = self.cron.add_job(jtype, pin, interval, chat_id, template)
                                reply = "Added cron job #{0}".format(jid)
                elif text.startswith("/cron del "):
                    if self.cron is None:
                        reply = "Cron unavailable."
                    else:
                        try:
                            jid = int(text[len("/cron del "):].strip())
                            if self.cron.remove_job(jid):
                                reply = "Removed job #{0}".format(jid)
                            else:
                                reply = "Job #{0} not found.".format(jid)
                        except ValueError:
                            reply = "Usage: /cron del <id>"
                elif text.startswith("/cron on ") or text.startswith("/cron off "):
                    if self.cron is None:
                        reply = "Cron unavailable."
                    else:
                        on = text.startswith("/cron on ")
                        try:
                            tail = text[9:].strip() if on else text[10:].strip()
                            jid = int(tail)
                            if self.cron.set_enabled(jid, on):
                                reply = "Job #{0} {1}".format(jid, "enabled" if on else "disabled")
                            else:
                                reply = "Job #{0} not found.".format(jid)
                        except ValueError:
                            reply = "Usage: /cron on|off <id>"
                elif text == "/wdt":
                    reply = self.wdt_status_text()
                elif text == "/exit":
                    self.disable_watchdog()
                    self.stop()
                    reply = "Stopping agent."
                elif text == "/model":
                    reply = self._llm_info()
                elif text == "/wifi":
                    ok = self.ensure_wifi()
                    reply = "[wifi] " + ("connected" if ok else "disconnected/reconnecting")
                elif text == "/memory":
                    snippets = self.memory.search(text, max_results=10)
                    reply = "\n".join(f"- {s[:100]}" for s in snippets) if snippets else "(memory empty)"
                elif text == "/skills":
                    names = sorted(self._skill_namespaces.keys())
                    if not names:
                        reply = "No skills loaded."
                    else:
                        lines = []
                        for name in names:
                            ns = self._skill_namespaces[name]
                            instr = ns.get("SKILL_INSTR", "(no instructions)")
                            tools = ns.get("TOOLS", {})
                            tool_names = ", ".join(tools.keys()) if tools else "no tools"
                            lines.append("- {0}: {1} (tools: {2})".format(name, instr, tool_names))
                        reply = "\n".join(lines)
                elif text.startswith("/skill_read "):
                    name = text[len("/skill_read "):].strip()
                    ns = self._skill_namespaces.get(name)
                    if not ns:
                        reply = "Skill '{0}' not found.".format(name)
                    else:
                        instr = ns.get("SKILL_INSTR", "(no instructions)")
                        reply = "[{0}]\n{1}".format(name, instr)
                elif text == "/clear":
                    self.history = []
                    self.memory.documents = []
                    self.memory.save()
                    reply = "History and memory cleared."
                else:
                    reply = self.run_turn(text, source="telegram")
                    speak_reply = True
                sent = self.telegram_send(chat_id, reply)
                if sent and speak_reply:
                    self._speak_telegram_reply(reply)
            except Exception as e:
                self._prompt_printed = False
                print("[telegram] handler error:", e)
                try:
                    self.telegram_send(chat_id, "Error: %s" % e)
                except Exception:
                    pass
        return processed_any
