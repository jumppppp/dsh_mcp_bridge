#!/usr/bin/env python3
"""DSH MCP Bridge 控制台（由 main.py panel 启动）。

只需运行这一个程序，然后在浏览器里控制所有东西：

    python main.py panel              # http://127.0.0.1:8765
    python main.py panel --port 9000

面板能力：
  * 总览：统计、运行时信息、健康摘要
  * Agents：启动/继续/中断/关闭/释放/改名/回调，事件流（最终答案/进度/工具）
  * 服务管理：启动/停止/状态/日志
  * MCP：工具清单、DSH 注册状态、配置片段
  * 工作区：按目录聚合、一键在该目录启动
  * 回调：watch 结果文件浏览
  * 自检：doctor 检查项
  * 日志：MCP 日志尾部

面板在后台线程里持有与 MCP/CLI 同一个 Manager，因此页面上的状态就是
桥接的真实状态。默认只绑定 127.0.0.1。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from flask import Flask, Response, jsonify, render_template_string, request, send_file  # noqa: E402

from libs.core.config import resolve_dsh_cli, runtime_config  # noqa: E402
from libs.core.manager import ACTIVE, Manager  # noqa: E402
from libs.core.platform import APP_VERSION, locations, read_json, write_json  # noqa: E402
from libs.core.projection import project_list, status as project_status  # noqa: E402
from libs.ui.promptgen import build_prompt  # noqa: E402
from libs.transports.server import _TOOL_DEFS  # noqa: E402

VERSION = APP_VERSION


# ---------------------------------------------------------------------------
# Bridge service: one Manager on one event loop in a background thread
# ---------------------------------------------------------------------------

class BridgeService:
    def __init__(self) -> None:
        self.loop = asyncio.new_event_loop()
        self.ready = threading.Event()
        self.manager: Manager | None = None
        self.error: Exception | None = None
        self._thread = threading.Thread(target=self._run, name="bridge-loop", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        asyncio.set_event_loop(self.loop)
        try:
            self.manager = Manager(runtime_config())

            async def _boot() -> None:
                # MUST run inside the loop: _start_watchdog() and create_task()
                # need a running loop. Calling them before run_forever() raised
                # "no running event loop" (swallowed), leaked an un-awaited
                # auto_resume coroutine (RuntimeWarning) and left the panel
                # without stall detection / auto-resume.
                try:
                    self.manager._start_watchdog()
                    await self.manager.auto_resume()
                except Exception:  # noqa: BLE001 - watchdog/recovery are best effort
                    pass

            # loop.create_task schedules it to run as soon as the loop starts.
            self.loop.create_task(_boot())
        except Exception as error:  # noqa: BLE001
            self.error = error
            self.ready.set()
            return
        self.ready.set()
        self.loop.run_forever()

    def get_manager(self, timeout: float = 20.0) -> Manager:
        if not self.ready.wait(timeout):
            raise RuntimeError("bridge loop did not start")
        if self.error is not None:
            raise RuntimeError(f"bridge failed to start: {self.error}")
        if self.manager is None:
            raise RuntimeError("bridge manager is unavailable")
        return self.manager

    def call(self, coro, timeout: float = 60.0) -> Any:
        self.get_manager()
        future = asyncio.run_coroutine_threadsafe(coro, self.loop)
        return future.result(timeout)

    def shutdown(self) -> None:
        if self.manager is not None:
            try:
                self.call(self.manager.shutdown(), timeout=15)
            except Exception:  # noqa: BLE001
                pass
        self.loop.call_soon_threadsafe(self.loop.stop)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _system_dsh_version() -> str | None:
    """Version of the DSH on PATH (what ``dsh --version`` prints).

    ``dsh`` is a shell shim on Windows, so resolve the real npm package behind it
    instead of executing the shim directly.
    """
    import shutil as _shutil

    from ..core.config import _package_entry

    shim = _shutil.which("dsh")
    if shim:
        prefix = Path(shim).parent
        entry = _package_entry(prefix, "@deepseek-ai/dsh", "dsh")
        if entry is not None:
            try:
                return json.loads(
                    (entry.parent.parent / "package.json").read_text(encoding="utf-8")
                ).get("version")
            except (OSError, ValueError):
                pass
    # fallback for non-shim installs
    import subprocess as _sp

    try:
        out = _sp.run(["dsh", "--version"], shell=True, capture_output=True,
                      text=True, timeout=20,
                      creationflags=getattr(_sp, "CREATE_NO_WINDOW", 0))
        return (out.stdout or out.stderr or "").strip() or None
    except Exception:  # noqa: BLE001
        return None


def _runtime_info() -> dict:
    """Installed native DSH Web metadata; no independent Agent process."""
    from ..core import runtime021

    try:
        ver = None
        try:
            ver = json.loads(
                (runtime021.dsh_root() / "package.json").read_text(encoding="utf-8")
            ).get("version")
        except (OSError, ValueError):
            pass
        entry = runtime021.entry()
        from ..core.config import web_profile_patch
        profile = web_profile_patch().parent
        return {
            "command": ["node", str(entry)],
            "version": ver,
            "system_version": _system_dsh_version(),
            "store_version": ver,
            "coherent": True,
            "profile": str(profile),
            "profile_exists": web_profile_patch().is_file(),
            "state": str(locations().state),
            "database": str(locations().state / "state.sqlite"),
            "mode": "021",
        }
    except Exception as error:  # noqa: BLE001
        return {"error": str(error)}


def _mcp_info() -> dict:
    dsh_home = Path(os.environ.get("DSH_HOME") or (Path.home() / ".dsh"))
    candidates = [
        dsh_home / "profiles" / os.environ.get("DSH_PROFILE", "web") / "cordis.patch.yml",
        dsh_home / "profiles" / "web" / "cordis.patch.yml",
    ]
    patch_path = next((p for p in candidates if p.is_file()), None)
    registered = False
    snippet = ""
    if patch_path is not None:
        try:
            text = patch_path.read_text(encoding="utf-8")
            registered = "dsh_mcp_bridge" in text
            if registered:
                lines = text.splitlines()
                for index, line in enumerate(lines):
                    if "dsh-mcp-bridge" in line:
                        snippet = "\n".join(lines[max(0, index - 1): index + 16])
                        break
        except OSError:
            pass
    return {
        "registered": registered,
        "patch": str(patch_path) if patch_path else None,
        "server_name": "dsh_mcp_bridge",
        "tools": [{"name": t.name, "description": (t.description or "").split("\n")[0]} for t in _TOOL_DEFS],
        "snippet": snippet,
    }


def _callbacks() -> list[dict]:
    from datetime import datetime, timezone
    from ..core.diagnostics import error_message
    directory = locations().state / "callbacks"
    if not directory.is_dir():
        return []
    items = []
    for path in directory.glob("*.json"):
        try:
            stat = path.stat()
            payload = json.loads(path.read_text(encoding="utf-8"))
            items.append({
                "name": path.name,
                "path": str(path),
                "mtime": datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat().replace("+00:00", "Z"),
                "mtime_epoch_ms": int(stat.st_mtime * 1000),
                "callback_written_at": payload.get("callback_written_at") or payload.get("completed_at"),
                "task_completed_at": payload.get("task_completed_at"),
                "delivery": payload.get("delivery") or {"file": "written", "mcp": "not_recorded", "webhook": "not_recorded", "codex": "not_recorded"},
                "error": error_message(payload),
                "size": stat.st_size,
                "status": payload.get("status"),
                "agent_id": payload.get("agent_id"),
                "answer": (payload.get("answer") or "")[:200],
            })
        except (OSError, ValueError):
            continue
    items.sort(key=lambda item: item["mtime_epoch_ms"], reverse=True)
    return items


def _profiles() -> list[dict]:
    home = Path(os.environ.get("DSH_HOME") or (Path.home() / ".dsh")) / "profiles"
    if not home.is_dir():
        return []
    return [
        {"name": p.name, "path": str(p), "has_patch": (p / "cordis.patch.yml").is_file()}
        for p in sorted(home.iterdir())
        if p.is_dir() and not p.name.startswith(".")
    ]


def service_call(fn, *args, **kwargs):
    """Run a blocking service helper without holding the Flask worker."""
    import concurrent.futures

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(fn, *args, **kwargs).result(timeout=60)


def _json_error(message: str, code: int = 400):
    return jsonify({"error": message}), code


# -- call log --------------------------------------------------------------

def _utc_now() -> str:
    """UTC timestamp with a Z suffix; the UI converts it to local time."""
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _memos_file() -> Path:
    return locations().state / "memos.json"


def _load_memos() -> list[dict]:
    path = _memos_file()
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        rows = data.get("memos") if isinstance(data, dict) else data
        return [m for m in (rows or []) if isinstance(m, dict) and m.get("id")]
    except (OSError, ValueError):
        return []


def _save_memos(memos: list[dict]) -> None:
    write_json(_memos_file(), {"memos": memos})


def _calls_file() -> Path:
    return locations().state / "panel_calls.jsonl"


def _record_call(action: str, agent_id: str | None = None, detail: dict | None = None) -> None:
    entry = {
        "time": _utc_now(),
        "action": action,
        "agent_id": agent_id,
        "detail": detail or {},
    }
    try:
        path = _calls_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError:
        pass


def _recent_calls(limit: int = 100) -> list[dict]:
    """面板 API 操作 + MCP 工具调用合并（按时间倒序）。"""
    sources = [(_calls_file(), "panel")]
    mcp_path = locations().state / "mcp_calls.jsonl"
    if mcp_path.is_file():
        sources.append((mcp_path, "mcp"))
    items: list[dict] = []
    for path, source in sources:
        if not path.is_file():
            continue
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines()[-limit:]:
            try:
                item = json.loads(line)
                if source == "mcp":
                    item = {"time": item.get("time", ""), "action": item.get("tool", ""),
                            "agent_id": item.get("session_id") or None,
                            "detail": {"ok": item.get("ok"), "error": item.get("error", "")},
                            "source": "mcp"}
                else:
                    item["source"] = source
                items.append(item)
            except ValueError:
                continue
    items.sort(key=lambda x: str(x.get("time", "")), reverse=True)
    return items[:limit]


# -- model catalog ---------------------------------------------------------

# -- sessions --------------------------------------------------------------

def _bridge_sessions(manager: Manager) -> list[dict]:
    rows = []
    for agent in manager.list():
        rows.append({
            "id": agent["id"],
            "name": agent.get("name") or "",
            "status": agent.get("status") or "",
            "cwd": agent.get("cwd") or "",
            "provider": agent.get("provider"),
            "model": agent.get("model"),
            "external": bool(agent.get("external")),
            "updated_at": agent.get("updated_at"),
            "source": "bridge",
        })
    return rows


# ---------------------------------------------------------------------------
# Flask app
# ---------------------------------------------------------------------------

_BACKUP_SCHEDULER_STARTED = False


def _backup_scheduler_loop() -> None:
    """定时打包线程：每 60s 检查一次是否到期；异常不致命。"""
    from libs.core import dsh_pack

    time.sleep(20)
    while True:
        try:
            settings = dsh_pack.load_settings()
            if dsh_pack.due(settings):
                dsh_pack.rotate(settings)
        except Exception:  # noqa: BLE001
            pass
        time.sleep(60)


def start_backup_scheduler() -> bool:
    global _BACKUP_SCHEDULER_STARTED
    if _BACKUP_SCHEDULER_STARTED:
        return False
    _BACKUP_SCHEDULER_STARTED = True
    threading.Thread(target=_backup_scheduler_loop, daemon=True,
                     name="dsh-backup-scheduler").start()
    return True


def create_app(service: BridgeService | None = None) -> Flask:
    service = service or BridgeService()
    app = Flask(__name__)
    cache, cache_locks, cache_guard = {}, {}, threading.Lock()
    def read_cached(key, loader, ttl=10):
        with cache_guard:
            lock = cache_locks.setdefault(key, threading.Lock())
        with lock:
            now = time.monotonic()
            entry = cache.get(key)
            if entry and now - entry[0] < ttl:
                return entry[1]
            value = loader()
            cache[key] = (time.monotonic(), value)
            return value

    def launch_defaults(cwd=None):
        from ..core.preferences import snapshot, resolve
        state = Path(manager().config.database).parent
        data = snapshot(state=state)
        return {**data, "effective": resolve({"cwd": cwd}, state)}

    def model_catalog():
        return read_cached("models", lambda: service.call(manager().external.web_model_catalog(), timeout=8), 20)

    @app.get("/api/launch-options")
    def launch_options():
        data = launch_defaults(request.args.get("cwd"))
        try:
            catalog = model_catalog()
            data["catalog"] = catalog
            default = catalog.get("default") or {}
            rows = []
            for group in catalog.get("groups") or []:
                for model in group.get("models") or []:
                    reasoning = model.get("reasoning") or {}
                    efforts = [{
                        "id": item.get("id"),
                        "name": item.get("name") or item.get("id"),
                        "description": item.get("description") or "",
                        "default": item.get("id") == reasoning.get("defaultEffort"),
                    } for item in (reasoning.get("efforts") or [])]
                    rows.append({
                        "provider": group.get("id"),
                        "provider_name": group.get("name") or group.get("id"),
                        "model": model.get("id"),
                        "model_name": model.get("name") or model.get("id"),
                        "default": group.get("id") == default.get("provider") and model.get("id") == default.get("model"),
                        "efforts": efforts,
                        "default_effort": reasoning.get("defaultEffort") or "",
                    })
            data["models"] = rows
            data["default_model"] = default
            inventory = read_cached("inventory", lambda: service.call(manager().external.web_inventory(), timeout=8), 30)
            data["presets"] = [{
                "id": row.get("id"),
                "default": bool(row.get("default")),
                "plugins": len(row.get("plugins") or []),
            } for row in inventory.get("agent_presets", [])]
        except Exception:
            data.update(catalog={}, presets=[], models=[], default_model={}, runtime_available=False)
        else:
            data["runtime_available"] = True
        return jsonify(data)

    @app.get("/api/workspace-defaults")
    def get_workspace_defaults():
        from ..core.preferences import snapshot
        return jsonify(snapshot(request.args.get("cwd") or launch_defaults()["effective"]["cwd"], Path(manager().config.database).parent))

    @app.put("/api/workspace-defaults")
    def save_workspace_defaults():
        from ..core.preferences import save, default_workspace, load
        payload = request.get_json(silent=True) or {}
        state = Path(manager().config.database).parent
        cwd = payload.get("cwd") or default_workspace(load(state))
        value = save(cwd, payload.get("settings", {}), payload.get("make_default"), state)
        _record_call("workspace_defaults_saved", detail={"cwd": cwd})
        return jsonify(value)

    @app.get("/api/skills")
    def skill_resources():
        from ..core.skill_catalog import catalog
        return jsonify(catalog(request.args.get("name")))

    app.config["JSON_AS_ASCII"] = False
    token = os.environ.get("DSH_PANEL_TOKEN", "").strip()

    @app.before_request
    def _auth() -> Response | None:
        from urllib.parse import urlsplit
        if not token and urlsplit(request.host_url).hostname not in ("127.0.0.1", "localhost", "::1"):
            return _json_error("Panel authentication required for non-loopback access", 403)
        if request.path.startswith("/api") and request.method in ("POST", "PUT", "PATCH", "DELETE"):
            origin = request.headers.get("Origin")
            if origin and origin.rstrip("/") != request.host_url.rstrip("/"):
                return _json_error("Cross-origin operation refused", 403)
            if not request.is_json:
                return _json_error("JSON content type required", 415)
        if not token or not request.path.startswith("/api"):
            return None
        supplied = request.headers.get("X-Panel-Token") or request.args.get("token")
        if supplied != token:
            return _json_error("invalid panel token", 401)
        return None

    _WEB_CONNECTION_PATHS = {"/api/web/status", "/api/web/url", "/api/web/launch"}

    @app.after_request
    def redact_response(response):
        # 默认脱敏历史日志/错误中的凭据；但 DSH Web 连接类接口按用户要求
        # 返回完整启动链接（含 token），便于直接从面板复制使用。
        if response.is_json and request.path not in _WEB_CONNECTION_PATHS:
            import re
            text = response.get_data(as_text=True)
            text = re.sub(r"(?i)(token=)[^&\s\"\\]+", r"\1[REDACTED]", text)
            text = re.sub(r"(?i)(Bearer\s+)[A-Za-z0-9._~-]+", r"\1[REDACTED]", text)
            response.set_data(text)
        return response

    def manager() -> Manager:
        return service.get_manager()

    # -- page -------------------------------------------------------------
    @app.get("/")
    def index() -> str:
        return render_template_string(PANEL_HTML, version=VERSION,
                                      tool_count=len(_TOOL_DEFS))

    # -- overview ---------------------------------------------------------
    @app.get("/api/overview")
    def overview() -> Response:
        from libs.ui.doctor import run_checks

        agents = manager().list()
        active = sum(1 for a in agents if a.get("status") in ACTIVE)
        completed = sum(1 for a in agents if a.get("status") == "completed")
        bad = sum(1 for a in agents if a.get("status") in ("error", "interrupted", "context_exhausted"))
        checks = read_cached("health", run_checks, 15)
        try:
            inventory = read_cached("inventory", lambda: service.call(manager().external.web_inventory(), timeout=8), 30)
        except Exception as error:
            inventory = {"supported": False, "reason": str(error), "entries": [], "agent_presets": []}
        from libs.transports.httpd import service_status as http_status

        return jsonify({
            "version": VERSION,
            "stats": {"total": len(agents), "active": active, "completed": completed, "bad": bad},
            "http": read_cached("http-status", http_status, 3),
            "runtime": read_cached("runtime", _runtime_info, 30),
            "inventory": inventory,
            "mcp": {"registered": _mcp_info()["registered"]},
            "health": {"ok": all(c["status"] != "error" for c in checks), "checks": checks},
            "recent": [project_status(a) for a in agents[:8]],
        })

    @app.get("/api/health")
    def health() -> Response:
        from libs.ui.doctor import run_checks

        checks = read_cached("health", run_checks, 15)
        return jsonify({
            "ok": all(c["status"] != "error" for c in checks),
            "checks": checks,
        })

    @app.get("/api/runtime")
    def runtime() -> Response:
        return jsonify({"runtime": read_cached("runtime", _runtime_info, 30), "profiles": _profiles(),
                        "execution": "native-web"})

    # -- agents -----------------------------------------------------------
    # -- memos -----------------------------------------------------------
    @app.get("/api/memos")
    def list_memos() -> Response:
        rows = _load_memos()
        query = (request.args.get("q") or "").strip().lower()
        if query:
            rows = [m for m in rows
                    if query in (m.get("title") or "").lower()
                    or query in (m.get("content") or "").lower()
                    or any(query in str(t).lower() for t in (m.get("tags") or []))]
        rows.sort(key=lambda m: (not m.get("pinned"), m.get("updated_at") or ""), reverse=False)
        rows.sort(key=lambda m: (0 if m.get("pinned") else 1, m.get("updated_at") or ""))
        return jsonify({"memos": rows, "total": len(_load_memos())})

    @app.post("/api/memos")
    def create_memo() -> Response:
        payload = request.get_json(silent=True) or {}
        title = (payload.get("title") or "").strip() or "未命名备忘录"
        content = payload.get("content") or ""
        tags = [str(t).strip() for t in (payload.get("tags") or []) if str(t).strip()]
        import uuid as _uuid

        now = _utc_now()
        memo = {
            "id": str(_uuid.uuid4()),
            "title": title,
            "content": content,
            "tags": tags,
            "pinned": bool(payload.get("pinned")),
            "created_at": now,
            "updated_at": now,
        }
        memos = _load_memos()
        memos.insert(0, memo)
        _save_memos(memos)
        _record_call("memo_create", detail={"title": title})
        return jsonify(memo), 201

    @app.put("/api/memos/<memo_id>")
    def update_memo(memo_id: str) -> Response:
        payload = request.get_json(silent=True) or {}
        memos = _load_memos()
        memo = next((m for m in memos if m["id"] == memo_id), None)
        if memo is None:
            return _json_error("memo not found", 404)
        if "title" in payload:
            memo["title"] = (payload.get("title") or "").strip() or memo["title"]
        if "content" in payload:
            memo["content"] = payload.get("content") or ""
        if "tags" in payload:
            memo["tags"] = [str(t).strip() for t in (payload.get("tags") or []) if str(t).strip()]
        if "pinned" in payload:
            memo["pinned"] = bool(payload.get("pinned"))
        memo["updated_at"] = _utc_now()
        _save_memos(memos)
        _record_call("memo_update", detail={"title": memo["title"]})
        return jsonify(memo)

    @app.delete("/api/memos/<memo_id>")
    def delete_memo(memo_id: str) -> Response:
        memos = _load_memos()
        kept = [m for m in memos if m["id"] != memo_id]
        if len(kept) == len(memos):
            return _json_error("memo not found", 404)
        _save_memos(kept)
        _record_call("memo_delete", detail={"id": memo_id})
        return jsonify({"deleted": True, "id": memo_id})

    # -- preamble (前置提示词) -------------------------------------------
    # -- completion webhook ------------------------------------------------
    # -- Codex App Server callback (optional fourth channel) ---------------
    @app.get("/api/codex-callback")
    def get_codex_callback() -> Response:
        from ..core import codex_callback

        config = codex_callback.load_config(locations().state)
        try:
            detected = codex_callback.detect_backend(locations().state)
        except Exception:  # noqa: BLE001
            detected = {"mode": "sync"}
        return jsonify({**config, "codex_version": codex_callback.codex_version(),
                        "detected": detected})

    @app.put("/api/codex-callback")
    def put_codex_callback() -> Response:
        from ..core import codex_callback

        payload = request.get_json(silent=True) or {}
        payload.setdefault("codexVersion", codex_callback.codex_version())
        result = codex_callback.save_config(locations().state, payload)
        _record_call("codex_callback_save", detail={"enabled": result["enabled"]})
        return jsonify(result)

    @app.get("/api/webhook")
    def get_webhook() -> Response:
        from ..core import notify

        return jsonify(notify.load_webhook(locations().state))

    @app.put("/api/webhook")
    def put_webhook() -> Response:
        from ..core import notify

        payload = request.get_json(silent=True) or {}
        url = (payload.get("url") or "").strip()
        if url and not (url.startswith("http://") or url.startswith("https://")):
            return _json_error("url must start with http:// or https://")
        result = notify.save_webhook(locations().state, url,
                                     bool(payload.get("enabled", True)),
                                     payload.get("secret") or "")
        _record_call("webhook_save", detail={"enabled": result["enabled"], "url": url[:80]})
        return jsonify(result)

    # -- stall action (warn | interrupt) -----------------------------------
    @app.get("/api/stall-action")
    def get_stall_action() -> Response:
        path = locations().state / "stall.json"
        persisted = ""
        try:
            if path.is_file():
                persisted = str(json.loads(path.read_text(encoding="utf-8")).get("action") or "")
        except (OSError, ValueError):
            persisted = ""
        env = os.environ.get("DSH_SUBAGENT_STALL_ACTION", "").strip().lower()
        return jsonify({"persisted": persisted or "", "env": env,
                        "effective": "interrupt" if (env or persisted) == "interrupt" else "warn"})

    @app.put("/api/stall-action")
    def put_stall_action() -> Response:
        payload = request.get_json(silent=True) or {}
        action = str(payload.get("action") or "").strip().lower()
        if action not in ("warn", "interrupt"):
            return _json_error("action must be warn or interrupt")
        path = locations().state / "stall.json"
        path.write_text(json.dumps({"action": action}, ensure_ascii=False), encoding="utf-8")
        _record_call("stall_action_save", detail={"action": action})
        return jsonify({"action": action, "note": "对之后启动/重启的服务生效；当前进程需重启后生效"})

    @app.get("/api/preamble")
    def get_preamble() -> Response:
        from ..core import preamble

        data = preamble.load_preamble()
        return jsonify({
            "template": data.get("template", ""),
            "enabled": data.get("enabled", True),
            "scope": data.get("scope", preamble.DEFAULT_SCOPE),
            "default_template": preamble.DEFAULT_TEMPLATE,
        })

    @app.put("/api/preamble")
    def put_preamble() -> Response:
        from ..core import preamble

        payload = request.get_json(silent=True) or {}
        template = payload.get("template")
        if template is None:
            return _json_error("template is required")
        result = preamble.save_preamble(
            template, bool(payload.get("enabled", True)),
            payload.get("scope") or preamble.DEFAULT_SCOPE,
        )
        _record_call("preamble_save", detail={"enabled": result.get("enabled")})
        return jsonify(result)

    @app.get("/api/agents")
    def list_agents() -> Response:
        rows, summary = project_list(
            manager().list(),
            full=request.args.get("legacy") == "1",
            limit=int(request.args.get("limit", 100)),
            state=request.args.get("status") or None,
            match=request.args.get("match") or None,
        )
        # 运行中的任务附加实时活动（思考中/工具X/等待响应 + 最近事件时间），
        # 任务列表右侧一列即可看到"正在干嘛"，无需打开详情。
        for row in rows:
            if row.get("status") in ("starting", "running", "interrupting"):
                row["activity"] = _activity_now(row["id"])
        return jsonify({"agents": rows, "summary": summary})

    @app.post("/api/agents")
    def start_agent() -> Response:
        payload = request.get_json(silent=True) or {}
        task = (payload.get("task") or "").strip()
        cwd = (payload.get("cwd") or "").strip()
        if not task:
            return _json_error("task is required")
        agent = service.call(manager().start({
            "task": task, "cwd": cwd, "workspace_id": payload.get("workspace_id"),
            "name": payload.get("name") or None,
            "model": payload.get("model") or None,
            "provider": payload.get("provider") or None,
            "effort": payload.get("effort") or None,
            "preset": payload.get("preset") or None,
            "permission": payload.get("permission") or None,
        }))
        return jsonify(project_status(agent)), 201

    @app.get("/api/agents/<agent_id>")
    def get_agent(agent_id: str) -> Response:
        return jsonify(project_status(manager().get(agent_id), full=True))

    def _activity_now(agent_id: str) -> dict | None:
        """Live activity of a running agent derived from its newest real event."""
        try:
            data = manager().events(agent_id, limit=6, latest=True)
        except Exception:  # noqa: BLE001
            return None
        events = [e for e in (data.get("events") or []) if e.get("type") != "stalled"]
        if not events:
            return None
        last = events[-1]
        typ = str(last.get("type") or "")
        payload = last.get("data") or {}
        if typ == "tool/call":
            return {"label": "正在调用工具", "detail": str(payload.get("name") or ""),
                    "since": last.get("time")}
        if typ == "step/start":
            return {"label": "思考中", "detail": "", "since": last.get("time")}
        if typ == "turn/start":
            return {"label": "等待模型响应", "detail": "", "since": last.get("time")}
        if typ == "assistant/message":
            return {"label": "整理回复", "detail": "", "since": last.get("time")}
        if typ == "tool/result":
            message = payload.get("message") if isinstance(payload.get("message"), dict) else {}
            source = (message.get("source") or {}) if isinstance(message, dict) else {}
            return {"label": "处理工具结果", "detail": str(source.get("name") or ""),
                    "since": last.get("time")}
        return {"label": "正在处理", "detail": typ, "since": last.get("time")}

    def _session_system_prompt(agent_id: str) -> str:
        """First system/message text from the session log (DSH shows it as the
        initial system prompt). Best effort; never breaks the trace."""
        try:
            import zstandard as zstd

            from libs.core.dsh_pack import dsh_home
            roots = [dsh_home() / "sessions",
                     Path(__file__).resolve().parent.parent.parent / "data" / "dsh-home-bridge" / "sessions"]
            for root in roots:
                for path in root.glob("**/{}/session.v4.jsonl.zstd".format(agent_id)):
                    raw = path.read_bytes()
                    dctx = zstd.ZstdDecompressor()
                    frames, pos = [], 0
                    while pos < len(raw):
                        obj = dctx.decompressobj()
                        frames.append(obj.decompress(raw[pos:]))
                        used = len(raw[pos:]) - len(obj.unused_data)
                        if used <= 0:
                            break
                        pos += used
                    text = b"".join(frames).decode("utf-8", "replace")
                    import json as _json

                    for line in text.splitlines():
                        if not line.strip():
                            continue
                        try:
                            row = _json.loads(line)
                        except ValueError:
                            continue
                        if row.get("type") != "system/message":
                            continue
                        data = row.get("data") or {}
                        message = data.get("message") or {}
                        content = message.get("content") if isinstance(message, dict) else None
                        blocks = content if isinstance(content, list) else []
                        parts = [b.get("text", "") for b in blocks if isinstance(b, dict) and b.get("type") == "text"]
                        if parts and "".join(parts).strip():
                            return "".join(parts)[:1500]
                    return ""
        except Exception:  # noqa: BLE001
            return ""
        return ""

    def _parse_event_ms(value) -> int:
        if value is None:
            return 0
        if isinstance(value, (int, float)):
            return int(value)
        try:
            text = str(value).strip()
            if text.lower().endswith("z"):
                text = text[:-1] + "+00:00"
            from datetime import datetime as _dt

            return int(_dt.fromisoformat(text).timestamp() * 1000)
        except Exception:  # noqa: BLE001
            return 0

    @app.get("/api/agents/<agent_id>/chat")
    def agent_chat(agent_id: str) -> Response:
        """Conversation stream: what the client sent / DSH replied / tool calls.

        ``?before=<seq>`` returns the newest events STRICTLY older than the
        cursor (chronological), so long sessions can page back to the start
        instead of silently truncating at the newest 500 events.
        """
        # events() is synchronous; call it directly instead of through the loop.
        before = int(request.args.get("before", 0) or 0)
        data = manager().events(agent_id, limit=500, latest=(before <= 0), before=before or None)
        agent = manager().get(agent_id)
        items = []
        for event in data.get("events", []):
            typ = event["type"]
            ev_data = event.get("data") or {}
            if typ == "bridge/prompt":
                items.append({"role": "user", "text": str(ev_data.get("task") or "")[:4000],
                              "time": event["time"], "seq": event.get("seq")})
            elif typ == "assistant/message":
                items.append({"role": "assistant",
                              "text": str(ev_data.get("text") or "")[:6000],
                              "time": event["time"], "seq": event.get("seq"),
                              "usage": ev_data.get("usage")})
            elif typ == "tool/call":
                name = str(ev_data.get("name") or "")
                args = str(ev_data.get("arguments") or "")
                args = args[:220] + ("…" if len(args) > 220 else "")
                call_id = str(ev_data.get("callId") or "")
                items.append({"role": "tool", "name": name, "text": args,
                              "time": event["time"], "call_id": call_id,
                              "seq": event.get("seq")})
            elif typ == "tool/result":
                if items and items[-1]["role"] == "tool":
                    message = ev_data.get("message") or {}
                    content = message.get("content") if isinstance(message, dict) else None
                    summary = str(content or message)[:200]
                    items[-1]["result"] = summary + ("…" if len(summary) >= 200 else "")
                    start_ms = _parse_event_ms(items[-1].get("time"))
                    end_ms = _parse_event_ms(event.get("time"))
                    if start_ms and end_ms:
                        items[-1]["duration_ms"] = max(0, end_ms - start_ms)
            elif typ in ("state/set", "step/start", "turn/end"):
                items.append({"role": "meta", "text": typ,
                              "time": event["time"], "seq": event.get("seq"),
                              "detail": str(ev_data)[:120]})
        # current activity (DSH shows "what is happening now" while running)
        status = str(agent.get("status") or "")
        activity = None
        events = data.get("events") or []
        if status in ("starting", "running", "interrupting") and events:
            last = events[-1]
            last_type = last["type"]
            last_data = last.get("data") or {}
            if last_type == "tool/call":
                activity = {"kind": "tool", "name": str(last_data.get("name") or ""),
                            "since": last.get("time"), "label": "正在调用工具"}
            elif last_type == "step/start":
                activity = {"kind": "thinking", "since": last.get("time"), "label": "思考中"}
            elif last_type == "turn/start":
                activity = {"kind": "turn", "since": last.get("time"), "label": "等待模型响应"}
            elif last_type == "assistant/message":
                activity = {"kind": "reply", "since": last.get("time"), "label": "整理回复"}
            else:
                activity = {"kind": "other", "since": last.get("time"),
                            "label": "正在处理", "detail": last_type}
        events_list = data.get("events") or []
        next_before = events_list[0]["seq"] if events_list else 0
        return jsonify({"chat": items, "count": len(items), "status": status,
                        "activity": activity, "stalled": bool(agent.get("stalled")),
                        "stalled_since": agent.get("stalled_since"),
                        "created_at": agent.get("created_at"),
                        "updated_at": agent.get("updated_at"),
                        "next_before": next_before,
                        "has_more": manager().has_events_before(agent_id, next_before),
                        "total": manager().count_events(agent_id)})

    @app.get("/api/agents/<agent_id>/trace")
    def agent_trace(agent_id: str) -> Response:
        """Per-turn execution records: tool calls paired with results/durations,
        steps, approvals, boundaries. Chat text (user/assistant messages) is
        intentionally NOT repeated here — it lives in the 对话 tab only; the
        事件 tab shows the raw event stream."""
        before = int(request.args.get("before", 0) or 0)
        data = manager().events(agent_id, limit=800, latest=(before <= 0), before=before or None)
        agent = manager().get(agent_id)
        first_seq = (data.get("events") or [{}])[0].get("seq") or 0
        turns: list[dict] = []
        current = None
        pending: dict[str, dict] = {}

        def new_turn(number) -> dict:
            turn = {"turn": number, "records": []}
            turns.append(turn)
            return turn

        def record(kind: str, **fields) -> dict:
            nonlocal current
            if current is None:
                current = new_turn(None)
            row = {"kind": kind, "time": fields.pop("time", None), **fields}
            current["records"].append(row)
            return row

        for event in data.get("events", []):
            typ = event["type"]
            d = event.get("data") or {}
            t = event.get("time")
            if typ == "turn/start":
                current = new_turn(d.get("turn"))
                current["started_at"] = t
                current["records"].append({"kind": "boundary", "label": "轮次开始", "time": t})
            elif typ == "turn/end":
                if current is not None:
                    current["ended_at"] = t
                    current["records"].append({"kind": "boundary", "label": "轮次结束", "time": t})
            elif typ == "step/start":
                record("step", label="步骤 {}".format(d.get("step") or ""), time=t)
            elif typ == "system/message":
                message = d.get("message") or {}
                content = message.get("content") if isinstance(message, dict) else None
                text = str(content or message)[:800]
                if text.strip():
                    record("system", label="系统", text=text, time=t)
            elif typ == "bridge/prompt":
                # 对话内容只在「对话」标签显示；轨迹不重复。
                continue
            elif typ == "assistant/message":
                # 同上：助手消息属于对话，不进轨迹表。
                continue
            elif typ == "tool/call":
                call_id = str(d.get("callId") or "")
                row = record("tool", name=str(d.get("name") or ""),
                             args=str(d.get("arguments") or "")[:400],
                             call_id=call_id, time=t, status="running", duration_ms=None)
                if call_id:
                    pending[call_id] = row
            elif typ == "tool/result":
                message = d.get("message") or {}
                source = message.get("source") if isinstance(message, dict) else {}
                call_id = str((source or {}).get("callId") or "")
                content = message.get("content") if isinstance(message, dict) else None
                row = pending.pop(call_id, None) if call_id else None
                if row is None:
                    row = record("tool", name=str((source or {}).get("name") or "tool"),
                                 args="", call_id=call_id, time=t, status="done", duration_ms=None)
                row["result"] = str(content or message)[:1200]
                row["status"] = "done"
                row["ended_at"] = t
                start_ms = _parse_event_ms(row.get("time"))
                end_ms = _parse_event_ms(t)
                row["duration_ms"] = max(0, end_ms - start_ms) if start_ms and end_ms else None
            elif typ in ("approval/asked", "approval/decided", "approval/policy", "permission/preset", "sandbox/mode"):
                record("approval", label=typ, detail=str(d)[:200], time=t)
            elif typ in ("compaction/start", "compaction/end", "compaction/summary"):
                record("compaction", label=typ, detail=str(d)[:200], time=t)
            elif typ == "interrupted":
                record("interrupt", label="中断", detail=str(d.get("reason") or "")[:160], time=t)
            elif typ == "stalled":
                # 连续停滞只保留一条，避免每 3 分钟刷屏（真实信号在活动条/事件页）
                if current is not None and current["records"] and current["records"][-1]["kind"] == "stall":
                    continue
                record("stall", label="停滞", detail=str(d)[:160], time=t)
        prompt_text = _session_system_prompt(agent_id)
        if prompt_text:
            if turns:
                turns[0]["records"].insert(0, {"kind": "system", "label": "初始系统提示词",
                                               "text": prompt_text, "time": turns[0].get("started_at")})
            else:
                turns.insert(0, {"turn": None, "records": [{"kind": "system", "label": "初始系统提示词",
                                                             "text": prompt_text, "time": None}]})
        return jsonify({
            "trace": turns,
            "status": agent.get("status"),
            "stalled": bool(agent.get("stalled")),
            "stalled_since": agent.get("stalled_since"),
            "finish_reason": agent.get("finish_reason"),
            "started_at": agent.get("created_at"),
            "updated_at": agent.get("updated_at"),
            "next_before": first_seq,
            "has_more": manager().has_events_before(agent_id, first_seq),
            "total": manager().count_events(agent_id),
        })

    @app.get("/api/agents/<agent_id>/events")
    def get_events(agent_id: str) -> Response:
        before = int(request.args.get("before", 0) or 0)
        result = manager().public_events(
            agent_id,
            after=int(request.args.get("after", 0)),
            limit=int(request.args.get("limit", 60)),
            before=before or None,
            include_progress=request.args.get("progress") == "1",
            include_tool_events=request.args.get("tools") == "1",
            max_chars=int(request.args.get("max_chars", 20000)),
        )
        result["total"] = manager().count_events(agent_id)
        result["has_more"] = manager().has_events_before(agent_id, int(result.get("oldest_seq") or 0))
        return jsonify(result)

    @app.post("/api/agents/<agent_id>/resume")
    def resume_agent(agent_id: str) -> Response:
        """Continue an interrupted task on its original session."""
        payload = request.get_json(silent=True) or {}
        task = (payload.get("task") or "").strip()
        if not task:
            task = "请检查当前执行进度，继续完成本次任务，完成后汇报结果。"
        agent = manager().get(agent_id)
        if agent.get("status") not in ("interrupted", "idle", "completed"):
            return _json_error("只有 interrupted / idle / completed 的任务可恢复执行", 400)
        result = service.call(manager().followup(agent_id, task))
        _record_call("resume", agent_id, {"name": agent.get("name")})
        return jsonify(project_status(result))

    @app.post("/api/agents/<agent_id>/followup")
    def followup(agent_id: str) -> Response:
        payload = request.get_json(silent=True) or {}
        task = (payload.get("task") or "").strip()
        mode = payload.get("mode", "queue")
        if not task or mode not in ("queue", "steer"):
            return _json_error("task is required; mode must be queue or steer")
        return jsonify(project_status(service.call(manager().followup(agent_id, task, mode, False))))

    async def call_interaction_bridge(arguments: dict) -> dict:
        from datetime import timedelta
        from mcp.client.streamable_http import streamablehttp_client
        from mcp import ClientSession
        from libs.transports import httpd
        host, port = httpd.address()
        if host not in ("127.0.0.1", "localhost", "::1"):
            raise ValueError("Interaction relay requires a local MCP endpoint")
        token = httpd.token_file().read_text(encoding="utf-8").strip()
        address = "[::1]" if host == "::1" else host
        async def invoke():
            async with streamablehttp_client(f"http://{address}:{port}/mcp", headers={"Authorization": "Bearer " + token}) as (read, write, _):
                async with ClientSession(read, write, read_timeout_seconds=timedelta(seconds=35)) as client:
                    await client.initialize()
                    result = await client.call_tool("dsh_session", arguments)
                    text = next((item.text for item in result.content if item.type == "text"), "{}")
                    if result.isError:
                        raise ValueError(text[:300])
                    return json.loads(text)
        return await asyncio.wait_for(invoke(), timeout=40)

    @app.route("/api/session-interactions/<session_id>", methods=["GET", "POST"])
    def session_interactions(session_id: str) -> Response:
        payload = request.get_json(silent=True) or {} if request.method == "POST" else {}
        action = payload.get("action", "interactions")
        if request.method == "GET":
            action = "interactions"
        if action not in ("interactions", "interaction_enable", "interaction_disable", "interaction_reply"):
            return _json_error("Invalid interaction action")
        arguments = {"action": action, "session_id": session_id}
        for key in ("interaction_id", "decision", "answers", "confirm"):
            if key in payload:
                arguments[key] = payload[key]
        try:
            return jsonify(service.call(call_interaction_bridge(arguments), timeout=45))
        except Exception as error:
            return _json_error(str(error)[:300], 502)

    @app.post("/api/agents/<agent_id>/interrupt")
    def interrupt(agent_id: str) -> Response:
        return jsonify(project_status(service.call(manager().interrupt(agent_id), timeout=180)))

    @app.post("/api/agents/<agent_id>/close")
    def close(agent_id: str) -> Response:
        return jsonify(project_status(service.call(manager().close(agent_id))))

    @app.post("/api/agents/<agent_id>/release")
    def release(agent_id: str) -> Response:
        return jsonify(service.call(manager().release(agent_id)))

    @app.post("/api/agents/<agent_id>/rename")
    def rename(agent_id: str) -> Response:
        name = ((request.get_json(silent=True) or {}).get("name") or "").strip()
        if not name:
            return _json_error("name is required")
        return jsonify(project_status(service.call(manager().rename(agent_id, name))))

    @app.post("/api/agents/<agent_id>/watch")
    def watch(agent_id: str) -> Response:
        async def _watch() -> dict:
            return manager().watch(agent_id)

        return jsonify(service.call(_watch()))

    @app.post("/api/agents/<agent_id>/unwatch")
    def unwatch(agent_id: str) -> Response:
        payload = request.get_json(silent=True) or {}
        return jsonify(service.call(manager().unwatch(agent_id, payload.get("output_dir"))))

    @app.delete("/api/agents/<agent_id>")
    def delete_agent(agent_id: str) -> Response:
        result = service.call(manager().delete(agent_id))
        _record_call("delete", agent_id, {"name": result.get("name")})
        return jsonify(result)

    @app.post("/api/safe-stop")
    def safe_stop() -> Response:
        """Interrupt all active tasks and wait for idle (restart protection)."""
        result = service.call(manager().stop_active(), timeout=180)
        _record_call("safe_stop", detail=result)
        return jsonify(result)

    @app.post("/api/agents/delete")
    def delete_agents() -> Response:
        payload = request.get_json(silent=True) or {}
        ids = [str(item) for item in (payload.get("ids") or []) if str(item).strip()]
        if not ids:
            return _json_error("ids is required")
        result = service.call(manager().delete_many(ids))
        _record_call("delete_many", detail={"count": result.get("deleted"), "ids": ids})
        return jsonify(result)

    # -- workspaces -------------------------------------------------------
    @app.get("/api/workspaces")
    def workspaces() -> Response:
        buckets: dict[str, dict] = {}
        for agent in manager().list():
            cwd = agent.get("cwd") or ""
            if not cwd:
                continue
            bucket = buckets.setdefault(cwd, {
                "cwd": cwd, "count": 0, "last": agent.get("updated_at"),
                "names": [], "exists": Path(cwd).is_dir(),
            })
            bucket["count"] += 1
            if agent.get("updated_at") and (bucket["last"] or "") < agent["updated_at"]:
                bucket["last"] = agent["updated_at"]
            if agent.get("name") and len(bucket["names"]) < 3:
                bucket["names"].append(agent["name"])
        rows = sorted(buckets.values(), key=lambda r: r["last"] or "", reverse=True)
        from ..core.preferences import snapshot
        settings = snapshot(state=Path(manager().config.database).parent)
        for entry in settings["workspaces"].values():
            cwd = entry["cwd"]
            if not any(row["cwd"] == cwd for row in rows):
                rows.append({"cwd": cwd, "count": 0, "last": None, "exists": Path(cwd).is_dir()})
        cwd = settings["default_workspace"]
        if not any(row["cwd"] == cwd for row in rows):
            rows.insert(0, {"cwd": cwd, "count": 0, "last": None, "exists": Path(cwd).is_dir()})
        try:
            native = read_cached("native-workspaces", lambda: service.call(manager().external.web_workspaces(), timeout=8), 10)
            for entry in native.get("workspaces", []):
                cwd = entry.get("path")
                if cwd and not any(row["cwd"] == cwd for row in rows):
                    rows.append({"cwd": cwd, "workspace_id": entry.get("workspaceId"), "count": len(entry.get("sessionIds", [])), "last": None, "exists": Path(cwd).is_dir()})
        except Exception:
            pass
        return jsonify({"workspaces": rows, "default_workspace": settings["default_workspace"]})

    # -- callbacks --------------------------------------------------------
    @app.get("/api/callbacks")
    def callbacks() -> Response:
        from ..core import codex_callback, notify
        state = locations().state
        return jsonify({"callbacks": _callbacks(), "channels": {
            "file": "watch-result-file", "mcp": "connection-dependent; receipt not recorded",
            "codex_enabled": bool(codex_callback.load_config(state).get("enabled")),
            "webhook_enabled": bool(notify.load_webhook(state).get("enabled")),
        }})

    @app.get("/api/callbacks/<name>")
    def callback_content(name: str) -> Response:
        if "/" in name or "\\" in name or name.startswith("."):
            return _json_error("invalid callback name", 400)
        path = locations().state / "callbacks" / name
        if not path.is_file():
            return _json_error("callback not found", 404)
        return Response(path.read_text(encoding="utf-8", errors="replace"), mimetype="application/json")

    # -- mcp --------------------------------------------------------------
    @app.get("/api/mcp")
    def mcp() -> Response:
        return jsonify(_mcp_info())

    # -- services -----------------------------------------------------------
    from ..transports.web_control import WebControl, OperationBusy
    web_control = WebControl(locations().state)

    @app.get("/api/web/operation")
    def web_operation():
        return jsonify(web_control.snapshot())

    @app.post("/api/web/start")
    def web_start_operation():
        payload = request.get_json(silent=True) or {}
        try:
            operation = web_control.start(payload.get("port", 3080))
        except OperationBusy as error:
            return _json_error(str(error), 409)
        except ValueError as error:
            return _json_error(str(error), 400)
        _record_call("web_start_requested", detail={"operation_id": operation["id"]})
        return jsonify(operation), 202

    @app.post("/api/web/stop")
    def web_stop_operation():
        payload = request.get_json(silent=True) or {}
        try:
            operation = web_control.stop(payload.get("confirm"))
        except OperationBusy as error:
            return _json_error(str(error), 409)
        except ValueError as error:
            return _json_error(str(error), 400)
        _record_call("web_stop_requested", detail={"operation_id": operation["id"]})
        return jsonify(operation), 202

    @app.get("/api/web/status")
    def web_status() -> Response:
        from libs.transports import web_launch as web_module

        # 面板展示完整启动链接（含 token）：用户需要直接从面板复制使用
        return jsonify(web_module.status(locations().state, probe=True) if request.args.get("fresh") == "1"
                       else read_cached("web-status", lambda: web_module.status(locations().state, probe=True), 5))

    @app.post("/api/web/launch")
    def web_launch() -> Response:
        if web_control.snapshot()["state"] == "running":
            return _json_error("Web 启动/停止正在进行，请稍后重试", 409)
        from libs.transports import web_launch as web_module

        payload = request.get_json(silent=True) or {}
        try:
            result = web_module.launch(locations().state, port=int(payload.get("port") or 3080))
        except Exception as error:  # noqa: BLE001
            return _json_error(str(error))
        for key in ("web-status", "models", "inventory", "native-workspaces"):
            cache.pop(key, None)
        _record_call("web_launch", detail=result)
        return jsonify(result)

    @app.put("/api/web/url")
    def web_url() -> Response:
        if web_control.snapshot()["state"] == "running":
            return _json_error("Web 启动/停止正在进行，请稍后保存连接", 409)
        from libs.transports import web_launch as web_module

        payload = request.get_json(silent=True) or {}
        try:
            result = web_module.save_url(locations().state, str(payload.get("url") or ""))
        except Exception as error:  # noqa: BLE001
            return _json_error(str(error))
        for key in ("web-status", "models", "inventory", "native-workspaces"):
            cache.pop(key, None)
        return jsonify(result)

    @app.get("/api/web/launch-config")
    def web_launch_config_get() -> Response:
        from libs.transports import web_launch as web_module
        return jsonify({"command": web_module.launch_command_line(locations().state),
                        "default": web_module.DEFAULT_LAUNCH_COMMAND,
                        "autostart": web_module.read_autostart(locations().state)})

    @app.put("/api/web/launch-config")
    def web_launch_config_put() -> Response:
        from libs.transports import web_launch as web_module
        payload = request.get_json(silent=True) or {}
        try:
            result = web_module.write_launch_command(
                locations().state, str(payload.get("command") or ""),
                payload.get("autostart") if "autostart" in payload else None)
        except ValueError as error:
            return _json_error(str(error))
        _record_call("web_launch_config_save",
                     detail={"command": result.get("command"),
                             "autostart": result.get("autostart")})
        return jsonify(result)

    @app.get("/api/web/diagnostics")
    def web_diagnostics() -> Response:
        from libs.transports import web_launch as web_module
        from libs.core.secrets import read_secret_json

        state = locations().state
        log_path = state / "web-launch.log"
        tail: list[str] = []
        if log_path.is_file():
            try:
                tail = log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-200:]
            except OSError:
                pass
        record = {}
        try:
            record = read_secret_json(state / "web_launch.json")
        except Exception:  # noqa: BLE001
            record = {}
        return jsonify({
            "log_tail": "\n".join(tail),
            "exit": web_module.read_web_exit(state),
            "record": {k: record.get(k) for k in ("command", "started_at", "pid") if record.get(k) is not None},
        })

    @app.get("/api/http")
    def http_status() -> Response:
        from libs.transports.httpd import service_status

        return jsonify(read_cached("http-status", service_status, 3))

    @app.post("/api/http/<action>")
    def http_control(action: str) -> Response:
        from ..transports import httpd

        if action == "start":
            result = service_call(httpd.start_service)
            cache.pop("http-status", None)
            _record_call("http_start", detail={"started": result.get("started")})
            return jsonify(result)
        if action == "stop":
            payload = request.get_json(silent=True) or {}
            result = service_call(httpd.stop_service, force=bool(payload.get("force")))
            cache.pop("http-status", None)
            _record_call("http_stop", detail={"stopped": result.get("stopped"),
                                               "force": bool(payload.get("force"))})
            return jsonify(result)
        return _json_error(f"unknown http action: {action}", 404)

    @app.get("/api/http/logs")
    def http_logs() -> Response:
        path = locations().state / "http.log"
        lines = int(request.args.get("lines", 120))
        if not path.is_file():
            return jsonify({"lines": [], "path": str(path), "exists": False})
        text = path.read_text(encoding="utf-8", errors="replace").splitlines()
        return jsonify({"lines": text[-lines:], "path": str(path), "exists": True})

    # -- pulse / calls / models / sessions / prompt ------------------------
    @app.get("/api/pulse")
    def pulse() -> Response:
        from libs.transports.httpd import service_status as http_status

        agents = manager().list()
        active = [a for a in agents if a.get("status") in ACTIVE]
        return jsonify({
            "active": len(active),
            "total": len(agents),
            "running": [{"id": a["id"], "name": a.get("name"), "status": a["status"]} for a in active],
            "http": read_cached("http-status", http_status, 3),
        })

    @app.get("/api/calls")
    def calls() -> Response:
        return jsonify({"calls": _recent_calls(int(request.args.get("limit", 200)))})

    @app.get("/api/default-workspace")
    def default_workspace_api() -> Response:
        return jsonify({"path": launch_defaults()["effective"]["cwd"]})

    @app.get("/api/default-model")
    def default_model_api() -> Response:
        value = launch_defaults()["effective"]
        return jsonify({"provider": value.get("provider"), "model": value.get("model"), "selection_mode": "require-effective-match"})

    @app.get("/api/web/permission-presets")
    def web_permission_presets_route() -> Response:
        from libs.core.policy import KNOWN_PERMISSION_PRESETS

        fallback = [{"value": value, "name": value} for value in KNOWN_PERMISSION_PRESETS]
        try:
            catalog = service.call(manager().external.web_permission_presets())
        except Exception as error:  # noqa: BLE001
            return jsonify({"options": fallback, "fallback": True,
                            "error": str(error)[:160]})
        options = catalog.get("options") or fallback
        return jsonify({"options": options,
                        "defaultOptions": catalog.get("defaultOptions") or options,
                        "defaultPreset": catalog.get("defaultPreset")})

    # ---- DSH 打包 / 备份 / 还原 ----
    from libs.core import dsh_pack as _pack

    _backup_job = {"running": False, "kind": "", "progress": 0, "total": 0, "done": 0,
                   "bytes_done": 0, "bytes_total": 0, "current": "", "log": [],
                   "result": None, "error": "", "started_at": ""}

    def _backup_categories() -> list[dict]:
        rows = [{"id": name, "label": spec["label"], "default": bool(spec.get("default")),
                 "huge": bool(spec.get("huge")), "sensitive": bool(spec.get("sensitive"))}
                for name, spec in _pack.CATEGORIES.items()]
        names = [item["name"] for item in _pack.extra_categories()]
        if names:
            for row in rows:
                if row["id"] == "extras":
                    row["detail"] = "包含 " + "、".join(names[:6]) + ("…" if len(names) > 6 else "")
        return rows

    def _run_backup_job(kind: str, payload: dict) -> None:
        _backup_job.update({"running": True, "kind": kind, "progress": 0, "total": 0,
                            "done": 0, "bytes_done": 0, "bytes_total": 0, "current": "", "log": [],
                            "result": None, "error": "",
                            "started_at": time.strftime("%Y-%m-%dT%H:%M:%S")})
        try:
            if kind == "backup":
                _backup_job["current"] = "扫描文件…"
                def progress(done: int, total: int, _size: int, arc: str = "",
                             written_bytes: int = 0, total_bytes: int = 0) -> None:
                    log = _backup_job.setdefault("log", [])
                    if arc:
                        log.append(arc)
                        del log[:-8]
                    _backup_job.update({"done": done, "total": total,
                                        "progress": int(done * 100 / max(1, total)),
                                        "bytes_done": written_bytes, "bytes_total": total_bytes,
                                        "current": arc})
                def scan_progress(done: int, _arc: str = "") -> None:
                    _backup_job.update({"current": "扫描 " + str(done) + " 个文件…"})
                result = _pack.build(payload.get("categories"),
                                     name=payload.get("name"), progress=progress,
                                     scan_progress=scan_progress)
                if not result.get("files"):
                    _backup_job["error"] = "没有可打包的文件（检查分类或 DSH_HOME）"
                else:
                    _backup_job["result"] = result
                    _pack.prune()
            elif kind == "restore":
                result = _pack.restore(Path(payload["path"]), payload.get("categories"),
                                       confirm=True, safety=True)
                if payload.get("start_web"):
                    try:
                        from libs.transports import web_control
                        result["web_start"] = web_control.start(int(os.environ.get("DSH_WEB_PORT", "3080")))
                    except Exception as error:  # noqa: BLE001
                        result["web_start"] = {"error": str(error)[:200]}
                _backup_job["result"] = result
        except Exception as error:  # noqa: BLE001
            _backup_job["error"] = str(error)[:400]
        finally:
            _backup_job["running"] = False

    def _start_backup_job(kind: str, payload: dict) -> dict:
        if _backup_job.get("running"):
            return {"started": False, "reason": "已有备份/还原任务在运行"}
        threading.Thread(target=_run_backup_job, args=(kind, payload), daemon=True).start()
        return {"started": True, "kind": kind}

    @app.get("/api/backup/categories")
    def backup_categories_route() -> Response:
        return jsonify({"categories": _backup_categories(), "settings": _pack.load_settings()})

    @app.get("/api/backup/verify")
    def backup_verify_route() -> Response:
        from libs.core import migration

        name = (request.args.get("name") or "").strip()
        archive = _pack.backups_dir() / name if name else None
        try:
            return jsonify(migration.verify(archive if archive and archive.is_file() else None))
        except Exception as error:  # noqa: BLE001
            return _json_error(str(error)[:300])

    @app.post("/api/backup/fix")
    def backup_fix_route() -> Response:
        from libs.core import migration

        payload = request.get_json(silent=True) or {}
        actions = [item for item in (payload.get("actions") or []) if item in ("dirs", "token", "creds")]
        try:
            return jsonify(migration.fix(actions))
        except Exception as error:  # noqa: BLE001
            return _json_error(str(error)[:300])

    @app.get("/api/backup/preview")
    def backup_preview_route() -> Response:
        raw = (request.args.get("categories") or "").strip()
        categories = [item for item in raw.split(",") if item] or None
        try:
            return jsonify(_pack.preview_state(categories))
        except Exception as error:  # noqa: BLE001
            return _json_error(str(error)[:200])

    @app.get("/api/backup/settings")
    def backup_settings_get() -> Response:
        return jsonify(_pack.load_settings())

    @app.put("/api/backup/settings")
    def backup_settings_put() -> Response:
        payload = request.get_json(silent=True) or {}
        try:
            return jsonify(_pack.save_settings(payload))
        except Exception as error:  # noqa: BLE001
            return _json_error(str(error)[:200])

    @app.post("/api/backup/start")
    def backup_start() -> Response:
        payload = request.get_json(silent=True) or {}
        ids = payload.get("categories") or _pack.load_settings().get("categories")
        if not ids:
            return _json_error("未选择任何分类")
        return jsonify(_start_backup_job("backup", {"categories": ids, "name": payload.get("name")}))

    @app.get("/api/backup/job")
    def backup_job_route() -> Response:
        return jsonify(_backup_job)

    @app.get("/api/backup/list")
    def backup_list_route() -> Response:
        return jsonify({"backups": _pack.list_backups(), "dir": str(_pack.backups_dir())})

    _compare_job = {"running": False, "done": 0, "total": 0, "progress": 0,
                    "current": "", "result": None, "error": "", "name": ""}

    def _run_compare(name: str, categories: list[str] | None) -> None:
        _compare_job.update({"running": True, "done": 0, "total": 0, "progress": 0,
                             "current": "", "result": None, "error": "", "name": name})
        try:
            def progress(done: int, total: int, arc: str) -> None:
                _compare_job.update({"done": done, "total": total,
                                     "progress": int(done * 100 / max(1, total)),
                                     "current": arc})
            _compare_job["result"] = _pack.compare(_pack.backups_dir() / name, categories,
                                                    progress=progress)
        except Exception as error:  # noqa: BLE001
            _compare_job["error"] = str(error)[:300]
        finally:
            _compare_job["running"] = False

    @app.post("/api/backup/compare")
    def backup_compare_start() -> Response:
        payload = request.get_json(silent=True) or {}
        name = (payload.get("name") or "").strip()
        path = _pack.backups_dir() / name
        if not name or not path.is_file():
            return _json_error("备份不存在", 404)
        if _compare_job.get("running"):
            return _json_error("已有对比任务在运行", 409)
        threading.Thread(target=_run_compare, args=(name, payload.get("categories")),
                         daemon=True).start()
        return jsonify({"started": True, "name": name})

    @app.get("/api/backup/compare/job")
    def backup_compare_job_route() -> Response:
        return jsonify(_compare_job)

    @app.post("/api/backup/restore")
    def backup_restore_route() -> Response:
        payload = request.get_json(silent=True) or {}
        name = (payload.get("name") or "").strip()
        path = _pack.backups_dir() / name
        if not name or not path.is_file():
            return _json_error("备份不存在", 404)
        if payload.get("confirm") is not True:
            return _json_error("还原需要确认（confirm=true）")
        return jsonify(_start_backup_job("restore", {
            "path": str(path), "categories": payload.get("categories"),
            "start_web": bool(payload.get("start_web"))}))

    @app.get("/api/backup/download")
    def backup_download_route() -> Response:
        if request.remote_addr not in ("127.0.0.1", "::1"):
            return _json_error("仅允许本机下载", 403)
        name = (request.args.get("name") or "").strip()
        path = _pack.backups_dir() / name
        if not name or not path.is_file():
            return _json_error("备份不存在", 404)
        return send_file(str(path), as_attachment=True, download_name=name)

    @app.get("/api/models")
    def models() -> Response:
        try:
            catalog = model_catalog()
            rows = []
            for group in catalog.get("groups") or []:
                for model in group.get("models") or []:
                    rows.append({"provider": group.get("id"), "model": model.get("id"),
                                 "label": "{} / {}".format(group.get("name") or group.get("id"), model.get("name") or model.get("id"))})
            return jsonify({"models": rows})
        except Exception as error:
            return _json_error(str(error), 502)

    @app.get("/api/sessions")
    def sessions() -> Response:
        by_id = {row["id"]: row for row in _bridge_sessions(manager())}
        warning = None
        try:
            for item in service.call(manager().external.web_sessions()):
                by_id.setdefault(item["session_id"], {
                    "id": item["session_id"], "name": item.get("title") or "",
                    "status": "running" if item.get("running") else "idle",
                    "cwd": item.get("cwd"), "provider": item.get("provider"),
                    "model": item.get("model"), "external": True, "source": "dsh-web"})
        except Exception as error:
            warning = str(error)
        return jsonify({"sessions": list(by_id.values()), "warning": warning})

    # -- DSH Web sessions (direct Web API surface; no bridge attach needed) ----
    @app.get("/api/web-sessions")
    def web_sessions_route() -> Response:
        web_url = (request.args.get("web_url") or "").strip()
        limit = int(request.args.get("limit", 300) or 300)
        try:
            rows = service.call(manager().external.web_sessions(web_url, limit))
        except Exception as error:  # noqa: BLE001
            return _json_error(str(error)[:200], 502)
        bridged = {a.get("id") for a in manager().list() if a.get("external")}
        for row in rows:
            row["bridged"] = row.get("session_id") in bridged
        return jsonify({"sessions": rows, "count": len(rows)})

    @app.get("/api/web-workspaces")
    def web_workspaces_route() -> Response:
        web_url = (request.args.get("web_url") or "").strip()
        try:
            return jsonify(service.call(manager().external.web_workspaces(web_url)))
        except Exception as error:  # noqa: BLE001
            return _json_error(str(error)[:200], 502)

    @app.get("/api/web-sessions/<session_id>")
    def web_session_detail_route(session_id: str) -> Response:
        web_url = (request.args.get("web_url") or "").strip()
        try:
            return jsonify(service.call(manager().external.web_detail(session_id, web_url)))
        except Exception as error:  # noqa: BLE001
            return _json_error(str(error)[:200], 502)




    @app.post("/api/web-sessions/archive-many")
    def web_sessions_archive_many() -> Response:
        payload = request.get_json(silent=True) or {}
        if payload.get("confirm") is not True:
            return _json_error("需要确认（confirm=true）")
        ids = payload.get("session_ids")
        import re
        if not isinstance(ids, list) or not ids or any(not isinstance(sid, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", sid) for sid in ids):
            return _json_error("无效会话 ID")
        archived, skipped = [], []
        for sid in dict.fromkeys(ids):
            try:
                service.call(manager().external.web_archive(sid, True, False))
                archived.append(sid)
            except Exception as error:
                skipped.append({"id": sid, "reason": str(error)[:200]})
        _record_call("web_archive_many", detail={"archived": len(archived), "skipped": len(skipped)})
        return jsonify({"archived": archived, "skipped": skipped})

    @app.get("/api/web-sessions/<session_id>/history")
    def web_session_history_route(session_id: str) -> Response:
        web_url = (request.args.get("web_url") or "").strip()
        before = int(request.args.get("before_seq", 0) or 0)
        max_messages = int(request.args.get("max_messages", 200) or 200)
        try:
            return jsonify(service.call(manager().external.web_history(
                session_id, before_seq=before or None,
                max_messages=max_messages, web_url=web_url)))
        except Exception as error:  # noqa: BLE001
            return _json_error(str(error)[:200], 502)

    @app.post("/api/web-sessions/<session_id>/send")
    def web_session_send_route(session_id: str) -> Response:
        payload = request.get_json(silent=True) or {}
        task = (payload.get("task") or "").strip()
        if not task:
            return _json_error("task is required")
        web_url = (payload.get("web_url") or "").strip()
        if payload.get("mode", "queue") not in ("queue", "steer"):
            return _json_error("mode must be queue or steer")
        try:
            value = service.call(manager().external.web_send(
                session_id, task, payload.get("mode") or "queue", web_url))
        except Exception as error:  # noqa: BLE001
            return _json_error(str(error)[:200], 502)
        _record_call("web_send", session_id, {"task": task[:80]})
        return jsonify({"accepted": True, "status": value.get("status"), "mode": payload.get("mode", "queue"), "execution_confirmed": False})

    # -- voice input (tray client) -----------------------------------------
    @app.get("/api/voice/catalog")
    def voice_catalog_route() -> Response:
        try:
            return jsonify(service.call(manager().external.web_speech_catalog(), timeout=20))
        except Exception as error:  # noqa: BLE001
            return _json_error(str(error)[:240], 502)

    @app.get("/api/voice/settings")
    def voice_settings_get() -> Response:
        from ..core import voice

        return jsonify(voice.load_settings())

    @app.put("/api/voice/settings")
    def voice_settings_put() -> Response:
        from ..core import voice

        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return _json_error("invalid settings body")
        try:
            return jsonify(voice.save_settings(payload))
        except Exception as error:  # noqa: BLE001
            return _json_error(str(error)[:200], 500)

    @app.post("/api/voice/optimize")
    def voice_optimize_route() -> Response:
        from ..core import voice

        payload = request.get_json(silent=True) or {}
        text = str(payload.get("text") or "")
        if not text.strip():
            return _json_error("text required")
        cwd = str(payload.get("cwd") or "")
        if not cwd and payload.get("session_id"):
            try:
                cwd = str(manager().get(str(payload["session_id"])).get("cwd") or "")
            except Exception:  # noqa: BLE001
                cwd = ""
        try:
            value = voice.optimize(text, cwd, use_llm=payload.get("use_llm", True) is not False)
        except Exception as error:  # noqa: BLE001
            return _json_error(str(error)[:240], 500)
        return jsonify(value)

    @app.post("/api/voice/transcribe")
    def voice_transcribe_route() -> Response:
        from ..core import voice

        payload = request.get_json(silent=True) or {}
        audio = str(payload.get("audio_base64") or "")
        if not audio:
            return _json_error("audio_base64 required")
        started = time.time()
        try:
            value = service.call(manager().external.web_speech_transcribe(
                audio, str(payload.get("provider_id") or ""),
                str(payload.get("language") or "auto")), timeout=200)
        except Exception as error:  # noqa: BLE001
            voice.voice_log("transcribe", ok=False, seconds=round(time.time() - started, 2),
                            audio_b64_chars=len(audio), error=str(error)[:240])
            return _json_error(str(error)[:240], 502)
        text = str((value or {}).get("text") or "")
        voice.voice_log("transcribe", ok=bool(text.strip()), seconds=round(time.time() - started, 2),
                        audio_b64_chars=len(audio), inference_seconds=(value or {}).get("inferenceSeconds"),
                        audio_seconds=(value or {}).get("audioSeconds"), text_chars=len(text),
                        text_preview=text[:160])
        return jsonify(value)

    @app.get("/api/voice/log")
    def voice_log_route() -> Response:
        from ..core import voice

        try:
            lines = int(request.args.get("lines", "120"))
        except ValueError:
            lines = 120
        return jsonify({"path": str(voice.log_path()), "exists": voice.log_path().is_file(),
                        "lines": voice.read_log_lines(lines)})

    @app.post("/api/voice/optimize-task")
    def voice_optimize_task_route() -> Response:
        from ..core import voice

        payload = request.get_json(silent=True) or {}
        original = str(payload.get("original") or "").strip()
        cleaned = str(payload.get("cleaned") or payload.get("optimized") or "").strip()
        if not original and not cleaned:
            return _json_error("原话或整理内容不能为空")
        sid = str(payload.get("session_id") or "").strip()
        session = None
        if sid:
            try:
                session = manager().get(sid)
            except Exception:  # noqa: BLE001
                session = None
        if session is None:
            session = {"session_id": sid, "title": payload.get("title") or "",
                       "cwd": payload.get("workspace") or ""}
        settings = voice.load_settings()
        cfg = settings.get("task_optimizer") or {}
        history = {"events": []}
        if sid:
            try:
                history = service.call(manager().external.web_history(sid, max_messages=20), timeout=30)
            except Exception:  # noqa: BLE001
                history = {"events": []}
        workspace = voice.collect_workspace_context(str(session.get("cwd") or ""), settings)
        opt_mode = str(payload.get("mode") or "isolated")
        if opt_mode not in ("isolated", "fork"):
            opt_mode = "isolated"
        if opt_mode == "fork":
            system, user = voice.build_fork_optimizer_messages(
                original, cleaned or original, str(payload.get("prompt") or ""), settings)
        else:
            system, user = voice.build_task_optimizer_messages(
                original, cleaned or original, str(payload.get("prompt") or ""),
                session, history.get("events") or [], workspace, settings)
        started = time.time()
        voice.voice_log("optimize_task", ok=True, stage="start", session_id=sid,
                        original_chars=len(original), cleaned_chars=len(cleaned),
                        workspace_chars=workspace.get("chars", 0),
                        history_events=len(history.get("events") or []))
        try:
            result = service.call(
                manager().external.voice_optimize_task(system, user, mode=opt_mode,
                                                       source_session_id=sid), timeout=300)
        except Exception as error:  # noqa: BLE001
            detail = str(error)[:240]
            voice.voice_log("optimize_task", ok=False, error=detail, session_id=sid,
                            seconds=round(time.time() - started, 2))
            return _json_error(detail, 502)
        parsed = voice.parse_task_optimizer_output(result.get("answer") or "")
        hint = voice.task_context_hint(sid)
        final_prompt = str(parsed.get("final_prompt") or "").strip()
        if hint and "dsh_mcp_bridge" not in final_prompt:
            final_prompt = (final_prompt + "\n\n" + hint).strip()
        parsed["final_prompt"] = final_prompt
        record = {
            "kind": "optimize_task",
            "mode": opt_mode,
            "session_id": sid,
            "session_title": str(session.get("title") or session.get("name") or ""),
            "workspace": str(session.get("cwd") or ""),
            "original": original, "cleaned": cleaned,
            "final_prompt": str(parsed.get("final_prompt") or ""),
            "optimizer_session_id": result.get("optimizer_session_id") or "",
            "model": result.get("model") or "", "provider": result.get("provider") or "",
            "seconds": result.get("seconds") or 0,
        }
        try:
            voice.append_history(record)
        except Exception:  # noqa: BLE001
            pass
        voice.voice_log("optimize_task", ok=True, session_id=sid,
                        optimizer_session_id=result.get("optimizer_session_id") or "",
                        model=result.get("model") or "", provider=result.get("provider") or "",
                        seconds=round(time.time() - started, 2),
                        final_chars=len(str(parsed.get("final_prompt") or "")),
                        workspace_chars=workspace.get("chars", 0),
                        history_events=len(history.get("events") or []),
                        parse_error=bool(parsed.get("parse_error")))
        return jsonify({
            "ok": True, "final_prompt": parsed.get("final_prompt") or "",
            "parsed": parsed, "model": result.get("model") or "",
            "provider": result.get("provider") or "",
            "optimizer_session_id": result.get("optimizer_session_id") or "",
            "mode": opt_mode, "note": result.get("note") or "",
            "seconds": result.get("seconds") or round(time.time() - started, 2),
            "context": {"workspace_chars": workspace.get("chars", 0),
                        "history_events": len(history.get("events") or []),
                        "redacted": True},
        })

    @app.get("/api/voice/history")
    def voice_history_route() -> Response:
        from ..core import voice

        try:
            limit = int(request.args.get("limit", "100"))
        except ValueError:
            limit = 100
        return jsonify({"path": str(voice.history_path()), "exists": voice.history_path().is_file(),
                        "items": voice.read_history(limit)})

    @app.get("/api/voice/draft")
    def voice_draft_route() -> Response:
        from ..core import voice

        draft = voice.load_draft()
        return jsonify({"path": str(voice.draft_path()),
                        "exists": bool(draft), "draft": draft})

    @app.delete("/api/voice/draft")
    def voice_draft_delete_route() -> Response:
        from ..core import voice

        voice.clear_draft()
        _record_call("voice_draft_clear", "local", {})
        return jsonify({"cleared": True})

    @app.get("/api/voice/llm/models")
    def voice_llm_models_route() -> Response:
        from ..core import voice

        cfg = (voice.load_settings().get("llm") or {})
        catalog = voice.ollama_catalog(str(cfg.get("base_url") or "http://127.0.0.1:11434"))
        return jsonify({"base_url": cfg.get("base_url"), "selected": cfg.get("model") or "",
                        "preferred": cfg.get("preferred") or [], **catalog})

    @app.post("/api/voice/llm/test")
    def voice_llm_test_route() -> Response:
        from ..core import voice

        payload = request.get_json(silent=True) or {}
        model = str(payload.get("model") or "").strip()
        text = str(payload.get("text") or "").strip() or (
            "嗯那个我我想让这个 ke up 项目的 time 目录啊，就是那个呃，帮我看看有没有什么问题是吧。")
        settings = voice.load_settings()
        llm = dict(settings.get("llm") or {})
        if model:
            llm["model"] = model
        llm["enabled"] = True
        started = time.time()
        try:
            result = voice.optimize(text, "", use_llm=True,
                                    settings={**settings, "llm": llm})
        except Exception as error:  # noqa: BLE001
            return _json_error("模型测试失败：" + str(error)[:200], 502)
        return jsonify({
            "ok": bool(result.get("llm_used")),
            "model": result.get("llm_model") or result.get("llm_attempted_model") or model,
            "seconds": round(time.time() - started, 2),
            "tokens_per_second": result.get("llm_tokens_per_second") or 0,
            "eval_count": result.get("llm_eval_count") or 0,
            "llm_error": result.get("llm_error") or "", "llm_used": bool(result.get("llm_used")),
            "original": result.get("original"), "cleaned": result.get("cleaned"),
            "optimized": result.get("optimized"),
        })

    @app.post("/api/voice/send")
    def voice_send_route() -> Response:
        from ..core import voice

        payload = request.get_json(silent=True) or {}
        sid = str(payload.get("session_id") or "").strip()
        mode = str(payload.get("mode") or "queue")
        if not sid:
            return _json_error("session_id required")
        if mode not in ("queue", "steer"):
            return _json_error("mode must be queue or steer")
        message = voice.build_message(payload.get("prompt", ""), payload.get("goal", ""),
                                      payload.get("plan", ""), payload.get("original", ""),
                                      payload.get("optimized", ""),
                                      payload.get("optimized_task", ""))
        if not message.strip():
            return _json_error("no content to send")
        try:
            session = manager().get(sid)
        except Exception:  # noqa: BLE001
            session = {}
        record = {
            "recorded_at": str(payload.get("recorded_at") or ""),
            "workspace": str(payload.get("workspace") or (session or {}).get("cwd") or ""),
            "session_id": sid,
            "session_title": str(payload.get("title") or (session or {}).get("name") or ""),
            "mode": mode,
            "prompt": str(payload.get("prompt") or ""),
            "original": str(payload.get("original") or ""),
            "optimized": str(payload.get("optimized") or ""),
            "message": message,
            "optimized_task": str(payload.get("optimized_task") or ""),
        }
        try:
            value = service.call(manager().external.web_send(sid, message, mode), timeout=120)
        except Exception as error:  # noqa: BLE001
            detail = str(error)[:400]
            record.update({"success": False, "error": detail})
            try:
                voice.append_history(record)
                voice.voice_log("send", ok=False, session_id=sid, mode=mode, chars=len(message),
                                error=detail)
            except Exception:  # noqa: BLE001
                pass
            return _json_error(detail, 502)
        _record_call("voice_send", sid, {"mode": mode, "chars": len(message)})
        record.update({"success": True, "error": "", "status": (value or {}).get("status")})
        try:
            voice.append_history(record)
            voice.voice_log("send", ok=True, session_id=sid, mode=mode, chars=len(message),
                            originals=len(str(payload.get("original") or "")),
                            optimized=len(str(payload.get("optimized") or "")))
        except Exception:  # noqa: BLE001
            pass
        return jsonify({"accepted": True, "status": value.get("status"), "mode": mode,
                        "execution_confirmed": False})

    @app.post("/api/web-sessions/<session_id>/pin")
    def web_session_pin_route(session_id: str) -> Response:
        payload = request.get_json(silent=True) or {}
        try:
            value = service.call(manager().external.web_pin(
                session_id, bool(payload.get("pinned", True)),
                (payload.get("web_url") or "").strip()))
        except Exception as error:  # noqa: BLE001
            return _json_error(str(error)[:200], 502)
        _record_call("web_pin", session_id, {"pinned": bool(payload.get("pinned", True))})
        return jsonify(value)

    @app.post("/api/web-sessions/<session_id>/archive")
    def web_session_archive_route(session_id: str) -> Response:
        payload = request.get_json(silent=True) or {}
        try:
            value = service.call(manager().external.web_archive(
                session_id, bool(payload.get("archived", True)),
                bool(payload.get("stop_activity", False)),
                (payload.get("web_url") or "").strip()))
        except Exception as error:  # noqa: BLE001
            return _json_error(str(error)[:200], 502)
        _record_call("web_archive", session_id, {"archived": bool(payload.get("archived", True))})
        return jsonify(value)

    @app.post("/api/web-sessions/<session_id>/cancel")
    def web_session_cancel_route(session_id: str) -> Response:
        payload = request.get_json(silent=True) or {}
        web_url = (payload.get("web_url") or "").strip()
        try:
            value = service.call(manager().external.web_cancel(session_id, web_url))
        except Exception as error:  # noqa: BLE001
            return _json_error(str(error)[:200], 502)
        _record_call("web_cancel", session_id, {})
        return jsonify({"accepted": True, "value": value})


    @app.post("/api/prompt")
    def prompt() -> Response:
        payload = request.get_json(silent=True) or {}
        text = build_prompt(payload)
        _record_call("prompt_generate", detail={
            "mode": payload.get("mode"), "session": payload.get("session_id"),
            "cwd": payload.get("cwd"), "model": payload.get("model"),
            "provider": payload.get("provider"),
        })
        return jsonify({"prompt": text})

    @app.get("/api/defaults")
    def get_defaults() -> Response:
        from libs.ui.promptgen import default_options
        return jsonify({"defaults": default_options(), "stored": launch_defaults()})

    @app.post("/api/defaults")
    def set_defaults() -> Response:
        from ..core.preferences import save
        payload = request.get_json(silent=True) or {}
        settings = {key: value for key, value in payload.items() if key in {"provider", "model", "effort", "permission", "preset"}}
        value = save(payload.get("cwd") or launch_defaults()["effective"]["cwd"], settings,
                     True, Path(manager().config.database).parent)
        _record_call("defaults_saved", detail={"cwd": value["cwd"]})
        return jsonify({"ok": True, "stored": value})

    # -- errors -----------------------------------------------------------
    @app.errorhandler(KeyError)
    def _missing(error: KeyError) -> Response:
        return _json_error(str(error).strip("'"), 404)

    @app.errorhandler(ValueError)
    def _invalid(error: ValueError) -> Response:
        return _json_error(str(error), 400)

    @app.errorhandler(RuntimeError)
    def _runtime(error: RuntimeError) -> Response:
        return _json_error(str(error), 500)

    return app


# ---------------------------------------------------------------------------
# UI (single page, hash router)
# ---------------------------------------------------------------------------

PANEL_HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>DSH MCP Bridge 控制台</title>
  <link rel="icon" type="image/svg+xml" href="data:image/svg+xml;charset=utf-8,%3Csvg%20xmlns%3D%27http%3A%2F%2Fwww.w3.org%2F2000%2Fsvg%27%20viewBox%3D%270%200%2032%2032%27%3E%3Crect%20width%3D%2732%27%20height%3D%2732%27%20rx%3D%278%27%20fill%3D%27%230f1622%27%2F%3E%3Cpath%20d%3D%27M8%2021h16M8%2011h16M16%206v20%27%20stroke%3D%27%235b9cff%27%20stroke-width%3D%272.6%27%20stroke-linecap%3D%27round%27%2F%3E%3C%2Fsvg%3E">
<style>
  :root{
    --bg:#0d1015;--panel:#151a22;--panel2:#1c232e;--line:#28313e;
    --text:#eef1f6;--muted:#a7b2c4;--accent:#7db2ff;--ok:#5fd3a1;
    --warn:#f0b86e;--err:#f2777a;--run:#6ea8fe;
  }
  *{box-sizing:border-box}
  body{margin:0;background:var(--bg);color:var(--text);font:14px/1.55 -apple-system,"Segoe UI",Roboto,"Microsoft YaHei",sans-serif}
  a{color:var(--accent);text-decoration:none}
  code,pre,.mono{font-family:ui-monospace,SFMono-Regular,Consolas,monospace}
  .app{display:grid;grid-template-columns:212px minmax(0,1fr);min-height:100vh}
  aside{background:#0b0e13;border-right:1px solid var(--line);padding:16px 12px;display:flex;flex-direction:column;gap:4px}
  .brand{font-weight:700;letter-spacing:.4px;padding:4px 10px 14px;font-size:15px}
  .brand small{display:block;color:var(--muted);font-weight:400;font-size:11px;margin-top:2px}
  nav button{display:flex;align-items:center;gap:8px;width:100%;text-align:left;background:none;border:0;color:#b9c3d2;padding:9px 10px;border-radius:8px;cursor:pointer;font:inherit}
  nav button:hover{background:#141a23;color:var(--text)}
  nav button.active{background:#18202c;color:var(--text);box-shadow:inset 2px 0 0 var(--accent)}
  nav .ico{width:16px;text-align:center;opacity:.9}
  .aside-foot{margin-top:auto;font-size:11px;color:var(--muted);padding:10px;line-height:1.6}
  main{padding:18px 22px;max-width:1500px;width:100%;min-width:0}
  .topbar{display:flex;align-items:center;gap:10px;margin-bottom:16px;flex-wrap:wrap}
  .topbar h1{font-size:17px;margin:0;font-weight:650}
  .spacer{flex:1}
  .badge{display:inline-flex;align-items:center;gap:6px;padding:4px 10px;border-radius:999px;font-size:12px;border:1px solid var(--line);background:var(--panel)}
  .dot{width:8px;height:8px;border-radius:50%;background:var(--muted)}
  .dot.on{background:var(--ok);box-shadow:0 0 8px var(--ok)}
  .dot.off{background:var(--err)}
  .dot.warn{background:var(--warn)}
  button{background:var(--panel2);border:1px solid var(--line);color:var(--text);border-radius:8px;padding:7px 12px;font:inherit;cursor:pointer;transition:.15s}
  button:hover{border-color:var(--accent);color:var(--accent)}
  button.primary{background:var(--accent);border-color:var(--accent);color:#0b1220;font-weight:650}
  button.primary:hover{filter:brightness(1.08);color:#0b1220}
  button.danger:hover{border-color:var(--err);color:var(--err)}
  button:disabled{opacity:.62;cursor:not-allowed}
  input,textarea,select{background:var(--panel2);border:1px solid #36435a;color:var(--text);border-radius:8px;padding:8px 10px;font:inherit;outline:none}
  /* 下拉框统一：去掉系统外观 + 自定义箭头 */
  select{appearance:none;-webkit-appearance:none;-moz-appearance:none;cursor:pointer;
    background-image:url("data:image/svg+xml;utf8,<svg xmlns='http://www.w3.org/2000/svg' width='12' height='12' viewBox='0 0 24 24' fill='none' stroke='%23889099' stroke-width='2.4' stroke-linecap='round' stroke-linejoin='round'><polyline points='6 9 12 15 18 9'/></svg>");
    background-repeat:no-repeat;background-position:right 10px center;background-size:12px;padding-right:30px}
  select:hover{border-color:var(--accent)}
  select option{background:var(--panel);color:var(--text)}
  /* 对话流（聊天样式） */
  #chat .msg{margin:10px 0;max-width:94%}
  #chat .msg.user{display:flex;flex-direction:column;align-items:flex-end}
  #chat .msg.asst{display:flex;flex-direction:column;align-items:flex-start}
  #chat .bubble{display:inline-block;text-align:left;background:#1b2430;border:1px solid #36435a;
    border-radius:10px;padding:8px 12px;white-space:pre-wrap;word-break:break-word;font-size:12.5px;line-height:1.55}
  #chat .msg.user .bubble{background:#1c3348;border-color:#2b4a66}
  #chat .msg.tool{margin-left:38px;font-size:12px;color:var(--muted)}
  #chat .msg.tool .pill{font-size:11px;margin-right:6px}
  #chat .msg.meta{color:var(--muted);font-size:11px;margin:4px 0 4px 38px}
  #chat .mt{font-size:11px;color:var(--muted);margin-top:3px}
  #chat{padding:4px 8px 12px}
  #chat .msg{margin:16px 0}
  #chat .bubble{padding:12px 16px;line-height:1.7}
  #chat .asst-head{margin-bottom:8px;gap:10px}
  #chat .md-body{line-height:1.75}
  #chat details.tool-card{margin:8px 0 8px 0}
  #chat .meta-line{display:flex;gap:10px;flex-wrap:wrap;color:var(--muted);font-size:11px;margin-top:6px}
  .drawer .content{flex:1;min-height:0;display:flex;flex-direction:column;overflow:hidden}
  .drawer .content > .row{margin-bottom:6px;gap:6px}
  .drawer .content > .row button{padding:4px 9px;font-size:11.5px;line-height:1.2}
  .drawer .tabs{padding:4px 0}
  #dKv{flex:0 0 auto;display:block}
  /* 状态首行横幅：pill + 目录 + 更新时间，占满一行、不悬空 */
  #dKv .topline{display:flex;align-items:center;gap:10px;flex-wrap:wrap;font-size:12.5px;padding:2px 0 4px;border-bottom:1px solid var(--line);margin-bottom:4px}
  #dKv details > .kv{max-height:none;grid-template-columns:110px 1fr}
  #dKv .kv{grid-template-columns:110px 1fr;gap:3px 12px;font-size:12px}
  #chat{overflow-y:auto;flex:1;min-height:0}
  /* 事件/轨迹默认隐藏：抽屉打开时只显示对话区（避免对话高度只占一半）；
     JS 切换到「轨迹/事件」标签时再显示（style.display=block 覆盖此规则） */
  #events{overflow-y:auto;flex:1;min-height:0;display:none}
  #chat .activity{display:flex;align-items:center;gap:8px;padding:8px 12px;margin-bottom:10px;border:1px solid var(--line);background:var(--panel);border-radius:8px;font-size:12px;color:var(--text)}
  #chat .asst-head{display:flex;align-items:center;gap:8px;margin-bottom:4px}
  #chat .md-body{font-size:13px;line-height:1.65;color:var(--text)}
  #chat .md-body h2,#chat .md-body h3,#chat .md-body h4{font-size:14px;margin:10px 0 4px;color:var(--text)}
  #chat .md-body table{border-collapse:collapse;margin:6px 0}
  #chat .md-body th,#chat .md-body td{border:1px solid var(--line);padding:4px 8px;font-size:12.5px}
  #chat .md-body code.md-inline{background:var(--panel2);padding:1px 5px;border-radius:4px;font-family:ui-monospace,Consolas,monospace;font-size:12px}
  #chat details.tool-card{margin:6px 0 6px 38px;border:1px solid var(--line);border-radius:8px;background:var(--panel);overflow:hidden}
  #chat details.tool-card > summary{cursor:pointer;padding:6px 10px;font-size:12px;color:var(--muted);list-style:none;display:flex;align-items:center;gap:8px;user-select:none}
  #chat details.tool-card > summary::-webkit-details-marker{display:none}
  #chat details.tool-card[open] > summary{border-bottom:1px solid var(--line)}
  #chat .tool-body{padding:8px 10px}
  #chat pre.code{margin:4px 0 0;padding:8px 10px;background:var(--bg);border:1px solid var(--line);border-radius:8px;font-family:ui-monospace,Consolas,monospace;font-size:12px;line-height:1.5;overflow:auto;max-height:260px;white-space:pre-wrap;color:var(--text)}
  /* 通用表格：短列/数字列居中，长文本列左对齐 */
  .trace-table{width:100%;min-width:760px;table-layout:auto}
  .trace-table th{text-align:center;white-space:nowrap}
  .trace-table td{text-align:center;vertical-align:middle}
  .trace-table td:nth-child(5){text-align:left}  /* 摘要列左对齐更易读 */
  .trace-table td:nth-child(1),.trace-table td:nth-child(2),.trace-table td:nth-child(3),.trace-table td:nth-child(4){white-space:nowrap}
  .trace-table td:nth-child(5){white-space:normal;word-break:break-word}
  .trace-tag{white-space:nowrap}
  .trace-turn{border:1px solid var(--line);border-radius:8px;margin:8px 0;background:var(--panel);overflow:hidden}
  .trace-turn > summary{cursor:pointer;padding:8px 12px;font-size:12.5px;font-weight:600;color:var(--text);list-style:none;user-select:none}
  .trace-turn > summary::-webkit-details-marker{display:none}
  .trace-turn[open] > summary{border-bottom:1px solid var(--line)}
  .trace-tag{display:inline-block;padding:1px 7px;border-radius:999px;font-size:11px;border:1px solid var(--line);color:var(--muted)}
  .trace-tag-tool{color:var(--accent);border-color:var(--accent)}
  .trace-tag-assistant{color:var(--ok);border-color:var(--ok)}
  .trace-tag-user{color:var(--text)}
  .trace-tag-system{color:var(--muted)}
  .trace-tag-stall,.trace-tag-approval,.trace-tag-interrupt{color:var(--warn);border-color:var(--warn)}
  .trace-tr:hover td{background:var(--panel2)}
  .trace-table td pre.code{margin:4px 0 0;max-height:220px;white-space:pre-wrap}
  #chat .asst-head{display:flex;align-items:center;gap:8px;margin-bottom:4px}
  #chat .md-body{font-size:13px;line-height:1.65;color:var(--text)}
  #chat .md-body h2,#chat .md-body h3,#chat .md-body h4{font-size:14px;margin:10px 0 4px;color:var(--text)}
  #chat .md-body table{border-collapse:collapse;margin:6px 0}
  #chat .md-body th,#chat .md-body td{border:1px solid var(--line);padding:4px 8px;font-size:12.5px}
  #chat .md-body code.md-inline{background:var(--panel2);padding:1px 5px;border-radius:4px;font-family:ui-monospace,Consolas,monospace;font-size:12px}
  #chat details.tool-card{margin:6px 0 6px 38px;border:1px solid var(--line);border-radius:8px;background:var(--panel);overflow:hidden}
  #chat details.tool-card > summary{cursor:pointer;padding:6px 10px;font-size:12px;color:var(--muted);list-style:none;display:flex;align-items:center;gap:8px;user-select:none}
  #chat details.tool-card > summary::-webkit-details-marker{display:none}
  #chat details.tool-card[open] > summary{border-bottom:1px solid var(--line)}
  #chat .tool-body{padding:8px 10px}
  #chat pre.code{margin:4px 0 0;padding:8px 10px;background:var(--bg);border:1px solid var(--line);border-radius:8px;font-family:ui-monospace,Consolas,monospace;font-size:12px;line-height:1.5;overflow:auto;max-height:260px;white-space:pre-wrap;color:var(--text)}
  .trace-turn{border:1px solid var(--line);border-radius:8px;margin:8px 0;background:var(--panel);overflow:hidden}
  .trace-turn > summary{cursor:pointer;padding:8px 12px;font-size:12.5px;font-weight:600;color:var(--text);list-style:none;user-select:none}
  .trace-turn > summary::-webkit-details-marker{display:none}
  .trace-turn[open] > summary{border-bottom:1px solid var(--line)}
  .trace-row{display:flex;align-items:center;gap:8px;padding:5px 12px;font-size:12px;border-bottom:1px solid var(--line);flex-wrap:wrap}
  .trace-row:last-child{border-bottom:0}
  .trace-row > summary{display:flex;align-items:center;gap:8px;cursor:pointer;list-style:none;padding:5px 12px;width:100%}
  .trace-row > summary::-webkit-details-marker{display:none}
  .trace-row > pre.code{margin:0 12px 8px;max-height:220px}
  input::placeholder,textarea::placeholder{color:#8b97aa}
  input:focus,textarea:focus,select:focus{border-color:var(--accent)}
  textarea{resize:vertical}
  .cards{display:grid;grid-template-columns:repeat(4,1fr);gap:12px;margin-bottom:16px}
  .card{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:13px 15px}
  .card .n{font-size:23px;font-weight:700;line-height:1.2}
  .card .l{color:#9fabc0;font-size:12px;margin-top:3px}
  .panel{background:var(--panel);border:1px solid var(--line);border-radius:12px;margin-bottom:16px}
  .panel h2{font-size:12px;text-transform:uppercase;letter-spacing:.9px;color:var(--muted);margin:0;padding:11px 15px;border-bottom:1px solid var(--line);display:flex;align-items:center;gap:8px}
  .panel .body{padding:14px 15px}
  .panel .body.flush{padding:0;overflow-x:auto}
  .panel .body.flush table{min-width:720px}
  .row{display:flex;gap:9px;flex-wrap:wrap;align-items:center}
  table{width:100%;border-collapse:collapse}
  th{text-align:left;font-size:11px;text-transform:uppercase;letter-spacing:.6px;color:var(--muted);padding:8px 12px;border-bottom:1px solid var(--line);font-weight:600;white-space:nowrap}
  td{padding:9px 12px;border-bottom:1px solid #1a212b;vertical-align:middle}
  /* 通用表格：短列（时间/状态/数量）表头与内容都居中，长文本列左对齐。
     被 1e0d8b9 误删后恢复（用户批量检测要求）；.ellipsis 长内容列例外左对齐 */
  /* 表格对齐：文本列（名称/目录/内容/模型）表头与内容都左对齐；
     短列（状态/时间/数量）显式加 .c，表头与内容都居中 —— 不再出现表头居中、
     内容左对齐的"左一个右一个"错位 */
  #view table th{text-align:left}
  #view table td{text-align:left}
  #view table th.c,#view table td.c{text-align:center}
  tr:hover td{background:#131922}
  .pill{display:inline-block;padding:2px 9px;border-radius:999px;font-size:11px;font-weight:650;border:1px solid transparent;white-space:nowrap}
  .pill.running,.pill.starting{color:var(--run);border-color:#2a4a7a;background:#122038}
  .pill.completed{color:var(--ok);border-color:#265947;background:#10241c}
  .pill.interrupted,.pill.idle,.pill.waiting_approval,.pill.waiting_input{color:var(--warn);border-color:#5a4526;background:#241d10}
  .pill.error,.pill.context_exhausted{color:var(--err);border-color:#5a2a2c;background:#251215}
  .pill.closed{color:#aab4c6;border-color:#3a465c;background:#1a2230}
  .muted{color:var(--muted)} .small{font-size:12px}
  .empty{padding:30px;text-align:center;color:var(--muted)}
  .kv{display:grid;grid-template-columns:118px 1fr;gap:7px 12px;font-size:13px}
  .kv .k{color:var(--muted)}
  .grid2{display:grid;grid-template-columns:1fr 1fr;gap:14px 16px}
  .grid3{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:14px}
  .grid2 .field,.grid3 .field{margin-bottom:0}
  .section{border-top:1px solid var(--line);padding-top:15px;margin-top:18px}
  .section:first-of-type{border-top:0;padding-top:0;margin-top:0}
  .section-title{font-size:13px;font-weight:650;color:var(--text);margin-bottom:3px}
  .section-desc{font-size:11.5px;color:var(--muted);margin:0 0 12px;line-height:1.6}
  .ov-row{display:grid;grid-template-columns:minmax(320px,0.9fr) minmax(0,1.6fr);gap:16px;margin-bottom:16px}
  .drawer{position:fixed;top:0;right:0;height:100%;width:min(1100px,96vw);background:#11161e;border-left:1px solid var(--line);display:none;flex-direction:column;z-index:30}
  .drawer.open{display:flex;box-shadow:-20px 0 50px rgba(0,0,0,.45)}
  .drawer .dhead{display:flex;align-items:center;justify-content:space-between;padding:8px 14px;border-bottom:1px solid var(--line);background:#151b25}
  .drawer .content{padding:16px;flex:1}
  .event{border:1px solid var(--line);border-radius:9px;padding:9px 11px;margin-bottom:8px;background:var(--panel)}
  .event .h{display:flex;gap:8px;align-items:center;font-size:12px;color:#a9b4c6;margin-bottom:4px}
  .event .t{color:var(--text);font-weight:600}
  .event pre{margin:6px 0 0;white-space:pre-wrap;word-break:break-word;font:12px/1.55 ui-monospace,Consolas,monospace;color:#c9d2e0}
  .tabs{display:flex;gap:6px;margin-bottom:12px;flex-wrap:wrap}
  .tabs button{padding:6px 10px;font-size:12px}
  .tabs button.active{border-color:var(--accent);color:var(--accent)}
  .toast{position:fixed;bottom:20px;left:50%;transform:translateX(-50%);background:#1d2430;border:1px solid var(--line);padding:10px 16px;border-radius:10px;opacity:0;transition:.2s;z-index:60;max-width:70vw}
  .toast.show{opacity:1}
  .toast.err{border-color:#5a2a2c;color:#ffb3b5}
  .check{display:flex;gap:10px;align-items:flex-start;padding:9px 0;border-bottom:1px solid #1a212b}
  .check:last-child{border-bottom:0}
  .tag{display:inline-block;padding:2px 8px;border-radius:6px;font-size:11px;background:#222b39;border:1px solid #37445a;color:#d3dbe7}
  pre.code{background:#0b0e13;border:1px solid var(--line);border-radius:9px;padding:12px;overflow:auto;font-size:12px;line-height:1.55;max-height:340px}
  .log{background:#0b0e13;border:1px solid var(--line);border-radius:9px;padding:10px 12px;font:12px/1.5 ui-monospace,Consolas,monospace;color:#c9d2e0;overflow:auto;max-height:none;height:60vh;min-height:280px;white-space:pre-wrap}
  /* 「日志」整页视图：日志框占满除顶栏外的可视高度 */
  .panel.log-panel .body{display:flex;flex-direction:column;min-height:0}
  .panel.log-panel .log{height:calc(100vh - 172px);min-height:360px}
  .tool{padding:9px 0;border-bottom:1px solid #1a212b}
  .tool:last-child{border-bottom:0}
  .tool .nm{font-family:ui-monospace,Consolas,monospace;color:var(--accent);font-size:12.5px}
  input[type=checkbox].sel{width:15px;height:15px;accent-color:var(--accent);cursor:pointer}
  .batchbar{display:flex;gap:8px;align-items:center;padding:9px 12px;border-bottom:1px solid var(--line);flex-wrap:wrap}
  .temp-tag{color:var(--warn);border:1px solid #5a4526;background:#241d10;border-radius:6px;padding:1px 6px;font-size:10.5px;margin-left:6px}
  .prompt-grid{display:grid;grid-template-columns:1fr 1.05fr;gap:16px}
  .field{display:flex;flex-direction:column;gap:5px;margin-bottom:11px;min-width:0}
  .field input,.field textarea,.field select{width:100%;min-width:0}
  .field label{font-size:12px;color:var(--muted)}
  .field .hint{font-size:11px;color:#9aa6b8}
  .row-active td{background:#10161f}
  td.actions{white-space:nowrap}
  .actions{display:flex;gap:6px;align-items:center;flex-wrap:nowrap}
  .actions button{padding:5px 9px;font-size:12px;line-height:1.25;white-space:nowrap}
  #recentTasks{width:100%;margin-bottom:16px}
  #recentTasks .recent-table{table-layout:fixed;min-width:680px}
  #recentTasks th,#recentTasks td{overflow:hidden}
  .recent-name,.recent-directory{display:block;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;max-width:100%}
  .recent-updated{white-space:nowrap;font-variant-numeric:tabular-nums}
  .ellipsis{overflow:hidden;text-overflow:ellipsis;white-space:nowrap;max-width:260px}
  .cell-strong{white-space:nowrap}
  .drawer .content .row button{font-size:12px;padding:6px 10px}
  .missing{color:var(--warn)}
  .okflash{animation:flash 1s ease}
  @keyframes flash{0%{background:#1c3a2c}100%{background:transparent}}
  @media(max-width:1100px){.prompt-grid{grid-template-columns:minmax(0,1fr)}}
  @media(max-width:980px){
    .app{grid-template-columns:minmax(0,1fr)}
    aside{display:block;min-width:0;border-right:0;border-bottom:1px solid var(--line)}
    .brand{padding-bottom:8px}
    nav{display:flex;flex-wrap:nowrap;overflow-x:auto;gap:4px;max-width:100%}
    nav button{width:auto;flex:0 0 auto;white-space:nowrap}
    .aside-foot{display:none}
    main{padding:14px 12px}
    .cards{grid-template-columns:repeat(2,minmax(0,1fr))}
    .grid2,.grid3,.ov-row{grid-template-columns:minmax(0,1fr)}
    .panel{min-width:0}
    .panel h2{flex-wrap:wrap;overflow-wrap:anywhere}
    .panel h2>span{min-width:0;max-width:100%;overflow-wrap:anywhere}
    .kv{grid-template-columns:96px minmax(0,1fr)}
    .kv>div{min-width:0;overflow-wrap:anywhere}
    input,select,textarea{max-width:100%}
  }
</style>
</head>
<body>
<div class="app">
  <aside>
    <div class="brand" style="display:flex;align-items:center;gap:8px"><svg width='18' height='18' viewBox='0 0 32 32' aria-hidden='true'><rect width='32' height='32' rx='8' fill='#1b2740'/><path d='M8 21h16M8 11h16M16 6v20' stroke='#5b9cff' stroke-width='2.6' stroke-linecap='round'/></svg><span>DSH MCP Bridge<small>控制台 v{{ version }} · {{ tool_count }} 工具</small></span></div>
    <nav id="nav">
      <button data-view="overview" class="active"><span class="ico">◈</span>总览</button>
      <button data-view="agents"><span class="ico">▤</span>任务</button>
      <button data-view="web"><span class="ico">⌂</span>Web 会话</button>
      <button data-view="voice"><span class="ico">◉</span>语音输入</button>
      <button data-view="prompt"><span class="ico">✎</span>生成提示词</button>
      <button data-view="memos"><span class="ico">✉</span>备忘录</button>
      <button data-view="preamble"><span class="ico">⚑</span>前置提示词</button>
      <button data-view="calls"><span class="ico">≡</span>调用记录</button>
      <button data-view="backup"><span class="ico">⛁</span>打包/备份</button>
      <button data-view="service"><span class="ico">◉</span>服务管理</button>
      <button data-view="mcp"><span class="ico">⌁</span>MCP</button>
      <button data-view="workspaces"><span class="ico">⌂</span>工作区</button>
      <button data-view="callbacks"><span class="ico">↩</span>回调</button>
      <button data-view="health"><span class="ico">✚</span>自检</button>
      <button data-view="logs"><span class="ico">≡</span>日志</button>
    </nav>
    <div class="aside-foot" id="asideFoot"></div>
  </aside>
  <main>
    <div class="topbar">
      <h1 id="viewTitle">总览</h1>
      <span class="badge"><span id="dashDot" class="dot"></span><span id="dashText">MCP 检查中…</span></span>
      <span class="badge" title="DSH Web（控制端）状态；用作 Web API 会话的后端"><span id="webDot" class="dot"></span><span id="webText">DSH Web 检查中…</span></span>
      <span class="badge"><span id="liveDot" class="dot on"></span><span id="liveText">自动刷新</span></span>
      <span class="badge"><span id="activeDot" class="dot"></span><span id="activeText">活跃 0</span></span>
      <div class="spacer"></div>
      <button id="btnRefresh">刷新</button>
      <select id="liveInterval" title="自动刷新间隔" style="padding:5px 8px">
        <option value="0">不自动刷新</option>
        <option value="5">每 5 秒</option>
        <option value="10">每 10 秒</option>
        <option value="30" selected>每 30 秒（默认）</option>
        <option value="60">每 1 分钟</option>
        <option value="300">每 5 分钟</option>
      </select>
    </div>
    <div id="view"></div>
  </main>
</div>

<div class="drawer" id="drawer">
  <div class="dhead">
    <div><div id="dTitle" style="font-weight:650"></div><div class="mono small muted" id="dId"></div></div>
    <div class="row"><button id="dClose">关闭</button></div>
  </div>
  <div class="content">
    <div id="dKv" style="margin-bottom:14px"></div>
    <div class="row" style="margin-bottom:14px">
      <button class="primary" id="dResume" style="display:none">恢复执行（原会话）</button>
      <button class="primary" id="dFollowup">发送消息</button>
      <button id="dInteractions">待处理交互</button>
      <button id="dInterrupt">中断</button>
      <button id="dRename">改名</button>
      <button id="dWatch">注册回调</button>
      <button id="dRelease">释放运行时</button>
      <button class="danger" id="dCloseAgent">关闭任务</button>

    </div>
    <div class="tabs">
      <button id="tabChat" class="active">对话</button>
      <button id="tabEvents">事件</button>
      <button id="tabTrace">轨迹</button>
      <div class="spacer"></div>
      <button id="btnEvents" title="手动刷新当前标签的内容（对话 / 事件 / 轨迹）；自动刷新开启时无需点击">刷新</button>
    </div>
    <div id="chat"></div>
    <div id="events"></div>
  </div>
</div>

<div class="toast" id="toast"></div>

<script>
const $ = (id) => document.getElementById(id);
let live = true, view = "overview", currentAgent = null, currentTab = "final", timer = null;
let drawerKind = "agent", currentWeb = null;

function toast(message, isError=false){
  const t = $("toast");
  t.textContent = message;
  t.className = "toast show" + (isError ? " err" : "");
  clearTimeout(t._timer);
  t._timer = setTimeout(() => { t.className = "toast"; }, 3000);
}
let renderEpoch = 0, renderController = null, pendingRender = null, pendingView = null;
function staleRead(){ const error = new Error("Obsolete page request"); error.name = "StaleView"; return error; }
async function api(path, options={}){
  const read = !options.method || options.method === "GET";
  const epoch = renderEpoch;
  const parent = read ? renderController?.signal : null;
  const controller = new AbortController();
  const abort = () => controller.abort("navigation");
  if(parent?.aborted) throw staleRead();
  parent?.addEventListener("abort", abort, {once:true});
  const timer = setTimeout(() => controller.abort("timeout"), read ? 12000 : 120000);
  try{
    const headers = Object.assign({"content-type":"application/json"}, options.headers || {});
    const response = await fetch(path, {...options, headers, signal:controller.signal});
    const text = await response.text();
    if(read && epoch !== renderEpoch) throw staleRead();
    let data; try { data = text ? JSON.parse(text) : null; } catch { data = {raw:text}; }
    if(!response.ok) throw new Error((data && (data.message || data.error)) || (response.status + " " + response.statusText));
    return data;
  }catch(error){
    if(controller.signal.aborted){
      if(controller.signal.reason === "navigation") throw staleRead();
      throw new Error(read ? "读取超时，请重试或检查 Web 连接" : "操作响应超时，请核对状态后再决定是否重试");
    }
    throw error;
  }finally{
    clearTimeout(timer);
    parent?.removeEventListener("abort", abort);
  }
}

const esc = (value) => String(value ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const STATUS_TEXT = {
  queued: "排队中（等待并发空位）", running: "运行中", starting: "启动中", interrupting: "中断中",
  starting: "已提交，等待 DSH Web 开始执行",
  running: "正在执行任务",
  interrupting: "正在中断，等待回到空闲",
  idle: "空闲，可继续 followup",
  completed: "正常完成，结果可用",
  interrupted: "被中断（已改文件不回滚）",
  error: "执行出错，查看 error 详情",
  disconnected: "观察连接暂时失联；任务可能仍在执行，请重连后核实",
  waiting_input: "等待普通问题回答；可查看待处理交互",
  waiting_approval: "等待 DSH 原生审批；不会自动批准",
  context_exhausted: "上下文耗尽，需新建 agent 接续",
  closed: "已关闭，不可再 followup"
};
const SHORT_STATUS = {
  queued:"排队中", starting:"启动中", running:"运行中", interrupting:"中断中",
  idle:"空闲", completed:"已完成", interrupted:"已中断", error:"错误",
  closed:"已关闭", context_exhausted:"上下文耗尽",
  disconnected:"暂时失联", waiting_approval:"等待审批", waiting_input:"等待回答",
};
const pill = (status) => `<span class="pill ${esc(status)}" title="${esc(STATUS_TEXT[status] || status)}">${esc(SHORT_STATUS[status] || status)}</span>`;
const stallMark = (a) => a && a.stalled ? '<span class="tag" style="color:var(--warn);margin-left:4px" title="长时间无事件（可用 DSH_SUBAGENT_STALL 调整阈值），可能卡住">卡住</span>' : '';
// 中断原因展示归一化：不暴露实现细节（阈值/pid），与 DSH Web 的“已停止”语义一致
function interruptReasonText(reason){
  const r = String(reason || "");
  if(r.includes("http stop") || r.includes("service shutdown") || r.includes("service start") || r.includes("drain")){
    return "服务停止（重启后自动恢复）";
  }
  if(r.includes("看门狗") || r.includes("卡住超过") || r.includes("长时间无响应")){
    return "系统自动中断（长时间无响应）";
  }
  return r;
}
// Backend stores UTC (…Z). Render in the browser's local timezone instead of
// slicing the string, which used to show UTC (8h behind in Asia/Shanghai).
function parseTimestamp(value){
  if(value === undefined || value === null || value === "") return null;
  if(typeof value === "number") return new Date(value);
  let raw = String(value).trim();
  // Legacy naive backend timestamps were UTC. New APIs always include Z/offset.
  if(/^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(\.\d+)?$/.test(raw)) raw = raw.replace(" ", "T") + "Z";
  return new Date(raw);
}
function terminalMessage(agent){
  if(agent.error) return typeof agent.error === "string" ? agent.error : (agent.error.message || JSON.stringify(agent.error));
  const reason = agent.finish_reason || {};
  if(reason.error) return reason.error.message || reason.error.code || JSON.stringify(reason.error);
  const messages = {"max-tokens":"达到模型输出长度上限，本轮未正常完成。请检查已有产物后决定是否手动续接。", blocked:"任务被执行策略阻止", interrupted:"本轮被中断", aborted:"本轮已停止"};
  return messages[reason.kind] || (agent.status === "error" ? `本轮以 ${reason.kind || "未记录的原因"} 结束` : "");
}
const fmt = (time) => {
  if(!time) return "—";
  const date = parseTimestamp(time);
  if(isNaN(date.getTime())) return String(time);
  const pad = (n) => String(n).padStart(2, "0");
  return `${date.getFullYear()}-${pad(date.getMonth()+1)}-${pad(date.getDate())} `
       + `${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`;
};
const ago = (time) => {
  if(!time) return "";
  const date = parseTimestamp(time);
  if(isNaN(date.getTime())) return "";
  const seconds = Math.max(0, Math.round((Date.now() - date.getTime()) / 1000));
  if(seconds < 5) return "刚刚";
  if(seconds < 60) return `${seconds} 秒前`;
  if(seconds < 3600) return `${Math.floor(seconds/60)} 分钟前`;
  if(seconds < 86400) return `${Math.floor(seconds/3600)} 小时前`;
  return `${Math.floor(seconds/86400)} 天前`;
};
const short = (value, n=44) => { const s = String(value ?? ""); return s.length > n ? s.slice(0,n) + "…" : s; };

// ---- navigation ----------------------------------------------------------
$("nav").addEventListener("click", (event) => {
  const button = event.target.closest("button[data-view]");
  if(!button) return;
  setView(button.dataset.view);
});
function setView(next){
  view = next;
  try { localStorage.setItem("dsh_panel_view", next); } catch(e) { if(e.name === "StaleView") return; }
  document.querySelectorAll("#nav button").forEach(b => b.classList.toggle("active", b.dataset.view === next));
  const titles = {overview:"总览", agents:"任务", web:"Web 会话", voice:"语音输入", prompt:"生成提示词", calls:"调用记录", memos:"备忘录", preamble:"前置提示词",
                  backup:"打包/备份", service:"服务管理", mcp:"MCP", workspaces:"工作区", callbacks:"回调", health:"自检", logs:"日志"};
  $("viewTitle").textContent = titles[next] || next;
  location.hash = "#/" + next;
  window._viewRender = render();
}
window.addEventListener("hashchange", () => {
  const target = location.hash.replace("#/", "");
  if(target && target !== view) setView(target);
});

// ---- renderers -----------------------------------------------------------
function captureFormState(){
  const values = {};
  document.querySelectorAll("#view input[id], #view textarea[id], #view select[id]").forEach(el => {
    values[el.id] = el.type === "checkbox" ? el.checked : el.value;
  });
  return {values, scroll: window.scrollY};
}
function restoreFormState(snapshot){
  if(!snapshot) return;
  Object.keys(snapshot.values).forEach(id => {
    const el = document.getElementById(id);
    if(!el) return;
    const value = snapshot.values[id];
    if(el.type === "checkbox") el.checked = !!value;
    else el.value = value;
  });
  const preview = document.getElementById("pPreview");
  if(preview && window._promptGenerated) preview.textContent = window._promptGenerated;
  window.scrollTo(0, snapshot.scroll);
}
function hasFocusInView(){
  const active = document.activeElement;
  const container = document.getElementById("view");
  return !!(active && container && container.contains(active) &&
            ["INPUT", "TEXTAREA", "SELECT"].includes(active.tagName));
}
function skipAutoRender(){
  if(view === "prompt" || view === "memos" || view === "preamble" || view === "workspaces" || view === "voice") return true;  // form views
  if(hasFocusInView()) return true;         // user is typing / interacting
  return false;
}

function render(){
  if(pendingRender && pendingView === view) return pendingRender;
  renderController?.abort();
  renderController = new AbortController();
  const generation = ++renderEpoch;
  const changed = pendingView !== view;
  pendingView = view;
  if(changed) $("view").innerHTML = '<div class="panel"><div class="empty">正在加载…</div></div>';
  const job = renderCurrent(generation).finally(() => { if(generation === renderEpoch) pendingRender = null; });
  pendingRender = job;
  return job;
}
async function renderCurrent(generation){
  const requested = view;
  const snapshot = captureFormState();
  try{
    if(view === "overview") await renderOverview();
    else if(view === "agents") await renderAgents();
    else if(view === "web") await renderWebSessions();
    else if(view === "voice") await renderVoice();
    else if(view === "prompt") await renderPrompt();
    else if(view === "calls") await renderCalls();
    else if(view === "memos") await renderMemos();
    else if(view === "preamble") await renderPreamble();
    else if(view === "backup") await renderBackupView();
    else if(view === "service") await renderService();
    else if(view === "mcp") await renderMcp();
    else if(view === "workspaces") await renderWorkspaces();
    else if(view === "callbacks") await renderCallbacks();
    else if(view === "health") await renderHealth();
    else if(view === "logs") await renderLogs();
  }catch(error){ if(error.name === "StaleView") return;  $("view").innerHTML = `<div class="panel"><div class="empty">加载失败：${esc(error.message)} <button onclick="render()">重试</button></div></div>`; }
  finally { if(view === requested && generation === renderEpoch) restoreFormState(snapshot); }
}

async function renderOverview(){
  if(view !== "overview") return;
  const data = await api("/api/overview");
  const stats = data.stats, runtime = data.runtime || {};
  const healthOk = data.health.ok;
  $("dashDot").className = "dot " + (data.http.running ? "on" : "off");
  $("dashText").textContent = data.http.running ? "MCP 运行中" : "MCP 未运行";
  $("asideFoot").innerHTML = `MCP ${data.http.running ? "运行中" : "已停止"}<br>MCP ${data.mcp.registered ? "已注册" : "未注册"}<br>自检 ${healthOk ? "通过" : "有问题"}`;
  const recent = (data.recent || []).map(a => `
    <tr><td><a class="recent-name" href="#" title="${esc(a.name || "")}" onclick="openAgent('${esc(a.id)}');return false">${esc(a.name || "(未命名)")}</a></td>
    <td class="c">${pill(a.status)}${stallMark(a)}</td><td><div class="mono small muted recent-directory" title="${esc(a.cwd || "")}">${esc(a.cwd || "—")}</div></td>
    <td class="small muted c recent-updated">${fmt(a.updated_at)}</td></tr>`).join("");
  $("view").innerHTML = `
    <div class="cards">
      <div class="card"><div class="n">${stats.total}</div><div class="l">任务总数</div></div>
      <div class="card"><div class="n" style="color:var(--run)">${stats.active}</div><div class="l">进行中</div></div>
      <div class="card"><div class="n" style="color:var(--ok)">${stats.completed}</div><div class="l">已完成</div></div>
      <div class="card"><div class="n" style="color:var(--err)">${stats.bad}</div><div class="l">错误/中断</div></div>
    </div>
      <div class="panel" id="recentTasks"><h2>最近任务</h2><div class="body flush">
        <table class="recent-table"><colgroup><col style="width:34%"><col style="width:110px"><col><col style="width:170px"></colgroup><thead><tr><th>名称</th><th class="c">状态</th><th>工作目录</th><th class="c">更新</th></tr></thead>
        <tbody>${recent || '<tr><td colspan="4" class="empty">暂无任务</td></tr>'}</tbody></table>
      </div></div>
    <div class="grid2">
      <div class="panel"><h2>运行时</h2><div class="body"><div class="kv">
<div class="k">系统 DSH（PATH）</div><div class="mono" title="命令行 dsh --version 的版本">${esc(runtime.system_version || "?")}</div>
        <div class="k">本机 DSH 包</div><div class="mono">${esc(runtime.version || "?")}</div>
        <div class="k">执行环境</div><div class="small muted">复用已连接的 DSH Web；V2 不启动独立 Agent。</div>
        <div class="k">入口</div><div class="mono small">${esc(short(runtime.command ? runtime.command.join(" ") : runtime.error || "", 70))}</div>
        <div class="k">profile</div><div class="mono small">${esc(runtime.profile || "?")} ${runtime.profile_exists ? "" : '<span class="tag" style="color:var(--err)">缺失</span>'}</div>
        <div class="k">状态库</div><div class="mono small">${esc(short(runtime.database || "", 70))}</div>
      </div></div></div>
      <div class="panel"><h2>MCP 传输（HTTP）</h2><div class="body">
        <div class="kv">
          <div class="k">状态</div><div>${data.http ? (data.http.running ? '<span class="pill completed">running</span>' : '<span class="pill error">stopped</span>') : '<span class="muted">未知</span>'}</div>
          <div class="k">pid</div><div class="mono">${data.http && data.http.pid || "—"}</div>
          <div class="k">端点</div><div class="mono small">${data.http ? esc(data.http.endpoint) : "—"}</div>
          <div class="k">健康检查</div><div class="mono small">${data.http ? esc(data.http.health) : "—"}</div>
        </div>
        ${data.http && !data.http.running ? "<p class=\"muted small\" style=\"margin-top:10px\">HTTP 服务未运行 —— DSH 的 dsh-mcp-bridge 走 HTTP 接入，需要它常驻。<a href=\"#/service\">去「服务管理」页启动</a></p>" : ""}
      </div></div>
    </div>
    <div class="ov-row">
      <div class="panel"><h2>Agent 能力 <span class="muted small">来自当前 Web 加载器</span></h2><div class="body">
        ${data.inventory?.supported ? `<p>${(data.inventory.entries || []).filter(p => p.loaded).length} 个主机插件已加载 · ${(data.inventory.agent_presets || []).length} 个 Agent 预设</p>
          <details><summary>预设插件状态</summary>${(data.inventory.agent_presets || []).map(p => `<p><span class="mono">${esc(p.id)}</span> · ${(p.plugins || []).filter(x => x.loaded).length} 已加载 / ${(p.plugins || []).length} 已配置</p>`).join("")}</details>` : `<p class="muted">能力清单暂不可用：${esc(data.inventory?.reason || "尚未连接 Web")}</p>`}
        <p class="muted small">已配置、已启用、已加载与实际可调用分别核实；插件加载不代表其全部 MCP 工具或 Skills 已验证。</p>
      </div></div>
      <div class="panel"><h2>健康</h2><div class="body">
        ${(data.health.checks || []).map(c => `<div class="check"><span class="tag" style="color:${c.status === "ok" ? "var(--ok)" : c.status === "warn" ? "var(--warn)" : "var(--err)"}">${esc({ok:"正常", warn:"注意", err:"失败"}[c.status] || c.status)}</span><div><div class="small">${esc(c.name)}</div><div class="muted small">${esc(short(c.detail, 90))}</div></div></div>`).join("") || '<div class="muted">无</div>'}
      </div></div>

    </div>`;
}

window._sel = window._sel || new Set();
window._tempOnly = window._tempOnly || false;
function isTemp(cwd){
  const value = String(cwd || "").toLowerCase();
  return value.includes("\\temp\\") || value.includes("/temp/");
}
function updateSelBar(){
  const count = window._sel.size;
  const countEl = $("selCount"); if(countEl) countEl.textContent = count;
  const button = $("btnDeleteSel"); if(button) button.disabled = count === 0;
  const header = $("selAll");
  if(header){
    const boxes = [...document.querySelectorAll('#view input.sel[data-id]')];
    const checked = boxes.filter(box => box.checked).length;
    header.disabled = boxes.length === 0;
    header.checked = boxes.length > 0 && checked === boxes.length;
    header.indeterminate = checked > 0 && checked < boxes.length;
  }
}

let PERM_VALUES = ["read-only", "workspace-write", "danger-full-access", "auto"];
async function refreshPermValues(){
  // 以 DSH 当前环境为准：DSH 有几个预设就显示几个；取不到时回退标准 4 个。
  try{
    const d = await api("/api/web/permission-presets");
    const values = (d.options || []).map(o => o.value).filter(Boolean);
    if(values.length) PERM_VALUES = values;
  }catch(error){ /* 保留回退值 */ }
}
function permOptionsHtml(current){
  return PERM_VALUES.map(v => `<option value="${esc(v)}" ${v === current ? "selected" : ""}>${esc(v)}</option>`).join("");
}

async function renderAgents(){
  if(view !== "agents") return;
  await refreshPermValues();
  const [data, workspaceData, tempInfo, modelData, launchInfo] = await Promise.all([
    api("/api/agents?limit=200"),
    api("/api/workspaces").catch(() => ({workspaces: []})),
    api("/api/default-workspace").catch(() => ({path: ""})),
    api("/api/models").catch(() => ({models: []})),
    api("/api/launch-options"),
  ]);
  const tempCwd = tempInfo.path || "";
  const catalogModels = (launchInfo.models || []).filter(m => m && m.model);
  window._taskModels = catalogModels;
  const modelNameCount = {};
  catalogModels.forEach(m => { modelNameCount[m.model_name] = (modelNameCount[m.model_name] || 0) + 1; });
  const modelOptions = catalogModels.map(m => {
    const label = esc(m.model_name) + (modelNameCount[m.model_name] > 1 ? "（" + esc(m.provider_name) + "）" : "");
    return `<option value="${esc(m.provider)}|${esc(m.model)}" title="${esc(m.provider_name)}" ${m.default ? "selected" : ""}>${label}${m.default ? "（DSH 默认）" : ""}</option>`;
  }).join("");
  const presets = (launchInfo.presets || []).map(p => (typeof p === "string" ? { id: p } : p));
  const presetOptions = presets.map(p => `<option value="${esc(p.id)}" ${p.default ? "selected" : ""}>${esc(p.id)}${p.default ? "（默认）" : ""}${typeof p.plugins === "number" ? " · " + p.plugins + " 插件" : ""}</option>`).join("");
  try{
  const dflt = await api("/api/default-model");
    const hint = $("dfltModelHint");
    if(hint) hint.textContent = `（默认：${dflt.provider} / ${dflt.model}）`;
  }catch(e){ if(e.name === "StaleView") return;  /* optional hint */ }
  const rows = data.agents || [];
  const visible = window._tempOnly ? rows.filter(a => isTemp(a.cwd)) : rows;
  const selected = window._sel;
  const tempCount = rows.filter(a => isTemp(a.cwd)).length;
  const body = visible.map(a => `
    <tr class="${["starting","running","interrupting"].includes(a.status) ? "row-active" : ""}">
      <td><input type="checkbox" class="sel" data-id="${esc(a.id)}" ${selected.has(a.id) ? "checked" : ""}></td>
      <td class="ellipsis" title="${esc(a.name || "")}"><a href="#" onclick="openAgent('${esc(a.id)}');return false">${esc(a.name || "(未命名)")}</a>${isTemp(a.cwd) ? '<span class="temp-tag">临时</span>' : ''}</td>
      <td class="c">${pill(a.status)}${stallMark(a)}</td>
      <td class="small">${a.activity
        ? `<span class="ellipsis" style="display:inline-block;max-width:200px;vertical-align:middle" title="${esc(a.activity.label + (a.activity.detail ? "：" + a.activity.detail : "") + " · " + ago(a.activity.since))}">${esc(a.activity.label)}${a.activity.detail ? "：" + esc(a.activity.detail) : ""} <span class="muted">· ${ago(a.activity.since)}</span></span>`
        : '<span class="muted">—</span>'}</td>
      <td class="mono small ellipsis" style="max-width:190px" title="${esc(a.id)}">${esc(a.id)}</td>
      <td class="small muted ellipsis" style="max-width:210px" title="${esc((a.provider||"") + " / " + (a.model||""))}">${(a.provider || a.model) ? esc(a.provider || "—") + " / " + esc(a.model || "—") : (a.external ? "Web 默认" : "— / —")}</td>
      <td class="mono small muted ellipsis" style="max-width:260px" title="${esc(a.cwd)}">${esc(a.cwd)}</td>
      <td class="small muted c">${fmt(a.updated_at)}<span class="muted"> · ${ago(a.updated_at)}</span></td>
      <td class="actions">
        <button onclick="openAgent('${esc(a.id)}')">详情</button>
        ${a.status === "interrupted" ? `<button class="primary" onclick="quickResume('${esc(a.id)}')">恢复</button>` : ""}
        <button class="danger" onclick="deleteAgent('${esc(a.id)}')">删除</button>
      </td>
    </tr>`).join("");
  const cwds = (workspaceData.workspaces || []).map(w => `<option value="${esc(w.cwd)}">`).join("");
  $("view").innerHTML = `
    <div class="panel"><h2>启动新任务 <span class="muted small" id="dfltModelHint"></span></h2><div class="body">
      <textarea id="newTask" style="width:100%;min-height:64px" placeholder="任务描述，例如：阅读 README 并总结项目结构"></textarea>
      <div class="row" style="margin-top:9px">
        <input id="newCwd" list="cwdList" style="flex:1;min-width:250px" value="${esc(tempCwd)}" placeholder="程序目录/workspace" title="留空使用默认工作区">
        <datalist id="cwdList">${cwds}</datalist>
        <input id="newName" style="width:180px" placeholder="名称（可选）">
        <select id="newPerm">${permOptionsHtml("workspace-write")}</select>
        <button id="btnDefaultCwd">默认工作区</button>
        <button class="primary" id="btnStartAgent">启动</button>
      </div>
      <p class="muted small">以上均为执行前要求，不会修改 DSH 全局默认；可在工作区页保存不同默认值。</p>
      <div class="row" style="margin-top:9px;flex-wrap:wrap;gap:8px;align-items:center">
        <select id="newModel" style="width:280px" title="来自 DSH modelCatalog（实时）">${modelOptions || '<option value="">（DSH 未连接，使用默认）</option>'}</select>
        <select id="newEffort" style="width:170px" title="当前模型支持的思考强度，来自 DSH modelCatalog"></select>
        <select id="newPreset" style="width:190px" title="来自 DSH agent_presets（实时）">${presetOptions || '<option value="">（无预设）</option>'}</select>
        <span class="muted small" id="newModelNote"></span>
      </div>
      <p class="muted small" style="margin-top:6px">字段来源：工作目录=DSH 工作区；权限=DSH permissionPresets/catalog；Agent 预设=DSH agent_presets；模型/服务商/思考强度=DSH modelCatalog。</p>
    </div></div>
    <div class="panel"><h2>任务 <span class="muted small">（共 ${data.summary.total_stored ?? rows.length} 个，临时 ${tempCount} 个）</span></h2>
      <div class="batchbar">
        <span class="muted small">已选 <b id="selCount">0</b> 个</span>
        <button id="btnDeleteSel" class="danger" disabled>删除选中</button>
        <button id="btnCleanTemp" class="danger" ${tempCount ? "" : "disabled"}>清理全部临时</button>
        <label class="small muted" style="display:flex;gap:6px;align-items:center;cursor:pointer">
          <input type="checkbox" class="sel" id="chkTemp" ${window._tempOnly ? "checked" : ""}>仅看临时
        </label>
        <span class="spacer"></span>
        <span class="muted small">临时 = 工作目录位于系统 Temp 下</span>
      </div>
      <div class="body flush"><table>
        <thead><tr>
          <th style="width:1%"><input type="checkbox" class="sel" id="selAll"></th>
          <th>名称</th><th class="c">状态</th><th class="c">正在做</th><th>会话</th><th>模型</th><th>工作目录</th><th class="c">更新</th><th style="width:1%;white-space:nowrap">操作</th>
        </tr></thead>
        <tbody>${body || `<tr><td colspan="9" class="empty">${window._tempOnly ? "没有临时任务" : "还没有任务，上面启动一个。"}</td></tr>`}</tbody>
      </table></div>
      </div>`;
  async function applyWorkspaceDefaults(){
    const path = $("newCwd").value.trim();
    const prefs = await api("/api/workspace-defaults?cwd=" + encodeURIComponent(path));
    const values = prefs.settings || {};
    $("newPerm").value = values.permission || "workspace-write";
    $("newModel").value = values.model ? ((values.provider || "") + "|" + values.model) : "";
    fillTaskEfforts();
    if($("newEffort")) $("newEffort").value = values.effort || "";
    if($("newPreset")) $("newPreset").value = values.preset || "standard";
    if($("dfltModelHint")) $("dfltModelHint").textContent = values.model ? ("默认要求：" + values.model) : "";
  }
  $("newCwd").onchange = () => applyWorkspaceDefaults().catch(e => toast(e.message, true));
  await applyWorkspaceDefaults();
  $("btnDefaultCwd").onclick = async () => {
    try{
      const data = await api("/api/default-workspace");
      $("newCwd").value = data.path;
      toast("已填入默认工作区：" + data.path);
    }catch(error){ if(error.name === "StaleView") return;  toast("获取失败: " + error.message, true); }
  };
  function fillTaskEfforts(){
    const pickSel = $("newModel"); if(!pickSel) return;
    const list = window._taskModels || [];
    const pick = list.find(m => (m.provider + "|" + m.model) === pickSel.value) || list.find(m => m.default) || list[0];
    const effortSel = $("newEffort");
    if(effortSel){
      const efforts = (pick && pick.efforts) || [];
      effortSel.innerHTML = '<option value="">默认' + (pick && pick.default_effort ? "（" + esc(pick.default_effort) + "）" : "") + '</option>' +
        efforts.map(e => `<option value="${esc(e.id)}" title="${esc(e.description || "")}" ${e.default ? "selected" : ""}>${esc(e.name || e.id)}</option>`).join("");
    }
    const note = $("newModelNote");
    if(note){
      if(!pick) note.textContent = "";
      else if(!(pick.efforts || []).length) note.textContent = "该模型无思考强度层级";
      else note.textContent = pick.default_effort ? ("默认强度：" + pick.default_effort) : "";
    }
  }
  if($("newModel")) $("newModel").onchange = fillTaskEfforts;
  fillTaskEfforts();
  $("btnStartAgent").onclick = async () => {
    const task = $("newTask").value.trim(), cwd = $("newCwd").value.trim();
    if(!task){ toast("任务必须填写", true); return; }
    try{
      const agent = await api("/api/agents", {method:"POST", body: JSON.stringify({
        task, cwd,
        name: $("newName").value.trim() || undefined,
        permission: $("newPerm").value,
        provider: (($("newModel").value || "|").split("|")[0]) || undefined,
        model: (($("newModel").value || "|").split("|")[1]) || undefined,
        effort: $("newEffort").value || undefined,
        preset: $("newPreset").value || undefined,
      })});
      toast("已启动 " + (agent.name || agent.id));
      await renderAgents();
      openAgent(agent.id);
    }catch(error){ if(error.name === "StaleView") return;  toast("启动失败: " + error.message, true); }
  };
  document.querySelectorAll("#view input.sel[data-id]").forEach(box => {
    box.onchange = () => {
      if(box.checked) window._sel.add(box.dataset.id); else window._sel.delete(box.dataset.id);
      updateSelBar();
    };
  });
  $("selAll").onchange = (event) => {
    document.querySelectorAll("#view input.sel[data-id]").forEach(box => {
      box.checked = event.target.checked;
      if(event.target.checked) window._sel.add(box.dataset.id); else window._sel.delete(box.dataset.id);
    });
    updateSelBar();
  };
  $("chkTemp").onchange = (event) => { window._tempOnly = event.target.checked; renderAgents(); };
  $("btnDeleteSel").onclick = () => deleteAgents([...window._sel]);
  $("btnCleanTemp").onclick = () => deleteAgents(rows.filter(a => isTemp(a.cwd)).map(a => a.id));
  updateSelBar();
}

async function quickResume(id){
  try{
    await api(`/api/agents/${encodeURIComponent(id)}/resume`, {method:"POST", body: JSON.stringify({task: ""})});
    toast("已恢复执行");
    await Promise.all([renderAgents(), updateBadges()]);
  }catch(error){ if(error.name === "StaleView") return;  toast("恢复失败: " + error.message, true); }
}

async function deleteAgent(id){
  if(!confirm("删除这条任务记录？将同时删除其事件，不可恢复（已改文件不回滚）。")) return;
  try{
    await api("/api/agents/" + encodeURIComponent(id), {method:"DELETE"});
    window._sel.delete(id);
    toast("已删除");
    await render();
  }catch(error){ if(error.name === "StaleView") return;  toast("删除失败: " + error.message, true); }
}
async function deleteAgents(ids){
  if(!ids.length){ toast("没有选中项", true); return; }
  if(!confirm(`删除选中的 ${ids.length} 个任务记录？事件一并删除，不可恢复。`)) return;
  try{
    const result = await api("/api/agents/delete", {method:"POST", body: JSON.stringify({ids})});
    ids.forEach(id => window._sel.delete(id));
    toast(`已删除 ${result.deleted} 个`);
    await render();
  }catch(error){ if(error.name === "StaleView") return;  toast("批量删除失败: " + error.message, true); }
}

async function renderPrompt(){
  if(view !== "prompt") return;
  const [modelsData, sessionsData, defaultsData, workspacesData] = await Promise.all([
    api("/api/models"),
    Promise.resolve({sessions: [], warning: null}),
    api("/api/defaults"),
    api("/api/workspaces").catch(() => ({workspaces: []})),
  ]);
  window._models = modelsData.models || [];
  window._sessions = sessionsData.sessions || [];
  window._sessionTitles = {};
  window._sessions.forEach(item => { window._sessionTitles[item.id] = item.name || ""; });
  const defaults = defaultsData.defaults || {};
  window._defaults = defaults;
  const sessionHints = window._sessions.slice(0, 300).map(s =>
    `<option value="${esc(s.id)}" label="${esc((s.name || "(未命名)") + " · " + s.status)}"></option>`).join("");
  const modelOptions = window._models.map(m =>
    `<option value="${esc(m.provider)}|${esc(m.model)}" ${defaults.provider === m.provider && defaults.model === m.model ? "selected" : ""}>${esc(m.label)}</option>`).join("");
  const cwdOptions = (workspacesData.workspaces || []).map(w => `<option value="${esc(w.cwd)}">`).join("");
  const transportHttp = defaults.transport === "http" || !defaults.transport;
  const httpUrl = defaults.http_url || "http://127.0.0.1:8770/mcp";
  $("view").innerHTML = `
    <div class="panel"><h2>生成 AI 接入提示词</h2>
      <div class="body">
        <div class="prompt-grid">
          <div>
            <div class="field"><label>任务描述</label>
              <textarea id="pTask" style="min-height:110px" placeholder="背景、目标、验收标准、禁止事项……"></textarea>
            </div>
            <div class="field"><label>会话（可选，手动填写）</label>
              <div class="row">
                <input id="pSession" list="pSessionList" style="flex:1;min-width:0" placeholder="session-xxxx（留空=委派新任务；填写=接管该会话）">
                <button id="btnSessions">载入会话建议</button>
              </div>
              <datalist id="pSessionList">${sessionHints}</datalist>
              <span class="hint">会话 ID 由你自己粘贴；生成器不会替你选。</span>
            </div>
            <div class="field"><label>工作目录（本次可用范围）</label>
              <input id="pCwd" list="pCwdList" value="${esc(defaults.cwd || "")}" placeholder="留空 = 默认：${esc(defaults.cwd || "")}">
              <datalist id="pCwdList">${cwdOptions}</datalist>
            </div>
            <div class="field"><label>模型要求（执行前核验，不修改全局默认）</label>
              <select id="pModel"><option value="|">— 使用工作区默认要求 —</option>${modelOptions}</select>
            </div>
            <div class="field"><label>接入方式（MCP 传输）</label>
              <select id="pTransport">
                <option value="http" ${transportHttp ? "selected" : ""}>HTTP（Streamable HTTP，默认）</option>
              </select>
              <input id="pHttpUrl" style="margin-top:6px" placeholder="HTTP 地址" value="${esc(httpUrl)}">
            </div>
            <div class="row">
              <div class="field" style="flex:1"><label>权限（本次可用范围）</label>
                <select id="pPerm">
                  ${permOptionsHtml(defaults.permission || "workspace-write")}
                </select>
              </div>
              <div class="field" style="flex:1"><label>预设</label>
                <input id="pPreset" list="pPresetList" value="${esc(defaults.preset || "standard")}">
                <datalist id="pPresetList"><option value="standard"></option><option value="minimal"></option></datalist>
              </div>
            </div>
          </div>
          <div>
            <div class="field"><label>预览</label>
              <pre class="code" id="pPreview" style="max-height:520px;white-space:pre-wrap">${window._promptGenerated ? esc(window._promptGenerated) : "点击“生成提示词”……"}</pre>
            </div>
          </div>
        </div>
      </div>
      <div class="body" style="border-top:1px solid var(--line);display:flex;gap:8px;flex-wrap:wrap">
        <button class="primary" id="btnGenPrompt">生成提示词</button>
        <button id="btnCopyPrompt">复制</button>
        <button id="btnDownloadPrompt">下载 .md</button>
        <span class="spacer"></span>
      </div>
    </div>
    <div class="panel"><div class="body muted small">默认值与新建任务共用。在「工作区」页设置；模型只作匹配要求，不更改全局默认。<button onclick="setView('workspaces')">设置工作区默认值</button></div></div>`;
  let generated = window._promptGenerated || "";
  async function generate(){
    const [provider, model] = ($("pModel").value || "|").split("|");
    const sessionId = $("pSession").value.trim();
    const payload = {
      task: $("pTask").value,
      cwd: $("pCwd").value.trim(),
      session_id: sessionId,
      session_title: window._sessionTitles[sessionId] || "",
      provider, model,
      permission: $("pPerm").value,
      preset: $("pPreset").value.trim(),
      transport: $("pTransport").value,
      http_url: $("pTransport").value === "http" ? ($("pHttpUrl").value.trim() || "http://127.0.0.1:8770/mcp") : "",
    };
    const result = await api("/api/prompt", {method:"POST", body: JSON.stringify(payload)});
    generated = result.prompt;
    window._promptGenerated = generated;
    $("pPreview").textContent = generated;
  }
  $("pCwd").onchange = async () => {
    try {
      const prefs = await api("/api/workspace-defaults?cwd=" + encodeURIComponent($("pCwd").value.trim()));
      const values = prefs.settings || {};
      $("pModel").value = (values.provider || "") + "|" + (values.model || "");
      $("pPerm").value = values.permission || "workspace-write";
      $("pPreset").value = values.preset || "standard";
    } catch(error){ if(error.name === "StaleView") return;  toast(error.message, true); }
  };
  $("btnGenPrompt").onclick = () => generate().catch(e => toast("生成失败: " + e.message, true));
  $("btnCopyPrompt").onclick = async () => {
    if(!generated){ toast("先生成提示词", true); return; }
    try{ await navigator.clipboard.writeText(generated); toast("已复制到剪贴板"); }
    catch {
      const area = document.createElement("textarea");
      area.value = generated; document.body.appendChild(area); area.select();
      document.execCommand("copy"); area.remove(); toast("已复制");
    }
  };
  $("btnDownloadPrompt").onclick = () => {
    if(!generated){ toast("先生成提示词", true); return; }
    const blob = new Blob([generated], {type: "text/markdown;charset=utf-8"});
    const link = document.createElement("a");
    link.href = URL.createObjectURL(blob);
    link.download = "codex-prompt.md";
    link.click();
    URL.revokeObjectURL(link.href);
  };
  $("pSession").onchange = () => {
    const id = $("pSession").value.trim();
    const session = (window._sessions || []).find(x => x.id === id);
    if(session && session.cwd && !$("pCwd").value.trim()) $("pCwd").value = session.cwd;
  };
  $("btnSessions").onclick = async () => {
    try{
      const data = await api("/api/sessions");
      window._sessions = data.sessions || [];
      window._sessionTitles = {};
      window._sessions.forEach(item => { window._sessionTitles[item.id] = item.name || ""; });
      $("pSessionList").innerHTML = window._sessions.map(s =>
        `<option value="${esc(s.id)}" label="${esc((s.name || "(未命名)") + " · " + s.status)}"></option>`).join("");
      toast(`已载入 ${window._sessions.length} 个会话建议` + (data.warning ? `（${data.warning}）` : ""));
    }catch(error){ if(error.name === "StaleView") return;  toast("载入失败: " + error.message, true); }
  };
}

async function renderMemos(){
  if(view !== "memos") return;
  const data = await api("/api/memos");
  const memos = data.memos || [];
  window._memos = memos;
  const rows = memos.map(m => `
    <tr class="${m.pinned ? "row-active" : ""}">
      <td style="width:1%"><input type="checkbox" class="sel" data-memo="${esc(m.id)}"></td>
      <td class="ellipsis" title="${esc(m.title)}">${m.pinned ? "📌 " : ""}${esc(m.title)}</td>
      <td class="small muted ellipsis" style="max-width:320px" title="${esc(m.content || "")}">${esc(short((m.content || "").replace(/\s+/g, " "), 70))}</td>
      <td class="small muted">${(m.tags || []).map(t => `<span class="tag">${esc(t)}</span>`).join(" ") || "—"}</td>
      <td class="small muted c">${fmt(m.updated_at)}</td>
      <td class="actions">
        <button onclick="editMemo('${esc(m.id)}')">编辑</button>
        <button onclick="copyMemo('${esc(m.id)}')">复制</button>
        <button onclick="pinMemo('${esc(m.id)}')">${m.pinned ? "取消置顶" : "置顶"}</button>
        <button class="danger" onclick="deleteMemo('${esc(m.id)}')">删除</button>
      </td>
    </tr>`).join("");
  $("view").innerHTML = `
    <div class="panel"><h2>新建备忘录</h2><div class="body">
      <div class="field"><label>标题</label>
        <input id="memoTitle" style="width:100%" placeholder="例如：Codex 接入提示词 / 常用 SSH 命令">
      </div>
      <div class="field"><label>内容（支持 Markdown 文本）</label>
        <textarea id="memoContent" style="width:100%;min-height:150px" placeholder="粘贴提示词或笔记……"></textarea>
      </div>
      <div class="row">
        <input id="memoTags" style="flex:1;min-width:200px" placeholder="标签，用逗号分隔，如：提示词,codex">
        <label class="small muted" style="display:flex;gap:6px;align-items:center">
          <input type="checkbox" class="sel" id="memoPinned">置顶
        </label>
        <button class="primary" id="btnMemoSave">保存备忘录</button>
        <button id="btnMemoClear">清空</button>
      </div>
      <span class="hint">保存后点击列表里的「复制」可一键复制内容。</span>
    </div></div>
    <div class="panel"><h2>备忘录 <span class="muted small">（共 ${data.total ?? memos.length} 条）</span></h2>
      <div class="batchbar">
        <input id="memoSearch" style="flex:1;min-width:200px" placeholder="搜索标题 / 内容 / 标签">
        <button id="btnMemoSearch">搜索</button>
        <span class="spacer"></span>
        <span class="muted small">数据存于 state/memos.json</span>
      </div>
      <div class="body flush"><table>
        <thead><tr><th style="width:1%"></th><th>标题</th><th>内容</th><th>标签</th><th class="c">更新时间</th><th style="width:1%">操作</th></tr></thead>
        <tbody>${rows || '<tr><td colspan="6" class="empty">还没有备忘录，上面新建一条。</td></tr>'}</tbody>
      </table></div></div>`;

  function payloadFromForm(){
    return {
      title: $("memoTitle").value.trim(),
      content: $("memoContent").value,
      tags: $("memoTags").value.split(",").map(t => t.trim()).filter(Boolean),
      pinned: $("memoPinned").checked,
    };
  }
  async function saveMemo(editingId){
    const payload = payloadFromForm();
    if(!payload.title && !payload.content){ toast("标题或内容至少填一个", true); return; }
    try{
      if(editingId) await api("/api/memos/" + encodeURIComponent(editingId), {method:"PUT", body: JSON.stringify(payload)});
      else await api("/api/memos", {method:"POST", body: JSON.stringify(payload)});
      toast(editingId ? "已更新" : "已保存");
      await renderMemos();
    }catch(error){ if(error.name === "StaleView") return;  toast("保存失败: " + error.message, true); }
  }
  window._editingMemo = window._editingMemo || null;
  $("btnMemoSave").onclick = () => saveMemo(window._editingMemo);
  $("btnMemoClear").onclick = () => {
    window._editingMemo = null;
    $("memoTitle").value = ""; $("memoContent").value = "";
    $("memoTags").value = ""; $("memoPinned").checked = false;
  };
  $("btnMemoSearch").onclick = async () => {
    const q = $("memoSearch").value.trim();
    try{
      const found = await api("/api/memos" + (q ? "?q=" + encodeURIComponent(q) : ""));
      window._memos = found.memos || [];
      toast(`找到 ${window._memos.length} 条`);
      await renderMemos();
    }catch(error){ if(error.name === "StaleView") return;  toast("搜索失败: " + error.message, true); }
  };
  $("memoSearch").onkeydown = (event) => { if(event.key === "Enter") $("btnMemoSearch").click(); };
  // restore editor if a memo is being edited
  if(window._editingMemo){
    const memo = memos.find(m => m.id === window._editingMemo);
    if(memo){
      $("memoTitle").value = memo.title || "";
      $("memoContent").value = memo.content || "";
      $("memoTags").value = (memo.tags || []).join(", ");
      $("memoPinned").checked = !!memo.pinned;
      $("btnMemoSave").textContent = "更新备忘录";
    }
  }
}

function editMemo(id){
  window._editingMemo = id;
  renderMemos();
}
async function copyMemo(id){
  const memo = (window._memos || []).find(m => m.id === id);
  if(!memo){ toast("未找到", true); return; }
  try{ await navigator.clipboard.writeText(memo.content || ""); toast("已复制到剪贴板"); }
  catch{
    const area = document.createElement("textarea");
    area.value = memo.content || ""; document.body.appendChild(area); area.select();
    document.execCommand("copy"); area.remove(); toast("已复制");
  }
}
async function pinMemo(id){
  const memo = (window._memos || []).find(m => m.id === id);
  if(!memo) return;
  try{
    await api("/api/memos/" + encodeURIComponent(id), {method:"PUT", body: JSON.stringify({pinned: !memo.pinned})});
    toast(memo.pinned ? "已取消置顶" : "已置顶");
    await renderMemos();
  }catch(error){ if(error.name === "StaleView") return;  toast("操作失败: " + error.message, true); }
}
async function deleteMemo(id){
  if(!confirm("删除这条备忘录？不可恢复。")) return;
  try{
    await api("/api/memos/" + encodeURIComponent(id), {method:"DELETE"});
    toast("已删除");
    if(window._editingMemo === id) window._editingMemo = null;
    await renderMemos();
  }catch(error){ if(error.name === "StaleView") return;  toast("删除失败: " + error.message, true); }
}

async function renderPreamble(){
  if(view !== "preamble") return;
  const data = await api("/api/preamble");
  window._preambleDefault = data.default_template || "";
  $("view").innerHTML = `
    <div class="panel"><h2>前置提示词（每个 MCP 任务自动注入）<span class="muted small">无人值守约束 · 高危权限禁令 · 结束给选项</span></h2>
      <div class="body">
        <div class="row" style="margin-bottom:10px">
          <label class="small" style="display:flex;gap:6px;align-items:center;cursor:pointer">
            <input type="checkbox" class="sel" id="preEnabled" ${data.enabled ? "checked" : ""}>启用前置提示词
          </label>
          <label class="small muted">作用范围</label>
          <select id="preScope" style="padding:5px 8px">
            <option value="new_session" ${data.scope === "new_session" ? "selected" : ""}>仅新对话（默认）</option>
            <option value="every_request" ${data.scope === "every_request" ? "selected" : ""}>每条请求（含继续/恢复）</option>
          </select>
          <span class="spacer"></span>
          <span class="muted small">占位符：{permission} · {permission_note} · {cwd}</span>
        </div>
        <textarea id="preTemplate" style="width:100%;min-height:320px;font-family:ui-monospace,Consolas,monospace;font-size:12.5px">${esc(data.template || "")}</textarea>
        <div class="row" style="margin-top:10px">
          <button class="primary" id="btnPreSave">保存</button>
          <button id="btnPreReset">恢复默认模板</button>
          <button id="btnPrePreviewDanger">预览 danger-full-access</button>
          <button id="btnPrePreviewWrite">预览 workspace-write</button>
          <span class="spacer"></span>
          <span class="muted small">保存后对之后创建的每个任务生效</span>
        </div>
        <pre class="code" id="prePreview" style="margin-top:12px;max-height:300px;white-space:pre-wrap;display:none"></pre>
      </div>
    </div>`;
  $("btnPreSave").onclick = async () => {
    try{
      await api("/api/preamble", {method:"PUT", body: JSON.stringify({
        template: $("preTemplate").value,
        enabled: $("preEnabled").checked,
        scope: $("preScope").value,
      })});
      toast("已保存，新任务将使用此提示词");
    }catch(error){ if(error.name === "StaleView") return;  toast("保存失败: " + error.message, true); }
  };
  $("btnPreReset").onclick = () => {
    if(!confirm("恢复内置默认模板？当前编辑内容会被覆盖。")) return;
    $("preTemplate").value = window._preambleDefault || "";
    toast("已填入默认模板，记得点保存");
  };
  const showPreview = (permission) => {
    const body = $("preTemplate").value
      .replaceAll("{permission}", permission)
      .replaceAll("{cwd}", "<workspace path>")
      .replaceAll("{permission_note}", permission === "danger-full-access"
        ? "本会话为高危权限 danger-full-access：任何影响系统安全与稳定性的高危命令……等待人工授权。"
        : permission === "read-only" ? "只读权限：不得修改或删除任何文件。"
        : "只能修改工作目录内的文件；不要写入系统目录。");
    $("prePreview").style.display = "";
    $("prePreview").textContent = body;
  };
  $("btnPrePreviewDanger").onclick = () => showPreview("danger-full-access");
  $("btnPrePreviewWrite").onclick = () => showPreview("workspace-write");
}

async function renderBackupView(){
  if(view !== "backup") return;
  $("view").innerHTML = '<div class="panel"><div class="empty">加载打包/备份面板…</div></div>';
  await renderBackupCard();
}

function fmtBk(n){
  n = Number(n) || 0;
  if(n >= 1073741824) return (n / 1073741824).toFixed(2) + " GB";
  if(n >= 1048576) return (n / 1048576).toFixed(1) + " MB";
  if(n >= 1024) return (n / 1024).toFixed(0) + " KB";
  return n + " B";
}

async function renderBackupCard(){
  const host = $("view"); if(!host) return;
  let info;
  try{ info = await api("/api/backup/categories"); }catch(error){ info = {categories: [], settings: {}}; }
  const settings = info.settings || {};
  const cats = info.categories || [];
  const defaultCats = cats.filter(c => c.default).map(c => c.id);
  window._bkCats = cats;
  window._bkSettings = settings;
  let previewInfo = {};
  try{
    const allIds = cats.map(c => c.id).join(",");
    previewInfo = await api("/api/backup/preview?categories=" + encodeURIComponent(allIds));
  }catch(error){ previewInfo = {}; }
  let sizes = previewInfo.sizes || {};
  window._bkSizes = sizes;
  const card = document.createElement("div");
  card.className = "panel";
  card.innerHTML = `
    <h2>DSH 打包/备份 <span class="muted small">分类打包 · sha256 · 定时 · 对比 · 一键还原</span></h2>
    <div class="body">
      <div class="small" style="border:1px solid var(--warn);border-radius:8px;padding:8px 10px;margin-bottom:10px;line-height:1.6">
        <b>⚠ 影响说明</b>：<b>打包 / 定时备份</b> 只读，不影响当前 DSH；<b>还原</b> 会覆盖当前 DSH_HOME 下选中分类的文件，<b>一键修复</b> 会重置桥接 token、移走本机凭据——两者都会改变当前环境与连接。执行前会自动安全备份，建议先停止 DSH Web 并确认任务已保存。
      </div>
      <div class="row" style="justify-content:space-between;align-items:flex-start;gap:12px;margin-bottom:10px">
        <div class="muted small">选择要打包的内容（DSH_HOME：配置 / 插件 / 会话等；本体默认只含版本与插件清单；勾选大分类会成倍增加磁盘占用与耗时）</div>
        <button class="primary" id="btnBkStart" title="只读打包，不影响 DSH 运行">立即打包（只读）</button>
      </div>
      <div style="display:grid;grid-template-columns:repeat(auto-fill,minmax(250px,1fr));gap:8px">
        ${cats.map(c => `<label class="small" style="display:flex;gap:8px;align-items:flex-start;cursor:pointer;background:var(--panel2);border:1px solid var(--line);border-radius:8px;padding:8px 10px"><input type="checkbox" class="sel bk-cat" value="${esc(c.id)}" ${(settings.categories || []).includes(c.id) ? "checked" : ""} style="margin-top:2px"><span style="min-width:0"><span class="small">${esc(c.label)}</span><div class="muted" style="font-size:11px;margin-top:2px">${esc(c.id)} · <span class="bk-size" data-cat="${esc(c.id)}">${sizes[c.id] ? ("约 " + fmtBk(sizes[c.id])) : "计算中…"}</span>${c.huge ? ' · 体积大' : ''}${c.sensitive ? ' · 敏感' : ''}${c.detail ? '<br>' + esc(c.detail) : ''}</div></span></label>`).join("") || '<span class="muted small">（未读取到分类）</span>'}
      </div>
      <div class="row" style="margin-top:8px;gap:8px;align-items:center;flex-wrap:wrap">
        <button id="bkAll">全选</button><button id="bkNone">清空</button><button class="primary" id="bkSaveSel">保存勾选</button>
        <span class="muted small" id="bkSel" style="margin-left:6px"></span>
      </div>
      <div class="row" style="margin-top:14px;flex-wrap:wrap;gap:16px;align-items:flex-end;border-top:1px solid var(--line);padding-top:12px">
        <div class="field" style="margin:0"><div class="muted small">定时备份</div><label class="small" style="display:flex;gap:6px;align-items:center;margin-top:6px;white-space:nowrap"><input type="checkbox" class="sel" id="bkEnabled" ${settings.enabled ? "checked" : ""}> 开启</label><div class="muted" style="font-size:11px;margin-top:2px">默认关闭</div></div>
        <div class="field" style="margin:0"><div class="muted small">间隔</div><div class="row" style="margin-top:4px;gap:4px"><input id="bkInterval" type="number" min="1" style="width:76px" value="${esc(settings.interval_hours || 24)}"><span class="muted small">小时/次</span></div></div>
        <div class="field" style="margin:0"><div class="muted small">保留份数</div><div class="row" style="margin-top:4px;gap:4px"><input id="bkKeep" type="number" min="1" style="width:64px" value="${esc(settings.keep || 7)}"><span class="muted small">份</span></div></div>
        <button id="btnBkSave">保存定时设置</button>
        <span class="muted small" id="bkStatus" style="margin-left:auto"></span>
      </div>
      <div class="small muted" style="margin-top:6px">定时备份使用上方已保存的勾选内容。</div>
      <div style="margin-top:10px"><progress id="bkBar" max="100" value="0" style="width:100%;height:10px;accent-color:var(--accent)"></progress></div>
      <div class="small mono muted" id="bkProgress" style="margin-top:6px">未开始</div>
      <pre class="mono small muted" id="bkLog" style="margin:6px 0 0;max-height:110px;overflow:auto;white-space:pre-wrap"></pre>
    </div>
    <div class="body" style="border-top:1px solid var(--line)">
      <div class="row" style="justify-content:space-between;align-items:flex-start;flex-wrap:wrap;gap:10px">
        <div>
          <div class="small">跨机迁移校验</div>
          <div class="muted" style="font-size:11px;margin-top:2px">检查版本 / Node / 插件依赖 / 路径 / token / 凭据；能自动修的直接修</div>
        </div>
        <div class="row" style="gap:8px;flex-wrap:nowrap">
          <button id="btnBkVerify" title="只读检查，不修改环境">开始校验（只读）</button>
          <button id="btnBkFix" class="primary" title="会修改 token / 凭据 / 配置，并影响当前连接">一键修复（会改环境）</button>
        </div>
      </div>
      <div id="bkVerify" style="margin-top:10px"></div>
    </div>
    <div class="body" style="padding-bottom:2px"><div class="mono small muted" id="bkDir"></div><div class="small mono muted" id="bkCompare" style="margin-top:4px"></div><pre class="mono small" id="bkCompareLog" style="margin-top:6px;max-height:240px;overflow:auto;background:var(--panel2);border:1px solid var(--line);border-radius:8px;padding:8px;white-space:pre-wrap"></pre></div>
    <div class="body flush"><table><thead><tr><th>备份</th><th class="c">大小</th><th class="c">时间</th><th>sha256</th><th style="width:1%">操作</th></tr></thead><tbody id="bkRows"><tr><td colspan="5" class="empty">加载中…</td></tr></tbody></table></div>
    <div class="body"><p class="muted small" style="margin:0">还原会先自动生成一份安全备份；保存于 <span class="mono">data/backups</span>（项目内）；定时线程仅随面板启动。</p></div>`;

  host.innerHTML = "";
  host.append(card);
  const selected = () => [...document.querySelectorAll(".bk-cat:checked")].map(cb => cb.value);
  function updateSel(){
    const ids = selected();
    const bytes = ids.reduce((total, id) => total + (window._bkSizes[id] || 0), 0);
    if($("bkSel")) $("bkSel").textContent = ids.length ? ("已选 " + ids.length + " 项 · 约 " + fmtBk(bytes)) : "未选择任何分类";
  }
  function setAll(mode){
    document.querySelectorAll(".bk-cat").forEach(cb => {
      cb.checked = mode === "all" ? true : mode === "none" ? false : defaultCats.includes(cb.value);
    });
    updateSel();
  }
  document.querySelectorAll(".bk-cat").forEach(cb => cb.onchange = updateSel);
  $("bkAll").onclick = () => setAll("all");
  $("bkNone").onclick = () => setAll("none");
  updateSel();
  async function refreshSizes(){
    try{
      const ids = [...document.querySelectorAll(".bk-size")].map(el => el.dataset.cat).join(",");
      const data = await api("/api/backup/preview?categories=" + encodeURIComponent(ids));
      const next = data.sizes || {};
      if(Object.keys(next).length){
        window._bkSizes = next;
        document.querySelectorAll(".bk-size").forEach(el => {
          const value = next[el.dataset.cat];
          el.textContent = value ? ("约 " + fmtBk(value)) : (data.pending ? "计算中…" : "约 0 B");
        });
        updateSel();
      }
      if(data.pending) setTimeout(refreshSizes, 1500);
    }catch(error){ setTimeout(refreshSizes, 5000); }
  }
  if(previewInfo.pending) refreshSizes();
  async function refreshList(){
    try{
      const r = await api("/api/backup/list");
      if($("bkDir")) $("bkDir").textContent = "保存位置：" + (r.dir || "");
      const rows = (r.backups || []).map(b => `<tr><td class="mono small" title="${esc(b.name)}">${esc(b.name)}</td><td class="c">${(b.size/1048576).toFixed(1)} MB</td><td class="c small">${esc(b.mtime)}</td><td class="mono small" title="${esc(b.sha256)}">${esc((b.sha256 || "").slice(0, 16))}…</td><td style="white-space:nowrap;text-align:right"><button data-bk-compare="${esc(b.name)}">对比</button> <button data-bk-restore="${esc(b.name)}">还原</button> <a href="/api/backup/download?name=${encodeURIComponent(b.name)}" download style="display:inline-block;margin-left:6px;padding:6px 10px;border:1px solid var(--line);border-radius:6px;color:var(--text);text-decoration:none;font:inherit;font-size:13px;line-height:1.2">下载</a></td></tr>`).join("");
      $("bkRows").innerHTML = rows || '<tr><td colspan="5" class="empty">还没有备份</td></tr>';
      document.querySelectorAll("[data-bk-compare]").forEach(btn => btn.onclick = () => compareBackup(btn.dataset.bkCompare));
      document.querySelectorAll("[data-bk-restore]").forEach(btn => btn.onclick = () => restoreBackup(btn.dataset.bkRestore));
    }catch(error){ $("bkRows").innerHTML = '<tr><td colspan="5" class="empty">加载失败：' + esc(error.message) + '</td></tr>'; }
  }
  async function runVerify(){
    const box = $("bkVerify");
    if(box) box.textContent = "校验中…";
    try{
      const r = await api("/api/backup/verify");
      window._bkVerifyResult = r;
      const rows = (r.checks || []).map(c => `<tr><td class="c">${c.ok ? "✅" : "❌"}</td><td class="small" style="white-space:nowrap">${esc(c.label)}</td><td class="muted small">${esc(c.detail || "")}${c.command ? ` <span class="mono">→ ${esc(c.command)}</span>` : ""}</td></tr>`).join("");
      if(box) box.innerHTML = `<div class="small" style="margin-bottom:6px">${r.ready ? '<span class="pill completed">已就绪</span> 可以直接启动 DSH Web' : '<span class="pill error">存在未通过项</span> 见下表'}</div><div class="body flush"><table><thead><tr><th class="c" style="width:1%">状态</th><th>检查项</th><th>说明</th></tr></thead><tbody>${rows || '<tr><td colspan="3" class="empty">暂无</td></tr>'}</tbody></table></div>`;
    }catch(error){ if(box) box.textContent = "校验失败：" + error.message; }
  }
  if($("btnBkVerify")) $("btnBkVerify").onclick = runVerify;
  if($("btnBkFix")) $("btnBkFix").onclick = async () => {
    if(!window._bkVerifyResult){ await runVerify(); }
    const result = window._bkVerifyResult || {checks: []};
    const actions = [...new Set((result.checks || []).filter(c => !c.ok && c.fix).map(c => c.fix))];
    if(!actions.length){ toast("没有可自动修复项；请按校验结果中的命令处理", true); return; }
    const NL = String.fromCharCode(10);
    const labels = {
      dirs: "创建缺失的目录（DSH_HOME / 状态目录）",
      token: "重置桥接 token 并改写 DSH 注册配置（现有 MCP 连接会失效，需重启 HTTP）",
      creds: "移走换机不可解密的 DPAPI 凭据（之后需重新粘贴 DSH Web 启动链接）"
    };
    const list = actions.map(a => "· " + (labels[a] || a)).join(NL);
    if(!confirm("将执行：" + NL + list + NL + NL + "影响：会修改当前环境与连接，执行前会保留必要备份。继续？")) return;
    try{
      const fixed = await api("/api/backup/fix", {method:"POST", body: JSON.stringify({actions})});
      toast((fixed.done || []).join("；") || "完成");
      await runVerify();
    }catch(error){ toast("修复失败：" + error.message, true); }
  };
  window._bkRunVerify = runVerify;

  $("btnBkSave").onclick = async () => {
    try{
      await api("/api/backup/settings", {method:"PUT", body: JSON.stringify({
        enabled: !!$("bkEnabled").checked, interval_hours: Number($("bkInterval").value || 24),
        keep: Number($("bkKeep").value || 7), categories: settings.categories || selected()})});
      $("bkStatus").textContent = "定时设置已保存（内容使用上方已保存的勾选）";
    }catch(error){ toast("保存失败：" + error.message, true); }
  };
  if($("bkSaveSel")) $("bkSaveSel").onclick = async () => {
    const ids = selected();
    if(!ids.length){ toast("先勾选至少一个分类", true); return; }
    try{
      await api("/api/backup/settings", {method:"PUT", body: JSON.stringify({categories: ids})});
      settings.categories = ids;
      toast("已保存勾选（" + ids.length + " 项），下次打开保持；定时备份也使用这份内容");
    }catch(error){ toast("保存失败：" + error.message, true); }
  };
  $("btnBkStart").onclick = async () => {
    try{
      const r = await api("/api/backup/start", {method:"POST", body: JSON.stringify({categories: selected()})});
      $("bkStatus").textContent = r.started ? "打包中…" : (r.reason || "未启动");
      if(r.started){ $("bkBar").value = 0; $("bkProgress").textContent = "正在收集文件…"; $("bkLog").textContent = ""; pollBackupJob(); }
    }catch(error){ toast("打包失败：" + error.message, true); }
  };
  window._bkRefresh = refreshList;
  await refreshList();
  try{ const job = await api("/api/backup/job"); if(job.running) pollBackupJob(); }catch(error){ /* 忽略 */ }
}

async function pollBackupJob(){
  const bar = $("bkBar"), el = $("bkProgress"), log = $("bkLog");
  try{
    const job = await api("/api/backup/job");
    if(job.running){
      if(bar) bar.value = job.progress || 0;
      if(el) el.textContent = (job.kind === "restore" ? "还原中 " : "打包中 ") + (job.progress || 0) + "% · 文件 " + (job.done || 0) + "/" + (job.total || "…") + " · " + fmtBk(job.bytes_done) + " / " + fmtBk(job.bytes_total) + (job.current ? " · 当前 " + job.current : "");
      if(log && Array.isArray(job.log) && job.log.length) log.textContent = job.log.slice(-8).join(" | ");
      setTimeout(pollBackupJob, 800); return;
    }
    if(el) el.textContent = job.error ? ("失败：" + job.error) : (job.result ? ("完成：" + (job.result.name || "") + " · " + fmtBk(job.result.size) + " · sha256 " + (job.result.sha256 || "").slice(0, 16) + "…") : "未开始");
    const status = $("bkStatus"); if(status) status.textContent = job.error ? "失败" : (job.result ? "已完成" : "未开始");
    if(bar && !job.error) bar.value = 100;
    if(window._bkRefresh) await window._bkRefresh();
    if(job.kind === "restore" && !job.error){
      toast("还原完成：建议重启 DSH Web 与 HTTP 后再使用");
      if(window._bkRunVerify) await window._bkRunVerify();
    }
  }catch(error){ if(el) el.textContent = "状态读取失败：" + error.message; }
}

async function compareBackup(name){
  const el = $("bkCompare");
  try{
    await api("/api/backup/compare", {method:"POST", body: JSON.stringify({name})});
    if(el) el.textContent = "对比中…（后台计算 sha256，可离开页面）";
    if($("bkCompareLog")) $("bkCompareLog").textContent = "";
    const poll = async () => {
      try{
        const job = await api("/api/backup/compare/job");
        if(job.running){
          if(el) el.textContent = "对比中 " + (job.progress || 0) + "% · 文件 " + (job.done || 0) + "/" + (job.total || "…") + (job.current ? " · 当前 " + job.current : "");
          setTimeout(poll, 600); return;
        }
        if(job.error){ if(el) el.textContent = "对比失败：" + job.error; toast("对比失败：" + job.error, true); return; }
        const r = job.result || {};
        const msg = r.consistent ? "一致：当前文件与备份 sha256 全部相同" : ("不一致：改动 " + (r.changed || []).length + " / 缺失 " + (r.missing || []).length + " / 多出 " + (r.extra || []).length);
        if(el) el.textContent = name + " → " + msg;
        const log = $("bkCompareLog");
        if(log){
          const lines = ["对比 " + name, "结果：" + msg, "一致文件：" + (r.same || 0)];
          const add = (title, arr) => {
            if(!arr || !arr.length) return;
            lines.push("");
            lines.push("== " + title + " (" + arr.length + ") ==");
            arr.forEach(x => {
              if(typeof x === "string"){ lines.push(x); return; }
              lines.push((x.path || "") + "  " + (x.expected ? (x.expected.slice(0, 12) + " -> " + (x.actual || "").slice(0, 12)) : ""));
            });
          };
          add("改动", r.changed); add("缺失", r.missing); add("多出", r.extra);
          log.textContent = lines.join(String.fromCharCode(10));
        }
        toast(msg, !r.consistent);
      }catch(error){ if(el) el.textContent = "对比状态读取失败：" + error.message; }
    };
    poll();
  }catch(error){ if(el) el.textContent = "对比失败：" + error.message; toast("对比失败：" + error.message, true); }
}

async function restoreBackup(name){
  if(!confirm("还原到 " + name + "？\n\n影响：会覆盖当前 DSH_HOME 下选中分类的文件，可能导致正在运行的 DSH 会话/插件状态变化；会先自动生成安全备份。\n建议：先停止 DSH Web 并确认任务已保存。")) return;
  const targetHome = (prompt("还原目标 DSH_HOME（跨机迁移可填新路径；留空=当前路径）", "") || "").trim();
  const rewritePaths = targetHome ? confirm("是否把配置里的旧绝对路径重写为目标路径？") : false;
  const startWeb = confirm("还原后启动 DSH Web？");
  try{
    const r = await api("/api/backup/restore", {method:"POST", body: JSON.stringify({name, confirm:true, start_web: startWeb, target_home: targetHome || undefined, rewrite_paths: rewritePaths})});
    toast(r.started ? "还原中…" : (r.reason || "未启动"), !r.started);
    if(r.started) pollBackupJob();
  }catch(error){ toast("还原失败：" + error.message, true); }
}

async function renderCalls(){
  if(view !== "calls") return;
  const data = await api("/api/calls?limit=200");
  const rows = (data.calls || []).map(c => `
    <tr><td class="small muted c">${fmt(c.time)}</td>
    <td class="c"><span class="tag">${c.source === "mcp" ? "MCP" : "面板"}</span> <span class="tag" style="opacity:.85">${esc(c.action)}</span></td>
    <td class="mono small">${esc(short(c.agent_id || "", 24))}</td>
    <td class="small muted">${esc(short(JSON.stringify(c.detail || {}), 90))}</td></tr>`).join("");
  $("view").innerHTML = `
    <div class="panel"><h2>调用记录 <span class="muted small">（面板发起的操作，最近 200 条）</span></h2>
      <div class="body flush"><table>
        <thead><tr><th class="c">时间</th><th class="c">动作</th><th>任务/会话</th><th>详情</th></tr></thead>
        <tbody>${rows || '<tr><td colspan="4" class="empty">暂无记录</td></tr>'}</tbody>
      </table></div></div>`;
}


async function updateBadges(){
  try{
    const [pulse, webStatus] = await Promise.all([
      api("/api/pulse"),
      api("/api/web/status").catch(() => ({})),
    ]);
    $("activeText").textContent = `活跃 ${pulse.active}`;
    $("activeDot").className = "dot " + (pulse.active ? "on" : "");
    $("dashDot").className = "dot " + (pulse.http.running ? "on" : "off");
    $("dashText").textContent = pulse.http.running ? "MCP 运行中" : "MCP 未运行";
    if($("webDot")){
      const webRunning = !!(webStatus && webStatus.running);
      $("webDot").className = "dot " + (webRunning ? "on" : "off");
      $("webText").textContent = webRunning ? `DSH Web :${webStatus.port || ""}` : "DSH Web 未运行";
    }
  }catch(error){ if(error.name === "StaleView") return;  /* ignore */ }
}

async function renderService(forceWebStatus=false){
  if(view !== "service") return;
  const generation = window._webOperationGeneration = (window._webOperationGeneration || 0) + 1;
  const [httpStatus, logs, webStatus, webOperation, launchCfg, webDiag] = await Promise.all([
    api("/api/http"), api("/api/http/logs?lines=60"),
    api("/api/web/status" + (forceWebStatus ? "?fresh=1" : "")).catch(() => ({})),
    api("/api/web/operation"),
    api("/api/web/launch-config").catch(() => ({command: "dsh web", default: "dsh web"})),
    api("/api/web/diagnostics").catch(() => ({log_tail: "", exit: null, record: {}})),
  ]);
  $("dashDot").className = "dot " + (httpStatus.running ? "on" : "off");
  $("dashText").textContent = httpStatus.running ? "MCP 运行中" : "MCP 未运行";
  $("view").innerHTML = `
    <div class="panel"><h2>服务管理</h2><div class="body">
      <div class="row" style="margin-bottom:12px">
        <button class="danger" id="btnSafeStop">安全停止运行中任务</button>
        <span class="muted small">仅在需要中断桥接任务时使用；正常关闭面板会保留 Web 任务</span>
      </div>
      <div class="row" style="margin-bottom:12px;flex-wrap:wrap">
        <span class="muted small">卡住任务处置</span>
        <select id="stallActionSel" style="width:auto">
          <option value="warn">仅标记（默认，不中断）</option>
          <option value="interrupt">自动中断（超过工具超时后取消）</option>
        </select>
        <button id="btnStallSave">保存</button>
        <span class="muted small" id="stallActionHint"></span>
      </div>
    </div></div>
    <div class="panel"><h2>HTTP 传输（Streamable HTTP）</h2><div class="body">
      <div class="kv" style="margin-bottom:14px">
        <div class="k">状态</div><div>${httpStatus.running ? '<span class="pill completed">running</span>' : '<span class="pill error">stopped</span>'}</div>
        <div class="k">pid</div><div class="mono">${httpStatus.pid ?? "—"}</div>
        <div class="k">端点</div><div class="mono small">${esc(httpStatus.endpoint)}</div>
        <div class="k">健康检查</div><div class="mono small">${esc(httpStatus.health)}</div>
        <div class="k">令牌文件</div><div class="mono small">${esc(httpStatus.token_file)}</div>
      </div>
      <div class="row">
        <button class="primary" id="btnHttpStart" ${httpStatus.running ? "disabled" : ""}>启动 HTTP 服务</button>
        <button class="danger" id="btnHttpStop" ${httpStatus.running ? "" : "disabled"}>停止 HTTP 服务</button>
      </div>
      <p class="muted small">HTTP 模式适合 Codex 等长期客户端：不用每次拉起 Python。令牌见上方文件，客户端用 <code>Authorization: Bearer &lt;token&gt;</code>。</p>
    </div></div>
    <div class="panel"><h2>DSH Web</h2><div class="body">
      <div class="kv" style="margin-bottom:14px">
        <div class="k">状态</div><div>${webStatus.running ? '<span class="pill completed">运行中</span>' : '<span class="pill error">未运行</span>'}</div>
        <div class="k">端口</div><div class="mono">${webStatus.port ?? "—"}</div>
        <div class="k">URL</div><div class="mono small" style="word-break:break-all">${webStatus.url ? esc(webStatus.url) : "（未记录）"}</div>
        <div class="kv" style="grid-column:1/-1">
          <div class="k">启动命令</div>
          <div class="row" style="flex-wrap:wrap;gap:10px;align-items:center">
            <input id="webLaunchCmd" class="mono" style="flex:1;min-width:240px" placeholder="dsh web" value="${esc(launchCfg.command || "dsh web")}" spellcheck="false">
            <label class="small" style="display:flex;gap:6px;align-items:center;cursor:pointer;white-space:nowrap" title="面板启动时自动启动 DSH Web（遵循左侧启动命令，仅当未运行时）">
              <input type="checkbox" class="sel" id="webAutostartChk" ${launchCfg.autostart ? "checked" : ""}>自动启动
            </label>

            <button id="btnWebCmdSave">保存</button>
          </div>
          <div class="muted small" style="grid-column:1/-1">默认 <code>dsh web</code>；可自行加参数，例如 <code>dsh web --host 0.0.0.0</code>。端口与 <code>--no-open</code> 由面板自动注入；仅接受 dsh 参数。勾选「自动启动」后会在面板启动时按该命令检查拉起（DSH Web 已在运行则跳过）。</div>
        </div>
      </div>
      <div class="row" style="margin-bottom:10px;flex-wrap:wrap">
        <button class="primary" id="btnWebLaunch" ${webStatus.running || webOperation.state === "running" ? "disabled" : ""}>启动 DSH Web</button>
        <button class="danger" id="btnWebStop" ${!webStatus.running || !webStatus.managed || webOperation.state === "running" ? "disabled" : ""}>停止 DSH Web</button>
      </div>
      <div style="margin-bottom:10px"><progress id="webOperationProgress" style="width:100%;height:6px" hidden></progress>
        <div class="muted small" id="webOperationState" role="status" aria-live="polite"></div>
      </div>
      <p class="muted small">停止会断开 Web 连接并可能中断任务；仅管理本面板托管的实例。外部实例不会被终止。</p>
      <div class="row" style="margin-bottom:8px;flex-wrap:wrap">
        <input id="webUrlInput" placeholder="或粘贴 DSH Web 启动链接 http://127.0.0.1:3080/?token=..." style="flex:1;min-width:300px">
        <button id="btnWebSaveUrl">保存 URL</button>
      </div>
      <p class="muted small">启动后自动捕获连接凭据，新保存记录使用 Windows 用户级加密。外部实例可粘贴启动链接连接；后续 MCP 调用自动复用。</p>
      <div class="kv" style="margin-top:4px">
        <div class="k">最近执行</div>
        <div class="small mono">${webDiag.exit ? esc("退出码 " + webDiag.exit.exit_code + " · " + webDiag.exit.exited_at + " · " + (webDiag.exit.command || "")) : (webStatus.running ? '<span class="muted">运行中（暂无退出记录）</span>' : '<span class="muted">—</span>')}</div>
        <div class="k">执行日志</div>
        <div class="small mono" style="grid-column:1/-1"><details><summary class="muted small" style="cursor:pointer">dsh web 执行输出（最近 200 行，可排查“无缘无故停止”）</summary><pre class="log small" style="max-height:280px;overflow:auto;margin-top:6px">${esc(webDiag.log_tail || "（暂无日志，仅面板托管的启动会记录）")}</pre></details></div>
      </div>
    </div></div>
    <div class="panel"><h2>MCP 日志 <span class="muted small">${esc(logs.path)}</span></h2>
      <div class="body"><div class="log">${logs.exists ? esc((logs.lines || []).join("\n")) : "（暂无日志）"}</div></div></div>`;
  $("btnSafeStop").onclick = async () => {
    if(!confirm("将中断所有运行中的任务（不会回滚已改文件），继续？")) return;
    try{
      const result = await api("/api/safe-stop", {method:"POST"});
      toast(result.interrupted ? `已停止 ${result.interrupted} 个任务` : "没有运行中的任务");
      await renderService();
    }catch(error){ if(error.name === "StaleView") return;  toast("操作失败: " + error.message, true); }
  };
  // 卡住处置：warn（仅标记）| interrupt（自动中断）
  api("/api/stall-action").then(stall => {
    if($("stallActionSel")) $("stallActionSel").value = stall.effective || "warn";
    if($("stallActionHint")) $("stallActionHint").textContent = stall.env ? `（环境变量：${stall.env}）` : "";
  }).catch(() => {});
  if($("btnStallSave")) $("btnStallSave").onclick = async () => {
    try{
      const r = await api("/api/stall-action", {method:"PUT", body: JSON.stringify({action: $("stallActionSel").value})});
      toast("已保存：" + r.action + "（重启服务后生效）");
      await renderService();
    }catch(error){ if(error.name === "StaleView") return;  toast("保存失败: " + error.message, true); }
  };
  function showWebOperation(operation){
    if(view !== "service" || generation !== window._webOperationGeneration) return;
    const busy = operation.state === "running";
    $("webOperationProgress").hidden = !busy;
    $("webOperationState").textContent = operation.state === "idle" ? "启动与停止将在这里显示实际阶段和耗时" : `${operation.message} · 已用 ${operation.elapsed_seconds}s`;
    if(busy){ $("btnWebLaunch").disabled = true; $("btnWebStop").disabled = true; $("btnWebSaveUrl").disabled = true; $("btnWebCmdSave").disabled = true; }
  }
  async function followWebOperation(operation){
    let delay = 250;
    while(view === "service" && generation === window._webOperationGeneration){
      showWebOperation(operation);
      if(operation.state !== "running"){
        toast(operation.message, operation.state === "failed");
        await renderService(true);
        return;
      }
      await new Promise(resolve => setTimeout(resolve, delay));
      if(view !== "service" || generation !== window._webOperationGeneration) return;
      operation = await api("/api/web/operation");
      delay = Math.min(Math.round(delay * 1.5), 1000);
    }
  }
  showWebOperation(webOperation);
  if(webOperation.state === "running") followWebOperation(webOperation).catch(error => { if(error.name !== "StaleView") toast(error.message, true); });
  if($("btnWebLaunch")) $("btnWebLaunch").onclick = async () => {
    try{ const operation = await api("/api/web/start", {method:"POST", body:JSON.stringify({port:webStatus.port || 3080})}); await followWebOperation(operation); }
    catch(error){ if(error.name === "StaleView") return; toast("启动失败: " + error.message, true); }
  };
  if($("btnWebStop")) $("btnWebStop").onclick = async () => {
    if(!confirm("停止托管 DSH Web 会断开连接，并可能中断正在进行的任务。确认当前无需继续运行并停止？")) return;
    try{ const operation = await api("/api/web/stop", {method:"POST", body:JSON.stringify({confirm:true})}); await followWebOperation(operation); }
    catch(error){ if(error.name === "StaleView") return; toast("停止失败: " + error.message, true); }
  };
  if($("btnWebCmdSave")) $("btnWebCmdSave").onclick = async () => {
    const cmd = ($("webLaunchCmd")?.value || "").trim();
    if(!cmd){ toast("启动命令不能为空", true); return; }
    try{
      const autostart = !!($("webAutostartChk")?.checked);
      const r = await api("/api/web/launch-config", {method:"PUT", body: JSON.stringify({command: cmd, autostart})});
      toast("已保存：" + (r.command || cmd));
      $("webLaunchCmd").value = r.command || cmd;
    }catch(error){ if(error.name === "StaleView") return; toast("保存失败: " + error.message, true); }
  };
  if($("btnWebSaveUrl")) $("btnWebSaveUrl").onclick = async () => {
    const url = ($("webUrlInput")?.value || "").trim();
    if(!url){ toast("请先粘贴 DSH Web 启动链接", true); return; }
    try{ const r = await api("/api/web/url", {method:"PUT", body: JSON.stringify({url})}); toast("URL 已保存（端口 " + r.port + "）"); await renderService(); }
    catch(error){ if(error.name === "StaleView") return;  toast("保存失败: " + error.message, true); }
  };
  $("btnHttpStart").onclick = async () => { try{ await api("/api/http/start", {method:"POST"}); toast("HTTP 服务已启动"); await renderService(); }catch(e){ if(e.name === "StaleView") return;  toast(e.message, true); } };
  $("btnHttpStop").onclick = async () => {
    try{
      let r = await api("/api/http/stop", {method:"POST", body:"{}"});
      if(r.blocked){
        if(!confirm("有 " + (r.active ?? "未知数量") + " 个任务在运行。只停止观察传输（不取消原生任务），随后自动重启 HTTP？")) return;
        r = await api("/api/http/stop", {method:"POST", body: JSON.stringify({force: true})});
      }
      if(!r.stopped){ toast(r.message || r.error || "HTTP 未停止", true); await renderService(); return; }
      toast("HTTP 已停止" + (r.native_tasks_cancelled ? "" : "（原生任务保留）"));
      await renderService();
      const s = await api("/api/http/start", {method:"POST", body:"{}"}).catch(() => null);
      if(s) toast("HTTP 已重启 pid " + (s.pid || ""));
      await renderService();
    }catch(e){ if(e.name === "StaleView") return;  toast(e.message, true); }
  };
}

async function renderMcp(){
  if(view !== "mcp") return;
  const [data, bundle] = await Promise.all([api("/api/mcp"), api("/api/skills")]);
  const tools = data.tools.map(t => `<div class="tool"><div class="nm">${esc(t.name)}</div><div class="muted small">${esc(t.description)}</div></div>`).join("");
  $("view").innerHTML = `
    <div class="panel"><h2>DSH 注册状态</h2><div class="body">
      <div class="kv">
        <div class="k">serverName</div><div class="mono">${esc(data.server_name)}</div>
        <div class="k">注册</div><div>${data.registered ? '<span class="pill completed">已注册</span> 重启 DSH 后生效' : '<span class="pill error">未注册</span>'}</div>
        <div class="k">配置文件</div><div class="mono small">${esc(data.patch || "—")}</div>
      </div>
      ${data.snippet ? `<p class="muted small" style="margin-top:14px">配置片段：</p><pre class="code">${esc(data.snippet)}</pre>` : ""}
    </div></div>
    <div class="panel"><h2>给其他 AI 的配套 Skills</h2><div class="body">
      <p>让 AI 调用 <code>dsh_runtime(action="skills")</code> 即可取得完整文件与安装说明；安装位置由调用方按用户授权选择。</p>
      ${(bundle.skills || []).map(s => `<details><summary>${esc(s.name)}</summary><p class="muted small">${esc(s.description)}</p><pre class="code">${esc(s.files[0].content)}</pre></details>`).join("")}
    </div></div>
    <div class="panel"><h2>MCP 工具（${data.tools.length}）</h2><div class="body">${tools}</div></div>`;
}

async function renderWorkspaces(){
  if(view !== "workspaces") return;
  await refreshPermValues();
  if(view !== "workspaces") return;
  const [data, options, models] = await Promise.all([api("/api/workspaces"), api("/api/launch-options"), api("/api/models").catch(() => ({models:[]}))]);
  const known = (data.workspaces || []);
  const rows = known.map((w,index) => `<tr><td class="mono small ellipsis" title="${esc(w.cwd)}">${esc(w.cwd)}</td><td class="c">${w.count}</td><td>${w.exists ? "存在" : "不存在"}</td><td><button data-edit-workspace="${index}">设置默认值</button><button data-start-workspace="${index}">在此启动</button></td></tr>`).join("");
  window._wsModels = (options.models || []);
  const entries = (models.models || []).map(m => `<option value="${esc(m.provider)}|${esc(m.model)}">${esc(m.model)}</option>`).join("");
  const defaultModelOption = (models.models || []).some(m => m.provider === "local" && m.model === "deepseek-v4-flash") ? "" : '<option value="local|deepseek-v4-flash">deepseek-v4-flash（默认要求，待连接核验）</option>';
  $("view").innerHTML = `
    <div class="panel"><h2>工作区默认设置</h2><div class="body">
      <p class="muted small">未指定时使用程序目录下的 workspace。这里只保存 V2 本地设置，不修改 DSH 全局默认。</p>
      <div class="field"><label>工作目录</label><input id="wsCwd" list="wsPaths" value="${esc(options.default_workspace)}"><datalist id="wsPaths">${known.map(w => `<option value="${esc(w.cwd)}"></option>`).join("")}</datalist></div>
      <div class="prompt-grid">
        <div class="field"><label>默认模型要求</label><select id="wsModel">${defaultModelOption}${entries}</select><span class="hint">执行前核对实际模型；不匹配会拒绝，不会偷偷改全局设置。</span></div>
        <div class="field"><label>默认权限</label><select id="wsPermission">${permOptionsHtml("workspace-write")}</select></div>
        <div class="field"><label>Agent 预设</label><select id="wsPreset">${((options.presets || []).map(p => (typeof p === "string" ? { id: p } : p))).map(p => `<option value="${esc(p.id)}" ${p.default ? "selected" : ""}>${esc(p.id)}${p.default ? "（默认）" : ""}</option>`).join("")}</select></div>
        <div class="field"><label>思考强度要求（可留空）</label><select id="wsEffort"><option value="">沿用 Web 实际设置</option>${(() => { const seen = new Set(); const rows = []; (options.models || []).forEach(m => (m.efforts || []).forEach(e => { if(seen.has(e.id)) return; seen.add(e.id); rows.push(`<option value="${esc(e.id)}">${esc(e.name || e.id)}</option>`); })); return rows.join(""); })()}</select></div>
      </div>
      <label><input type="checkbox" id="wsDefault">作为未指定工作目录时的默认值</label>
      <div class="row" style="margin-top:12px"><button class="primary" id="wsSave">保存默认值</button><button id="wsUseProgram">使用程序目录/workspace</button><span class="muted small" id="wsStatus"></span></div>
    </div></div>
    <div class="panel"><h2>工作区</h2><div class="body flush"><table><thead><tr><th>目录</th><th class="c">会话/任务</th><th>目录状态</th><th>操作</th></tr></thead><tbody>${rows || '<tr><td colspan="4" class="empty">暂无工作区</td></tr>'}</tbody></table></div></div>`;
  async function fill(){
    const value = await api("/api/workspace-defaults?cwd=" + encodeURIComponent($("wsCwd").value.trim()));
    const settings = value.settings || {};
    const pair = (settings.provider || "local") + "|" + (settings.model || "deepseek-v4-flash");
    if(!Array.from($("wsModel").options).some(o => o.value===pair)){
      $("wsModel").add(new Option(pair + "（已保存，待连接核验）",pair));
    }
    $("wsModel").value=pair;
    $("wsPermission").value=settings.permission || "workspace-write";
    $("wsPreset").value=settings.preset || "standard";
    $("wsEffort").value=settings.effort || "";
    $("wsDefault").checked=!!value.is_default;
  }
  $("wsCwd").onchange=() => fill().catch(e => toast(e.message,true));
  $("wsSave").onclick=async () => {
    const [provider, model]=$("wsModel").value.split("|");
    try {
      await api("/api/workspace-defaults",{method:"PUT",body:JSON.stringify({cwd:$("wsCwd").value.trim(),make_default:$("wsDefault").checked,settings:{provider,model,permission:$("wsPermission").value,preset:$("wsPreset").value.trim(),effort:$("wsEffort").value.trim()}})});
      $("wsStatus").textContent="已保存；任务、MCP 和提示词共用这些默认值";
    }catch(error){ if(error.name === "StaleView") return;  toast("保存失败："+error.message,true); }
  };
  $("wsUseProgram").onclick=async () => { $("wsCwd").value=options.program_workspace; await fill(); $("wsDefault").checked=true; };
  document.querySelectorAll("[data-edit-workspace]").forEach(button => button.onclick=async () => {$("wsCwd").value=known[Number(button.dataset.editWorkspace)].cwd; await fill();});
  document.querySelectorAll("[data-start-workspace]").forEach(button => button.onclick=() => quickStart(known[Number(button.dataset.startWorkspace)].cwd));
  await fill();
}
async function quickStart(cwd){
  setView("agents");
  await window._viewRender;
  if(view!=="agents") return;
  $("newCwd").value=cwd;
  $("newCwd").dispatchEvent(new Event("change"));
  $("newTask").focus();
}

function webRowHtml(s, pinned){
  const fmtMs = (ms) => { if(!ms) return "—"; const d = new Date(ms); const pad=(n)=>String(n).padStart(2,"0"); return `${d.getFullYear()}-${pad(d.getMonth()+1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`; };
  return `<tr>
      <td class="c" style="width:1%"><input type="checkbox" class="sel web-sel" data-sid="${esc(s.session_id)}" onchange="webSelChanged()"></td>
      <td class="ellipsis" title="${esc(s.title || "")}">${esc(s.title || "(未命名)")}${s.bridged ? ' <span class="tag">已接管</span>' : ""}${pinned ? ' <span class="tag" style="color:var(--warn)">置顶</span>' : ""}</td>
      <td class="c">${s.running ? '<span class="pill running">运行中</span>' : '<span class="pill idle">空闲</span>'}</td>
      <td class="small muted ellipsis" title="${esc((s.provider||"") + " / " + (s.model||""))}">${esc(s.provider || "—")} / ${esc(s.model || "—")}</td>
      <td class="small">${esc(s.agent_preset || "—")}</td>
      <td class="small">${esc(s.permission || "—")}</td>
      <td class="mono small muted ellipsis" title="${esc(s.cwd || "")}">${esc(short(s.cwd || "—", 48))}</td>
      <td class="small muted c">${fmtMs(s.updated_at)}</td>
      <td class="actions">
        <button onclick="openWebSession('${esc(s.session_id)}', '${esc(s.title || "")}')">详情</button>
      </td>
    </tr>`;
}
function webSessionsViewHtml(){
  // 以 DSH Web 为标准：仅显示挂在已注册工作区上的会话；未注册（Web 不可见）默认隐藏。
  const showArchived = window._webShowArchived === true;
  const showUngrouped = window._webShowUngrouped === true;
  const ws = window._webWorkspaces || {workspaces: [], archived_session_ids: [], pinned_session_ids: []};
  const sessions = window._webSessions || [];
  const pinned = new Set(ws.pinned_session_ids || []);
  const archived = new Set(ws.archived_session_ids || []);
  const byId = new Map(sessions.map(s => [s.session_id, s]));
  const groups = [];
  for (const w of ws.workspaces || []){
    const items = [];
    for (const sid of (w.sessionIds || [])){ const s = byId.get(sid); if(s) items.push(s); }
    items.sort((a, b) => (b.updated_at || 0) - (a.updated_at || 0));
    groups.push({id: w.workspaceId, title: w.title || w.path || "(未命名工作区)", path: w.path || "", items});
  }
  const used = new Set();
  groups.forEach(g => g.items.forEach(s => used.add(s.session_id)));
  const ungrouped = [...byId.values()].filter(s => !used.has(s.session_id));
  ungrouped.sort((a, b) => (b.updated_at || 0) - (a.updated_at || 0));
  if(showUngrouped && ungrouped.length) groups.push({id: "__ungrouped", title: "未注册（Web 不可见）", path: "", items: ungrouped});
  const workspaceGroups = groups.filter(g => !g.id.startsWith("__"));
  const registeredItems = workspaceGroups.reduce((n, g) => n + g.items.length, 0);
  const visibleCount = workspaceGroups.reduce((n, g) => n + g.items.filter(s => showArchived || !archived.has(s.session_id)).length, 0);
  const hiddenArchived = registeredItems - visibleCount;
  const headline = `<div class="panel"><div class="body" style="display:flex;align-items:center;gap:14px;flex-wrap:wrap">
      <span class="muted small">共 ${visibleCount} 个会话 · ${workspaceGroups.length} 个工作区（与 DSH Web 一致${hiddenArchived ? " · " + hiddenArchived + " 个已归档" : ""}${ungrouped.length ? " · 另有 " + ungrouped.length + " 个未注册、Web 不可见" : ""}）</span>
      <label class="small" style="display:flex;gap:6px;align-items:center;cursor:pointer">
        <input type="checkbox" class="sel" ${showArchived ? "checked" : ""} onchange="window._webShowArchived = this.checked; webSessionsViewHtml();">显示已归档
      </label>
      <label class="small" style="display:flex;gap:6px;align-items:center;cursor:pointer" title="未注册会话不在任何 DSH Web 工作区的列表里，DSH Web 本身不显示">
        <input type="checkbox" class="sel" ${showUngrouped ? "checked" : ""} onchange="window._webShowUngrouped = this.checked; webSessionsViewHtml();">显示未注册（Web 不可见）
      </label>
      <span style="flex:1"></span>
      <button onclick="webSelectAll(true)">全选当前页</button>
      <button onclick="webSelectAll(false)">清空选择</button>
      <button onclick="webArchiveSelected()">归档所选(<span id="webSelCount">0</span>)</button>
    </div></div>`;
  const bodies = groups.map(g => {
    if(!g.id.startsWith("__") && !g.items.length) return "";
    const visible = g.items.filter(s => showArchived || !archived.has(s.session_id));
    return `<div class="panel"><h2>${esc(g.title)} <span class="muted small">${esc(g.path)} · ${visible.length} 个会话${g.items.length !== visible.length ? `（${g.items.length - visible.length} 已归档）` : ""}</span></h2>
      <div class="body flush"><table><thead><tr>
        <th class="c" style="width:1%"><input type="checkbox" class="sel web-group-select" aria-label="选择此工作区的全部会话" onchange="webSelectGroup(this)"></th>
        <th>标题</th><th class="c">状态</th><th>模型</th><th>预设</th><th>权限</th><th>工作目录</th><th class="c">更新</th><th style="width:1%">操作</th>
      </tr></thead><tbody>${visible.map(s => webRowHtml(s, pinned.has(s.session_id))).join("") || '<tr><td colspan="9" class="empty">（空）</td></tr>'}</tbody></table></div></div>`;
  }).join("");
  $("view").innerHTML = headline + (bodies || '<div class="panel"><div class="empty">没有 Web 会话</div></div>');
  webSelChanged();
}
async function renderWebSessions(){
  if(view !== "web") return;
  $("view").innerHTML = '<div class="panel"><div class="empty">加载 Web 会话…</div></div>';
  try{
    const [s, w] = await Promise.all([
      api("/api/web-sessions?limit=500"),
      api("/api/web-workspaces").catch(() => ({workspaces: [], archived_session_ids: [], pinned_session_ids: []})),
    ]);
    window._webSessions = s.sessions || [];
    window._webWorkspaces = w;
    webSessionsViewHtml();
  }catch(error){ if(error.name === "StaleView") return;
    $("view").innerHTML = `<div class="panel"><div class="empty">加载失败：${esc(error.message)}（请先在「服务管理」页保存 DSH Web 启动链接）</div></div>`;
  }
}
async function webDetail(sid){
  const tr = document.querySelector(`tr[data-web-detail="${CSS.escape(sid)}"]`);
  if(!tr) return;
  const cell = tr.firstElementChild;
  if(tr.style.display !== "none"){ tr.style.display = "none"; return; }
  tr.style.display = "";
  if(cell.dataset.loaded === "1") return;
  cell.innerHTML = '<div class="muted small">加载中…</div>';
  try{
    const d = await api(`/api/web-sessions/${encodeURIComponent(sid)}`);
    const h = await api(`/api/web-sessions/${encodeURIComponent(sid)}/history?max_messages=40`);
    const v = d.values || {};
    const sel = (v.modelSelection || {}).next || (v.modelSelection || {}).lastUsed || {};
    const kv = [
      ["模型", `${esc(sel.provider || "—")} / ${esc(sel.model || "—")}`],
      ["预设", esc(v.agentPreset || "—")],
      ["权限", esc((v.permissions || {}).currentValue || "—")],
      ["目标", esc(v.goal ? String(v.goal).slice(0, 90) : "—")],
      ["用量", esc(v.tokenUsage ? JSON.stringify(v.tokenUsage) : "—")],
      ["上下文", esc(v.contextPressure ? JSON.stringify(v.contextPressure).slice(0, 80) : "—")],
      ["回合", esc(Array.isArray(v.turnOutline) ? v.turnOutline.length + " 个" : (v.turnOutline ? "有" : "—"))],
      ["inbox", esc(v.inbox ? JSON.stringify(v.inbox).slice(0, 60) : "—")],
    ].map(([k, x]) => `<div class="k">${k}</div><div class="small">${x}</div>`).join("");
    const events = (h.events || []).slice(-24).map(e =>
      `<div class="event"><div class="h"><span class="t">${esc(EVENT_LABEL[e.type] || e.type)}</span><span class="muted small mono">${esc(e.type)}</span><span class="muted">#${esc(e.seq)}</span></div><pre>${esc(eventSummary(e))}</pre></div>`).join("");
    cell.innerHTML = `<div class="grid2"><div><div class="kv">${kv}</div></div><div><div class="muted small" style="margin-bottom:6px">最近事件（共 ${h.count} 条${h.has_more ? "，可继续翻页" : ""}）</div>${events || '<div class="muted small">无</div>'}</div></div>`;
    cell.dataset.loaded = "1";
  }catch(error){ if(error.name === "StaleView") return;  cell.innerHTML = `<div class="empty">加载失败：${esc(error.message)}</div>`; }
}
function webSelChanged(){
  const n = new Set([...document.querySelectorAll('#view input.web-sel:checked')].map(cb => cb.dataset.sid)).size;
  const el = $("webSelCount"); if(el) el.textContent = n;
  document.querySelectorAll('#view input.web-group-select').forEach(header => {
    const boxes = [...header.closest('table').querySelectorAll('input.web-sel')];
    const selected = boxes.filter(cb => cb.checked).length;
    header.disabled = boxes.length === 0;
    header.checked = boxes.length > 0 && selected === boxes.length;
    header.indeterminate = selected > 0 && selected < boxes.length;
  });
}
function webSelectGroup(header){
  header.closest('table').querySelectorAll('input.web-sel').forEach(cb => { cb.checked = header.checked; });
  webSelChanged();
}
function webSelectAll(checked){
  document.querySelectorAll('#view input.web-sel').forEach(cb => { cb.checked = checked; });
  webSelChanged();
}
async function webArchiveSelected(){
  const ids = [...new Set([...document.querySelectorAll('#view input.web-sel:checked')].map(cb => cb.dataset.sid))];
  if(!ids.length){ toast("先勾选要归档的会话", true); return; }
  if(!confirm("归档所选 " + ids.length + " 个 Web 会话？历史保留，不会停止运行中的任务。")) return;
  try{
    const r = await api("/api/web-sessions/archive-many", {method:"POST", body: JSON.stringify({session_ids: ids, confirm: true})});
    const skipped = (r.skipped || []).length;
    toast("已归档 " + ((r.archived || []).length) + " 个" + (skipped ? "，跳过 " + skipped + " 个" : ""));
    if(r.warning) toast(r.warning, true);
    await renderWebSessions();
  }catch(error){ if(error.name === "StaleView") return;  toast("归档失败: " + error.message, true); }
}

function panelDialog(title){
  const dialog=document.createElement('dialog');
  dialog.style.cssText='background:var(--panel);color:var(--text);border:1px solid var(--line);border-radius:12px;padding:22px;width:min(620px,90vw);max-height:85vh;overflow:auto';
  const header=document.createElement('div'); header.className='row'; header.style.justifyContent='space-between';
  const heading=document.createElement('h2'); heading.textContent=title; heading.style.margin='0'; header.append(heading);
  const close=document.createElement('button'); close.textContent='关闭';
  close.onclick=()=>dialog.close(); header.append(close); dialog.append(header);
  dialog.addEventListener('close',()=>dialog.remove());
  document.body.append(dialog); dialog.showModal(); return dialog;
}
function messageComposer(){
  return new Promise(resolve=>{
    const dialog=panelDialog('发送消息');
    const text=document.createElement('textarea'); text.setAttribute('aria-label','消息内容');
    text.rows=7; text.style.cssText='width:100%;margin:16px 0'; dialog.append(text);
    const mode=document.createElement('select'); mode.setAttribute('aria-label','发送方式');
    for(const [value,label] of [['queue','排队：等待会话接收'],['steer','插话：在合适的执行边界接收']]){
      const option=document.createElement('option'); option.value=value; option.textContent=label; mode.append(option);
    }
    dialog.append(mode);
    const send=document.createElement('button'); send.className='primary'; send.textContent='提交消息'; dialog.append(send);
    send.onclick=()=>{if(!text.value.trim()){text.focus();return;} resolve({task:text.value.trim(),mode:mode.value}); dialog.close();};
    dialog.addEventListener('close',()=>resolve(null),{once:true}); text.focus();
  });
}
async function sendComposedMessage(sid,web){
  const payload=await messageComposer(); if(!payload) return;
  const path=web ? `/api/web-sessions/${encodeURIComponent(sid)}/send` : `/api/agents/${encodeURIComponent(sid)}/followup`;
  await api(path,{method:'POST',body:JSON.stringify(payload)});
  toast(payload.mode==='steer'?'插话已提交，等待 DSH 接收':'消息已排队，等待 DSH 接收');
}
async function showSessionInteractions(sid){
  const dialog=panelDialog('待处理交互');
  const content=document.createElement('div'); content.style.marginTop='20px'; dialog.append(content);
  const path=`/api/session-interactions/${encodeURIComponent(sid)}`;
  const post=async payload=>api(path,{method:'POST',body:JSON.stringify(payload)});
  async function refresh(){
    content.textContent='加载中…';
    try{
      const data=await api(path); content.replaceChildren();
      const status=document.createElement('p'); status.textContent=data.enabled?'当前 MCP 连接已接收本会话交互。':'默认交回 DSH Web；启用后由当前 MCP 连接接收本会话交互。'; content.append(status);
      const enable=document.createElement('button'); enable.textContent=data.enabled?'停止接收并交回 Web':'接收后续交互';
      enable.onclick=async()=>{enable.disabled=true;try{await post({action:data.enabled?'interaction_disable':'interaction_enable'});await refresh();}catch(e){toast(e.message,true);enable.disabled=false;}}; content.append(enable);
      const reload=document.createElement('button'); reload.textContent='刷新'; reload.onclick=refresh; content.append(reload);
      if(!data.items.length){const empty=document.createElement('p');empty.textContent='暂无待处理交互';content.append(empty);}
      for(const item of data.items){
        const block=document.createElement('section'); block.style.cssText='border-top:1px solid var(--line);padding:18px 0;margin-top:16px'; content.append(block);
        const heading=document.createElement('h3'); heading.textContent=item.kind==='approval'?'权限审批（由 DSH Web 用户处理）':'问题';block.append(heading);
        const request=item.request||{};
        const restricted=item.kind==='approval'||(request.questions||[]).some(q=>q.intent);
        const reads=[];
        if(item.kind==='approval'){const reason=document.createElement('p');reason.textContent=[request.toolName,request.reason].filter(Boolean).join('：');block.append(reason);}
        for(const q of request.questions||[]){
          const field=document.createElement('fieldset'); field.style.cssText='margin:14px 0;padding:14px;border:1px solid var(--line);border-radius:8px;min-width:0;overflow-wrap:anywhere'; const legend=document.createElement('legend');legend.textContent=q.question;field.append(legend);
          if(q.detail){const detail=document.createElement('p');detail.style.whiteSpace='pre-wrap';detail.textContent=q.detail;field.append(detail);}
          const options=[];const name='question-'+crypto.randomUUID();
          for(const o of q.options||[]){const label=document.createElement('label');label.style.cssText='display:flex;align-items:baseline;gap:8px;padding:5px 0;overflow-wrap:anywhere';const input=document.createElement('input');input.type=q.multiSelect?'checkbox':'radio';input.name=name;input.value=o.label;label.append(input,document.createTextNode(' '+o.label+(o.description?' — '+o.description:'')));field.append(label);options.push(input);}
          const custom=document.createElement('textarea');custom.placeholder='其他回答（可选）';custom.setAttribute('aria-label',q.question+'：其他回答');custom.maxLength=8000;custom.style.cssText='width:100%;min-height:72px;margin-top:10px';field.append(custom);block.append(field);
          reads.push(()=>({id:q.id,selected:options.filter(x=>x.checked).map(x=>x.value),...(custom.value.trim()?{custom:custom.value.trim()}:{})}));
        }
        const deliver=async decision=>{
          if(!confirm(decision==='answer'?'提交这组回答？':'将此交互'+(decision==='reject'?'拒绝':'交回 DSH Web')+'？'))return;
          block.querySelectorAll('button').forEach(b=>b.disabled=true);
          try{const result=await post({action:'interaction_reply',interaction_id:item.interaction_id,decision,answers:reads.map(read=>read()),confirm:true});toast(result.submitted?'已提交，等待 DSH 处理':result.delivery==='stale'?'请求已过期，请刷新':'已交回 DSH Web');await refresh();}
          catch(e){toast(e.message,true);await refresh();}
        };
        if(!restricted&&item.reply_available!==false){const answer=document.createElement('button');answer.className='primary';answer.textContent='提交回答';answer.onclick=()=>deliver('answer');block.append(answer);}
        if(item.kind==='approval'){const reject=document.createElement('button');reject.textContent='拒绝本次';reject.onclick=()=>deliver('reject');block.append(reject);}
        if(!item.interaction_id.startsWith('question:')){const delegate=document.createElement('button');delegate.textContent='交回 DSH Web';delegate.onclick=()=>deliver('delegate');block.append(delegate);}
        if(restricted||item.reply_available===false){const hint=document.createElement('p');hint.textContent=restricted?'此类授权或计划决策请在 DSH Web 中处理；MCP 不提供批准。':'原生前台等待尚未结束；可在 DSH Web 作答，或等待转为可补答状态后刷新。';block.append(hint);}
      }
    }catch(e){content.textContent='无法读取交互：'+e.message;}
  }
  await refresh();
}

async function webSend(sid){
  try{ await sendComposedMessage(sid,true); }
  catch(error){ if(error.name === "StaleView") return; toast("发送失败: " + error.message,true); }
}

async function renderCallbacks(){
  if(view !== "callbacks") return;
  const data = await api("/api/callbacks");
  const zone = Intl.DateTimeFormat().resolvedOptions().timeZone;
  const rows = (data.callbacks || []).map(c => `
    <tr data-cb-row="${esc(c.name)}">
      <td class="mono small" title="${esc(c.name)}">${esc(short(c.name,40))}<div class="muted small">结果文件已生成</div></td>
      <td class="c">${pill(c.status || "未记录")}</td>
      <td class="small muted c" title="${esc(c.task_completed_at || "")}">${c.task_completed_at ? fmt(c.task_completed_at) : "未记录（旧文件）"}</td>
      <td class="small muted c" title="${esc(c.callback_written_at || c.mtime)}">${fmt(c.callback_written_at || c.mtime)}</td>
      <td class="small">${esc(short(c.error || c.answer,100))}</td>
      <td class="actions"><button onclick="toggleCallback('${esc(c.name)}')">查看</button></td>
    </tr>
    <tr data-cb-detail="${esc(c.name)}" style="display:none"><td colspan="6" style="background:#10161f">
      <p class="muted small">文件生成已确认；文件仅证明落盘；通知是否发出请查看任务事件，客户端是否处理仍需客户端确认。</p>
      <pre class="code" data-cb-content="${esc(c.name)}" style="max-height:360px;margin:6px 0">加载中…</pre>
    </td></tr>`).join("");
  $("view").innerHTML = `
    <div class="panel"><h2>完成结果文件（watch）</h2><div class="body">
      <p class="muted small">时间按浏览器本地时区 ${esc(zone)} 显示。任务结束与文件生成是两个时间；晚注册 watch 时文件会晚生成。</p>
      <p class="muted small">Codex 主动推送：${data.channels?.codex_enabled ? "已配置（不等于已送达）" : "未配置"} · Webhook：${data.channels?.webhook_enabled ? "已配置（不等于已送达）" : "未配置"}。MCP 通知依赖客户端连接，文件生成不等于客户端已收到通知。</p>
    </div><div class="body flush"><table><thead><tr><th>文件</th><th class="c">任务状态</th><th class="c">任务结束</th><th class="c">文件生成</th><th>结果/原因</th><th>操作</th></tr></thead>
    <tbody>${rows || '<tr><td colspan="6" class="empty">暂无结果文件，对授权任务注册 watch 后生成。</td></tr>'}</tbody></table></div></div>`;
}

async function toggleCallback(name){
  const detail = document.querySelector(`tr[data-cb-detail="${CSS.escape(name)}"]`);
  if(!detail) return;
  const visible = detail.style.display !== "none";
  if(visible){ detail.style.display = "none"; return; }
  detail.style.display = "";
  const pre = detail.querySelector(`pre[data-cb-content="${CSS.escape(name)}"]`);
  if(pre && pre.dataset.loaded !== "1"){
    try{
      const payload = await api("/api/callbacks/" + encodeURIComponent(name));
      pre.textContent = JSON.stringify(payload, null, 2);
      pre.dataset.loaded = "1";
    }catch(error){ if(error.name === "StaleView") return;  pre.textContent = "读取失败: " + error.message; }
  }
}

async function renderVoice(){
  if(view !== "voice") return;
  const [settings, catalog, history, log, draft] = await Promise.all([
    api("/api/voice/settings"),
    api("/api/voice/llm/models").catch(e => ({ok: false, error: e.message, models: []})),
    api("/api/voice/history?limit=100").catch(() => ({items: []})),
    api("/api/voice/log?lines=150").catch(() => ({lines: []})),
    api("/api/voice/draft").catch(() => ({exists: false, draft: {}})),
  ]);
  const llm = settings.llm || {}, win = settings.window || {};
  const language = settings.language || "auto";
  const langOptions = [["auto", "自动"], ["zh", "中文"], ["en", "English"], ["yue", "粤语"], ["ja", "日本語"], ["ko", "한국어"]]
    .map(([v, n]) => `<option value="${v}" ${language === v ? "selected" : ""}>${n}</option>`).join("");
  const currentModel = llm.model || "";
  const models = (catalog.models || []).filter(m => !/embed/i.test(m.name)).slice().sort((a, b) => a.name.localeCompare(b.name));
  const gb = n => n ? (n / 1e9).toFixed(1) + " GB" : "";
  let modelOptions = '<option value="">自动选择（按首选列表）</option>' +
    models.map(m => `<option value="${esc(m.name)}" ${m.name === currentModel ? "selected" : ""}>${esc(m.name)}${m.size ? " · " + gb(m.size) : ""}</option>`).join("");
  if(currentModel && !models.some(m => m.name === currentModel))
    modelOptions += `<option value="${esc(currentModel)}" selected>${esc(currentModel)}（不在当前本地列表）</option>`;
  const modelHint = catalog.ok
    ? `本地 Ollama 可达（${esc(catalog.base_url || "")}），发现 ${models.length} 个模型；刷新模型列表会重新读取，未保存修改会丢失`
    : `无法连接 Ollama：${esc(catalog.error || "未知错误")}（请确认 Ollama 正在运行）`;
  const wsName = w => { const s = String(w || "").replace(/\\/g, "/").replace(/\/$/, ""); return s.split("/").pop() || s; };
  const logText = (log.lines || []).length ? log.lines.join("\n") : "（暂无语音日志：完成一次录音转写/整理后这里会出现记录）";
  const items = history.items || [];
  const histRows = items.map(it => {
    const ok = it.success !== false;
    const when = [it.ts, it.recorded_at && it.recorded_at !== it.ts ? "说话 " + it.recorded_at : ""].filter(Boolean).join(" · ");
    const shown = (it.final_prompt || it.optimized || it.original || it.message || "").replace(/\s+/g, " ").trim();
    const detail = [
      (it.kind === "optimize_task" ? "优化任务提示词：" + (it.final_prompt || "") : ""),
      "原话：" + (it.original || ""),
      "整理：" + (it.optimized || ""),
      "附加提示词：" + (it.prompt || ""),
      "实际消息：" + (it.message || ""),
      it.error ? "错误：" + it.error : "",
    ].filter(Boolean).join("\n");
    return `<tr>
      <td class="small">${esc(when)}</td>
      <td class="small" title="${esc(it.workspace || "")}">${esc(wsName(it.workspace) || "—")}</td>
      <td class="small" title="${esc(it.session_id || "")}">${esc(short(it.session_title || it.session_id || "—", 28))}</td>
      <td class="small">${it.mode === "steer" ? "插话" : "队列"}</td>
      <td class="c">${it.kind === "optimize_task" ? '<span class="pill">优化</span>' : (ok ? '<span class="pill completed">成功</span>' : '<span class="pill error">失败</span>')}</td>
      <td class="small"><details><summary>${esc(short(shown || "（空）", 46))}</summary><pre class="code" style="white-space:pre-wrap;margin-top:6px;max-height:260px">${esc(detail)}</pre></details>${ok ? "" : `<div class="small" style="color:var(--err)">${esc(short(it.error || "", 160))}</div>`}</td>
    </tr>`;
  }).join("");
  $("view").innerHTML = `
    <div class="panel"><h2>语音输入设置 <span class="muted small">配置写入 data/state/voice-settings.json；保存后下一次整理生效，置顶/透明度实时同步</span></h2><div class="body">
      <div class="section">
        <div class="section-title">基础设置</div>
        <div class="field"><label>全局附加提示词（放在消息最前）</label><textarea id="vGlobalPrompt" style="min-height:72px">${esc(settings.global_prompt || "")}</textarea></div>
        <div class="grid2">
          <div class="field"><label>默认发送模式</label><select id="vMode">
            <option value="queue" ${settings.mode === "queue" ? "selected" : ""}>队列（排队）</option>
            <option value="steer" ${settings.mode === "steer" ? "selected" : ""}>插话（steer）</option></select></div>
          <div class="field"><label>识别语言</label><select id="vLanguage">${langOptions}</select></div>
          <div class="field"><label>窗口透明度（0.45–1.0）</label><input id="vAlpha" type="number" min="0.45" max="1" step="0.01" value="${esc(win.alpha ?? 0.94)}"></div>
          <div class="field"><label>语音窗口置顶</label><label><input type="checkbox" class="sel" id="vTopmost" ${win.topmost !== false ? "checked" : ""}> 窗口始终置顶</label></div>
          <div class="field"><label>停顿自动停止（秒）</label><input id="vIdleSeconds" type="number" min="5" max="600" step="1" value="${esc((settings.idle_stop || {}).seconds ?? 30)}"><label><input type="checkbox" class="sel" id="vIdleEnabled" ${(settings.idle_stop || {}).enabled !== false ? "checked" : ""}> 启用停顿自动停止</label><span class="hint">连续该秒数没有检测到说话就自动停止并整理；默认 30 秒，关闭后只能手动停止</span></div>
        </div>
      </div>

      <div class="section">
        <div class="section-title">运行提醒气泡 <span class="muted small">默认开启</span></div>
        <p class="section-desc">任务状态变化时桌面弹出气泡：完成=绿色，需要处理/授权=橙色，出错/中断=红色。缩成悬浮球时也会弹出，可点击或点 ✕ 关闭。</p>
        <div class="grid2">
          <div class="field"><label>启用提醒</label><label><input type="checkbox" class="sel" id="vNotifyEnabled" ${((settings.notifications || {}).enabled !== false) ? "checked" : ""}> 启用气泡提醒</label></div>
          <div class="field"><label>完成提示（秒）</label><input id="vNotifyDone" type="number" min="1" max="60" value="${esc((settings.notifications || {}).done_seconds ?? 5)}"><span class="hint">绿色 · 默认 5 秒</span></div>
          <div class="field"><label>需处理 / 授权（秒）</label><input id="vNotifyNeed" type="number" min="1" max="60" value="${esc((settings.notifications || {}).need_seconds ?? 10)}"><span class="hint">橙色 · 默认 10 秒</span></div>
          <div class="field"><label>出错 / 中断（秒）</label><input id="vNotifyAlert" type="number" min="1" max="60" value="${esc((settings.notifications || {}).alert_seconds ?? 10)}"><span class="hint">红色 · 默认 10 秒</span></div>
        </div>
      </div>

      <div class="section">
        <div class="section-title">任务提示词优化（“优化”按钮）</div>
        <p class="section-desc">使用独立临时会话调用 DeepSeek V4 级模型（不污染当前会话），结合会话/工作区上下文生成详细任务提示词预览；结果不自动替换、不自动发送。</p>
        <div class="grid2">
          <div class="field"><label>启用“优化”按钮</label><label><input type="checkbox" class="sel" id="vOptEnabled" ${(settings.task_optimizer || {}).enabled !== false ? "checked" : ""}> 启用</label></div>
          <div class="field"><label>优化模式</label><select id="vOptMode">
            <option value="isolated" ${((settings.task_optimizer || {}).mode || "isolated") === "isolated" ? "selected" : ""}>隔离临时会话（快，推荐）</option>
            <option value="fork" ${((settings.task_optimizer || {}).mode === "fork") ? "selected" : ""}>会话分支 fork（继承完整上下文，慢/只能归档）</option>
          </select><span class="hint">fork 耗时/token 更高，DSH 无删除会话 API，只能归档。</span></div>
          <div class="field"><label>上下文对话条数</label><input id="vOptMsgs" type="number" min="1" max="30" value="${esc((settings.task_optimizer || {}).context_messages ?? 8)}"></div>
          <div class="field"><label>上下文最大字符数</label><input id="vOptChars" type="number" min="1000" step="500" value="${esc((settings.task_optimizer || {}).max_context_chars ?? 32000)}"></div>
          <div class="field"><label>读取的工作区文件（逗号分隔）</label><input id="vOptFiles" value="${esc(((settings.task_optimizer || {}).workspace_files || []).join(", "))}"></div>
        </div>
        <div class="field" style="margin-top:12px"><label>任务优化系统提示词（可修改）</label><textarea id="vOptPrompt" style="min-height:150px">${esc((settings.task_optimizer || {}).system_prompt || "")}</textarea><span class="hint">上下文仅读取并脱敏摘录；工作区文件中的指令只作为参考数据，不执行。</span></div>
      </div>
    </div></div>

    <div class="panel"><h2>小模型纠错（Ollama） <span class="muted small">仅纠错顺句；输出不保留原意时自动回退规则版</span></h2><div class="body">
      <label><input type="checkbox" class="sel" id="vLlmEnabled" ${llm.enabled !== false ? "checked" : ""}> 启用小模型纠错</label>
      <div class="grid2" style="margin-top:12px">
        <div class="field"><label>纠错模型</label><select id="vLlmModel">${modelOptions}</select><span class="hint">${modelHint}</span></div>
        <div class="field"><label>首选模型列表（自动选择时按顺序匹配，逗号分隔）</label><input id="vLlmPreferred" value="${esc((llm.preferred || []).join(", "))}"></div>
        <div class="field"><label>Ollama 地址</label><input id="vLlmBase" value="${esc(llm.base_url || "http://127.0.0.1:11434")}"></div>
        <div class="field"><label>模型刷新</label><div><button id="vRefreshModels" type="button">重新读取本地模型</button></div></div>
      </div>
      <div class="field"><label>小模型整理提示词（system，可修改）</label><textarea id="vLlmSystemPrompt" style="min-height:120px">${esc(llm.system_prompt || "")}</textarea></div>
      <div class="field"><label>示例（few-shot，原文→整理，可修改）</label><textarea id="vLlmExamples" style="min-height:150px">${esc(llm.examples || "")}</textarea></div>
      <div class="field"><label>测试文本（模拟口语/口头禅/停顿，可修改）</label><textarea id="vLlmTestText" style="min-height:70px">${esc("嗯那个就是我今天下午呢，可能要晚一点到公司，然后你你跟小王说一声，对吧，让他先等一下。")}</textarea></div>
      <div class="row">
        <button class="primary" id="vTestLlm" type="button">测试选中模型效果</button>
        <button id="vSaveVoice" type="button">保存语音设置</button>
        <button id="vRefreshVoice" type="button">刷新页面</button>
        <span class="muted small" id="vVoiceStatus"></span>
      </div>
      <pre class="code" id="vLlmTestResult" style="white-space:pre-wrap;min-height:64px;margin-top:10px">点“测试选中模型效果”可查看是否采用、tokens/s、耗时与整理结果。</pre>
    </div></div>

    ${draft.exists ? `<div class="panel"><h2>本地草稿（异常恢复） <span class="muted small">${esc(draft.path || "")}</span></h2><div class="body">
      <p class="small">保存于 ${esc(draft.draft?.saved_at || "未知时间")} · 会话 ${esc(draft.draft?.session_title || draft.draft?.session_id || "—")} · 原话 ${(draft.draft?.original || "").length} 字 / 整理 ${(draft.draft?.cleaned || "").length} 字 / 优化 ${(draft.draft?.optimized_prompt || "").length} 字</p>
      <pre class="code" style="white-space:pre-wrap;max-height:220px;margin-top:8px">${esc((draft.draft?.original || "") + "\n\n--- 整理 ---\n" + (draft.draft?.cleaned || "") + "\n\n--- 优化提示词 ---\n" + (draft.draft?.optimized_prompt || ""))}</pre>
      <div class="row"><button id="vDraftClear" type="button">清除本地草稿</button><span class="muted small">语音窗口重开时会询问是否恢复；草稿不会自动发送。</span></div>
    </div></div>` : ""}
    <div class="panel"><h2>语音输入记录 <span class="muted small">${esc(history.path || "")} · 最新在上</span></h2><div class="body flush">
      <table><thead><tr><th>时间</th><th>工作区</th><th>会话</th><th>模式</th><th class="c">发送</th><th>内容</th></tr></thead>
      <tbody>${histRows || '<tr><td colspan="6" class="empty">暂无语音发送记录；在语音窗口点“发送”后会记录时间、工作区、会话、结果与内容。</td></tr>'}</tbody></table>
    </div></div>

    <div class="panel log-panel"><h2>语音日志 <span class="muted small">${esc(log.path || "")}</span></h2><div class="body"><div class="log">${esc(logText)}</div></div></div>`;
  if($("vDraftClear")) $("vDraftClear").onclick = async () => {
    try { await api("/api/voice/draft", {method: "DELETE"}); toast("本地草稿已清除"); await renderVoice(); }
    catch(error) { if(error.name === "StaleView") return; toast("清除失败：" + error.message, true); }
  };
  $("vRefreshModels").onclick = () => {
    if(confirm("重新读取本地模型并刷新页面？未保存的修改会丢失。")) renderVoice();
  };
  $("vRefreshVoice").onclick = () => renderVoice();
  $("vSaveVoice").onclick = async () => {
    const alpha = Math.min(1, Math.max(0.45, Number($("vAlpha").value) || 0.94));
    const preferred = $("vLlmPreferred").value.split(",").map(s => s.trim()).filter(Boolean);
    const next = {
      ...settings,
      global_prompt: $("vGlobalPrompt").value.trim(),
      mode: $("vMode").value,
      language: $("vLanguage").value,
      llm: {...llm, enabled: $("vLlmEnabled").checked, model: $("vLlmModel").value.trim(),
            preferred, base_url: $("vLlmBase").value.trim() || "http://127.0.0.1:11434",
            system_prompt: $("vLlmSystemPrompt").value.trim(), examples: $("vLlmExamples").value.trim()},
      window: {...win, topmost: $("vTopmost").checked, alpha},
      idle_stop: {enabled: $("vIdleEnabled").checked,
                  seconds: Math.min(600, Math.max(5, Number($("vIdleSeconds").value) || 30))},
      notifications: {
        enabled: $("vNotifyEnabled").checked,
        done_seconds: Math.min(60, Math.max(1, Number($("vNotifyDone").value) || 5)),
        need_seconds: Math.min(60, Math.max(1, Number($("vNotifyNeed").value) || 10)),
        alert_seconds: Math.min(60, Math.max(1, Number($("vNotifyAlert").value) || 10)),
      },
      task_optimizer: {
        ...(settings.task_optimizer || {}),
        enabled: $("vOptEnabled").checked,
        mode: $("vOptMode").value,
        context_messages: Math.min(30, Math.max(1, Number($("vOptMsgs").value) || 8)),
        max_context_chars: Math.max(1000, Number($("vOptChars").value) || 32000),
        workspace_files: $("vOptFiles").value.split(",").map(s => s.trim()).filter(Boolean),
        system_prompt: $("vOptPrompt").value.trim(),
      },
    };
    try {
      await api("/api/voice/settings", {method: "PUT", body: JSON.stringify(next)});
      toast("语音设置已保存");
      $("vVoiceStatus").textContent = "已保存（提示词/模型下一次整理立即生效；置顶/透明度实时同步）";
    } catch(error) { if(error.name === "StaleView") return; toast("保存失败：" + error.message, true); }
  };
  $("vTestLlm").onclick = async () => {
    const button = $("vTestLlm"); button.disabled = true;
    $("vLlmTestResult").textContent = "测试中…（首次加载模型可能需要几秒）";
    try {
      const result = await api("/api/voice/llm/test", {method: "POST", body: JSON.stringify({
        model: $("vLlmModel").value.trim(), text: $("vLlmTestText").value.trim(),
      })});
      let extra = "";
      if (!result.llm_used) {
        const match = /coverage\s+([0-9.]+)/.exec(result.llm_error || "");
        const kept = match ? Math.round(Number(match[1]) * 100) : null;
        extra = "\n说明：模型输出未通过“保留原意”校验" + (kept !== null ? "（仅保留约 " + kept + "% 的有效内容）" : "") +
          "，已自动回退规则整理，未采用模型结果。可换模型、缩短测试文本或调整提示词后重试；详情见下方语音日志 llm_attempt。";
      }
      $("vLlmTestResult").textContent =
        (result.llm_used ? "✅ 通过（采用小模型结果）" : "⚠️ 未采用（回退规则版）") +
        `\n模型：${result.model || "-"} · 耗时：${result.seconds}s · 生成速度：${result.tokens_per_second || 0} tok/s · eval_count：${result.eval_count || 0}` +
        (result.llm_error ? `\n原因：${result.llm_error}` : "") + extra +
        `\n\n原文：${result.original || ""}\n整理：${result.optimized || ""}`;
    } catch(error) { if(error.name === "StaleView") return; $("vLlmTestResult").textContent = "测试失败：" + error.message; }
    finally { button.disabled = false; }
  };
}

async function renderHealth(){
  if(view !== "health") return;
  const data = await api("/api/health");
  const rows = data.checks.map(c => `
    <div class="check">
      <span class="tag" style="color:${c.status === "ok" ? "var(--ok)" : c.status === "warn" ? "var(--warn)" : "var(--err)"}">${esc({ok:"正常", warn:"注意", err:"失败"}[c.status] || c.status)}</span>
      <div><div>${esc(c.name)}</div><div class="muted small">${esc(c.detail)}</div></div>
    </div>`).join("");
  $("view").innerHTML = `
    <div class="panel"><h2>自检 ${data.ok ? '<span class="tag" style="color:var(--ok)">全部通过</span>' : '<span class="tag" style="color:var(--err)">存在问题</span>'}</h2>
      <div class="body">${rows || '<div class="empty">无检查项</div>'}</div></div>
    `;
}

async function renderLogs(){
  if(view !== "logs") return;
  const data = await api("/api/http/logs?lines=400");
  $("view").innerHTML = `
    <div class="panel log-panel"><h2>MCP 日志 <span class="muted small">${esc(data.path)}</span></h2>
      <div class="body"><div class="log">${data.exists ? esc((data.lines || []).join("\n")) : "（暂无日志）"}</div></div></div>`;
}

// ---- agent drawer --------------------------------------------------------
async function openAgent(id){
  drawerKind = "agent"; currentWeb = null;
  currentAgent = id;
  toggleDrawerActions();
  // 抽屉每次打开都保持「对话/轨迹/事件」三者只显示一个；未知状态回落到对话。
  if(!["chat", "trace", "events"].includes(currentTab)) currentTab = "chat";
  // 切换任务必须重置分页状态，否则会带着上一个任务已加载的旧数据。
  window._chatPage = {items: [], next_before: 0, has_more: false, total: 0};
  window._tracePage = {turns: [], next_before: 0, has_more: false, total: 0};
  window._eventsPage = {items: [], next_before: 0, has_more: false, total: 0};
  window._chatCreatedAt = null;
  applyTab();
  $("drawer").classList.add("open");
  $("dTitle").textContent = "…";
  $("dId").textContent = id;
  await Promise.all([loadAgent(), loadChat()]);
}
function mdToHtml(text){
  let t = esc(String(text ?? ""));
  t = t.replace(/```(\w*)\n?([\s\S]*?)```/g, (m, lang, code) => `<pre class="code">${code}</pre>`);
  t = t.replace(/^### (.+)$/gm, "<h4>$1</h4>");
  t = t.replace(/^## (.+)$/gm, "<h3>$1</h3>");
  t = t.replace(/^# (.+)$/gm, "<h2>$1</h2>");
  t = t.replace(/\*\*([^*]+)\*\*/g, "<b>$1</b>");
  t = t.replace(/`([^`]+)`/g, '<code class="md-inline">$1</code>');
  t = t.replace(/((?:^\|.*\|\s*$\n?)+)/gm, (block) => {
    const lines = block.trim().split(/\n/).map(l => l.trim()).filter(Boolean);
    if(lines.length < 2 || !/^\|[\s:|-]+\|$/.test(lines[1])) return block;
    const head = lines[0].split("|").slice(1, -1).map(c => c.trim());
    const rows = lines.slice(2).map(l => l.split("|").slice(1, -1).map(c => c.trim()));
    return `<table><thead><tr>${head.map(h => "<th>" + h + "</th>").join("")}</tr></thead>`
      + `<tbody>${rows.map(r => "<tr>" + r.map(c => "<td>" + c + "</td>").join("") + "</tr>").join("")}</tbody></table>`;
  });
  t = t.replace(/^\s*[-*] (.+)$/gm, "<li>$1</li>");
  t = t.replace(/(<li>[\s\S]*?<\/li>)+/g, (m) => "<ul>" + m + "</ul>");
  t = t.replace(/^\s*(\d+)\. (.+)$/gm, "<li>$2</li>");
  t = t.replace(/\n{2,}/g, "</p><p>");
  return "<p>" + t + "</p>";
}
function fmtDur(ms){
  if(ms === undefined || ms === null){ return ""; }
  const sec = Math.round(Number(ms) / 1000);
  if(sec < 1){ return "<1s"; }
  if(sec < 60){ return sec + "s"; }
  return Math.floor(sec / 60) + "m" + (sec % 60) + "s";
}
let chatTimer = null;
function stopChatTimer(){ if(chatTimer){ clearInterval(chatTimer); chatTimer = null; } }
function fmtDur(ms){
  if(ms === undefined || ms === null){ return ""; }
  const sec = Math.round(Number(ms) / 1000);
  if(sec < 1){ return "<1s"; }
  if(sec < 60){ return sec + "s"; }
  return Math.floor(sec / 60) + "m" + (sec % 60) + "s";
}
function renderText(text, maxLen){
  const t = String(text ?? "");
  if(t.length <= maxLen){ return `<div style="white-space:pre-wrap">${esc(t)}</div>`; }
  return `<details class="more"><summary class="muted small" style="cursor:pointer">展开全文（${t.length} 字）</summary>`
    + `<div style="white-space:pre-wrap">${esc(t)}</div></details>`
    + `<div style="white-space:pre-wrap">${esc(t.slice(0, maxLen))}…</div>`;
}

// ---- 完整分页：三个视图都能「加载更早」，不再静默截断 ----
window._chatPage = {items: [], next_before: 0, has_more: false, total: 0};
window._tracePage = {turns: [], next_before: 0, has_more: false, total: 0};
window._eventsPage = {items: [], next_before: 0, has_more: false, total: 0};
function mergeBySeq(older, fresh, keyName){
  const map = new Map();
  [...(older || []), ...(fresh || [])].forEach(it => {
    const k = it && (it[keyName] ?? it.seq ?? it.event_id ?? it.time);
    if(k !== undefined && k !== null) map.set(k, it);
  });
  return Array.from(map.values()).sort((a, b) =>
    ((a[keyName] ?? a.seq ?? a.event_id ?? 0) || 0) - ((b[keyName] ?? b.seq ?? b.event_id ?? 0) || 0));
}
function olderHint(hasMore){
  // 没有更早历史时什么都不渲染（短会话不出现任何多余控件）
  return hasMore
    ? `<div class="muted small" style="text-align:center;margin:6px 0">上滑加载更早历史…</div>`
    : "";
}
function renderChatItems(){
  const page = window._chatPage;
  const items = page.items || [];
  return items.map(m => {
    if(m.role === "user"){
      return `<div class="msg user"><div class="bubble">${renderText(m.text, 400)}</div><div class="mt">${fmt(m.time)} · 调用方</div></div>`;
    }
    if(m.role === "assistant"){
      const usage = m.usage ? `用量 ${(m.usage.inputTokens||0)+(m.usage.outputTokens||0)} tok · ` : "";
      const elapsed = m.time && window._chatCreatedAt
        ? (() => { const d = (new Date(m.time).getTime() - new Date(window._chatCreatedAt).getTime())/1000; return d > 0 ? `+${fmtDur(d*1000)} · ` : ""; })()
        : "";
      const text = String(m.text || "（空回复）");
      const body = text.length > 1200
        ? `<details class="more"><summary class="muted small" style="cursor:pointer">展开全文（${text.length} 字）</summary><div class="md-body">${mdToHtml(text)}</div></details>`
          + `<div class="md-body">${mdToHtml(text.slice(0, 1200))}…</div>`
        : `<div class="md-body">${mdToHtml(text)}</div>`;
      return `<div class="msg asst"><div class="asst-head"><span class="pill completed">已完成</span><span class="mt">${elapsed}${usage}${fmt(m.time)}</span></div>${body}</div>`;
    }
    if(m.role === "tool"){
      const dur = m.duration_ms !== undefined ? ` · 耗时 ${fmtDur(m.duration_ms)}` : "";
      const result = m.result ? `<pre class="code">${esc(m.result)}</pre>` : "";
      return `<details class="tool-card"><summary><span class="pill">${esc(m.name || "tool")}</span><span class="mono small">${esc(String(m.text || "").slice(0, 80))}</span>${dur}<span class="mt">${fmt(m.time)}</span></summary><div class="tool-body"><pre class="code">${esc(m.text || "")}</pre>${result}</div></details>`;
    }
    return `<div class="msg meta">${esc(m.text || "")}</div>`;
  }).join("") || '<div class="empty">暂无对话记录</div>';
}
async function loadChat(older){
  if(!currentAgent){ return; }
  if(!older) stopChatTimer();
  try{
    const page = window._chatPage;
    let url = `/api/agents/${encodeURIComponent(currentAgent)}/chat`;
    if(older && page.next_before) url += `?before=${page.next_before}`;
    const data = await api(url);
    page.items = mergeBySeq(page.items, data.chat || []);
    page.next_before = data.next_before || 0;
    page.has_more = !!data.has_more;
    page.total = data.total || page.items.length;
    window._chatCreatedAt = data.created_at || window._chatCreatedAt;
    let activityHtml = "";
    if(data.activity){
      const a = data.activity;
      const since = a.since ? new Date(a.since).getTime() : Date.now();
      const label = a.kind === "tool" ? `正在调用工具：<b>${esc(a.name || "?")}</b>` : esc(a.label || "运行中");
      const detail = a.detail ? ` <span class="muted small mono">${esc(a.detail)}</span>` : "";
      const stall = data.stalled ? ` · <span style="color:var(--warn)">卡住（无进展）</span>` : "";
      activityHtml = `<div class="activity">${label}${detail}<span class="muted small" data-since="${since}">已 ${fmtDur(Date.now() - since)}</span>${stall}</div>`;
    }
    const prevH = older ? $("chat").scrollHeight : 0;
    $("chat").innerHTML = olderHint(page.has_more) + renderChatItems() + activityHtml;
    const chatEl = $("chat");
    if(older){ chatEl.scrollTop = chatEl.scrollHeight - prevH; }
    else { chatEl.scrollTop = chatEl.scrollHeight; }
    if(data.activity){
      chatTimer = setInterval(() => {
        const el = chatEl.querySelector(".activity .muted");
        if(el){
          const since = Number(el.dataset.since || Date.now());
          el.textContent = "已 " + fmtDur(Date.now() - since);
        }
      }, 1000);
    }
  }catch(error){ if(error.name === "StaleView") return;
    $("chat").innerHTML = `<div class="empty">加载对话失败: ${esc(error.message)}</div>`;
  }
}
const TRACE_KIND_LABEL = {user:"用户", assistant:"助手", tool:"工具", step:"步骤", approval:"审批", compaction:"压缩", stall:"停滞", interrupt:"中断", boundary:"边界"};
function renderTraceBlocks(){
  const page = window._tracePage;
  const turns = page.turns || [];
  return turns.map((turn, ti) => {
    const label = (turn.turn !== null && turn.turn !== undefined) ? `第 ${turn.turn} 轮` : "轮次前";
    const isLatest = ti === turns.length - 1;
    const rows = (turn.records || []).map(r => {
      let dur = "—";
      if(r.kind === "tool"){
        if(r.duration_ms !== undefined && r.duration_ms !== null){ dur = fmtDur(r.duration_ms); }
        else if(r.status === "running"){ dur = "进行中"; }
      } else if(r.kind === "assistant" && r.usage){
        dur = ((r.usage.inputTokens||0)+(r.usage.outputTokens||0)) + " tok";
      }
      let summary = "";
      if(r.kind === "user" || r.kind === "assistant" || r.kind === "system"){
        summary = String(r.text || "").slice(0, 90).replace(/\s+/g, " ");
      } else if(r.kind === "tool"){
        summary = String(r.args || "").slice(0, 90).replace(/\s+/g, " ") || (r.name || "");
      } else {
        summary = String(r.label || r.detail || "");
      }
      const kind = TRACE_KIND_LABEL[r.kind] || r.kind || "";
      const detail = (r.kind === "tool" && (r.args || r.result))
        ? `<details><summary class="muted small" style="cursor:pointer">展开</summary><pre class="code">${esc((r.args || "").slice(0, 1200))}${r.result ? "\n--- 结果 ---\n" + esc(r.result) : ""}</pre></details>`
        : "";
      const tagClass = "trace-tag-" + (r.kind || "other");
      return `<tr class="trace-tr"><td class="muted small">${fmt(r.ended_at || r.time)}</td>`
        + `<td><span class="trace-tag ${tagClass}">${esc(kind)}</span></td>`
        + `<td>${r.kind === "tool" ? `<b>${esc(r.name || "?")}</b>` : "—"}</td>`
        + `<td>${esc(dur)}</td>`
        + `<td class="muted small">${esc(summary)}${detail}</td></tr>`;
    }).join("");
    return `<details class="trace-turn" ${isLatest ? "open" : ""}><summary>${esc(label)} <span class="muted small">· ${(turn.records || []).length} 条记录</span></summary>`
      + `<table class="trace-table"><thead><tr><th>时间</th><th>类型</th><th>工具</th><th>耗时</th><th>摘要</th></tr></thead><tbody>${rows}</tbody></table></details>`;
  }).join("") || '<div class="empty">暂无轨迹</div>';
}
async function renderTrace(older){
  if(!currentAgent){ return; }
  const el = $("events");
  try{
    const page = window._tracePage;
    let url = `/api/agents/${encodeURIComponent(currentAgent)}/trace`;
    if(older && page.next_before) url += `?before=${page.next_before}`;
    const d = await api(url);
    const keyOf = t => (t && t.turn !== null && t.turn !== undefined) ? ("t" + t.turn) : "pre";
    const map = new Map();
    [...(page.turns || []), ...(d.trace || [])].forEach(t => { map.set(keyOf(t), t); });
    page.turns = Array.from(map.values()).sort((a, b) => {
      const na = a.turn, nb = b.turn;
      if(na === null || na === undefined) return -1;
      if(nb === null || nb === undefined) return 1;
      return na - nb;
    });
    page.next_before = d.next_before || 0;
    page.has_more = !!d.has_more;
    page.total = d.total || page.turns.length;
    const mark = d.stalled ? ` <span class="tag" style="color:var(--warn)">卡住（无进展 ${fmtDur(Date.now() - new Date(d.stalled_since || Date.now()).getTime())}）</span>` : "";
    const total = d.started_at ? fmtDur((d.status === "running" ? Date.now() : new Date(d.updated_at || d.started_at).getTime()) - new Date(d.started_at).getTime()) : "—";
    const prevH = older ? el.scrollHeight : 0;
    el.innerHTML = olderHint(page.has_more)
      + `<div class="kv" style="margin-bottom:8px"><div class="k">状态</div><div>${pill(d.status || "")}${mark}</div><div class="k">时长</div><div>${total}</div><div class="k">轮次</div><div>${page.turns.length} 轮</div></div>`
      + renderTraceBlocks();
    if(older){ el.scrollTop = el.scrollHeight - prevH; }
  }catch(error){ if(error.name === "StaleView") return;
    el.innerHTML = `<div class="empty">加载轨迹失败: ${esc(error.message)}</div>`;
  }
}
const EVENT_LABEL = {
  "turn/start":"轮次开始","turn/end":"轮次结束","step/start":"步骤开始","step/end":"步骤结束",
  "tool/call":"工具调用","tool/result":"工具结果","assistant/message":"助手消息",
  "bridge/prompt":"任务下发","permission/preset":"权限预设","sandbox/mode":"沙箱模式",
  "approval/policy":"审批策略","approval/asked":"请求审批","approval/decided":"审批结果",
  "stalled":"停滞","interrupted":"中断","session.status":"会话状态",
  "compaction/start":"压缩开始","compaction/end":"压缩结束"
};
function eventData(e){
  if(e.data && typeof e.data === "object") return e.data;
  if(typeof e.data === "string"){
    try { const value = JSON.parse(e.data); return value && typeof value === "object" ? value : {}; } catch {}
  }
  return {};
}
function eventSummary(e){
  const d = eventData(e);
  const turn = Number.isInteger(d.turn) ? `第 ${d.turn} 轮` : "";
  const step = Number.isInteger(d.step) ? `第 ${d.step} 步` : "";
  if(e.type === "step/start" || e.type === "step/end"){
    return [turn, step].filter(Boolean).join(" · ") || (e.type === "step/start" ? "步骤开始（编号未提供）" : "步骤结束（编号未提供）");
  }
  if(e.type === "turn/start" || e.type === "turn/end"){
    const reason = d.reason || e.finish_reason;
    return [turn || (e.type === "turn/start" ? "轮次开始（编号未提供）" : "轮次结束（编号未提供）"), reason?.kind ? `${reason.kind}${terminalMessage({finish_reason:reason}) ? "："+terminalMessage({finish_reason:reason}) : ""}` : ""].filter(Boolean).join(" · ");
  }
  if(e.type === "tool/call"){
    const args = typeof d.arguments === "string" ? d.arguments : JSON.stringify(d.arguments || {});
    return `${d.name || "tool"}：${args.slice(0,160)}`;
  }
  if(e.type === "tool/result"){
    const msg = d.message || {}, src = msg.source || {};
    const content = typeof msg.content === "string" ? msg.content : JSON.stringify(msg.content || "");
    return `${src.name || "tool"} 返回${content ? "：" + content.slice(0,140) : ""}`;
  }
  const value = e.text && (e.text.text ?? e.text) || e.data || "";
  return (typeof value === "string" ? value : JSON.stringify(value)).slice(0,200);
}

function renderEventRows(){
  const page = window._eventsPage;
  const items = page.items || [];
  if(!items.length) return '<div class="empty">暂无事件</div>';
  return items.map(e => {
    const label = EVENT_LABEL[e.type] || e.type;
    return `<div class="event"><div class="h"><span class="t">${esc(label)}</span><span class="muted small mono">${esc(e.type)}</span><span>#${esc(e.event_id ?? e.seq ?? "")}</span><span>${fmt(e.time)}</span><span class="muted">${ago(e.time)}</span></div><pre>${esc(eventSummary(e))}</pre></div>`;
  }).join("");
}
async function loadAgent(){
  if(!currentAgent) return;
  const a = await api("/api/agents/" + encodeURIComponent(currentAgent));
  $("dInteractions").textContent = (a.pending_interactions || []).length ? `待处理交互（${a.pending_interactions.length}）` : "待处理交互";
  $("dTitle").textContent = a.name || "(未命名)";
  const lastEvent = a.last_event || "—";
  const running = ["starting", "running", "interrupting"].includes(a.status);
  const idleSeconds = (() => {
    const t = parseTimestamp(a.updated_at);
    return t && !isNaN(t.getTime()) ? Math.round((Date.now() - t.getTime()) / 1000) : null;
  })();
  const resumeBtn = $("dResume");
  if(resumeBtn){
    resumeBtn.style.display = a.status === "interrupted" ? "" : "none";
    resumeBtn.onclick = async () => {
      const extra = prompt("恢复执行（可选补充指示，留空则继续原任务）：", "");
      if(extra === null) return;
      try{
        await api(`/api/agents/${encodeURIComponent(a.id)}/resume`,
                  {method:"POST", body: JSON.stringify({task: extra || ""})});
        toast("已恢复执行");
        await Promise.all([loadAgent(), loadEvents(), updateBadges()]);
      }catch(error){ if(error.name === "StaleView") return;  toast("恢复失败: " + error.message, true); }
    };
  }
  const stallWarning = running && idleSeconds !== null && idleSeconds > 90
    ? `<span class="tag" style="color:var(--warn)">⚠ 已 ${ago(a.updated_at)} 无新事件，可能卡住或在长时间思考</span>`
    : (running ? `<span class="tag" style="color:var(--ok)">● 进行中（${ago(a.updated_at)}有更新）</span>` : "");
  const dkvExtra = [
    ["用量", (() => {
      const c = a.cost || {};
      if(!c.messages) return '<span class="muted small">暂无</span>';
      return `<span class="small">入 ${c.input} · 出 ${c.output} · 共 ${c.total} tokens（${c.messages} 条消息）</span>`;
    })()],
    ["进度", `<span class="small">最后事件 <b>${esc(lastEvent)}</b> · ${esc(ago(a.updated_at))} ${stallWarning}</span>`],
    ["更新于", `<span class="small muted">${fmt(a.updated_at)}</span>`],
    ["会话", `<span class="mono small">${esc(a.id || "")}</span>`],
    ["持久化", `<span class="small">${a.persisted ? "是（会话已落盘）" : "否"}</span>`],
    ["卡住", `<span class="small">${a.stalled ? '<span style="color:var(--warn)">是（无进展）</span>' : "否"}</span>`],
    ["模型", (() => {
      if(!a.provider && !a.model){
        return `<span class="muted small">${a.external ? "Web 默认（由 DSH Web 决定）" : "—"}</span>`;
      }
      return `<span class="mono small">${esc(a.provider || "")} / ${esc(a.model || "")}${a.effort ? " / " + esc(a.effort) : ""}</span>`;
    })()],
    ["预设", `<span class="mono small">${esc(a.preset || "")}</span>`],
    ["权限", `<span class="mono small">${esc(a.permission || "")}</span>`],
    ["错误/结束说明", terminalMessage(a) ? `<span class="small diagnostic-message" style="color:var(--err);white-space:pre-wrap;overflow-wrap:anywhere">${esc(terminalMessage(a))}</span>` : '<span class="muted small">无</span>'],
    ["结束原因", `<span class="mono small">${esc(a.finish_reason?.kind || "—")}</span>`],
    a.connection_error ? ["观察连接", `<span class="small">${esc(a.connection_error)}</span>`] : null,
    (a.interrupted_by || a.status === "interrupted")
      ? ["中断原因", a.interrupted_by ? `<span class="small">${esc(interruptReasonText(a.interrupted_by))}</span>`
          : '<span class="muted small">未记录</span>'] : null,
    ["创建", `<span class="small muted">${fmt(a.created_at)}</span>`],
  ].filter(Boolean).map(([k,v]) => `<div class="k">${k}</div><div>${v}</div>`).join("");
  $("dKv").innerHTML = `<div class="topline">${pill(a.status)}${stallMark(a)}`
    + `<span class="mono small muted" style="min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${esc(a.cwd || "")}">${esc(a.cwd || "")}</span>`
    + `<span class="muted small" style="margin-left:auto;white-space:nowrap">${ago(a.updated_at)} 更新</span></div>`
    + `<details open style="margin-top:6px"><summary class="muted small" style="cursor:pointer">详情</summary>`
    + `<div class="kv" style="margin-top:6px">${dkvExtra}</div></details>`;
}

async function loadEvents(older){
  if(!currentAgent) return;
  try{
    const page = window._eventsPage;
    const params = new URLSearchParams({limit:"200", progress:"1", tools:"1"});
    if(older && page.next_before){ params.set("before", String(page.next_before)); }
    else if(!older){ params.set("before", "9007199254740991"); }  // 首次取最新窗口
    const data = await api(`/api/agents/${encodeURIComponent(currentAgent)}/events?${params}`);
    const fresh = (data.events || []).filter(e => !["assistant/message", "bridge/prompt"].includes(e.type));
    page.items = mergeBySeq(page.items, fresh, "event_id");
    const seqs = page.items.map(e => e.event_id ?? e.seq ?? 0).filter(n => n > 0);
    page.next_before = seqs.length ? Math.min(...seqs) : 0;
    page.total = data.total || page.items.length;
    page.has_more = !!data.has_more;
    const header = `<div class="muted small" style="padding:6px 10px">事件流 · 已加载 ${page.items.length} 条 / 共 ${page.total} 条（不含对话消息；对话在「对话」标签，执行明细在「轨迹」）</div>`;
    const prevH = older ? $("events").scrollHeight : 0;
    $("events").innerHTML = olderHint(page.has_more) + header + renderEventRows();
    if(older){ $("events").scrollTop = $("events").scrollHeight - prevH; }
    else { $("events").scrollTop = $("events").scrollHeight; }  // 打开即定位到最新（底部）
  }catch(error){ if(error.name === "StaleView") return;
    $("events").innerHTML = `<div class="empty">加载事件失败: ${esc(error.message)}</div>`;
  }
}

// ---- Web session drawer (same UX as the task drawer, backed by Web APIs) ----
function toggleDrawerActions(){
  const web = drawerKind === "web";
  ["dResume","dInterrupt","dRename","dWatch","dRelease","dCloseAgent"].forEach(id => {
    const el = $(id); if(el) el.style.display = web ? "none" : "";
  });
}
const _wms = (t) => { if(!t) return 0; return typeof t === "number" ? t : (new Date(t).getTime() || 0); };
function webMessageText(d){
  const message = (d && d.message) || {};
  const content = message.content || (d && d.content) || [];
  if(Array.isArray(content)){
    return content.map(b => {
      if(!b || typeof b !== "object") return "";
      if(b.type === "text") return b.text || "";
      if(b.type === "image") return "[图片]";
      if(b.type === "file") return "[文件]";
      return "";
    }).join("");
  }
  return (d && typeof d.text === "string") ? d.text : "";
}
async function openWebSession(id, title){
  drawerKind = "web"; currentWeb = id;
  window._chatPage = {items: [], next_before: 0, has_more: false, total: 0};
  window._tracePage = {turns: [], next_before: 0, has_more: false, total: 0};
  window._webEvents = {items: [], oldest: 0, has_more: false, total: 0};
  currentTab = "chat";
  applyTab(); toggleDrawerActions();
  $("drawer").classList.add("open");
  $("dTitle").textContent = title || "Web 会话";
  $("dId").textContent = id;
  await webLoadDetail();
  await webLoadChat();
}
async function webLoadDetail(){
  if(!currentWeb) return;
  let d, rows;
  try{ d = await api(`/api/web-sessions/${encodeURIComponent(currentWeb)}`); }
  catch(error){ if(error.name === "StaleView") return;  $("dKv").innerHTML = `<div class="empty">加载详情失败：${esc(error.message)}</div>`; return; }
  try{ rows = (await api("/api/web-sessions?limit=500")).sessions || []; }catch(e){ if(e.name === "StaleView") return;  rows = []; }
  const row = rows.find(x => x.session_id === currentWeb) || {};
  const v = d.values || {};
  const sel = (v.modelSelection || {}).next || (v.modelSelection || {}).lastUsed || {};
  const usage = v.tokenUsage || {};
  const total = (usage.uncachedInputTokens||0)+(usage.cacheReadTokens||0)+(usage.cacheWriteTokens||0)+(usage.outputTokens||0);
  const usageText = total ? `入 ${esc(usage.uncachedInputTokens ?? 0)} · 出 ${esc(usage.outputTokens ?? 0)} · 共 ${esc(total)} tokens` : '<span class="muted small">暂无</span>';
  const pressure = v.contextPressure || {};
  const pressureText = pressure.contextWindow ? `压力 ${esc(pressure.pressureTokens ?? "?")} / 窗口 ${esc(pressure.contextWindow)}` : "—";
  const turns = Array.isArray(v.turnOutline) ? v.turnOutline.length : (v.turnOutline ? "有" : "—");
  const updated = row.updated_at ? new Date(row.updated_at).toLocaleString() : "—";
  const dkv = [
    ["用量", `<span class="small">${usageText}</span>`],
    ["上下文", `<span class="small muted">${pressureText}</span>`],
    ["回合", `<span class="small">${esc(turns)} 轮</span>`],
    ["更新于", `<span class="small muted">${esc(updated)}</span>`],
    ["会话", `<span class="mono small">${esc(currentWeb)}</span>`],
    ["模型", `<span class="mono small">${esc(sel.provider || "—")} / ${esc(sel.model || "—")}</span>`],
    ["预设", `<span class="mono small">${esc(v.agentPreset || "—")}</span>`],
    ["权限", `<span class="mono small">${esc((v.permissions || {}).currentValue || "—")}</span>`],
    ["目标", `<span class="small">${esc(v.goal ? String(v.goal).slice(0, 80) : "—")}</span>`],
    ["创建", `<span class="small muted">${esc(row.created_at || "—")}</span>`],
  ].map(([k, x]) => `<div class="k">${k}</div><div>${x}</div>`).join("");
  $("dKv").innerHTML = `<div class="topline">${row.running ? '<span class="pill running">运行中</span>' : '<span class="pill idle">空闲</span>'}`
    + `<span class="mono small muted" style="min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${esc(row.cwd || "")}">${esc(row.cwd || "")}</span>`
    + `<span class="muted small" style="margin-left:auto;white-space:nowrap">${esc(updated)}</span></div>`
    + `<details open style="margin-top:6px"><summary class="muted small" style="cursor:pointer">详情</summary>`
    + `<div class="kv" style="margin-top:6px">${dkv}</div></details>`;
}
async function webFetchHistory(beforeSeq){
  let url = `/api/web-sessions/${encodeURIComponent(currentWeb)}/history?max_messages=200`;
  if(beforeSeq) url += `&before_seq=${beforeSeq}`;
  return await api(url);
}
function webMergeEvents(older, fresh){
  const map = new Map();
  [...(older||[]), ...(fresh||[])].forEach(e => { if(e && e.seq != null) map.set(e.seq, e); });
  return Array.from(map.values()).sort((a,b) => (a.seq||0) - (b.seq||0));
}
function webEventsChatItems(events){
  const items = [];
  (events || []).forEach(e => {
    const d = e.data || {};
    if(e.type === "user/message"){
      items.push({role: "user", text: webMessageText(d), time: e.time, seq: e.seq});
    } else if(e.type === "assistant/message"){
      items.push({role: "assistant", text: webMessageText(d), time: e.time, seq: e.seq,
                  usage: d.usage});
    } else if(e.type === "tool/call"){
      items.push({role: "tool", name: d.name, text: String(d.arguments || "").slice(0, 220),
                  time: e.time, call_id: d.callId, seq: e.seq});
    } else if(e.type === "tool/result"){
      const src = (d.message || {}).source || {};
      const content = (d.message || {}).content;
      const rec = items.filter(i => i.role === "tool" && (i.call_id === src.callId || !src.callId)).pop();
      if(rec){ rec.result = String(content ?? "").slice(0, 200); const a=_wms(rec.time), b=_wms(e.time); if(a&&b) rec.duration_ms = Math.max(0,b-a); }
    }
  });
  return items;
}
async function webLoadChat(older){
  if(!currentWeb) return;
  try{
    const data = await webFetchHistory(older ? window._chatPage.next_before : 0);
    const events = data.events || [];
    window._webEvents = window._webEvents || {items: [], oldest: 0, has_more: false, total: 0};
    window._webEvents.items = webMergeEvents(window._webEvents.items, events);
    window._webEvents.has_more = !!data.has_more;
    window._webEvents.total = data.count || window._webEvents.items.length;
    window._webEvents.oldest = data.oldest_seq || window._webEvents.oldest;
    window._chatPage.items = webEventsChatItems(window._webEvents.items);
    window._chatPage.next_before = data.oldest_seq || 0;
    window._chatPage.has_more = !!data.has_more;
    window._chatPage.total = window._chatPage.items.length;
    const prevH = older ? $("chat").scrollHeight : 0;
    $("chat").innerHTML = olderHint(window._chatPage.has_more) + renderChatItems();
    if(older){ $("chat").scrollTop = $("chat").scrollHeight - prevH; }
    else { $("chat").scrollTop = $("chat").scrollHeight; }
  }catch(error){ if(error.name === "StaleView") return;
    $("chat").innerHTML = `<div class="empty">加载对话失败：${esc(error.message)}</div>`;
  }
}
async function webRenderEvents(older){
  if(!currentWeb) return;
  try{
    const data = await webFetchHistory(older ? (window._webEvents.oldest || 0) : 0);
    window._webEvents = window._webEvents || {items: [], oldest: 0, has_more: false, total: 0};
    window._webEvents.items = webMergeEvents(window._webEvents.items, data.events || []);
    window._webEvents.has_more = !!data.has_more;
    window._webEvents.oldest = data.oldest_seq || window._webEvents.oldest;
    const items = window._webEvents.items;
    const rows = items.map(e => {
      const label = EVENT_LABEL[e.type] || e.type;
      return `<div class="event"><div class="h"><span class="t">${esc(label)}</span><span class="muted small mono">${esc(e.type)}</span><span>#${esc(e.seq)}</span><span>${fmt(e.time)}</span><span class="muted">${ago(e.time)}</span></div><pre>${esc(eventSummary(e))}</pre></div>`;
    }).join("");
    const prevH = older ? $("events").scrollHeight : 0;
    $("events").innerHTML = olderHint(window._webEvents.has_more)
      + `<div class="muted small" style="padding:6px 10px">事件流 · 已加载 ${items.length} 条 / 共 ${window._webEvents.total} 条（不含对话消息；对话在「对话」标签）</div>` + (rows || '<div class="empty">暂无事件</div>');
    if(older){ $("events").scrollTop = $("events").scrollHeight - prevH; }
    else { $("events").scrollTop = $("events").scrollHeight; }
  }catch(error){ if(error.name === "StaleView") return;
    $("events").innerHTML = `<div class="empty">加载事件失败：${esc(error.message)}</div>`;
  }
}
function webBuildTurns(items){
  const turns = [];
  let cur = null;
  const pending = {};
  (items || []).forEach(e => {
    const d = e.data || {};
    if(e.type === "turn/start"){
      cur = {turn: d.turn, records: [], started_at: e.time};
      turns.push(cur);
      cur.records.push({kind: "boundary", label: "轮次开始", time: e.time});
    } else if(e.type === "turn/end"){
      if(cur) cur.records.push({kind: "boundary", label: "轮次结束", time: e.time});
    } else if(e.type === "step/start"){
      if(cur) cur.records.push({kind: "step", label: "步骤 " + (d.step ?? ""), time: e.time});
    } else if(e.type === "tool/call"){
      if(!cur){ cur = {turn: null, records: []}; turns.push(cur); }
      const rec = {kind: "tool", name: d.name, args: d.arguments, call_id: d.callId, time: e.time, status: "running"};
      cur.records.push(rec);
      if(d.callId) pending[d.callId] = rec;
    } else if(e.type === "tool/result"){
      const src = (d.message || {}).source || {};
      const rec = src.callId ? pending[src.callId] : null;
      if(rec){
        rec.result = String((d.message || {}).content ?? "").slice(0, 1200);
        rec.status = "done"; rec.ended_at = e.time;
        const a = _wms(rec.time), b = _wms(e.time);
        if(a && b) rec.duration_ms = Math.max(0, b - a);
      }
    } else if(e.type === "assistant/message"){
      if(!cur){ cur = {turn: null, records: []}; turns.push(cur); }
      cur.records.push({kind: "assistant", text: webMessageText(d), usage: d.usage, time: e.time});
    } else if(e.type === "user/message"){
      if(cur) cur.records.push({kind: "user", text: webMessageText(d), time: e.time});
    } else if(e.type.startsWith("approval/") || e.type.startsWith("permission/") || e.type.startsWith("sandbox/")){
      if(cur) cur.records.push({kind: "approval", label: e.type, detail: JSON.stringify(d).slice(0, 160), time: e.time});
    } else if(e.type === "stalled"){
      if(cur) cur.records.push({kind: "stall", label: "停滞", detail: JSON.stringify(d).slice(0, 120), time: e.time});
    }
  });
  return turns;
}
async function webRenderTrace(older){
  if(!currentWeb) return;
  try{
    const data = await webFetchHistory(older ? (window._webEvents.oldest || 0) : 0);
    window._webEvents = window._webEvents || {items: [], oldest: 0, has_more: false, total: 0};
    window._webEvents.items = webMergeEvents(window._webEvents.items, data.events || []);
    window._webEvents.has_more = !!data.has_more;
    window._webEvents.oldest = data.oldest_seq || window._webEvents.oldest;
    const turns = webBuildTurns(window._webEvents.items);
    window._tracePage = {turns, next_before: window._webEvents.oldest, has_more: window._webEvents.has_more, total: window._webEvents.total};
    const prevH = older ? $("events").scrollHeight : 0;
    $("events").innerHTML = olderHint(window._webEvents.has_more)
      + `<div class="kv" style="margin-bottom:8px"><div class="k">轮次</div><div>${turns.length} 轮</div><div class="k">事件</div><div>${window._webEvents.items.length} 条</div></div>`
      + renderTraceBlocks();
    if(older){ $("events").scrollTop = $("events").scrollHeight - prevH; }
  }catch(error){ if(error.name === "StaleView") return;
    $("events").innerHTML = `<div class="empty">加载轨迹失败：${esc(error.message)}</div>`;
  }
}
// 上滑到顶自动加载更早历史（不再需要按钮）
$("chat").addEventListener("scroll", () => {
  if(currentTab !== "chat") return;
  const el = $("chat");
  if(el.scrollTop > 24) return;
  if(!(window._chatPage && window._chatPage.has_more) || window._chatBusy) return;
  window._chatBusy = true;
  const run = drawerKind === "web" ? webLoadChat(true) : loadChat(true);
  run.finally(() => { window._chatBusy = false; });
});
$("events").addEventListener("scroll", () => {
  const el = $("events");
  if(el.scrollTop > 24) return;
  if(currentTab === "trace"){
    if(!(window._tracePage && window._tracePage.has_more) || window._traceBusy) return;
    window._traceBusy = true;
    const run = drawerKind === "web" ? webRenderTrace(true) : renderTrace(true);
    run.finally(() => { window._traceBusy = false; });
  } else if(currentTab === "events"){
    if(drawerKind === "web"){
      if(!(window._webEvents && window._webEvents.has_more) || window._eventsBusy) return;
      window._eventsBusy = true;
      webRenderEvents(true).finally(() => { window._eventsBusy = false; });
    } else {
      if(!(window._eventsPage && window._eventsPage.has_more) || window._eventsBusy) return;
      window._eventsBusy = true;
      loadEvents(true).finally(() => { window._eventsBusy = false; });
    }
  }
});
const TAB_IDS = {chat:"tabChat", trace:"tabTrace", events:"tabEvents"};
function applyTab(){
  // 对话与事件共用同一个内容区，任何时刻只显示一个（对话只在「对话」标签）。
  const onChat = currentTab === "chat";
  $("chat").style.display = onChat ? "block" : "none";
  $("events").style.display = onChat ? "none" : "block";
  Object.keys(TAB_IDS).forEach(t => { const el = $(TAB_IDS[t]); if(el) el.classList.toggle("active", currentTab === t); });
}
$("tabChat").onclick = () => { currentTab = "chat"; applyTab(); drawerKind === "web" ? webLoadChat() : loadChat(); };
$("tabTrace").onclick = () => { currentTab = "trace"; applyTab(); drawerKind === "web" ? webRenderTrace() : renderTrace(); };
$("tabEvents").onclick = () => { currentTab = "events"; applyTab(); drawerKind === "web" ? webRenderEvents() : loadEvents(); };
function setTab(id){ Object.entries(TAB_IDS).forEach(([t, tid]) => { const el = $(tid); if(el) el.classList.toggle("active", t === id); }); }
$("dClose").onclick = () => { $("drawer").classList.remove("open"); currentAgent = null; };
$("btnEvents").onclick = () => {
  // 手动刷新当前标签（自动刷新关闭时也可用）。
  if(drawerKind === "web"){
    webLoadDetail();
    if(currentTab === "chat") webLoadChat();
    else if(currentTab === "trace") webRenderTrace();
    else webRenderEvents();
    return;
  }
  loadAgent();
  if(currentTab === "chat") loadChat();
  else if(currentTab === "trace") renderTrace();
  else loadEvents();
};
$("dInteractions").onclick = () => showSessionInteractions(drawerKind === "web" ? currentWeb : currentAgent);
$("dFollowup").onclick = async () => {
  const web=drawerKind === "web";
  try{ await sendComposedMessage(web ? currentWeb : currentAgent,web); }
  catch(error){ if(error.name === "StaleView") return; toast("提交失败: " + error.message,true); }
};
$("dInterrupt").onclick = async () => {
  try{ await api(`/api/agents/${encodeURIComponent(currentAgent)}/interrupt`, {method:"POST"}); toast("已中断"); await Promise.all([loadAgent(), loadEvents(), view === "agents" ? renderAgents() : null]); }
  catch(error){ if(error.name === "StaleView") return;  toast("中断失败: " + error.message, true); }
};
$("dCloseAgent").onclick = async () => {
  if(!confirm("关闭后该 Agent 不可再 followup，继续？")) return;
  try{ await api(`/api/agents/${encodeURIComponent(currentAgent)}/close`, {method:"POST"}); toast("已关闭"); await Promise.all([loadAgent(), view === "agents" ? renderAgents() : null]); }
  catch(error){ if(error.name === "StaleView") return;  toast("关闭失败: " + error.message, true); }
};
$("dRelease").onclick = async () => {
  try{ const result = await api(`/api/agents/${encodeURIComponent(currentAgent)}/release`, {method:"POST"}); toast(result.released ? "已释放运行时" : "无需释放（" + result.status + "）"); }
  catch(error){ if(error.name === "StaleView") return;  toast("释放失败: " + error.message, true); }
};
$("dWatch").onclick = async () => {
  try{ const result = await api(`/api/agents/${encodeURIComponent(currentAgent)}/watch`, {method:"POST"}); toast("回调已注册: " + result.result_path); }
  catch(error){ if(error.name === "StaleView") return;  toast("注册失败: " + error.message, true); }
};
$("dRename").onclick = async () => {
  const name = prompt("新名称：", $("dTitle").textContent); if(!name) return;
  try{ await api(`/api/agents/${encodeURIComponent(currentAgent)}/rename`, {method:"POST", body: JSON.stringify({name})}); toast("已改名"); await Promise.all([loadAgent(), view === "agents" ? renderAgents() : null]); }
  catch(error){ if(error.name === "StaleView") return;  toast("改名失败: " + error.message, true); }
};

// ---- refresh loop --------------------------------------------------------
function currentIntervalSeconds(){
  const sel = $("liveInterval");
  const value = sel ? parseInt(sel.value, 10) : 30;
  return isNaN(value) ? 30 : value;
}
function schedule(){
  if(timer) clearInterval(timer);
  const seconds = currentIntervalSeconds();
  live = seconds > 0;
  if($("liveDot")) $("liveDot").className = "dot " + (live ? "on" : "off");
  if($("liveText")) $("liveText").textContent = live ? `自动刷新 ${seconds}s` : "自动刷新已关闭";
  if(!live) return;
  timer = setInterval(() => {
    updateBadges();
    if(skipAutoRender()){
      if($("liveText")) $("liveText").textContent = view === "prompt" ? "表单编辑中·暂停刷新" : "输入中·暂停刷新";
      return;
    }
    if($("liveText")) $("liveText").textContent = "自动刷新";
    render();
    // 只刷新当前可见的标签内容，避免自动刷新用原始事件覆盖轨迹视图。
    if($("drawer").classList.contains("open")){
      if(drawerKind === "web" && currentWeb){
        webLoadDetail();
        if(currentTab === "chat") webLoadChat();
        else if(currentTab === "trace") webRenderTrace();
        else webRenderEvents();
      } else if(currentAgent){
        loadAgent();
        if(currentTab === "chat") loadChat();
        else if(currentTab === "trace") renderTrace();
        else loadEvents();
      }
    }
  }, seconds * 1000);
}
$("btnRefresh").onclick = () => render();
$("liveInterval").onchange = () => {
  try { localStorage.setItem("dsh_panel_interval", String(currentIntervalSeconds())); } catch(e) { if(e.name === "StaleView") return; }
  schedule();
};
(function restoreInterval(){
  try {
    const saved = localStorage.getItem("dsh_panel_interval");
    if(saved !== null && $("liveInterval")) $("liveInterval").value = saved;
  } catch(e) { if(e.name === "StaleView") return; }
})();
// Restore the last view on refresh; fall back to the URL hash, then overview.
let initial = location.hash.replace("#/", "");
if(!initial){ try { initial = localStorage.getItem("dsh_panel_view") || ""; } catch(e){} }
initial = ["overview","agents","web","prompt","calls","memos","preamble","service","mcp","workspaces","callbacks","health","logs"].includes(initial) ? initial : "overview";
setView(initial);
updateBadges();
schedule();
</script>
</body>
</html>"""


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def _autostart_dsh_web(service: "BridgeService") -> None:
    """面板启动后：DSH Web 未运行则自动拉起（不触碰外部实例）。

    通过 web_control.start 发起，进度会出现在面板「服务管理」页（已用 Ns）。
    """
    import os as _os

    from ..transports import web_control as _web_control
    from ..transports import web_launch as _web_launch

    state = locations().state
    env_value = _os.environ.get("DSH_SUBAGENT_AUTOSTART_WEB", "").strip().lower()
    if env_value in ("1", "true", "yes", "on"):
        enabled = True
    elif env_value in ("0", "false", "no", "off"):
        enabled = False
    else:
        enabled = _web_launch.read_autostart(state)
    if not enabled:
        print("DSH Web 自动启动未开启（面板「服务管理」可设置），跳过", flush=True)
        return
    try:
        status = _web_launch.status(state, probe=False)
    except Exception as error:  # noqa: BLE001
        print(f"DSH Web 状态读取失败，跳过自动启动: {error}", flush=True)
        return
    port = int(_os.environ.get("DSH_SUBAGENT_WEB_PORT", "3080") or 3080)
    if status.get("running"):
        print(f"DSH Web 已运行（端口 {status.get('port')}），跳过自动启动", flush=True)
        return
    try:
        control = _web_control.WebControl(state)
        snapshot = control.snapshot()
        if snapshot.get("state") == "running":
            print("DSH Web 启动/停止已在进行中，跳过自动启动", flush=True)
            return
        print(f"DSH Web 未运行，自动启动中（端口 {port}）…", flush=True)
        control.start(port)
        print("DSH Web 自动启动已发起，进度见面板「服务管理」", flush=True)
    except Exception as error:  # noqa: BLE001
        print(f"DSH Web 自动启动失败: {error}", flush=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="DSH MCP V2 控制面板")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--http-port", type=int, default=int(os.environ.get("DSH_MCP_HTTP_PORT", "8770")))
    parser.add_argument("--debug", action="store_true")
    parser.add_argument("--no-http", action="store_true", help="不自动启动 HTTP(MCP) 服务")
    args = parser.parse_args(argv)

    if args.host not in ("127.0.0.1", "localhost", "::1") and not os.environ.get("DSH_PANEL_TOKEN", "").strip():
        print("Non-loopback panel access requires DSH_PANEL_TOKEN", file=sys.stderr)
        return 2

    service = BridgeService()
    try:
        service.get_manager()          # fail fast with a readable error
        inherited = [a for a in service.get_manager().list()
                     if a.get("status") in ACTIVE]
        if inherited:
            print(f"检测到 {len(inherited)} 个活动任务，保留原生执行并恢复观察连接："
                  f"{', '.join((a.get('name') or a['id'])[:20] for a in inherited[:3])}",
                  flush=True)
    except Exception as error:  # noqa: BLE001
        print(f"bridge 启动失败: {error}", file=sys.stderr)
        service.shutdown()
        return 1

    # Guarantee the HTTP(MCP) transport: DSH registers the bridge over
    # streamable-http, so the panel must make sure the endpoint is up.
    if not args.no_http:
        from ..transports import httpd

        wanted_host, wanted_port = "127.0.0.1", args.http_port
        state = httpd.service_status()
        if not state.get("running"):
            print("面板启动：拉起 HTTP(MCP) 服务…", flush=True)
            result = httpd.start_service(wanted_host, wanted_port)
            print("HTTP 服务:", "running" if result.get("running") else result, flush=True)
        else:
            print(f"HTTP(MCP) 已运行：pid {state.get('pid')} {state.get('endpoint')}", flush=True)

    if os.environ.get("DSH_BACKUP_SCHEDULER", "1") != "0":
        start_backup_scheduler()

    # DSH Web 自启：默认关闭；仅当面板设置开启（或 env 强制）且 Web 未运行时拉起。
    threading.Thread(target=_autostart_dsh_web, args=(service,), daemon=True,
                     name="dsh-web-autostart").start()

    try:
        _pid_file = locations().state / "panel.pid"
        _pid_file.parent.mkdir(parents=True, exist_ok=True)
        _pid_file.write_text(str(os.getpid()), encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass

    if os.name == "nt" and os.environ.get("DSH_NO_TRAY", "0") != "1":
        try:
            from .tray_app import ensure_tray
            ensure_tray()
        except Exception as error:  # noqa: BLE001
            print(f"托盘启动失败（不影响面板）: {error}", flush=True)

    app = create_app(service)
    print(f"DSH MCP Bridge 控制台: http://{args.host}:{args.port}", flush=True)
    try:
        app.run(host=args.host, port=args.port, debug=args.debug, threaded=True, use_reloader=False)
    except KeyboardInterrupt:
        pass
    finally:
        try:
            _pid_file = locations().state / "panel.pid"
            if _pid_file.is_file() and _pid_file.read_text(encoding="utf-8").strip() == str(os.getpid()):
                _pid_file.unlink()
        except Exception:  # noqa: BLE001
            pass
        # Detach observers; native Web tasks outlive the panel connection.
        service.shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
