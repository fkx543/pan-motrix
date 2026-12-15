"""PanPush: local web app that turns Baidu / Quark share links into Motrix tasks.

Run from the project folder:
    .venv\\Scripts\\python app.py
"""
from __future__ import annotations

import json
import logging
import os
import secrets
import threading
import time
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from adapters import AdapterError, BaiduAdapter, QuarkAdapter
from adapters.base import BaseAdapter, Entry
from motrix import MotrixClient, MotrixError, build_aria2_options, relative_out_name

ROOT = Path(__file__).resolve().parent
STATIC_DIR = ROOT / "static"
CONFIG_PATH = Path(os.environ.get("PAN_MOTRIX_CONFIG") or (ROOT / "config.json"))
FALLBACK_CONFIG = ROOT / "config.example.json"

ADAPTER_CLASSES: tuple[type[BaseAdapter], ...] = (BaiduAdapter, QuarkAdapter)

SESSION_TTL = 30 * 60
MAX_SESSIONS = 30
_sessions: dict[str, dict[str, Any]] = {}
_sessions_lock = threading.Lock()

app = FastAPI(title="PanPush", docs_url=None, redoc_url=None, openapi_url=None)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


# --------------------------------------------------------------------- config
def load_config() -> dict[str, Any]:
    path = CONFIG_PATH if CONFIG_PATH.exists() else FALLBACK_CONFIG
    if not path.exists():
        raise RuntimeError("找不到 config.json，也没有 config.example.json")
    return json.loads(path.read_text(encoding="utf-8-sig"))


def get_download_dir(cfg: dict[str, Any]) -> Path:
    raw = str((cfg.get("motrix") or {}).get("download_dir") or "downloads").strip()
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = ROOT / path
    path = path.resolve()
    path.mkdir(parents=True, exist_ok=True)
    return path


def make_adapter(name: str, cfg: dict[str, Any]) -> BaseAdapter:
    for cls in ADAPTER_CLASSES:
        if cls.name == name:
            return cls(cfg.get(name) or {})
    raise AdapterError("未知的解析器，请重新解析链接")


def pick_adapter(text: str, cfg: dict[str, Any]) -> BaseAdapter:
    for cls in ADAPTER_CLASSES:
        adapter = cls(cfg.get(cls.name) or {})
        if adapter.match(text):
            return adapter
    raise AdapterError("暂不支持该链接：目前支持百度网盘（pan.baidu.com）和夸克网盘（pan.quark.cn）分享链接")


# ------------------------------------------------------------------- sessions
def _cleanup_sessions_locked(now: float) -> None:
    for key in [k for k, v in _sessions.items() if v["expires_at"] < now]:
        _sessions.pop(key, None)
    while len(_sessions) > MAX_SESSIONS:
        oldest = min(_sessions, key=lambda k: _sessions[k]["created_at"])
        _sessions.pop(oldest, None)


def new_session(adapter: BaseAdapter, state: dict[str, Any], entries: list[Entry]) -> dict[str, Any]:
    now = time.time()
    parse_id = secrets.token_urlsafe(12)
    session = {
        "id": parse_id,
        "provider": adapter.name,
        "title": str(state.get("title") or f"{adapter.label}分享"),
        "state": state,
        "entries": {e.id: e for e in entries},
        "created_at": now,
        "expires_at": now + SESSION_TTL,
    }
    with _sessions_lock:
        _cleanup_sessions_locked(now)
        _sessions[parse_id] = session
    return session


def get_session(parse_id: str) -> dict[str, Any]:
    now = time.time()
    with _sessions_lock:
        session = _sessions.get(parse_id)
        if not session or session["expires_at"] < now:
            _sessions.pop(parse_id, None)
            raise AdapterError("解析会话不存在或已过期，请重新解析链接")
        session["expires_at"] = now + SESSION_TTL
        return session


def serialize_entry(entry: Entry) -> dict[str, Any]:
    return {"id": entry.id, "name": entry.name, "size": entry.size, "is_dir": entry.is_dir, "path": entry.path}


# --------------------------------------------------------------------- errors
def error_response(exc: Exception) -> JSONResponse:
    if isinstance(exc, (AdapterError, MotrixError)):
        return JSONResponse(status_code=400, content={"ok": False, "error": str(exc)})
    if isinstance(exc, httpx.HTTPError):
        detail = str(exc)
        if len(detail) > 300:
            detail = detail[:300] + "…"
        return JSONResponse(
            status_code=502,
            content={"ok": False, "error": f"网络请求失败：{exc.__class__.__name__}: {detail}"},
        )
    logging.exception("Unhandled error in PanPush", exc_info=exc)
    return JSONResponse(
        status_code=500,
        content={"ok": False, "error": f"服务器内部错误：{type(exc).__name__}: {exc}"},
    )


# --------------------------------------------------------------------- models
class ParseRequest(BaseModel):
    url: str = ""
    passcode: str | None = None


class ListRequest(BaseModel):
    parseId: str = ""
    dirId: str | None = None


class PushRequest(BaseModel):
    parseId: str = ""
    fileIds: list[str] = Field(default_factory=list)


# --------------------------------------------------------------------- routes
@app.get("/")
def index() -> FileResponse:
    return FileResponse(str(STATIC_DIR / "index.html"), headers={"Cache-Control": "no-cache"})


