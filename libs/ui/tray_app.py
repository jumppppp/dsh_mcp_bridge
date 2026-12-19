"""Windows system tray for DSH MCP Bridge.

Grouped, state-driven menu:
- status lines (MCP / DSH Web / panel + active tasks)
- open panel, voice input, voice-window always-on-top (owned here, not in window)
- one dynamic MCP action: start when stopped / stop when running / disabled while busy
- exit-all (stops MCP + closes panel + voice window; DSH Web native tasks untouched)
"""

from __future__ import annotations

import ctypes
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PANEL = "http://127.0.0.1:8765"
MCP_HEALTH = "http://127.0.0.1:8770/health"
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _state_dir() -> Path:
    try:
        from ..core.platform import locations
        return locations().state
    except Exception:  # noqa: BLE001
        return ROOT / "data" / "state"


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            kernel32 = ctypes.windll.kernel32
            handle = kernel32.OpenProcess(0x1000, False, int(pid))
            if not handle:
                return False
            code = ctypes.c_ulong()
            kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
            kernel32.CloseHandle(handle)
            return code.value == 259
        except Exception:  # noqa: BLE001
            return False
    try:
        os.kill(int(pid), 0)
        return True
    except OSError:
        return False


def _read_pid(name: str) -> int:
    try:
        return int((_state_dir() / name).read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return 0


def _write_pid(name: str, pid: int) -> None:
    try:
        path = _state_dir() / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(str(pid), encoding="utf-8")
    except OSError:
        pass


def _remove_pid(name: str) -> None:
    try:
        path = _state_dir() / name
        if path.is_file() and _read_pid(name) == os.getpid():
            path.unlink()
    except OSError:
        pass


def _get(url: str, timeout: float = 1.5) -> dict:
    with _OPENER.open(url, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8") or "{}")


def _post(url: str, body: dict | None = None, timeout: float = 12.0) -> dict:
    data = json.dumps(body or {}, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(url, data=data, method="POST",
                                     headers={"Content-Type": "application/json"})
    with _OPENER.open(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8") or "{}")


def _voice_settings() -> dict:
    try:
        return _get(PANEL + "/api/voice/settings", timeout=5.0)
    except Exception:  # noqa: BLE001
        pass
    try:
        return json.loads((_state_dir() / "voice-settings.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save_voice_settings(data: dict) -> None:
    try:
        payload = json.dumps(data, ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(PANEL + "/api/voice/settings", data=payload, method="PUT",
                                         headers={"Content-Type": "application/json"})
        with _OPENER.open(request, timeout=8.0) as response:
            response.read()
        return
    except Exception:  # noqa: BLE001
        pass
    try:
        path = _state_dir() / "voice-settings.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    except OSError:
        pass


def _topmost_from_disk() -> bool:
    try:
        data = json.loads((_state_dir() / "voice-settings.json").read_text(encoding="utf-8"))
        return bool(((data.get("window") or {}).get("topmost", True)))
    except (OSError, ValueError):
        return True


def snapshot() -> dict:
    state = {"panel": False, "mcp": False, "mcp_pid": 0, "web": False, "web_port": 3080,
             "active": 0}
    try:
        pulse = _get(PANEL + "/api/pulse", timeout=6.0)
        state["panel"] = True
        http_info = pulse.get("http") or {}
        state["mcp"] = bool(http_info.get("running"))
        state["mcp_pid"] = int(http_info.get("pid") or 0)
        state["active"] = len(pulse.get("running") or [])
    except Exception:  # noqa: BLE001
        try:
            health = _get(MCP_HEALTH, timeout=1.5)
            state["mcp"] = bool(health.get("ok", True))
        except Exception:  # noqa: BLE001
            state["mcp"] = False
    if state["panel"]:
        try:
            web = _get(PANEL + "/api/web/status", timeout=5.0)
            state["web"] = bool(web.get("running"))
            state["web_port"] = int(web.get("port") or 3080)
        except Exception:  # noqa: BLE001
            state["web"] = False
    else:
        try:
            with socket.create_connection(("127.0.0.1", 3080), timeout=0.5):
                state["web"] = True
        except OSError:
            state["web"] = False
    return state


def _spawn(args: list[str]) -> subprocess.Popen:
    flags = 0
    if os.name == "nt":
        flags = 0x00000008 | 0x08000000 | 0x00000200
    env = {**os.environ, "PYTHONUTF8": "1"}
    return subprocess.Popen(args, cwd=str(ROOT), env=env, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
                            creationflags=flags, start_new_session=os.name != "nt")


def _pid_has_visible_window(pid: int) -> bool:
    if os.name != "nt":
        return True
    if pid <= 0:
        return False
    try:
        user32 = ctypes.windll.user32
        found = [False]

        @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
        def callback(hwnd, lparam):
            if user32.IsWindowVisible(hwnd):
                owner = ctypes.c_ulong(0)
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
                if owner.value == pid:
                    found[0] = True
                    return False
            return True

        user32.EnumWindows(callback, 0)
        return found[0]
    except Exception:  # noqa: BLE001
        return True


def _signal_voice_reveal(pid: int) -> bool:
    """Raise ALL visible windows owned by pid, then also signal the in-app event fallback."""
    raised = False
    try:
        import ctypes
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        handles = []

        @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        def callback(hwnd, _lparam):
            owner = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
            if owner.value == pid and user32.IsWindowVisible(hwnd):
                handles.append(hwnd)
            return True

        user32.EnumWindows(callback, 0)
        for hwnd in handles:
            try:
                user32.ShowWindow(hwnd, 9)  # SW_RESTORE
                user32.BringWindowToTop(hwnd)
                user32.SetWindowPos(hwnd, -1, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0040)  # HWND_TOPMOST then...
                user32.SetWindowPos(hwnd, -2, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0040)  # NOTOPMOST, keep size/pos
                user32.SetForegroundWindow(hwnd)
                raised = True
            except Exception:  # noqa: BLE001
                pass
        # Windows foreground lock: simulate ALT key so SetForegroundWindow succeeds.
        if raised:
            try:
                user32.keybd_event(0x12, 0, 0, 0)
                user32.keybd_event(0x12, 0, 2, 0)
            except Exception:  # noqa: BLE001
                pass
        # In-process fallback (only works if the voice client is still polling).
        handle = kernel32.OpenEventW(0x0002, False, "dsh-mcp-voice-reveal-{}".format(pid))
        if handle:
            kernel32.SetEvent(handle)
            kernel32.CloseHandle(handle)
    except Exception:  # noqa: BLE001
        return False
    return raised


def ensure_voice() -> bool:
    pid = _read_pid("voice.pid")
    if _pid_alive(pid):
        if _pid_has_visible_window(pid):
            _signal_voice_reveal(pid)
            return False
        # Ghost state: process alive but its window is closed/hidden (e.g. Qt.Tool
        # close without quit, or close blocked on network). Replace it.
        try:
            os.kill(pid, signal.SIGTERM)
        except Exception:  # noqa: BLE001
            pass
        for _ in range(10):
            time.sleep(0.1)
            if not _pid_alive(pid):
                break
        try:
            path = _state_dir() / "voice.pid"
            if path.is_file() and _read_pid("voice.pid") == pid:
                path.unlink()
        except OSError:
            pass
    _spawn([sys.executable, str(ROOT / "main.py"), "voice"])
    return True


def ensure_tray() -> int:
    if os.environ.get("DSH_NO_TRAY", "0") == "1":
        return 0
    pid = _read_pid("tray.pid")
    if _pid_alive(pid):
        return pid
    proc = _spawn([sys.executable, str(ROOT / "main.py"), "tray"])
    return proc.pid


# -- 16px menu icons (Pillow) ----------------------------------------------
def _icon_assets():
    from PIL import Image, ImageDraw

    def canvas():
        return Image.new("RGBA", (16, 16), (0, 0, 0, 0))

    assets = {}
    img = canvas(); d = ImageDraw.Draw(img)
    d.rounded_rectangle((2, 3, 14, 13), radius=2, outline=(147, 197, 253, 255), width=1)
    d.line((4, 6, 12, 6), fill=(147, 197, 253, 255)); d.line((4, 9, 10, 9), fill=(147, 197, 253, 255))
    assets["panel"] = img

    img = canvas(); d = ImageDraw.Draw(img)
    d.rounded_rectangle((6, 2, 10, 9), radius=2, fill=(96, 165, 250, 255))
    d.arc((4, 5, 12, 12), 0, 180, fill=(96, 165, 250, 255), width=1)
    d.line((8, 12, 8, 14), fill=(96, 165, 250, 255)); d.line((6, 14, 10, 14), fill=(96, 165, 250, 255))
    assets["mic"] = img

    img = canvas(); d = ImageDraw.Draw(img)
    d.ellipse((5, 2, 11, 10), outline=(250, 204, 21, 255), width=2)
    d.line((8, 10, 8, 14), fill=(250, 204, 21, 255)); d.line((4, 14, 12, 14), fill=(250, 204, 21, 255))
    assets["pin"] = img

    img = canvas(); d = ImageDraw.Draw(img)
    d.arc((3, 3, 13, 13), -60, 240, fill=(74, 222, 128, 255), width=2)
    d.line((8, 2, 8, 8), fill=(74, 222, 128, 255), width=2)
    assets["power"] = img

    img = canvas(); d = ImageDraw.Draw(img)
    d.rounded_rectangle((2, 2, 11, 14), radius=2, outline=(248, 113, 113, 255), width=1)
    d.line((10, 8, 15, 8), fill=(248, 113, 113, 255), width=1)
    d.line((12, 5, 15, 8), fill=(248, 113, 113, 255), width=1)
    d.line((12, 11, 15, 8), fill=(248, 113, 113, 255), width=1)
    assets["exit"] = img
    return assets


def _icon_image():
    from PIL import Image, ImageDraw
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.ellipse((2, 2, 62, 62), fill=(37, 99, 235, 255))
    draw.rounded_rectangle((25, 12, 39, 36), radius=7, fill=(255, 255, 255, 255))
    draw.arc((19, 20, 45, 44), 0, 180, fill=(255, 255, 255, 255), width=3)
    draw.line((32, 44, 32, 52), fill=(255, 255, 255, 255), width=3)
    draw.line((24, 52, 40, 52), fill=(255, 255, 255, 255), width=3)
    return img


def main(argv: list[str] | None = None) -> int:
    if os.name != "nt":
        print("tray 目前仅支持 Windows", file=sys.stderr)
        return 2
    try:
        import pystray
        from pystray import Menu, MenuItem
    except Exception as error:  # noqa: BLE001
        print("缺少 pystray/Pillow，无法启动托盘：" + str(error), file=sys.stderr)
        return 2

    existing = _read_pid("tray.pid")
    if existing and existing != os.getpid() and _pid_alive(existing):
        print("托盘已在运行 pid={}".format(existing))
        return 0
    _write_pid("tray.pid", os.getpid())

    state = {"value": snapshot(), "icon": None, "op": "", "last_voice": 0.0}
    stop = threading.Event()

    def notify(message: str, title: str = "DSH MCP Bridge") -> None:
        icon = state["icon"]
        try:
            if icon is not None:
                icon.notify(message, title)
        except Exception:  # noqa: BLE001
            pass

    def refresh_menu() -> None:
        icon = state["icon"]
        if icon is None:
            return
        try:
            icon.menu = build_menu()
            icon.update_menu()
        except Exception:  # noqa: BLE001
            pass

    def open_panel(_icon=None, _item=None) -> None:
        webbrowser.open(PANEL + "/")

    def voice_input(_icon=None, _item=None) -> None:
        now = time.time()
        if now - state.get("last_voice", 0.0) < 0.8:
            return
        state["last_voice"] = now
        try:
            # Silent: revealing an already-open window is normal, no toast needed.
            ensure_voice()
        except Exception as error:  # noqa: BLE001
            state["last_voice"] = 0.0
            notify("打开语音窗口失败：" + str(error)[:160])

    def _run_mcp(action: str) -> None:
        if state["op"]:
            return
        state["op"] = action
        refresh_menu()
        try:
            if action == "start":
                try:
                    result = _post(PANEL + "/api/http/start")
                    notify("MCP 服务已启动" if (result.get("started") or result.get("running"))
                           else "启动结果：" + str(result)[:90])
                except Exception:  # noqa: BLE001
                    _spawn([sys.executable, str(ROOT / "main.py"), "http", "start"])
                    notify("已请求启动 MCP 服务")
            else:
                try:
                    result = _post(PANEL + "/api/http/stop", {}, timeout=30.0)
                    if result.get("stopped"):
                        notify("MCP 服务已停止")
                    else:
                        notify("未停止：" + str(result.get("message") or result)[:110])
                except Exception:  # noqa: BLE001
                    _spawn([sys.executable, str(ROOT / "main.py"), "http", "stop"])
                    notify("已请求停止 MCP 服务")
        finally:
            state["value"] = snapshot()
            state["op"] = ""
            refresh_menu()

    def start_mcp(_icon=None, _item=None) -> None:
        threading.Thread(target=_run_mcp, args=("start",), daemon=True).start()

    def stop_mcp(_icon=None, _item=None) -> None:
        threading.Thread(target=_run_mcp, args=("stop",), daemon=True).start()

    def force_stop_mcp(_icon=None, _item=None) -> None:
        if state["op"]:
            return
        state["op"] = "stopping"
        refresh_menu()

        def work():
            try:
                result = _post(PANEL + "/api/http/stop", {"force": True}, timeout=30.0)
                notify("MCP 已强制停止（只断开观察，不取消原生任务）" if result.get("stopped")
                       else "强制停止失败：" + str(result.get("message") or result)[:100])
            except Exception as error:  # noqa: BLE001
                notify("强制停止失败：" + str(error)[:100])
            finally:
                state["value"] = snapshot()
                state["op"] = ""
                refresh_menu()
        threading.Thread(target=work, daemon=True).start()

    def exit_all(_icon=None, _item=None) -> None:
        try:
            answer = ctypes.windll.user32.MessageBoxW(
                0,
                "退出全部程序将：\n"
                "  · 停止 MCP 服务（强制断开观察连接）\n"
                "  · 关闭控制面板与语音输入窗口\n"
                "  · 退出系统托盘\n\n"
                "DSH Web 及其原生任务不会被停止。\n\n继续吗？",
                "退出 DSH MCP Bridge", 0x00000004 | 0x00000030 | 0x00010000)
            if answer != 6:  # IDYES
                return
        except Exception:  # noqa: BLE001
            pass
        state["op"] = "exiting"
        refresh_menu()
        try:
            _post(PANEL + "/api/http/stop", {"force": True}, timeout=15.0)
        except Exception:  # noqa: BLE001
            pass
        voice_pid = _read_pid("voice.pid")
        if voice_pid and _pid_alive(voice_pid):
            try:
                os.kill(voice_pid, signal.SIGTERM)
            except Exception:  # noqa: BLE001
                pass
        panel_pid = _read_pid("panel.pid")
        if panel_pid and _pid_alive(panel_pid):
            try:
                os.kill(panel_pid, signal.SIGTERM)
            except Exception:  # noqa: BLE001
                pass
        stop.set()
        icon = state["icon"]
        if icon is not None:
            icon.stop()

    def build_menu():
        snap = state["value"]
        op = state["op"]
        mcp_online = snap["mcp"]
        mcp_text = ("MCP 服务：运行中 · pid {}".format(snap["mcp_pid"]) if mcp_online
                    else "MCP 服务：已停止")
        web_text = ("DSH Web：运行中 · :{}".format(snap["web_port"]) if snap["web"]
                    else "DSH Web：未运行")
        panel_text = ("面板：运行中 · 活动任务 {}".format(snap["active"]) if snap["panel"]
                      else "面板：未连接")
        if op == "starting":
            mcp_item = MenuItem("MCP 服务正在启动…", None, enabled=False)
        elif op == "stopping":
            mcp_item = MenuItem("MCP 服务正在停止…", None, enabled=False)
        elif mcp_online:
            mcp_item = MenuItem("停止 MCP 服务", stop_mcp)
        else:
            mcp_item = MenuItem("启动 MCP 服务", start_mcp)
        items = [
            MenuItem(mcp_text, None, enabled=False),
            MenuItem(web_text, None, enabled=False),
            MenuItem(panel_text, None, enabled=False),
            Menu.SEPARATOR,
            MenuItem("打开控制面板", open_panel),
            MenuItem("语音输入…", voice_input, default=True),            Menu.SEPARATOR,
            mcp_item,
        ]
        if mcp_online and snap["active"] > 0 and not op:
            items.append(MenuItem("强制停止 MCP（仅断开观察）", force_stop_mcp))
        items += [Menu.SEPARATOR, MenuItem("退出全部程序…", exit_all)]
        return Menu(*items)

    icon = pystray.Icon("dsh-mcp-bridge", _icon_image(), "DSH MCP Bridge", build_menu())
    state["icon"] = icon

    def poll() -> None:
        while not stop.is_set():
            try:
                snap = snapshot()
                state["value"] = snap
                icon.title = (
                    ("MCP 运行中" if snap["mcp"] else "MCP 已停止")
                    + " · DSH Web " + ("运行中" if snap["web"] else "未运行"))
                icon.menu = build_menu()
                icon.update_menu()
            except Exception:  # noqa: BLE001
                pass
            stop.wait(4.0)

    def setup(ic):
        ic.visible = True
        threading.Thread(target=poll, name="tray-poll", daemon=True).start()

    try:
        icon.run(setup=setup)
    finally:
        stop.set()
        _remove_pid("tray.pid")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
