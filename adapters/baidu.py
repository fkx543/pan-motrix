"""Baidu Pan (pan.baidu.com) share-link adapter.

Flow: share/wxlist (listing + seckey/shareid/uk) -> share/tplconfig (sign/timestamp)
      -> api/sharedownload (temporary dlink).
Uses only the user's own logged-in Cookie from local config.
"""
from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urlparse

import httpx

from .base import AdapterError, BaseAdapter, Entry, ResolvedFile, parse_pwd, response_json, truthy

PAN = "https://pan.baidu.com"
UA_NETDISK = "netdisk"
UA_SIGN = "netdisk;pan.baidu.com"
UA_BROWSER = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/110.0.0.0 Safari/537.36 Edg/110.0.1587.69"
)

URL_RE = re.compile(
    r"(?:https?://)?pan\.baidu\.com/[A-Za-z0-9\-._~:/?#\[\]@!$&'()*+,;=%]+",
    re.IGNORECASE,
)

ERRNO_MESSAGES = {
    -9: "分享链接已失效或被取消",
    -6: "登录状态无效或 Cookie 已过期",
    -20: "触发了验证码/频率限制，请稍后再试",
    2: "参数错误（请检查链接和提取码）",
    113: "百度拒绝下载该分享文件，可尝试先转存到自己的网盘",
    118: "分享文件可能违规或被限制下载，可尝试先转存到自己的网盘",
    112: "下载签名已过期，请重试",
    9013: "账号或请求被百度风控限制，请稍后再试",
    9019: "需要账号安全验证，请确认 baidu.cookie 是完整登录 Cookie",
}


