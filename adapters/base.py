"""Common data structures and helpers for pan share-link adapters."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any


class AdapterError(RuntimeError):
    """An error that is safe and useful to show to the user."""


@dataclass
class Entry:
    id: str
    name: str
    size: int = 0
    is_dir: bool = False
    path: str = ""
    raw: dict[str, Any] = field(default_factory=dict, repr=False)


@dataclass
class ResolvedFile:
    entry: Entry
    url: str
    headers: dict[str, str]
    filename: str = ""


_PWD_TEXT_RE = re.compile(
    r"(?:提取码|访问码|密码|pwd|passcode)\s*[:：=]?\s*([A-Za-z0-9]{4,8})(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_PWD_QUERY_RE = re.compile(r"[?&](?:pwd|passcode)=([A-Za-z0-9]+)", re.IGNORECASE)


def parse_pwd(text: str) -> str:
    """Extract a share passcode from a URL query or a share message."""
    m = _PWD_QUERY_RE.search(text or "")
    if m:
        return m.group(1)
    m = _PWD_TEXT_RE.search(text or "")
    if m:
        return m.group(1)
    return ""


def response_json(resp, what: str) -> dict[str, Any]:
    try:
        data = resp.json()
    except ValueError as exc:
        raise AdapterError(f"{what}：HTTP {resp.status_code}，接口没有返回 JSON") from exc
    if not isinstance(data, dict):
        raise AdapterError(f"{what}：接口返回格式异常")
    return data


def truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes")
    return bool(value)


class BaseAdapter:
    name = "base"
    label = "网盘"

    def match(self, text: str) -> bool:
        raise NotImplementedError

    def parse(self, text: str, passcode: str = "") -> tuple[dict[str, Any], list[Entry]]:
        raise NotImplementedError

    def list_dir(self, state: dict[str, Any], dir_entry: Entry | None = None) -> list[Entry]:
        raise NotImplementedError

    def resolve(self, state: dict[str, Any], entries: list[Entry]) -> list[ResolvedFile]:
        raise NotImplementedError
