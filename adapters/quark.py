"""Quark Pan (pan.quark.cn) share-link adapter.

Flow: token -> detail (directory listing) -> file/download (temporary direct URL).
Only uses the user's own logged-in Cookie from local config; no account pool.
"""
from __future__ import annotations

import re
import time
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx

from .base import AdapterError, BaseAdapter, Entry, ResolvedFile, parse_pwd, response_json, truthy

API_BASE = "https://drive-pc.quark.cn/1/clouddrive"
PAN_ORIGIN = "https://pan.quark.cn"

UA_WEB = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/150.0.0.0 Safari/537.36"
)
UA_CLIENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "quark-cloud-drive/3.20.0 Chrome/112.0.5615.165 "
    "Electron/24.1.3.8 Safari/537.36 Channel/pckk_other_ch"
)

URL_RE = re.compile(
    r"(?:https?://)?(?:pan|drive)\.quark\.cn/s/[A-Za-z0-9\-._~:/?#\[\]@!$&'()*+,;=%]+",
    re.IGNORECASE,
)

STATUS_MESSAGES = {
    41008: "分享链接已失效或不存在",
    41010: "提取码错误",
    41011: "分享链接已失效",
    23018: "账号下载大小/登录状态受限（23018）：请确认 Cookie 是已登录账号的完整 Cookie",
}


