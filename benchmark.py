#!/usr/bin/env python3
"""Benchmark Motrix single-connection vs multi-connection download speed.

Two modes:
  controlled : local HTTP server throttled to N MiB/s per connection (deterministic)
  real       : real public file download for a fixed duration per connection count

All tasks are sent through the same Motrix JSON-RPC used by the website.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from motrix import MotrixClient, MotrixError  # noqa: E402

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

MIB = 1024 * 1024
ZERO_CHUNK = b"\x00" * (32 * 1024)
DEFAULT_REAL_URL = (
    "https://mirrors.tuna.tsinghua.edu.cn/ubuntu-releases/22.04/ubuntu-22.04.5-desktop-amd64.iso"
)


# --------------------------------------------------------------------- config
def load_config() -> tuple[dict[str, Any], Path]:
    path = ROOT / "config.json"
    if not path.exists():
        path = ROOT / "config.example.json"
    cfg = json.loads(path.read_text(encoding="utf-8-sig"))
    download_dir = Path(str((cfg.get("motrix") or {}).get("download_dir") or "downloads")).expanduser()
    if not download_dir.is_absolute():
        download_dir = ROOT / download_dir
    return cfg, download_dir.resolve()


def make_client(cfg: dict[str, Any]) -> MotrixClient:
    mx = cfg.get("motrix") or {}
    return MotrixClient(
        rpc=str(mx.get("rpc") or "http://127.0.0.1:16800/jsonrpc"),
        secret=str(mx.get("secret") or ""),
        timeout=20.0,
    )


def cleanup_out(bench_dir: Path, out_name: str) -> None:
    for _ in range(8):
        leftovers = [p for p in bench_dir.glob(out_name + "*") if p.is_file()]
        if not leftovers:
            return
        for path in leftovers:
            try:
                path.unlink()
            except OSError:
                pass
        time.sleep(0.15)


def cleanup_result(client: MotrixClient, gid: str) -> None:
    for _ in range(8):
        try:
            client.remove_download_result(gid)
            return
        except MotrixError:
            time.sleep(0.15)


def stop_task(client: MotrixClient, gid: str, completed: bool = False) -> None:
    if not completed:
        try:
            client.force_remove(gid)
        except MotrixError:
            pass
        time.sleep(0.3)
    cleanup_result(client, gid)


# ---------------------------------------------------- controlled test server
class ThrottleState:
    def __init__(self, rate_bytes_per_sec: float, file_size: int):
        self.rate = float(rate_bytes_per_sec)
        self.file_size = int(file_size)
        self.lock = threading.Lock()
        self.range_requests = 0
        self.active = 0
        self.max_active = 0
        self.bytes_sent = 0

    def reset(self) -> None:
        with self.lock:
            self.range_requests = 0
            self.active = 0
            self.max_active = 0
            self.bytes_sent = 0

    def snapshot(self) -> dict[str, int]:
        with self.lock:
            return {
                "range_requests": self.range_requests,
                "max_active": self.max_active,
                "bytes_sent": self.bytes_sent,
            }


class _ThrottledServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: tuple[str, int], state: ThrottleState):
        self.state = state
        super().__init__(address, _ThrottledHandler)


class _ThrottledHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: Any) -> None:  # silence request logs
        return

    def _parse_range(self, size: int):
        header = self.headers.get("Range")
        if not header:
            return None
        m = re.match(r"bytes=(\d+)-(\d*)", header.strip())
        if not m:
            return None
        start = int(m.group(1))
        end = int(m.group(2)) if m.group(2) else size - 1
        end = min(end, size - 1)
        if start >= size or start > end:
            return "invalid"
        return start, end

    def _send_headers(self, status: int, start: int, end: int, size: int) -> None:
        length = end - start + 1
        self.send_response(status)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.send_header("Connection", "close")
        self.end_headers()

    def do_HEAD(self) -> None:  # noqa: N802
        state: ThrottleState = self.server.state  # type: ignore[attr-defined]
        rng = self._parse_range(state.file_size)
        if rng == "invalid":
            self.send_response(416)
            self.send_header("Content-Range", f"bytes */{state.file_size}")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if rng is None:
            self._send_headers(200, 0, state.file_size - 1, state.file_size)
        else:
            self._send_headers(206, rng[0], rng[1], state.file_size)
        self.close_connection = True

    def do_GET(self) -> None:  # noqa: N802
        state: ThrottleState = self.server.state  # type: ignore[attr-defined]
        rng = self._parse_range(state.file_size)
        if rng == "invalid":
            self.send_response(416)
            self.send_header("Content-Range", f"bytes */{state.file_size}")
            self.send_header("Content-Length", "0")
            self.end_headers()
            self.close_connection = True
            return
        if rng is None:
            status, (start, end) = 200, (0, state.file_size - 1)
        else:
            status, (start, end) = 206, rng
        length = end - start + 1
        self._send_headers(status, start, end, state.file_size)
        self.close_connection = True

        with state.lock:
            state.range_requests += 1
            state.active += 1
            state.max_active = max(state.max_active, state.active)
        sent = 0
        started = time.perf_counter()
        try:
            while sent < length:
                chunk = min(len(ZERO_CHUNK), length - sent)
                self.wfile.write(ZERO_CHUNK[:chunk])
                sent += chunk
                with state.lock:
                    state.bytes_sent += chunk
                delay = sent / state.rate - (time.perf_counter() - started)
                if delay > 0:
                    time.sleep(delay)
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError, OSError):
            pass
        finally:
            with state.lock:
                state.active -= 1


def run_controlled(
    client: MotrixClient,
    bench_dir: Path,
    size_mib: float,
    rate_mib: float,
    connections_list: list[int],
    poll_interval: float = 0.03,
    timeout: float = 120.0,
) -> dict[str, Any]:
    bench_dir.mkdir(parents=True, exist_ok=True)
    size_bytes = int(size_mib * MIB)
    state = ThrottleState(rate_mib * MIB, size_bytes)
    server = _ThrottledServer(("127.0.0.1", 0), state)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    port = server.server_address[1]
    url = f"http://127.0.0.1:{port}/bench.bin"
    rows: list[dict[str, Any]] = []
    try:
        for conns in connections_list:
            out_name = f"controlled_{conns}conn.bin"
            cleanup_out(bench_dir, out_name)
            state.reset()
            options = {
                "dir": str(bench_dir),
                "out": out_name,
                "split": str(conns),
                "max-connection-per-server": str(conns),
                "min-split-size": "1M",
                "continue": "false",
                "allow-overwrite": "true",
                "auto-file-renaming": "false",
                "file-allocation": "none",
                "max-tries": "1",
                "timeout": "15",
                "connect-timeout": "5",
                "pause": "false",
            }
            started = time.perf_counter()
            gid = client.add_uri(url, options)
            last: dict[str, Any] = {}
            finished = False
            try:
                while True:
                    last = client.tell_status(gid)
                    if last.get("status") in ("complete", "error", "removed"):
                        elapsed = time.perf_counter() - started
                        finished = last.get("status") == "complete"
                        break
                    if time.perf_counter() - started > timeout:
                        raise TimeoutError(f"受控测速超时（{conns} 连接）")
                    time.sleep(poll_interval)
                snap = state.snapshot()
                if not finished:
                    raise RuntimeError(f"Motrix 任务未完成：{last.get('status')} {last.get('errorMessage')}")
                path = bench_dir / out_name
                actual_size = path.stat().st_size if path.exists() else 0
                if actual_size != size_bytes:
                    raise RuntimeError(f"文件大小不符：{actual_size} != {size_bytes}")
                speed = (size_bytes / MIB) / elapsed
                rows.append(
                    {
                        "connections": conns,
                        "size_mib": size_mib,
                        "seconds": round(elapsed, 3),
                        "downloaded_mib": round(size_bytes / MIB, 2),
                        "speed_mib_s": round(speed, 2),
                        "server_range_requests": snap["range_requests"],
                        "server_max_active_connections": snap["max_active"],
                        "aria2_reported_connections": last.get("connections"),
                        "status": "complete",
                    }
                )
                print(
                    f"[controlled] {conns:>2} 连接: {elapsed:6.2f}s  "
                    f"{speed:6.2f} MiB/s  (server max active={snap['max_active']})"
                )
            finally:
                stop_task(client, gid, completed=finished)
                cleanup_out(bench_dir, out_name)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
        try:
            bench_dir.rmdir()
        except OSError:
            pass

    baseline = rows[0]["speed_mib_s"] if rows else 0.0
    for row in rows:
        row["speedup_vs_1"] = round(row["speed_mib_s"] / baseline, 2) if baseline else None
        row["theoretical_max_speedup"] = round(row["connections"] / rows[0]["connections"], 2) if rows else None
    return {
        "mode": "controlled",
        "description": "本地限速服务器：每条连接限速固定值，文件由 Motrix RPC 真实下载完成",
        "per_connection_limit_mib_s": rate_mib,
        "file_size_mib": size_mib,
        "rows": rows,
    }


# ------------------------------------------------------------- real network
def probe_range(url: str) -> tuple[bool, str, int | None]:
    try:
        with httpx.Client(timeout=httpx.Timeout(15.0, connect=8.0), follow_redirects=True) as client:
            with client.stream("GET", url, headers={"Range": "bytes=0-1023"}) as resp:
                next(resp.iter_bytes(1024), b"")
                content_range = resp.headers.get("content-range") or ""
                m = re.search(r"/(\d+)$", content_range)
                total = int(m.group(1)) if m else None
                if resp.status_code != 206 or not content_range:
                    return False, f"HTTP {resp.status_code}，服务器不支持 Range 分段请求", total
                return True, f"HTTP 206（{content_range}）", total
    except Exception as exc:  # noqa: BLE001
        return False, f"{type(exc).__name__}: {exc}", None


def run_real(
    client: MotrixClient,
    bench_dir: Path,
    url: str,
    duration: float,
    connections_list: list[int],
    poll_interval: float = 0.05,
) -> dict[str, Any]:
    bench_dir.mkdir(parents=True, exist_ok=True)
    ok, probe_msg, total_size = probe_range(url)
    print(f"[real] {url}\n       探测：{probe_msg}")
    result: dict[str, Any] = {
        "mode": "real",
        "url": url,
        "probe": probe_msg,
        "total_size_bytes": total_size,
        "duration_target_s": duration,
        "rows": [],
    }
    if not ok:
        result["skipped"] = "URL 不支持 Range 或无法访问，已跳过"
        return result

    rows: list[dict[str, Any]] = []
    try:
        for conns in connections_list:
            out_name = f"real_{conns}conn.bin"
            cleanup_out(bench_dir, out_name)
            options = {
                "dir": str(bench_dir),
                "out": out_name,
                "split": str(conns),
                "max-connection-per-server": str(conns),
                "min-split-size": "1M",
                "continue": "false",
                "allow-overwrite": "true",
                "auto-file-renaming": "false",
                "file-allocation": "none",
                "max-tries": "1",
                "timeout": "20",
                "connect-timeout": "10",
                "pause": "false",
                "header": ["User-Agent: aria2/1.36.0"],
            }
            started = time.perf_counter()
            gid = client.add_uri(url, options)
            completed_early = False
            final: dict[str, Any] = {}
            try:
                while True:
                    final = client.tell_status(gid)
                    status = final.get("status")
                    now = time.perf_counter()
                    if status == "complete":
                        completed_early = True
                        break
                    if status in ("error", "removed"):
                        raise RuntimeError(f"Motrix 任务结束：{status} {final.get('errorMessage')}")
                    if now - started >= duration:
                        break
                    time.sleep(poll_interval)
                elapsed = time.perf_counter() - started
                if completed_early:
                    final = client.tell_status(gid)
                    completed = int(final.get("completedLength") or final.get("totalLength") or 0)
                else:
                    final = client.tell_status(gid)
                    completed = int(final.get("completedLength") or 0)
                speed = (completed / MIB) / elapsed if elapsed > 0 else 0.0
                rows.append(
                    {
                        "connections": conns,
                        "elapsed_s": round(elapsed, 2),
                        "downloaded_mib": round(completed / MIB, 1),
                        "speed_mib_s": round(speed, 2),
                        "completed_early": completed_early,
                        "status": final.get("status"),
                        "aria2_reported_connections": final.get("connections"),
                    }
                )
                print(
                    f"[real]     {conns:>2} 连接: {elapsed:6.2f}s  "
                    f"下载 {completed / MIB:7.1f} MiB  {speed:6.2f} MiB/s"
                    + ("  (提前完成)" if completed_early else "")
                )
            except Exception as exc:  # noqa: BLE001
                elapsed = time.perf_counter() - started
                rows.append(
                    {
                        "connections": conns,
                        "elapsed_s": round(elapsed, 2),
                        "downloaded_mib": round(int(final.get("completedLength") or 0) / MIB, 1),
                        "speed_mib_s": 0.0,
                        "completed_early": False,
                        "status": "error",
                        "error": str(exc),
                    }
                )
                print(f"[real]     {conns:>2} 连接: 失败 - {exc}")
            finally:
                stop_task(client, gid, completed=completed_early)
                cleanup_out(bench_dir, out_name)
    finally:
        try:
            bench_dir.rmdir()
        except OSError:
            pass

    baseline = rows[0]["speed_mib_s"] if rows and rows[0]["speed_mib_s"] else 0.0
    for row in rows:
        row["speedup_vs_1"] = round(row["speed_mib_s"] / baseline, 2) if baseline else None
    result["rows"] = rows
    return result


# -------------------------------------------------------------------- report
def to_markdown(results: dict[str, Any]) -> str:
    lines = ["# Motrix 下载速度测试结果", ""]
    lines.append(f"- 生成时间：{results.get('generated_at')}")
    lines.append(f"- Motrix / aria2 版本：{results.get('motrix_version')}")
    lines.append(f"- RPC：{results.get('rpc')}")
    lines.append(f"- 下载目录：{results.get('download_dir')}")
    lines.append("")

    controlled = results.get("controlled")
    if controlled:
        lines += [
            "## 受控限速测试（模拟单连接被限速的网盘）",
            "",
            f"- 文件大小：{controlled['file_size_mib']} MiB",
            f"- 单连接限速：{controlled['per_connection_limit_mib_s']} MiB/s",
            "- 说明：本地 HTTP 服务器按连接限速，下载任务真实走 Motrix JSON-RPC 直到完成。",
            "",
            "| 连接数 | 耗时 (s) | 平均速度 (MiB/s) | 相对单线程提升 | 理论上限 | 服务端并发连接 |",
            "|---:|---:|---:|---:|---:|---:|",
        ]
        for row in controlled["rows"]:
            speedup = f"{row['speedup_vs_1']}x" if row.get("speedup_vs_1") is not None else "—"
            theoretical = (
                f"{row['theoretical_max_speedup']}x" if row.get("theoretical_max_speedup") is not None else "—"
            )
            lines.append(
                f"| {row['connections']} | {row['seconds']} | {row['speed_mib_s']} | "
                f"{speedup} | {theoretical} | {row.get('server_max_active_connections')} |"
            )
        lines.append("")

    for real in results.get("real", []) or []:
        lines += [
            f"## 真实网络测试：{real['url']}",
            "",
            f"- Range 探测：{real.get('probe')}",
            f"- 每组时长上限：{real.get('duration_target_s')} s（未下完到时停止并清理临时文件）",
            "",
        ]
        if real.get("skipped"):
            lines += [f"> 跳过：{real['skipped']}", ""]
            continue
        lines += [
            "| 连接数 | 实际耗时 (s) | 下载量 (MiB) | 平均速度 (MiB/s) | 相对单线程提升 | 备注 |",
            "|---:|---:|---:|---:|---:|---|",
        ]
        for row in real["rows"]:
            note = "提前下完" if row.get("completed_early") else ("失败：" + row.get("error", "") if row.get("status") == "error" else "到时停止")
            speedup = f"{row['speedup_vs_1']}x" if row.get("speedup_vs_1") is not None else "—"
            lines.append(
                f"| {row['connections']} | {row['elapsed_s']} | {row['downloaded_mib']} | "
                f"{row['speed_mib_s']} | {speedup} | {note} |"
            )
        lines.append("")
    return "\n".join(lines) + "\n"


def save_results(results: dict[str, Any], output: str = "") -> Path:
    results_dir = ROOT / "results"
    results_dir.mkdir(exist_ok=True)
    payload = json.dumps(results, ensure_ascii=False, indent=2) + "\n"
    markdown = to_markdown(results)
    if output:
        path = Path(output)
    else:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        path = results_dir / f"benchmark-{stamp}.json"
    path.write_text(payload, encoding="utf-8")
    (results_dir / "latest.json").write_text(payload, encoding="utf-8")
    (results_dir / "latest.md").write_text(markdown, encoding="utf-8")
    return path


def parse_conns(raw: str) -> list[int]:
    values = []
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        value = int(part)
        if 1 <= value <= 16 and value not in values:
            values.append(value)
    if not values:
        raise ValueError("连接数列表为空（允许 1-16）")
    return values


def main() -> int:
    parser = argparse.ArgumentParser(description="测试 Motrix 单连接与多连接下载速度")
    parser.add_argument("--mode", choices=["all", "controlled", "real"], default="all")
    parser.add_argument("--conns", default="1,4,8,16", help="受控测试连接数，如 1,4,8,16")
    parser.add_argument("--real-conns", default="1,4,16", help="真实网络测试连接数")
    parser.add_argument("--controlled-size-mib", type=float, default=20.0)
    parser.add_argument("--controlled-rate-mib", type=float, default=1.5, help="受控测试单连接限速 MiB/s")
    parser.add_argument("--duration", type=float, default=8.0, help="真实网络测试每个连接数的时长（秒）")
    parser.add_argument("--real-url", action="append", default=[], help="真实测试 URL，可重复指定")
    parser.add_argument("--output", default="", help="结果 JSON 输出路径（默认 results/benchmark-时间.json）")
    args = parser.parse_args()

    cfg, download_dir = load_config()
    client = make_client(cfg)
    try:
        version_info = client.get_version() or {}
    except MotrixError as exc:
        print(f"无法连接 Motrix RPC：{exc}", file=sys.stderr)
        return 1

    bench_dir = download_dir / "_benchmark"
    results: dict[str, Any] = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "motrix_version": version_info.get("version"),
        "rpc": client.rpc,
        "download_dir": str(download_dir),
    }
    try:
        if args.mode in ("all", "controlled"):
            results["controlled"] = run_controlled(
                client,
                bench_dir,
                size_mib=args.controlled_size_mib,
                rate_mib=args.controlled_rate_mib,
                connections_list=parse_conns(args.conns),
            )
        if args.mode in ("all", "real"):
            urls = args.real_url or [DEFAULT_REAL_URL]
            results["real"] = [
                run_real(client, bench_dir, url, args.duration, parse_conns(args.real_conns))
                for url in urls
            ]
    except Exception as exc:  # noqa: BLE001
        print(f"测试失败：{type(exc).__name__}: {exc}", file=sys.stderr)
        return 1

    path = save_results(results, args.output)
    markdown = to_markdown(results)
    print("\n" + markdown)
    print(f"结果已保存：{path}")
    print(f"Markdown 报告：{ROOT / 'results' / 'latest.md'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
