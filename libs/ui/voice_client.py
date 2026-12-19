"""Floating voice-input client for DSH MCP Bridge (Tkinter + sounddevice + DSH speech engine).

Features:
- always-on-top toggle, adjustable window opacity, compact draggable window
- target session picker grouped by workspace
- send mode: queue (队列) / steer (插话)
- optional 目标 / 计划 fields (included as message fields)
- per-session prompt memory + global default prompt
- continuous listening: VAD segments audio, DSH speech/transcribe per <=120s WAV segment
- stop -> rule/glossary/Ollama cleanup preview (original + cleaned) -> user edits -> send
"""

from __future__ import annotations

import audioop
import base64
import collections
import io
import json
import os
import queue
import sys
import threading
import time
import urllib.request
import wave
from urllib.error import URLError

import tkinter as tk
from tkinter import messagebox, ttk

BASE = "http://127.0.0.1:" + os.environ.get("DSH_PANEL_PORT", "8765")
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

SAMPLE_RATE = 16000
CHUNK_BYTES = 3200          # 0.1 s @ 16k mono PCM16
RMS_THRESHOLD = 320         # speech gate
SILENCE_CHUNKS = 12         # 1.2 s silence closes one segment
MAX_SEGMENT_SECONDS = 100   # DSH limit is 120 s; keep margin


def api(path: str, method: str = "GET", body: dict | None = None, timeout: float = 30.0) -> dict:
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    request = urllib.request.Request(BASE + path, data=data, method=method,
                                     headers={"Content-Type": "application/json"})
    try:
        with _OPENER.open(request, timeout=timeout) as response:
            raw = response.read()
        return json.loads(raw.decode("utf-8") or "{}")
    except URLError as error:
        reason = getattr(error, "reason", error)
        raise RuntimeError("面板未运行或不可达（{}）：{}".format(BASE, reason)) from None


def pcm_to_wav_b64(pcm: bytes) -> str:
    buff = io.BytesIO()
    with wave.open(buff, "wb") as writer:
        writer.setnchannels(1)
        writer.setsampwidth(2)
        writer.setframerate(SAMPLE_RATE)
        writer.writeframes(pcm)
    return base64.b64encode(buff.getvalue()).decode("ascii")