class QuarkAdapter(BaseAdapter):
    name = "quark"
    label = "夸克网盘"

    def __init__(self, config: dict[str, Any] | None = None):
        config = config or {}
        self.cookie = str(config.get("cookie") or "").strip()

    def match(self, text: str) -> bool:
        return bool(URL_RE.search(text or ""))

    # ------------------------------------------------------------------ helpers
    def _api_headers(self, ua: str, pwd_id: str | None = None) -> dict[str, str]:
        return {
            "User-Agent": ua,
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "zh-CN,zh;q=0.9",
            "Origin": PAN_ORIGIN,
            "Referer": f"{PAN_ORIGIN}/s/{pwd_id}" if pwd_id else f"{PAN_ORIGIN}/",
            "Cookie": self.cookie,
        }

    def _download_headers(self) -> dict[str, str]:
        return {
            "User-Agent": UA_CLIENT,
            "Cookie": self.cookie,
            "Referer": f"{PAN_ORIGIN}/",
            "Origin": PAN_ORIGIN,
        }

    @staticmethod
    def _params() -> dict[str, str]:
        return {
            "pr": "ucpro",
            "fr": "pc",
            "uc_param_str": "",
            "__dt": "1000",
            "__t": str(int(time.time() * 1000)),
        }

    @staticmethod
    def _client() -> httpx.Client:
        return httpx.Client(timeout=httpx.Timeout(25.0, connect=10.0), follow_redirects=True)

    @staticmethod
    def _extract_title(data: dict[str, Any]) -> str:
        for source in (data, data.get("share") if isinstance(data.get("share"), dict) else {}):
            for key in ("title", "share_title", "shareTitle"):
                value = source.get(key)
                if isinstance(value, str) and value.strip():
                    return value.strip()
        return ""

    @staticmethod
    def _error_message(j: dict[str, Any]) -> str:
        code = j.get("code")
        message = j.get("message") or ""
        if code in STATUS_MESSAGES:
            base = STATUS_MESSAGES[code]
            return f"{base}：{message}" if message and message not in base else base
        if message:
            return f"{message}（code={code}, status={j.get('status')}）"
        return "夸克接口返回异常"

    @staticmethod
    def _chunks(items: list[Any], size: int) -> list[list[Any]]:
        return [items[i : i + size] for i in range(0, len(items), size)]

    # --------------------------------------------------------------- interface
    def parse(self, text: str, passcode: str = "") -> tuple[dict[str, Any], list[Entry]]:
        if not self.cookie:
            raise AdapterError(
                "未配置夸克 Cookie：请把你已登录夸克网盘的 Cookie 填入 config.json 的 quark.cookie，然后点页面上的“刷新状态”"
            )

        m = URL_RE.search(text or "")
        raw = m.group(0) if m else (text or "").strip()
        raw = raw.rstrip(".,;:!?)]}>\"'")
        if not re.match(r"https?://", raw, re.IGNORECASE):
            raw = "https://" + raw
        parsed = urlparse(raw)
        pm = re.search(r"/s/([^/?#\s]+)", parsed.path)
        if not pm:
            raise AdapterError("无法识别夸克分享链接，格式应类似 https://pan.quark.cn/s/xxxx")
        pwd_id = pm.group(1)

        query = parse_qs(parsed.query)
        password = (
            (passcode or "").strip()
            or (query.get("pwd") or query.get("passcode") or [""])[0]
            or parse_pwd(text or "")
            or ""
        ).strip()

        token_data: dict[str, Any] = {}
        with self._client() as client:
            resp = client.post(
                f"{API_BASE}/share/sharepage/token",
                params=self._params(),
                json={"pwd_id": pwd_id, "passcode": password},
                headers=self._api_headers(UA_WEB, pwd_id),
            )
            j = response_json(resp, "获取夸克分享令牌失败")
            if j.get("status") != 200 or not j.get("data"):
                raise AdapterError(f"夸克分享解析失败：{self._error_message(j)}")
            token_data = j.get("data") or {}
            stoken = token_data.get("stoken")
            if isinstance(stoken, dict):
                stoken = stoken.get("token", "")
            if not stoken:
                raise AdapterError("夸克接口没有返回 stoken，分享可能已失效")
            title = self._extract_title(token_data) or f"夸克分享 {pwd_id}"

        state: dict[str, Any] = {
            "provider": self.name,
            "pwd_id": pwd_id,
            "stoken": str(stoken),
            "password": password,
            "cookie": self.cookie,
            "title": title,
        }
        entries = self.list_dir(state, None)
        if not entries:
            raise AdapterError("夸克分享内容为空，或链接已失效")
        return state, entries

    def list_dir(self, state: dict[str, Any], dir_entry: Entry | None = None) -> list[Entry]:
        pwd_id = state["pwd_id"]
        stoken = state["stoken"]
        pdir_fid = str(dir_entry.raw.get("fid")) if dir_entry else "0"
        base_path = dir_entry.path if dir_entry else ""

        raw_items: list[dict[str, Any]] = []
        total: int | None = None
        page = 1
        with self._client() as client:
            while page <= 50:
                params = {
                    **self._params(),
                    "pwd_id": pwd_id,
                    "stoken": stoken,
                    "pdir_fid": pdir_fid,
                    "force": "0",
                    "_page": str(page),
                    "_size": "50",
                    "_sort": "file_type:asc,updated_at:desc",
                    "_fetch_total": "1",
                    "_fetch_share": "1",
                }
                resp = client.get(
                    f"{API_BASE}/share/sharepage/detail",
                    params=params,
                    headers=self._api_headers(UA_WEB, pwd_id),
                )
                j = response_json(resp, "读取夸克分享目录失败")
                if j.get("status") != 200 or not j.get("data"):
                    raise AdapterError(f"读取夸克分享目录失败：{self._error_message(j)}")
                data = j["data"] or {}
                if dir_entry is None:
                    title = self._extract_title(data)
                    if title:
                        state["title"] = title
                batch = data.get("list") or []
                raw_items.extend(x for x in batch if isinstance(x, dict))
                meta = j.get("metadata") or {}
                try:
                    total = int(meta.get("_total") or len(raw_items))
                    count = int(meta.get("_count") or len(batch))
                    page_size = int(meta.get("_size") or 50)
                except (TypeError, ValueError):
                    total, count, page_size = len(raw_items), len(batch), 50
                if not batch or len(raw_items) >= total or count < page_size:
                    break
                page += 1

        entries: list[Entry] = []
        for item in raw_items:
            fid = str(item.get("fid") or "")
            if not fid:
                continue
            name = str(item.get("file_name") or "未命名")
            is_dir = truthy(item.get("dir"))
            try:
                size = int(item.get("size") or 0)
            except (TypeError, ValueError):
                size = 0
            path = f"{base_path}/{name}" if base_path else f"/{name}"
            entries.append(Entry(id=fid, name=name, size=size, is_dir=is_dir, path=path, raw=item))
        return entries

    def resolve(self, state: dict[str, Any], entries: list[Entry]) -> list[ResolvedFile]:
        files = [e for e in entries if not e.is_dir]
        if not files:
            return []
        pwd_id = state["pwd_id"]
        stoken = state["stoken"]
        api_headers = self._api_headers(UA_CLIENT, pwd_id)
        dl_headers = self._download_headers()

        resolved: list[ResolvedFile] = []
        with self._client() as client:
            for chunk in self._chunks(files, 50):
                payload = {
                    "fids": [e.id for e in chunk],
                    "fids_token": [str(e.raw.get("share_fid_token") or "") for e in chunk],
                    "pwd_id": pwd_id,
                    "stoken": stoken,
                }
                resp = client.post(
                    f"{API_BASE}/file/download",
                    params={"entry": "ft", "fr": "pc", "pr": "ucpro"},
                    json=payload,
                    headers=api_headers,
                )
                j = response_json(resp, "获取夸克下载地址失败")
                code = j.get("code")
                if code == 23018:
                    raise AdapterError(f"获取夸克下载地址失败：{self._error_message(j)}")
                if j.get("status") != 200 and code not in (0, None):
                    raise AdapterError(f"获取夸克下载地址失败：{self._error_message(j)}")

                data = j.get("data") or []
                if isinstance(data, dict):
                    data = data.get("list") or data.get("data") or []
                if not isinstance(data, list):
                    data = []
                items = [x for x in data if isinstance(x, dict)]
                by_fid = {str(x.get("fid")): x for x in items if x.get("fid") is not None}

                for index, entry in enumerate(chunk):
                    info = by_fid.get(entry.id)
                    if info is None and len(items) == len(chunk):
                        info = items[index]
                    if not info:
                        raise AdapterError(f"夸克没有返回「{entry.name}」的下载地址")
                    url = info.get("download_url")
                    if not url:
                        raise AdapterError(f"夸克没有返回「{entry.name}」的下载直链（可能文件受限制）")
                    resolved.append(ResolvedFile(entry=entry, url=str(url), headers=dict(dl_headers), filename=entry.name))
        return resolved
