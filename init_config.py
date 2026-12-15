"""Create config.json from config.example.json and auto-fill the local Motrix RPC settings."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def find_motrix_config() -> Path | None:
    candidates = []
    appdata = os.environ.get("APPDATA")
    if appdata:
        candidates.append(Path(appdata) / "Motrix" / "system.json")
    candidates.append(Path.home() / "Library" / "Application Support" / "Motrix" / "system.json")
    candidates.append(Path.home() / ".config" / "Motrix" / "system.json")
    for path in candidates:
        if path.exists():
            return path
    return None


def main() -> int:
    target = ROOT / "config.json"
    if target.exists() and "--force" not in sys.argv:
        print(f"config.json 已存在，未修改：{target}")
        print("如需重新生成请加 --force（会覆盖 Cookie）。")
        return 0

    example = ROOT / "config.example.json"
    cfg = json.loads(example.read_text(encoding="utf-8-sig"))
    motrix_path = find_motrix_config()
    if motrix_path:
        try:
            motrix = json.loads(motrix_path.read_text(encoding="utf-8-sig"))
            port = int(motrix.get("rpc-listen-port") or 16800)
            cfg["motrix"]["rpc"] = f"http://127.0.0.1:{port}/jsonrpc"
            cfg["motrix"]["secret"] = str(motrix.get("rpc-secret") or "")
            print(f"已从 {motrix_path} 读取 Motrix RPC 端口与密钥。")
        except Exception as exc:
            print(f"读取 Motrix 配置失败（将使用默认端口/空密钥）：{exc}")
    else:
        print("未找到 Motrix system.json，请手动填写 config.json 的 motrix.rpc / motrix.secret。")

    target.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (ROOT / "downloads").mkdir(exist_ok=True)
    print(f"已生成：{target}")
    print("下一步：把百度/夸克 Cookie 填入 config.json 对应的 cookie 字段。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
