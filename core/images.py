"""从消息 / 引用 / 合并转发中提取图片并转为 (filename, bytes) 列表。"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import logging
import re
import time
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from .quote_expand import (
    DEFAULT_MAX_DEPTH,
    DEFAULT_MAX_FETCH,
    collect_image_refs,
    iter_event_components,
)

try:  # aiohttp 是 AstrBot 的运行时依赖，缺失时退化为只读本地/内嵌图片
    import aiohttp
except Exception:  # pragma: no cover
    aiohttp = None

logger = logging.getLogger(__name__)

DEFAULT_MAX_IMAGES = 200
_DOWNLOAD_CONCURRENCY = 8
_MAX_IMAGE_BYTES = 10 * 1024 * 1024
_HTTP_TIMEOUT_SECONDS = 20

_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif"}


def collect_image_components(event: Any) -> list[Any]:
    """当前消息与引用链里「已嵌入」的 Image 组件（不发网络请求）。"""
    return [
        comp
        for comp in iter_event_components(event)
        if type(comp).__name__ == "Image"
    ]


def _local_path(ref: str) -> Path | None:
    if ref.startswith("file:"):
        parsed = urlparse(ref)
        path = unquote(parsed.path or "")
        # Windows: file:///C:/x -> /C:/x -> C:/x
        if path.startswith("/") and len(path) > 2 and path[2] == ":":
            path = path[1:]
        candidate = Path(path) if path else None
    else:
        candidate = Path(ref)
    if candidate and candidate.is_file():
        return candidate
    return None


def _sniff_ext(content: bytes) -> str:
    if content.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if content.startswith(b"\xff\xd8"):
        return ".jpg"
    if content.startswith((b"GIF87a", b"GIF89a")):
        return ".gif"
    if content[:4] == b"RIFF" and content[8:12] == b"WEBP":
        return ".webp"
    if content.startswith(b"BM"):
        return ".bmp"
    return ".png"


async def _http_bytes(url: str) -> bytes | None:
    if aiohttp is None:
        logger.warning("[randommeme] aiohttp 不可用，无法下载远程图片: %s", url[:120])
        return None
    timeout = aiohttp.ClientTimeout(total=_HTTP_TIMEOUT_SECONDS)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(url) as resp:
                if resp.status != 200:
                    logger.warning(
                        "[randommeme] 图片下载失败 status=%s url=%s",
                        resp.status,
                        url[:120],
                    )
                    return None
                content = await resp.read()
    except Exception as exc:
        logger.warning("[randommeme] 图片下载异常 url=%s: %s", url[:120], exc)
        return None
    if not content or len(content) > _MAX_IMAGE_BYTES:
        logger.warning(
            "[randommeme] 图片大小异常 bytes=%d url=%s", len(content), url[:120]
        )
        return None
    return content


def _make_ref_resolver(event: Any):
    """返回一个把 NapCat file id 解析成可读引用的协程（get_image/get_file）。"""
    bot = getattr(event, "bot", None)
    api = getattr(bot, "api", None)
    call_action = getattr(api, "call_action", None)
    if not callable(call_action):
        return None

    async def _resolve(ref: str) -> str | None:
        params_list: list[tuple[str, dict]] = [
            ("get_image", {"file": ref}),
            ("get_image", {"file_id": ref}),
            ("get_image", {"id": ref}),
            ("get_image", {"image": ref}),
            ("get_file", {"file_id": ref}),
            ("get_file", {"file": ref}),
        ]
        for action, params in params_list:
            try:
                ret = await call_action(action, **params)
            except Exception as exc:
                logger.debug("[randommeme] %s 失败 %s: %s", action, params, exc)
                continue
            data = ret.get("data") if isinstance(ret, dict) else None
            data = data if isinstance(data, dict) else ret
            if not isinstance(data, dict):
                continue
            for key in ("url", "file", "path"):
                value = data.get(key)
                if isinstance(value, str) and value.strip():
                    return value.strip()
        logger.warning("[randommeme] 无法解析图片 file id: %s", ref[:120])
        return None

    return _resolve


async def _read_ref(ref: str, resolve=None) -> tuple[str, bytes] | None:
    """把图片引用（URL / file:// / 本地路径 / base64 / file id）读成 (来源, 内容)。"""
    text = (ref or "").strip()
    if not text:
        return None
    try:
        if text.startswith("base64://"):
            return "", base64.b64decode(text[len("base64://") :], validate=True)
        if text.lower().startswith("data:image/"):
            _, _, payload = text.partition(",")
            return "", base64.b64decode(payload, validate=True)
        if text.startswith(("http://", "https://")):
            content = await _http_bytes(text)
            return (text, content) if content else None
        path = _local_path(text)
        if path is not None:
            return str(path), await asyncio.to_thread(path.read_bytes)
    except Exception:
        logger.exception("[randommeme] 图片引用读取失败: %s", text[:120])
        return None

    if resolve is not None:
        resolved = await resolve(text)
        if resolved and resolved != text:
            return await _read_ref(resolved, None)
    logger.warning("[randommeme] 无法解析的图片引用: %s", text[:120])
    return None


def _filename_for(source: str, content: bytes, index: int) -> str:
    stem = ""
    ext = ""
    if source.startswith(("http://", "https://", "file:")):
        name = unquote(Path(urlparse(source).path).name)
        stem, ext = Path(name).stem, Path(name).suffix
    elif source:
        stem, ext = Path(source).stem, Path(source).suffix

    ext = ext.lower()
    if ext not in _IMAGE_EXTS:
        ext = _sniff_ext(content)
    stem = re.sub(r"[^0-9A-Za-z_-]+", "_", stem)[:24] or f"pic{index}"
    return f"chat_{int(time.time())}_{stem}{ext}"


async def _ref_to_upload(ref: str, index: int, resolve=None) -> tuple[str, bytes] | None:
    item = await _read_ref(ref, resolve)
    if not item:
        return None
    source, content = item
    if not content:
        return None
    return _filename_for(source, content, index), content


async def extract_image_uploads(
    event: Any,
    *,
    max_images: int = DEFAULT_MAX_IMAGES,
    max_fetch: int = DEFAULT_MAX_FETCH,
    max_depth: int = DEFAULT_MAX_DEPTH,
) -> list[tuple[str, bytes]]:
    """提取消息内全部图片（含引用 / 合并转发 / 嵌套）为 add_images 所需的 uploads。"""
    refs = await collect_image_refs(event, max_fetch=max_fetch, max_depth=max_depth)
    if not refs:
        return []

    limit = max(1, int(max_images))
    if len(refs) > limit:
        logger.info(
            "[randommeme] 图片 %d 张超过单次上限 %d，仅处理前 %d 张",
            len(refs),
            limit,
            limit,
        )
        refs = refs[:limit]

    resolve = _make_ref_resolver(event)
    semaphore = asyncio.Semaphore(_DOWNLOAD_CONCURRENCY)

    async def _one(index: int, ref: str):
        async with semaphore:
            return index, await _ref_to_upload(ref, index, resolve)

    results = await asyncio.gather(
        *(_one(index, ref) for index, ref in enumerate(refs))
    )

    uploads: list[tuple[str, bytes]] = []
    seen: set[str] = set()
    for _index, item in sorted(results, key=lambda pair: pair[0]):
        if not item:
            continue
        content = item[1]
        digest = hashlib.sha256(content).hexdigest()
        if digest in seen:
            continue
        seen.add(digest)
        uploads.append(item)

    logger.info(
        "[randommeme] 图片提取完成 refs=%d uploads=%d", len(refs), len(uploads)
    )
    return uploads
