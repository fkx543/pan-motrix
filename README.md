# PanPush — 百度 / 夸克分享链接解析并一键推送 Motrix

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Release](https://img.shields.io/github/v/release/fkx543/pan-motrix?style=flat-square)](https://github.com/fkx543/pan-motrix/releases)
[![CI](https://github.com/fkx543/pan-motrix/actions/workflows/ci.yml/badge.svg)](https://github.com/fkx543/pan-motrix/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB?style=flat-square&logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-009688?style=flat-square&logo=fastapi&logoColor=white)
![Motrix](https://img.shields.io/badge/Motrix-aria2-FF6A00?style=flat-square)

自用本地小站：粘贴百度网盘或夸克网盘分享链接（整段分享文案也可以）→ 解析文件列表 → 勾选文件 → 一键推送 Motrix 多线程下载。

- 只监听 `127.0.0.1`，Cookie、Motrix RPC 密钥只保存在本机 `config.json`。
- 仅支持自己的账号登录态，不包含账号池等方式；请勿用于对外提供公共服务。
- 百度/夸克使用的是网页端非官方接口，可能随网盘改版失效；报错会直接显示在页面里。

## 功能

- 自动识别百度网盘（`pan.baidu.com/s/...`）和夸克网盘（`pan.quark.cn/s/...`）分享链接，自动从整段文案中提取提取码
- 目录浏览（进入子文件夹）、跨目录多选、全选本目录文件、显示已选总大小
- 点击“推送到 Motrix”时才实时解析直链，避免提前解析导致直链过期
- 通过 Motrix 内置 aria2 的 JSON-RPC 下发任务，并把直链所需的 `User-Agent` / `Referer` / `Cookie` 请求头一并传给 Motrix
- 状态面板：Motrix 连通性与版本、下载保存目录、百度/夸克 Cookie 配置状态
- 附带全链路自检脚本、受控限速测速和真实网络测速脚本

## 目录结构

```
pan-motrix/
├─ app.py                # FastAPI 入口 + 静态页面服务 + 会话/推送逻辑
├─ motrix.py             # aria2/Motrix JSON-RPC 客户端与任务参数构建
├─ adapters/
│  ├─ base.py            # Entry / ResolvedFile / 公共工具
│  ├─ quark.py           # 夸克网盘 Adapter
│  └─ baidu.py           # 百度网盘 Adapter
├─ static/
│  ├─ index.html
│  ├─ style.css
│  └─ app.js
├─ config.example.json   # 配置模板
├─ config.json           # 本机配置（含 Cookie/RPC 密钥，已被 .gitignore 忽略）
├─ init_config.py        # 生成 config.json，并自动读取本机 Motrix RPC 端口/密钥
├─ selftest.py           # 不依赖网盘 Cookie 的全链路自检
├─ benchmark.py          # Motrix 单线程 vs 多线程测速
├─ downloads/            # 站点默认下载保存目录（可在配置里改）
├─ results/              # 测速结果（benchmark-all.json / latest.json / latest.md）
├─ BENCHMARK.md          # 测速汇总报告
├─ requirements.txt
└─ .venv/                # 已创建好的 Python 虚拟环境
```

## 快速开始

前提：Windows + Python 3.11 及以上（这里用 Python 3.13.9 验证）、已安装并启动 Motrix（Motrix 1.8.19，aria2 1.36.0）。

```powershell
cd pan-motrix

# 当前目录已经创建好 .venv 和 config.json；如需从零重建：
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe init_config.py

# 1) 编辑 config.json，填入百度 / 夸克 Cookie
notepad config.json

# 2) 启动服务（启动前确认 Motrix 已打开）
.\.venv\Scripts\python.exe app.py
```

然后浏览器打开：<http://127.0.0.1:8787>

> `init_config.py` 会自动读取 `%APPDATA%\Motrix\system.json` 里的 RPC 端口和密钥填入 `config.json`。如果 Motrix 里设置了 RPC 密钥或改了端口，重新运行 `init_config.py --force` 即可（会覆盖 Cookie，请先备份），也可以手动编辑。
>

## 配置 Cookie

只使用你自己的账号：

1. 浏览器登录自己的百度网盘 / 夸克网盘。
2. 按 F12 → Network（网络）→ 刷新页面 → 选 `pan.baidu.com` 或 `pan.quark.cn` 域下的任意请求 → 复制 Request Headers 里的整段 `Cookie`。
3. 填入 `config.json`：

```json
{
  "motrix": {
    "rpc": "http://127.0.0.1:16800/jsonrpc",
    "secret": "",
    "download_dir": "downloads",
    "connections": 8,
    "min_split_size": "1M"
  },
  "baidu": {
    "cookie": "BDUSS=...; STOKEN=...; 其他字段保持原样",
    "download_user_agent": "netdisk;pan.baidu.com"
  },
  "quark": {
    "cookie": "你的夸克完整 Cookie"
  }
}
```

保存后不需要重启后端（后端每次请求都会重新读取 `config.json`），在页面点“刷新状态”即可看到 Cookie 已配置。

- `config.json` 已加入 `.gitignore`，不要发给别人或提交到仓库。
- 两个 Cookie 缺一个只会影响对应网盘，状态卡片会分别显示。

## 配置项说明

| 配置项 | 说明 |
|---|---|
| `server.host` / `server.port` | 本地服务监听地址，默认 `127.0.0.1:8787`；**不要改成对外网开放** |
| `motrix.rpc` | Motrix/aria2 JSON-RPC 地址，默认 `http://127.0.0.1:16800/jsonrpc` |
| `motrix.secret` | Motrix 设置 → 高级 → RPC 密钥；没设置就留空 |
| `motrix.download_dir` | 下载保存目录；相对路径相对于项目目录，默认 `downloads` |
| `motrix.connections` | 每个任务的连接数，默认 `8`（建议 4~8；确认源站支持且不限流时可用 16） |
| `motrix.min_split_size` | aria2 `min-split-size`，默认 `1M` |
| `baidu.cookie` | 百度网盘登录 Cookie（至少需要 BDUSS、STOKEN 等完整字段） |
| `baidu.download_user_agent` | 下载百度直链时携带的 UA；若直链 403 可尝试改为 `pan.baidu.com` 或 `netdisk` |
| `quark.cookie` | 夸克网盘完整登录 Cookie |

## 使用方法

1. 打开页面，确认顶部状态卡片：“Motrix 已连接”、下载目录正确、对应网盘 Cookie 已配置。
2. 在输入框粘贴分享链接或整段分享文案（例如 `链接：https://pan.baidu.com/s/1xxxx 提取码：abcd`），链接里没有提取码时可手动填写；按 `Ctrl+Enter` 或点“解析链接”。
3. 在结果列表里点击文件夹“打开”进入子目录；勾选要下载的文件（可跨目录多选，工具栏显示已选数量和大小）。
4. 点“推送到 Motrix”。站点此时才实时获取直链，并把任务提交到 Motrix，任务会出现在 Motrix 列表并保存到 `downloads/`（或你配置的目录）。下方会显示每个任务的 gid 或失败原因。
5. 推送到 Motrix 的任务默认以多线程下载；保存文件名会把分享内相对路径中的 `/` 替换为 `__`（避免子目录问题）。

## 已知限制与排查

- **非官方接口**：百度、夸克使用的是网页端接口，不是付费开放平台接口；可能随改版、风控调整失效。页面会显示网盘返回的错误码/信息。
- **夸克 `23018`**：下载大小/登录态限制。先确认 `quark.cookie` 是完整已登录 Cookie，且不是游客态；仍报错说明受到夸克账号/大小限制，本项目没有做绕过。
- **百度返回加密的下载信息 / errno 113 / 118**：该分享无法直接取链，需要先把文件转存到你自己的百度网盘再下载（本项目暂未实现自动临时转存兜底；可以先在官方网页转存，再用本项目解析你自己生成的分享，或直接下自己网盘中的文件）。
- **百度直链 403**：不同时期/文件对 UA 的校验可能不同。把 `baidu.download_user_agent` 依次尝试改为 `pan.baidu.com`、`netdisk`；同时确认 `Referer` 已由本项目自动携带（`https://pan.baidu.com/`）。
- **解析会话 30 分钟过期**：长时间没操作后推送会提示会话过期，重新解析一次即可。
- **直链短时有效**：本项目只在点击推送的瞬间解析直链并立刻提交给 Motrix；如果 Motrix 开始后仍然 403/失效，通常是上游限制或请求头问题。
- **账号级限速**：非会员账号的账号级限速无法靠多线程突破；Motrix 多线程主要改善“单连接限速 / 跨境链路慢”的情况，详见 `BENCHMARK.md`。会员状态下能否跑满还取决于账号、资源、时段。
- **只推文件**：文件夹请点进去选里面的文件；不支持把文件夹作为单个任务（aria2 本身也是按文件下载）。
- **安全**：站点没有登录鉴权但只监听 127.0.0.1；不要把端口暴露到局域网/公网，也不要把 `config.json` 发给别人。本工具仅供自用，请遵守各网盘服务条款。

## 全链路自检

不需要真实网盘 Cookie，用内置的假 Adapter + 本地临时 HTTP 文件验证“解析 → 一键推送 → Motrix 下载”是否打通：

```powershell
.\.venv\Scripts\python.exe selftest.py
```

通过时会输出 `PASS: 解析 → 一键推送 → Motrix 下载 全链路通过`。本次已通过（aria2 1.36.0）。

## 测速结果摘要

完整报告见 [`BENCHMARK.md`](BENCHMARK.md)，原始数据见 `results/benchmark-all.json`。

| 测试场景 | 单线程 | 多线程 | 提升 |
|---|---:|---:|---:|
| 受控单连接限速 1.5 MiB/s（8 连接） | 1.45 MiB/s | 7.68 MiB/s | 5.30x |
| 受控单连接限速 1.5 MiB/s（16 连接） | 1.45 MiB/s | 11.08 MiB/s | 7.64x |
| 真实网络 · OVH 海外源（4 连接） | 1.42 MiB/s | 4.06 MiB/s | 2.86x（16 连接触发 429） |
| 真实网络 · Hetzner 德国源（4 连接） | 0.44 MiB/s | 2.14 MiB/s | 4.86x（16 连接为 3.61x） |
| 真实网络 · 清华 TUNA 镜像（4/16 连接） | 11.80 MiB/s | 10.87 / 10.15 MiB/s | 0.92x / 0.86x（带宽已跑满，无提升） |

结论：多线程提速取决于源站是否限制单连接以及线路是否成为瓶颈；本项目实测受限海外源 4 连接提升约 2.9x~4.9x。连接数不是越多越好，默认推荐 8，遇到 429/403 或速度下降就调到 4。

## 测速命令

```powershell
# 受控限速测试（1/4/8/16 连接，约 22 秒）
.\.venv\Scripts\python.exe benchmark.py --mode controlled

# 真实网络测试（每组默认 8 秒，到时停止并清理临时文件）
.\.venv\Scripts\python.exe benchmark.py --mode real `
  --real-url "https://proof.ovh.net/files/100Mb.dat" `
  --real-conns 1,4,16 --duration 8

# 全部测试
.\.venv\Scripts\python.exe benchmark.py --mode all --duration 8
```

测速任务通过 Motrix RPC 真实下载，结束后会移除任务并清理 `downloads/_benchmark/` 临时文件。