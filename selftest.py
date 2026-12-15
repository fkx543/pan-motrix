"""End-to-end self test for PanPush without real cloud-drive cookies.

It injects a tiny fake adapter, calls /api/parse and /api/push through FastAPI,
lets Motrix download a generated local file, and verifies the result.

Run:
    .venv\\Scripts\\python selftest.py
"""
from __future__ import annotations

import sys
import threading
import time
import warnings
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

warnings.filterwarnings("ignore", message=".*httpx.*", category=Warning)

import app as pan_app  # noqa: E402
from adapters.base import BaseAdapter, Entry, ResolvedFile  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from motrix import MotrixClient, MotrixError  # noqa: E402

TEST_SIZE = 4 * 1024 * 1024
PAYLOAD = (b"PanPush self test payload 0123456789abcdef\n" * (TEST_SIZE // 40 + 1))[:TEST_SIZE]
SERVER_URL = ""


class _QuietServer(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request: Any, client_address: Any) -> None:
        return


class _RangeHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: Any) -> None:
        return

    def handle(self) -> None:
        try:
            super().handle()
        except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
            pass

    def do_GET(self) -> None:  # noqa: N802
        size = len(PAYLOAD)
        start, end = 0, size - 1
        status = 200
        rng = self.headers.get("Range")
        if rng and rng.startswith("bytes="):
            a, _, b = rng[6:].partition("-")
            start = int(a)
            end = min(int(b) if b else size - 1, size - 1)
            status = 206
        body = PAYLOAD[start : end + 1]
        self.send_response(status)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(len(body)))
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        self.wfile.write(body)


def _cleanup(download_dir: Path) -> None:
    for path in download_dir.glob("selftest.bin*"):
        try:
            path.unlink()
        except OSError:
            pass


class FakeAdapter(BaseAdapter):
    name = "fake"
    label = "自检测试"

    def __init__(self, config: dict[str, Any] | None = None):
        self.config = config or {}

    def match(self, text: str) -> bool:
        return text.strip().startswith("fake://share")

    def parse(self, text: str, passcode: str = "") -> tuple[dict[str, Any], list[Entry]]:
        state = {"provider": self.name, "title": "自检测试分享", "cookie": "", "x": 1}
        entries = [
            Entry(id="selftest-file", name="selftest.bin", size=TEST_SIZE, is_dir=False, path="/selftest.bin"),
        ]
        return state, entries

    def list_dir(self, state: dict[str, Any], dir_entry: Entry | None = None) -> list[Entry]:
        return []

    def resolve(self, state: dict[str, Any], entries: list[Entry]) -> list[ResolvedFile]:
        return [
            ResolvedFile(
                entry=entries[0],
                url=SERVER_URL,
                headers={"User-Agent": "PanPushSelfTest/1.0", "X-Self-Test": "1"},
                filename=entries[0].name,
            )
        ]


def main() -> int:
    global SERVER_URL
    cfg = pan_app.load_config()
    mx_cfg = cfg.get("motrix") or {}
    download_dir = pan_app.get_download_dir(cfg)
    client = MotrixClient(
        rpc=str(mx_cfg.get("rpc") or "http://127.0.0.1:16800/jsonrpc"),
        secret=str(mx_cfg.get("secret") or ""),
        timeout=10.0,
    )
    try:
        version = (client.get_version() or {}).get("version")
    except MotrixError as exc:
        print(f"FAIL: 无法连接 Motrix RPC：{exc}")
        print("请先启动 Motrix，并确认 config.json 的 motrix.rpc / motrix.secret 正确。")
        return 1

    server = _QuietServer(("127.0.0.1", 0), _RangeHandler)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    SERVER_URL = f"http://127.0.0.1:{server.server_address[1]}/selftest.bin"
    _cleanup(download_dir)

    original_adapters = pan_app.ADAPTER_CLASSES
    pan_app.ADAPTER_CLASSES = (FakeAdapter,)
    gid = ""
    try:
        with TestClient(pan_app.app) as http:
            status = http.get("/api/status").json()
            assert status.get("ok") and status["motrix"]["connected"], status
            parsed = http.post("/api/parse", json={"url": "fake://share"}).json()
            assert parsed.get("ok"), parsed
            assert parsed["entries"][0]["name"] == "selftest.bin", parsed
            pushed = http.post(
                "/api/push",
                json={"parseId": parsed["parseId"], "fileIds": ["selftest-file"]},
            ).json()
            assert pushed.get("ok") and pushed.get("tasks"), pushed
            gid = pushed["tasks"][0]["gid"]

        deadline = time.time() + 30
        final: dict[str, Any] = {}
        while time.time() < deadline:
            final = client.tell_status(gid)
            if final.get("status") in ("complete", "error", "removed"):
                break
            time.sleep(0.1)
        assert final.get("status") == "complete", f"Motrix 任务未完成：{final.get('status')} {final.get('errorMessage')}"
        target = download_dir / "selftest.bin"
        assert target.exists() and target.stat().st_size == TEST_SIZE, "下载文件缺失或大小不符"
        target.unlink()
        print(f"PASS: 解析 → 一键推送 → Motrix 下载 全链路通过（aria2 {version}，gid={gid}，{TEST_SIZE // 1024} KiB）")
        print(f"      保存目录：{download_dir}")
        return 0
    except AssertionError as exc:
        print(f"FAIL: {exc}")
        return 1
    except MotrixError as exc:
        print(f"FAIL: Motrix RPC 错误：{exc}")
        return 1
    finally:
        pan_app.ADAPTER_CLASSES = original_adapters
        if gid:
            try:
                client.remove_download_result(gid)
            except MotrixError:
                pass
        _cleanup(download_dir)
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


if __name__ == "__main__":
    raise SystemExit(main())
