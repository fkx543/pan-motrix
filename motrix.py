"""Small JSON-RPC client for Motrix's built-in aria2 engine."""
from __future__ import annotations

import re
import uuid
from typing import Any

import httpx


class MotrixError(RuntimeError):
    """A user-facing Motrix / aria2 RPC error."""


class MotrixClient:
    def __init__(self, rpc: str = "http://127.0.0.1:16800/jsonrpc", secret: str = "", timeout: float = 15.0):
        self.rpc = rpc
        self.secret = secret or ""
        self.timeout = timeout

    def call(self, method: str, params: list[Any] | None = None) -> Any:
        params = list(params or [])
        if self.secret:
            params = [f"token:{self.secret}", *params]
        payload = {"jsonrpc": "2.0", "id": uuid.uuid4().hex, "method": method, "params": params}
        try:
            resp = httpx.post(self.rpc, json=payload, timeout=self.timeout)
            resp.raise_for_status()
        except httpx.ConnectError as exc:
            raise MotrixError("连接 Motrix RPC 失败：请确认 Motrix 已启动，且 config.json 中的 RPC 地址和端口正确") from exc
        except httpx.TimeoutException as exc:
            raise MotrixError("连接 Motrix RPC 超时：请确认 Motrix 正在运行") from exc
        except httpx.HTTPStatusError as exc:
            raise MotrixError(f"Motrix RPC 返回 HTTP {exc.response.status_code}") from exc
        try:
            data = resp.json()
        except ValueError as exc:
            raise MotrixError("Motrix RPC 返回的不是 JSON，请检查 RPC 地址") from exc
        if "error" in data:
            err = data["error"]
            msg = err.get("message") if isinstance(err, dict) else str(err)
            if "Unauthorized" in msg:
                raise MotrixError("Motrix RPC 密钥错误：请把 Motrix 设置 → 高级 → RPC 密钥填入 config.json 的 motrix.secret")
            raise MotrixError(f"Motrix RPC 错误：{msg}")
        return data.get("result")

    def get_version(self) -> dict[str, Any]:
        return self.call("aria2.getVersion")

    def add_uri(self, uri: str, options: dict[str, str] | None = None, position: int | None = None) -> str:
        params: list[Any] = [[uri], options or {}]
        if position is not None:
            params.append(position)
        return self.call("aria2.addUri", params)

    def tell_status(self, gid: str, keys: list[str] | None = None) -> dict[str, Any]:
        params: list[Any] = [gid]
        if keys:
            params.append(keys)
        return self.call("aria2.tellStatus", params)

    def force_remove(self, gid: str) -> Any:
        return self.call("aria2.forceRemove", [gid])

    def remove_download_result(self, gid: str) -> Any:
        return self.call("aria2.removeDownloadResult", [gid])

    def get_global_option(self) -> dict[str, str]:
        return self.call("aria2.getGlobalOption")


_ILLEGAL_FILENAME = re.compile(r'[\x00-\x1f<>:"/\\|?*]')


def sanitize_filename(name: str, max_len: int = 180) -> str:
    name = _ILLEGAL_FILENAME.sub("_", (name or "").strip()).strip(" .")
    if not name:
        name = "download"
    if len(name) > max_len:
        stem, dot, ext = name.rpartition(".")
        if dot and 0 < len(ext) <= 12:
            keep = max_len - len(ext) - 1
            name = f"{stem[:keep]}.{ext}"
        else:
            name = name[:max_len]
    return name


def relative_out_name(path: str, name: str) -> str:
    """Flatten the share-relative path into one safe aria2 'out' filename."""
    rel = (path or "").strip("/")
    if not rel:
        rel = name
    elif "/" not in rel:
        rel = name or rel
    return sanitize_filename(rel.replace("/", "__"))


def build_aria2_options(
    headers: dict[str, str],
    out_name: str,
    download_dir: str,
    connections: int = 16,
    min_split_size: str = "1M",
) -> dict[str, str]:
    connections = max(1, min(int(connections or 16), 16))
    options: dict[str, str] = {
        "dir": str(download_dir),
        "out": out_name,
        "split": str(connections),
        "max-connection-per-server": str(connections),
        "min-split-size": min_split_size,
        "continue": "true",
        "auto-file-renaming": "true",
        "max-tries": "5",
        "retry-wait": "2",
        "file-allocation": "none",
        "pause": "false",
    }
    header_lines = [f"{k}: {v}" for k, v in headers.items() if v]
    if header_lines:
        options["header"] = header_lines
    return options
