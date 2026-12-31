"""每群表情包管理员列表的持久化与 QQ 打码工具。

数据文件::

    <plugin_data>/astrbot_plugin_randommeme/group_admins.json
    {
        "200000001": ["1000000002", "100000003"]
    }

键是群号（字符串），值是该群的插件管理员 QQ 号列表。
"""

from __future__ import annotations

import asyncio
import re
from typing import Any

from .storage import plugin_data_dir, read_json, write_json

GROUP_ADMINS_FILE = "group_admins.json"

_QQ_DIGITS_RE = re.compile(r"\d+")


def normalize_qq(value: Any) -> str:
    """Extract the digit QQ number from a value; return "" when invalid."""
    if value is None:
        return ""
    text = str(value).strip()
    if not text:
        return ""
    match = _QQ_DIGITS_RE.search(text)
    if not match:
        return ""
    digits = match.group(0)
    if not (5 <= len(digits) <= 12):
        return ""
    return digits


def mask_qq(qq: Any) -> str:
    """Mask a QQ number, keeping only the first two and last two digits."""
    text = str(qq or "").strip()
    if not text:
        return ""
    if len(text) <= 4:
        return "*" * len(text)
    return f"{text[:2]}{'*' * (len(text) - 4)}{text[-2:]}"


class GroupAdminStore:
    """In-memory per-group admin list backed by ``group_admins.json``."""

    FILE_NAME = GROUP_ADMINS_FILE

    def __init__(self) -> None:
        self._path = plugin_data_dir() / self.FILE_NAME
        self._data: dict[str, list[str]] = {}
        self._lock = asyncio.Lock()

    async def load(self) -> None:
        async with self._lock:
            raw = await read_json(self._path, default={})
            self._data = self._normalize(raw)
            await self._save_locked()

    @staticmethod
    def _normalize(raw: Any) -> dict[str, list[str]]:
        if not isinstance(raw, dict):
            return {}
        result: dict[str, list[str]] = {}
        for group_id, ids in raw.items():
            if not isinstance(ids, list):
                continue
            seen: list[str] = []
            for item in ids:
                qq = normalize_qq(item)
                if qq and qq not in seen:
                    seen.append(qq)
            if seen:
                result[str(group_id)] = seen
        return result

    def list(self, group_id: Any) -> list[str]:
        """Return the admin QQ list of a group (copy)."""
        return list(self._data.get(str(group_id), []))

    def contains(self, group_id: Any, qq: Any) -> bool:
        q = normalize_qq(qq)
        return bool(q) and q in self._data.get(str(group_id), [])

    async def add(self, group_id: Any, qq: Any) -> bool:
        """Add an admin to a group. Return True if newly added."""
        q = normalize_qq(qq)
        if not q:
            raise ValueError("无效的 QQ 号")
        gid = str(group_id)
        async with self._lock:
            ids = self._data.setdefault(gid, [])
            if q in ids:
                return False
            ids.append(q)
            await self._save_locked()
            return True

    async def remove(self, group_id: Any, qq: Any) -> bool:
        """Remove an admin from a group. Return True if actually removed."""
        q = normalize_qq(qq)
        if not q:
            raise ValueError("无效的 QQ 号")
        gid = str(group_id)
        async with self._lock:
            ids = self._data.get(gid)
            if not ids or q not in ids:
                return False
            ids.remove(q)
            if ids:
                self._data[gid] = ids
            else:
                self._data.pop(gid, None)
            await self._save_locked()
            return True

    async def _save_locked(self) -> None:
        await write_json(self._path, self._data)