class Recorder:
    """Continuous microphone capture with energy-based segmentation."""

    def __init__(self, on_event):
        self.on_event = on_event
        self.stream = None
        self._buf = bytearray()
        self._preroll = collections.deque(maxlen=3)
        self._silence = 0
        self._speech = False
        self._running = False

    def start(self) -> None:
        import sounddevice as sd

        self._running = True
        self._buf = bytearray()
        self._preroll.clear()
        self._silence = 0
        self._speech = False
        try:
            self.stream = sd.RawInputStream(
                samplerate=SAMPLE_RATE, channels=1, dtype="int16",
                blocksize=CHUNK_BYTES // 2, callback=self._callback)
            self.stream.start()
        except Exception as error:  # noqa: BLE001
            self._running = False
            raise RuntimeError("无法打开麦克风：{}".format(error)) from None

    def _flush(self) -> None:
        if self._speech and len(self._buf) >= SAMPLE_RATE * 2 * 0.35:
            self.on_event("segment", pcm_to_wav_b64(bytes(self._buf)))
        self._buf = bytearray()
        self._speech = False
        self._silence = 0

    def _callback(self, indata, frames, time_info, status) -> None:
        if not self._running:
            return
        data = bytes(indata)
        try:
            rms = audioop.rms(data, 2)
        except Exception:  # noqa: BLE001
            rms = 0
        self.on_event("level", rms)
        if rms >= RMS_THRESHOLD:
            if not self._speech:
                self._speech = True
                self._buf = bytearray(b"".join(self._preroll))
            self._silence = 0
            self._buf.extend(data)
        elif self._speech:
            self._silence += 1
            self._buf.extend(data)
            if self._silence >= SILENCE_CHUNKS:
                self._flush()
        else:
            self._preroll.append(data)
        if self._speech and len(self._buf) >= SAMPLE_RATE * 2 * MAX_SEGMENT_SECONDS:
            self._flush()

    def stop(self) -> None:
        self._running = False
        try:
            if self.stream is not None:
                self.stream.stop()
                self.stream.close()
        except Exception:  # noqa: BLE001
            pass
        self.stream = None
        self._flush()


class VoiceWindow:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.settings = self._load_settings()
        self.sessions: list[dict] = []
        self.current_session: dict | None = None
        self.recorder: Recorder | None = None
        self.recording = False
        self.stopping = False
        self.transcript_parts: list[str] = []
        self.seg_queue: queue.Queue = queue.Queue()
        self.event_queue: queue.Queue = queue.Queue()
        self.provider_id = ""
        self.language = str((self.settings.get("language") or "auto"))
        self._drag_x = 0
        self._drag_y = 0
        self._apply_window_settings()
        self._build_ui()
        self._load_sessions()
        self._load_catalog()
        self.root.after(100, self._drain_events)
        self.root.protocol("WM_DELETE_WINDOW", self.close)
        self.root.bind("<Escape>", lambda _e: self.close())

    # -- config ---------------------------------------------------------
    def _load_settings(self) -> dict:
        try:
            return api("/api/voice/settings")
        except Exception:  # noqa: BLE001
            return {"global_prompt": "", "session_prompts": {}, "session_goals": {},
                    "session_plans": {}, "goal": "", "plan": "", "mode": "queue",
                    "window": {"topmost": True, "alpha": 0.94, "geometry": ""},
                    "llm": {"enabled": True}}

    def _save_settings(self) -> None:
        try:
            api("/api/voice/settings", "PUT", self.settings)
        except Exception as error:  # noqa: BLE001
            self._status("保存设置失败：" + str(error)[:80])

    def _apply_window_settings(self) -> None:
        win = self.settings.get("window") or {}
        self.topmost_var = tk.BooleanVar(value=bool(win.get("topmost", True)))
        self.alpha_var = tk.DoubleVar(value=float(win.get("alpha", 0.94)))
        geometry = str(win.get("geometry") or "")
        if geometry:
            try:
                self.root.geometry(geometry)
            except tk.TclError:
                pass
        else:
            self.root.geometry("400x560+120+120")
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", bool(self.topmost_var.get()))
        self.root.attributes("-alpha", float(self.alpha_var.get()))

    # -- UI -------------------------------------------------------------
    def _build_ui(self) -> None:
        bg = "#111827"
        fg = "#e5e7eb"
        accent = "#3b82f6"
        self.root.configure(bg=bg)
        top = tk.Frame(self.root, bg="#1f2937")
        top.pack(fill="x")
        title = tk.Label(top, text="● DSH 语音输入", bg="#1f2937", fg=fg, anchor="w", padx=8, pady=5)
        title.pack(side="left")
        tk.Button(top, text="×", command=self.close, bg="#1f2937", fg=fg, bd=0,
                  activebackground="#374151", activeforeground=fg, padx=8, pady=3).pack(side="right")
        for widget in (top, title):
            widget.bind("<ButtonPress-1>", self._start_drag)
            widget.bind("<B1-Motion>", self._on_drag)

        body = tk.Frame(self.root, bg=bg, padx=8, pady=6)
        body.pack(fill="both", expand=True)

        row = tk.Frame(body, bg=bg)
        row.pack(fill="x")
        tk.Label(row, text="工作区", bg=bg, fg="#9ca3af", width=6, anchor="w").pack(side="left")
        self.ws_var = tk.StringVar(value="全部")
        self.ws_box = ttk.Combobox(row, textvariable=self.ws_var, state="readonly", width=30)
        self.ws_box.pack(side="left", fill="x", expand=True)
        self.ws_box.bind("<<ComboboxSelected>>", lambda _e: self._fill_sessions())
        tk.Button(row, text="刷新", command=self._load_sessions, padx=4).pack(side="left", padx=(4, 0))

        row2 = tk.Frame(body, bg=bg)
        row2.pack(fill="x", pady=(4, 0))
        tk.Label(row2, text="会话", bg=bg, fg="#9ca3af", width=6, anchor="w").pack(side="left")
        self.session_var = tk.StringVar()
        self.session_box = ttk.Combobox(row2, textvariable=self.session_var, state="readonly", width=36)
        self.session_box.pack(side="left", fill="x", expand=True)
        self.session_box.bind("<<ComboboxSelected>>", self._on_session_change)

        row3 = tk.Frame(body, bg=bg)
        row3.pack(fill="x", pady=(4, 0))
        tk.Label(row3, text="发送", bg=bg, fg="#9ca3af", anchor="w").pack(side="left", padx=(0, 4))
        self.mode_var = tk.StringVar(value=str(self.settings.get("mode") or "queue"))
        ttk.Radiobutton(row3, text="队列", value="queue", variable=self.mode_var).pack(side="left")
        ttk.Radiobutton(row3, text="插话", value="steer", variable=self.mode_var).pack(side="left", padx=(4, 8))
        self.llm_var = tk.BooleanVar(value=bool((self.settings.get("llm") or {}).get("enabled", True)))
        ttk.Checkbutton(row3, text="小模型纠错", variable=self.llm_var).pack(side="left")

        row4 = tk.Frame(body, bg=bg)
        row4.pack(fill="x", pady=(4, 0))
        tk.Label(row4, text="目标", bg=bg, fg="#9ca3af", width=6, anchor="w").pack(side="left")
        self.goal_var = tk.StringVar()
        tk.Entry(row4, textvariable=self.goal_var, bg="#0b1220", fg=fg, insertbackground=fg).pack(side="left", fill="x", expand=True)
        row5 = tk.Frame(body, bg=bg)
        row5.pack(fill="x", pady=(4, 0))
        tk.Label(row5, text="计划", bg=bg, fg="#9ca3af", width=6, anchor="w").pack(side="left")
        self.plan_var = tk.StringVar()
        tk.Entry(row5, textvariable=self.plan_var, bg="#0b1220", fg=fg, insertbackground=fg).pack(side="left", fill="x", expand=True)

        tk.Label(body, text="附加提示词（放最前，按会话记忆；留空用全局）", bg=bg, fg="#9ca3af",
                 anchor="w").pack(fill="x", pady=(6, 0))
        self.prompt_text = tk.Text(body, height=3, bg="#0b1220", fg=fg, insertbackground=fg,
                                   wrap="word", relief="flat")
        self.prompt_text.pack(fill="x")
        prompt_btns = tk.Frame(body, bg=bg)
        prompt_btns.pack(fill="x")
        tk.Button(prompt_btns, text="设为全局默认", command=self._set_global_prompt,
                  bg="#374151", fg=fg, bd=0, padx=5, pady=2).pack(side="right")

        self.mic_btn = tk.Button(body, text="🎤 点击开始说话", command=self.toggle_recording,
                                 bg=accent, fg="white", activebackground="#2563eb",
                                 font=("Segoe UI", 13, "bold"), height=2, bd=0)
        self.mic_btn.pack(fill="x", pady=(6, 2))
        self.status_var = tk.StringVar(value="就绪")
        tk.Label(body, textvariable=self.status_var, bg=bg, fg="#9ca3af", anchor="w").pack(fill="x")

        tk.Label(body, text="原话（保留）", bg=bg, fg="#9ca3af", anchor="w").pack(fill="x", pady=(4, 0))
        self.original_text = tk.Text(body, height=4, bg="#0b1220", fg=fg, insertbackground=fg, wrap="word", relief="flat")
        self.original_text.pack(fill="x")
        tk.Label(body, text="整理（去口水词/纠错；可编辑）", bg=bg, fg="#9ca3af", anchor="w").pack(fill="x")
        self.optimized_text = tk.Text(body, height=4, bg="#0b1220", fg=fg, insertbackground=fg, wrap="word", relief="flat")
        self.optimized_text.pack(fill="x")

        bottom = tk.Frame(body, bg=bg)
        bottom.pack(fill="x", pady=(6, 0))
        self.top_var = self.topmost_var
        ttk.Checkbutton(bottom, text="置顶", variable=self.top_var, command=self._apply_top).pack(side="left")
        tk.Label(bottom, text="透明", bg=bg, fg="#9ca3af").pack(side="left", padx=(6, 0))
        self.alpha_scale = tk.Scale(bottom, from_=0.55, to=1.0, resolution=0.01, orient="horizontal",
                                    variable=self.alpha_var, showvalue=False, length=70, bg=bg,
                                    highlightthickness=0, command=lambda _v: self._apply_alpha())
        self.alpha_scale.pack(side="left")
        tk.Button(bottom, text="发送", command=self.send, bg="#16a34a", fg="white", bd=0,
                  padx=14, pady=4, font=("Segoe UI", 11, "bold")).pack(side="right")

    def _start_drag(self, event) -> None:
        self._drag_x, self._drag_y = event.x, event.y

    def _on_drag(self, event) -> None:
        x = self.root.winfo_x() + event.x - self._drag_x
        y = self.root.winfo_y() + event.y - self._drag_y
        self.root.geometry("+{}+{}".format(x, y))

    def _apply_top(self) -> None:
        self.root.attributes("-topmost", bool(self.top_var.get()))
        self._remember_window()

    def _apply_alpha(self) -> None:
        self.root.attributes("-alpha", float(self.alpha_var.get()))
        self._remember_window()

    def _remember_window(self) -> None:
        win = self.settings.setdefault("window", {})
        win["topmost"] = bool(self.top_var.get())
        win["alpha"] = round(float(self.alpha_var.get()), 2)
        try:
            win["geometry"] = self.root.winfo_geometry()
        except tk.TclError:
            pass

    def _status(self, text: str) -> None:
        self.status_var.set(text)

    # -- sessions -------------------------------------------------------
    def _load_sessions(self) -> None:
        try:
            data = api("/api/web-sessions?limit=500")
        except Exception as error:  # noqa: BLE001
            self._status("读取会话失败：" + str(error)[:80])
            return
        self.sessions = list(data.get("sessions") or [])
        workspaces = sorted({str(s.get("cwd") or "") for s in self.sessions if s.get("cwd")})
        self.ws_box["values"] = ["全部"] + workspaces
        if self.ws_var.get() not in self.ws_box["values"]:
            self.ws_var.set("全部")
        self._fill_sessions()

    def _visible_sessions(self) -> list[dict]:
        ws = self.ws_var.get()
        rows = self.sessions if ws == "全部" else [s for s in self.sessions if str(s.get("cwd") or "") == ws]
        return rows

    def _session_label(self, s: dict) -> str:
        sid = str(s.get("session_id") or "")
        title = str(s.get("title") or "(未命名)")
        cwd = str(s.get("cwd") or "")
        base = cwd.replace("\\", "/").rstrip("/").split("/")[-1] if cwd else ""
        flag = "● " if s.get("running") else ""
        return "{}〔{}〕{} · {}".format(flag, base, title[:26], sid[:14])

    def _fill_sessions(self) -> None:
        rows = self._visible_sessions()
        self._labels = [self._session_label(s) for s in rows]
        self.session_box["values"] = self._labels
        if self.session_var.get() not in self._labels:
            self.session_var.set(self._labels[0] if self._labels else "")
        self._on_session_change()

    def _on_session_change(self, _event=None) -> None:
        label = self.session_var.get()
        reply = getattr(self, "_labels", [])
        if label not in reply:
            self.current_session = None
            return
        row = self._visible_sessions()[reply.index(label)]
        self.current_session = row
        sid = str(row.get("session_id") or "")
        prompts = self.settings.get("session_prompts") or {}
        goals = self.settings.get("session_goals") or {}
        plans = self.settings.get("session_plans") or {}
        prompt = prompts.get(sid, self.settings.get("global_prompt") or "")
        self._set_text(self.prompt_text, prompt)
        self.goal_var.set(goals.get(sid, self.settings.get("goal") or ""))
        self.plan_var.set(plans.get(sid, self.settings.get("plan") or ""))

    @staticmethod
    def _set_text(widget: tk.Text, value: str) -> None:
        widget.delete("1.0", "end")
        widget.insert("1.0", value)

    @staticmethod
    def _get_text(widget: tk.Text) -> str:
        return widget.get("1.0", "end").strip()

    def _save_session_texts(self) -> None:
        self.settings["mode"] = self.mode_var.get()
        self.settings.setdefault("llm", {})["enabled"] = bool(self.llm_var.get())
        if self.current_session:
            sid = str(self.current_session.get("session_id") or "")
            (self.settings.setdefault("session_prompts", {}))[sid] = self._get_text(self.prompt_text)
            (self.settings.setdefault("session_goals", {}))[sid] = self.goal_var.get().strip()
            (self.settings.setdefault("session_plans", {}))[sid] = self.plan_var.get().strip()
        self._remember_window()
        self._save_settings()

    def _set_global_prompt(self) -> None:
        self.settings["global_prompt"] = self._get_text(self.prompt_text)
        self._save_settings()
        self._status("已保存为全局默认提示词")

    # -- speech catalog -------------------------------------------------
    def _load_catalog(self) -> None:
        def work():
            try:
                data = api("/api/voice/catalog", timeout=20)
                selection = data.get("selection") or {}
                self.provider_id = str(selection.get("providerId") or "")
                lang = str(self.settings.get("language") or "")
                if not lang:
                    lang = str(selection.get("language") or "auto")
                self.language = lang or "auto"
                self.root.after(0, lambda: self._status("语音引擎就绪：" + (self.provider_id or "默认")))
            except Exception as error:  # noqa: BLE001
                self.root.after(0, lambda: self._status("语音引擎不可用：" + str(error)[:80]))
        threading.Thread(target=work, daemon=True).start()

    # -- recording / transcription --------------------------------------
    def toggle_recording(self) -> None:
        if self.recording:
            self.stop_recording()
        else:
            self.start_recording()

    def start_recording(self) -> None:
        if not self.current_session:
            messagebox.showwarning("未选择会话", "请先选择目标会话")
            return
        self._save_session_texts()
        self.transcript_parts = []
        self._set_text(self.original_text, "")
        self._set_text(self.optimized_text, "")
        try:
            self.recorder = Recorder(self.event_queue.put)
            self.recorder.start()
        except Exception as error:  # noqa: BLE001
            messagebox.showerror("麦克风不可用", str(error))
            self._status("麦克风不可用")
            return
        self.recording = True
        self.stopping = False
        self.mic_btn.configure(text="⏹ 停止并整理", bg="#dc2626", activebackground="#b91c1c")
        self._status("录音中… 说话停顿会自动分段，再点一次停止")
        threading.Thread(target=self._transcribe_worker, daemon=True).start()

    def stop_recording(self) -> None:
        if not self.recording:
            return
        self.recording = False
        self.stopping = True
        try:
            if self.recorder:
                self.recorder.stop()
        except Exception:  # noqa: BLE001
            pass
        self.recorder = None
        self.mic_btn.configure(text="🎤 点击开始说话", bg="#3b82f6", activebackground="#2563eb")
        self._status("正在转写剩余语音…")

    def _transcribe_worker(self) -> None:
        while True:
            if self.stopping and self.seg_queue.empty():
                self.event_queue.put(("transcribed", "\n".join(p for p in self.transcript_parts if p)))
                break
            try:
                wav_b64 = self.seg_queue.get(timeout=0.15)
            except queue.Empty:
                continue
            try:
                result = api("/api/voice/transcribe", "POST", {
                    "audio_base64": wav_b64,
                    "provider_id": self.provider_id,
                    "language": self.language,
                }, timeout=200)
                text = str(result.get("text") or "").strip()
                if text:
                    self.transcript_parts.append(text)
                    self.event_queue.put(("partial", "\n".join(self.transcript_parts)))
            except Exception as error:  # noqa: BLE001
                self.event_queue.put(("error", "转写失败：" + str(error)[:120]))

    def _drain_events(self) -> None:
        try:
            while True:
                kind, payload = self.event_queue.get_nowait()
                if kind == "level":
                    continue
                if kind == "segment":
                    self.seg_queue.put(payload)
                elif kind == "partial":
                    self._set_text(self.original_text, payload)
                    self._status("转写中… 已识别 {} 段".format(len(self.transcript_parts)))
                elif kind == "transcribed":
                    self._on_transcribed(payload)
                elif kind == "optimized":
                    self._on_optimized(payload)
                elif kind == "error":
                    self._status(str(payload)[:120])
                elif kind == "sent":
                    self._status(str(payload)[:120])
        except queue.Empty:
            pass
        self.root.after(100, self._drain_events)

    def _on_transcribed(self, text: str) -> None:
        self._set_text(self.original_text, text)
        if not text.strip():
            self._status("没有识别到语音内容，请重试")
            return
        self._status("正在整理（去口水词/纠错）…")
        sid = str((self.current_session or {}).get("session_id") or "")
        cwd = str((self.current_session or {}).get("cwd") or "")
        use_llm = bool(self.llm_var.get())

        def work():
            try:
                result = api("/api/voice/optimize", "POST", {
                    "text": text, "session_id": sid, "cwd": cwd, "use_llm": use_llm,
                }, timeout=150)
                self.event_queue.put(("optimized", result))
            except Exception as error:  # noqa: BLE001
                self.event_queue.put(("error", "整理失败：" + str(error)[:120]))
        threading.Thread(target=work, daemon=True).start()

    def _on_optimized(self, result: dict) -> None:
        self._set_text(self.original_text, str(result.get("original") or ""))
        self._set_text(self.optimized_text, str(result.get("optimized") or result.get("cleaned") or ""))
        notes = []
        if result.get("llm_used"):
            notes.append("小模型纠错：" + str(result.get("llm_model") or ""))
        elif result.get("llm_error"):
            notes.append("小模型未生效（已用规则版）：" + str(result.get("llm_error"))[:60])
        if result.get("corrections"):
            notes.append("词表修正 {} 处".format(len(result["corrections"])))
        self._status("已整理，可编辑后点发送" + ("｜" + "；".join(notes) if notes else ""))

    # -- send ------------------------------------------------------------
    def send(self) -> None:
        session = self.current_session
        if not session:
            messagebox.showwarning("未选择会话", "请先选择目标会话")
            return
        original = self._get_text(self.original_text)
        optimized = self._get_text(self.optimized_text)
        if not original and not optimized:
            messagebox.showwarning("没有内容", "请先录音并转写")
            return
        self._save_session_texts()
        payload = {
            "session_id": str(session.get("session_id") or ""),
            "mode": self.mode_var.get(),
            "prompt": self._get_text(self.prompt_text),
            "goal": self.goal_var.get().strip(),
            "plan": self.plan_var.get().strip(),
            "original": original,
            "optimized": optimized,
        }
        self._status("发送中…")

        def work():
            try:
                result = api("/api/voice/send", "POST", payload, timeout=120)
                mode = "插话" if payload["mode"] == "steer" else "队列"
                self.event_queue.put(("sent", "已发送（{}）到会话 {}".format(mode, payload["session_id"][:14])))
            except Exception as error:  # noqa: BLE001
                self.event_queue.put(("error", "发送失败：" + str(error)[:140]))
        threading.Thread(target=work, daemon=True).start()

    def close(self) -> None:
        try:
            if self.recording:
                self.stop_recording()
            self._save_session_texts()
        except Exception:  # noqa: BLE001
            pass
        try:
            self.root.destroy()
        except tk.TclError:
            pass


def _pid_path():
    try:
        from ..core.platform import locations
        return locations().state / "voice.pid"
    except Exception:  # noqa: BLE001
        return None


def main(argv: list[str] | None = None) -> int:
    pid_file = _pid_path()
    try:
        if pid_file is not None:
            pid_file.parent.mkdir(parents=True, exist_ok=True)
            pid_file.write_text(str(os.getpid()), encoding="utf-8")
    except OSError:
        pid_file = None
    try:
        root = tk.Tk()
        root.title("DSH 语音输入")
        VoiceWindow(root)
        root.mainloop()
    finally:
        try:
            if pid_file is not None and pid_file.is_file() and pid_file.read_text(encoding="utf-8").strip() == str(os.getpid()):
                pid_file.unlink()
        except OSError:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