@app.get("/api/status")
def api_status() -> Any:
    try:
        cfg = load_config()
        mx_cfg = cfg.get("motrix") or {}
        download_dir = get_download_dir(cfg)
        client = MotrixClient(
            rpc=str(mx_cfg.get("rpc") or "http://127.0.0.1:16800/jsonrpc"),
            secret=str(mx_cfg.get("secret") or ""),
            timeout=4.0,
        )
        motrix_info: dict[str, Any] = {
            "connected": False,
            "version": "",
            "rpc": client.rpc,
            "download_dir": str(download_dir),
            "error": "",
        }
        try:
            version = client.get_version() or {}
            motrix_info["connected"] = True
            motrix_info["version"] = str(version.get("version") or "")
        except Exception as exc:  # status endpoint stays useful even if Motrix is offline
            motrix_info["error"] = str(exc)

        providers = []
        for cls in ADAPTER_CLASSES:
            section = cfg.get(cls.name) or {}
            providers.append(
                {
                    "name": cls.name,
                    "label": cls.label,
                    "cookie_configured": bool(str(section.get("cookie") or "").strip()),
                }
            )
        return {"ok": True, "motrix": motrix_info, "providers": providers, "configPath": str(CONFIG_PATH)}
    except Exception as exc:
        return error_response(exc)


@app.post("/api/parse")
def api_parse(req: ParseRequest) -> Any:
    try:
        text = (req.url or "").strip()
        if not text:
            raise AdapterError("请先粘贴分享链接")
        cfg = load_config()
        adapter = pick_adapter(text, cfg)
        state, entries = adapter.parse(text, (req.passcode or "").strip())
        session = new_session(adapter, state, entries)
        return {
            "ok": True,
            "parseId": session["id"],
            "provider": adapter.name,
            "providerLabel": adapter.label,
            "title": session["title"],
            "entries": [serialize_entry(e) for e in entries],
        }
    except Exception as exc:
        return error_response(exc)


@app.post("/api/list")
def api_list(req: ListRequest) -> Any:
    try:
        session = get_session(req.parseId)
        dir_entry: Entry | None = None
        if req.dirId:
            dir_entry = session["entries"].get(req.dirId)
            if dir_entry is None:
                raise AdapterError("目录不存在或会话已更新，请重新解析链接")
            if not dir_entry.is_dir:
                raise AdapterError("目标不是文件夹")
        cfg = load_config()
        adapter = make_adapter(session["provider"], cfg)
        entries = adapter.list_dir(session["state"], dir_entry)
        now = time.time()
        with _sessions_lock:
            for entry in entries:
                session["entries"][entry.id] = entry
            session["title"] = str(session["state"].get("title") or session["title"])
            session["expires_at"] = now + SESSION_TTL
        return {
            "ok": True,
            "title": session["title"],
            "entries": [serialize_entry(e) for e in entries],
        }
    except Exception as exc:
        return error_response(exc)


def _safe_connections(value: Any, default: int = 16) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return max(1, min(number, 16))


@app.post("/api/push")
def api_push(req: PushRequest) -> Any:
    try:
        session = get_session(req.parseId)
        file_ids = list(dict.fromkeys(req.fileIds or []))
        if not file_ids:
            raise AdapterError("请先勾选要下载的文件")
        with _sessions_lock:
            selected: list[Entry] = []
            for file_id in file_ids:
                entry = session["entries"].get(file_id)
                if entry is None:
                    raise AdapterError("部分文件已失效，请重新解析链接")
                selected.append(entry)
        if any(entry.is_dir for entry in selected):
            raise AdapterError("这里只能推送文件，文件夹请进入后再选择文件")

        cfg = load_config()
        adapter = make_adapter(session["provider"], cfg)
        resolved = adapter.resolve(session["state"], selected)
        if not resolved:
            raise AdapterError("没有可推送的文件")

        mx_cfg = cfg.get("motrix") or {}
        client = MotrixClient(
            rpc=str(mx_cfg.get("rpc") or "http://127.0.0.1:16800/jsonrpc"),
            secret=str(mx_cfg.get("secret") or ""),
            timeout=15.0,
        )
        download_dir = get_download_dir(cfg)
        connections = _safe_connections(mx_cfg.get("connections"), 16)
        min_split_size = str(mx_cfg.get("min_split_size") or "1M")

        tasks: list[dict[str, Any]] = []
        errors: list[dict[str, Any]] = []
        for resolved_file in resolved:
            entry = resolved_file.entry
            out_name = relative_out_name(entry.path, entry.name)
            options = build_aria2_options(
                resolved_file.headers,
                out_name,
                str(download_dir),
                connections=connections,
                min_split_size=min_split_size,
            )
            try:
                gid = client.add_uri(resolved_file.url, options)
                tasks.append({"fileId": entry.id, "name": entry.name, "out": out_name, "gid": gid})
            except MotrixError as exc:
                errors.append({"fileId": entry.id, "name": entry.name, "error": str(exc)})

        if not tasks:
            message = errors[0]["error"] if errors else "推送到 Motrix 失败"
            return JSONResponse(status_code=502, content={"ok": False, "error": message, "errors": errors})
        return {"ok": True, "tasks": tasks, "errors": errors, "downloadDir": str(download_dir)}
    except Exception as exc:
        return error_response(exc)


if __name__ == "__main__":
    import uvicorn

    try:
        _cfg = load_config()
        _server = _cfg.get("server") or {}
    except Exception:
        _server = {}
    _host = str(_server.get("host") or "127.0.0.1")
    _port = int(_server.get("port") or 8787)
    uvicorn.run(app, host=_host, port=_port, log_level="info")