class BaiduAdapter(BaseAdapter):
    name = "baidu"
    label = "百度网盘"

    def __init__(self, config: dict[str, Any] | None = None):
        config = config or {}
        self.cookie = str(config.get("cookie") or "").strip()
        self.download_ua = str(config.get("download_user_agent") or "netdisk;pan.baidu.com").strip()

    def match(self, text: str) -> bool:
        return bool(URL_RE.search(text or ""))

    # ------------------------------------------------------------------ helpers
    @staticmethod
    def _client() -> httpx.Client:
        return httpx.Client(timeout=httpx.Timeout(25.0, connect=10.0), follow_redirects=True)

    @staticmethod
    def _decode_seckey(seckey: str) -> str:
        # wxlist returns a base64url-like seckey; sharedownload wants it transformed.
        return unquote(str(seckey or "").replace("-", "+").replace("~", "=").replace("_", "/"))

    @staticmethod
    def _error(errno: Any, info: str = "", action: str = "请求") -> AdapterError:
        try:
            code = int(errno)
        except (TypeError, ValueError):
            code = -1
        base = ERRNO_MESSAGES.get(code, "百度网盘返回错误")
        detail = f"：{info}" if info and info.strip().lower() != "success" else ""
        return AdapterError(f"{action}失败：{base}（errno={code}）{detail}")

    def _cookie_with_bdclnd(self, state: dict[str, Any]) -> str:
        cookie = self.cookie
        randsk = str(state.get("randsk") or "")
        if randsk and "BDCLND=" not in cookie:
            cookie = f"{cookie}; BDCLND={randsk}" if cookie else f"BDCLND={randsk}"
        return cookie

    @staticmethod
    def _extract_share(text: str) -> tuple[str, str, str]:
        m = URL_RE.search(text or "")
        raw = m.group(0) if m else (text or "").strip()
        raw = raw.rstrip(".,;:!?)]}>\"'")
        if raw and not re.match(r"https?://", raw, re.IGNORECASE):
            raw = "https://" + raw
        sm = re.search(r"/s/([0-9A-Za-z_-]+)", raw)
        if not sm:
            sm = re.search(r"[?&]surl=([0-9A-Za-z_-]+)", raw)
        if not sm:
            raise AdapterError("无法识别百度分享链接，格式应类似 https://pan.baidu.com/s/1xxxx")
        surl = sm.group(1)
        if not surl.startswith("1"):
            surl = "1" + surl
        query = parse_qs(urlparse(raw).query)
        url_pwd = (query.get("pwd") or [""])[0]
        return raw, surl, url_pwd

    # ------------------------------------------------------------- API methods
    def _wxlist_page(
        self,
        client: httpx.Client,
        state: dict[str, Any],
        dir_param: str,
        is_root: bool,
        page: int,
        cookie_header: str,
    ) -> dict[str, Any]:
        params = {"channel": "weixin", "version": "2.2.2", "clienttype": "25", "web": "1"}
        body = (
            f"shorturl={quote(state['surl'])}"
            f"&dir={quote(dir_param or '')}"
            f"&root={'1' if is_root else '0'}"
            f"&pwd={quote(state.get('pwd') or '')}"
            f"&page={page}&num=1000&order=time"
        )
        headers = {
            "User-Agent": UA_NETDISK,
            "Cookie": cookie_header,
            "Referer": "https://pan.baidu.com/disk/home",
            "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
        }
        resp = client.post(f"{PAN}/share/wxlist", params=params, content=body.encode("utf-8"), headers=headers)
        return response_json(resp, "获取百度分享列表失败")

    @staticmethod
    def _entry_from_item(item: dict[str, Any], parent_path: str = "") -> Entry | None:
        fs_id = item.get("fs_id")
        if fs_id is None:
            return None
        name = str(item.get("server_filename") or "").strip()
        raw_path = str(item.get("path") or "").strip()
        if not name:
            name = raw_path.rsplit("/", 1)[-1] if raw_path else f"file_{fs_id}"
        if not raw_path:
            raw_path = f"{parent_path.rstrip('/')}/{name}" if parent_path else f"/{name}"
        try:
            size = int(item.get("size") or 0)
        except (TypeError, ValueError):
            size = 0
        return Entry(
            id=str(fs_id),
            name=name,
            size=size,
            is_dir=truthy(item.get("isdir")),
            path=raw_path,
            raw=dict(item),
        )

    # --------------------------------------------------------------- interface
    def parse(self, text: str, passcode: str = "") -> tuple[dict[str, Any], list[Entry]]:
        if not self.cookie:
            raise AdapterError(
                "未配置百度 Cookie：请把你已登录百度网盘的 Cookie 填入 config.json 的 baidu.cookie，然后点页面上的“刷新状态”"
            )
        raw_url, surl, url_pwd = self._extract_share(text)
        pwd = (passcode or "").strip() or url_pwd or parse_pwd(text or "")
        state: dict[str, Any] = {
            "provider": self.name,
            "surl": surl,
            "pwd": pwd,
            "cookie": self.cookie,
            "title": f"百度分享 {surl}",
            "shareid": "",
            "uk": "",
            "seckey": "",
            "randsk": "",
            "raw_url": raw_url,
        }
        entries = self.list_dir(state, None)
        if not state.get("shareid") or not state.get("uk"):
            raise AdapterError("百度分享信息不完整：链接可能已失效或提取码不正确")
        if not entries:
            raise AdapterError("百度分享内容为空，或链接已失效")
        return state, entries

    def list_dir(self, state: dict[str, Any], dir_entry: Entry | None = None) -> list[Entry]:
        is_root = dir_entry is None
        dir_param = "" if is_root else str(dir_entry.raw.get("path") or dir_entry.path or "")
        parent_path = "" if is_root else dir_entry.path
        cookie_header = self.cookie if is_root else self._cookie_with_bdclnd(state)

        all_items: list[dict[str, Any]] = []
        with self._client() as client:
            for page in range(1, 21):
                j = self._wxlist_page(client, state, dir_param, is_root, page, cookie_header)
                errno = j.get("errno")
                if errno != 0:
                    info = str(j.get("show_msg") or j.get("errmsg") or "")
                    raise self._error(errno, info, action="获取百度分享文件列表")
                data = j.get("data") or {}
                if is_root and page == 1:
                    state["shareid"] = str(data.get("shareid") or "")
                    state["uk"] = str(data.get("uk") or "")
                    state["seckey"] = str(data.get("seckey") or "")
                    state["randsk"] = self._decode_seckey(state["seckey"]) if state["seckey"] else ""
                    title = str(data.get("title") or "").strip()
                    if title:
                        state["title"] = title
                batch = data.get("list") or []
                all_items.extend(x for x in batch if isinstance(x, dict))
                if not data.get("has_more") or not batch:
                    break

        entries: list[Entry] = []
        for item in all_items:
            entry = self._entry_from_item(item, parent_path)
            if entry is not None:
                entries.append(entry)
        return entries

    def _get_bdstoken(self, client: httpx.Client, state: dict[str, Any], cookie_header: str) -> str:
        resp = client.get(
            f"{PAN}/api/loginStatus",
            params={"clienttype": "0", "app_id": "250528", "web": "1", "channel": "chunlei"},
            headers={"User-Agent": UA_SIGN, "Cookie": cookie_header, "Referer": "https://pan.baidu.com/disk/home"},
        )
        j = response_json(resp, "检查百度登录状态失败")
        if j.get("errno") == -6:
            raise self._error(-6, "", action="检查百度登录状态")
        info = j.get("login_info") or {}
        return str(info.get("bdstoken") or "")

    def _get_sign(
        self,
        client: httpx.Client,
        state: dict[str, Any],
        cookie_header: str,
        bdstoken: str,
    ) -> tuple[str, str]:
        params = {
            "surl": state["surl"],
            "fields": "sign,timestamp",
            "channel": "chunlei",
            "web": "1",
            "app_id": "250528",
            "clienttype": "0",
        }
        if bdstoken:
            params["bdstoken"] = bdstoken
        resp = client.get(
            f"{PAN}/share/tplconfig",
            params=params,
            headers={"User-Agent": UA_SIGN, "Cookie": cookie_header, "Referer": "https://pan.baidu.com/"},
        )
        j = response_json(resp, "获取百度下载签名失败")
        errno = j.get("errno")
        if errno != 0:
            info = str(j.get("show_msg") or j.get("errmsg") or "")
            raise self._error(errno, info, action="获取百度下载签名")
        data = j.get("data") or {}
        sign = str(data.get("sign") or "")
        timestamp = str(data.get("timestamp") or "")
        if not sign or not timestamp:
            raise AdapterError("获取百度下载签名失败：接口没有返回 sign/timestamp")
        return sign, timestamp

    def _sharedownload(
        self,
        client: httpx.Client,
        state: dict[str, Any],
        cookie_header: str,
        fs_id: str,
        sign: str,
        timestamp: str,
        bdstoken: str,
        variant: int = 1,
    ) -> dict[str, Any]:
        if variant == 1:
            params = {
                "app_id": "250528",
                "channel": "chunlei",
                "clienttype": "12",
                "sign": sign,
                "timestamp": timestamp,
                "web": "1",
            }
        else:
            params = {
                "app_id": "250528",
                "channel": "chunlei",
                "clienttype": "0",
                "sign": sign,
                "timestamp": timestamp,
                "web": "1",
            }
            if bdstoken:
                params["bdstoken"] = bdstoken
        extra = json.dumps({"sekey": str(state.get("randsk") or "")}, separators=(",", ":"), ensure_ascii=False)
        form = {
            "encrypt": "0",
            "extra": extra,
            "fid_list": f"[{fs_id}]",
            "primaryid": state["shareid"],
            "uk": state["uk"],
            "product": "share",
            "type": "nolimit",
        }
        headers = {
            "User-Agent": UA_BROWSER,
            "Cookie": cookie_header,
            "Referer": "https://pan.baidu.com/disk/home",
            "X-Requested-With": "XMLHttpRequest",
        }
        resp = client.post(f"{PAN}/api/sharedownload", params=params, data=form, headers=headers)
        return response_json(resp, "获取百度直链失败")

    def resolve(self, state: dict[str, Any], entries: list[Entry]) -> list[ResolvedFile]:
        files = [e for e in entries if not e.is_dir]
        if not files:
            return []
        cookie_header = self._cookie_with_bdclnd(state)
        result: list[ResolvedFile] = []
        with self._client() as client:
            bdstoken = self._get_bdstoken(client, state, cookie_header)
            sign, timestamp = self._get_sign(client, state, cookie_header, bdstoken)
            for entry in files:
                action = f"获取「{entry.name}」的直链"
                j = self._sharedownload(client, state, cookie_header, entry.id, sign, timestamp, bdstoken, variant=1)
                errno = j.get("errno")
                if errno == 9019 and bdstoken:
                    j = self._sharedownload(client, state, cookie_header, entry.id, sign, timestamp, bdstoken, variant=2)
                    errno = j.get("errno")
                if errno != 0:
                    info = str(j.get("show_msg") or j.get("errmsg") or "")
                    raise self._error(errno, info, action=action)
                lst = j.get("list")
                if isinstance(lst, str):
                    raise AdapterError(
                        "百度返回了加密的下载信息：该分享无法直接取链，请先把文件转存到自己的网盘后再下载"
                    )
                if not isinstance(lst, list) or not lst or not isinstance(lst[0], dict) or not lst[0].get("dlink"):
                    raise AdapterError(f"{action}失败：百度没有返回 dlink（文件可能受限）")
                headers = {
                    "User-Agent": self.download_ua or UA_SIGN,
                    "Referer": "https://pan.baidu.com/",
                    "Cookie": cookie_header,
                }
                result.append(ResolvedFile(entry=entry, url=str(lst[0]["dlink"]), headers=headers, filename=entry.name))
        return result
