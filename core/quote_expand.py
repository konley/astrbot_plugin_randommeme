"""递归收集「引用 / 合并转发 / 嵌套」里的图片引用。

AstrBot 的 aiocqhttp 适配器只展开一层引用：被引用消息里再出现的 reply 段不会
继续拉取（适配器递归时传 ``get_reply=False``），合并转发（forward）只保留 id。
因此这里按 OneBot 段结构自己做有界递归：reply -> get_msg、forward ->
get_forward_msg，并共享 visited 集合与抓取上限，避免环与爆炸。
"""

from __future__ import annotations

import json
import logging
from typing import Any, Awaitable, Callable, Iterable

logger = logging.getLogger(__name__)

DEFAULT_MAX_FETCH = 32
DEFAULT_MAX_DEPTH = 6

_NON_IMAGE_LOCALIZABLE = frozenset({"Record", "File", "Video"})

_IMAGE_SEG_TYPES = frozenset({"image"})
_FORWARD_SEG_TYPES = frozenset({"forward", "forward_msg", "nodes", "node"})
_REPLY_SEG_TYPES = frozenset({"reply"})


def iter_event_components(event: Any) -> list[Any]:
    """收集当前消息与 Reply 引用链中的组件（仅已嵌入的，不发网络请求）。"""
    messages: list[Any] = []
    get_messages = getattr(event, "get_messages", None)
    if callable(get_messages):
        try:
            messages = list(get_messages() or [])
        except Exception:
            messages = []
    if not messages:
        msg_obj = getattr(event, "message_obj", None)
        messages = list(getattr(msg_obj, "message", None) or [])

    out: list[Any] = []
    for comp in messages:
        out.append(comp)
        chain = getattr(comp, "chain", None)
        if chain:
            out.extend(list(chain))
    return out


def _class_name(obj: Any) -> str:
    return type(obj).__name__


def _as_segments(value: Any) -> list[Any]:
    """把 list / JSON 字符串 / None 归一成段列表。"""
    if isinstance(value, list):
        return value
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return []
        try:
            parsed = json.loads(text)
        except (json.JSONDecodeError, TypeError, ValueError):
            return []
        return parsed if isinstance(parsed, list) else []
    return []


def _unwrap_data(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        return {}
    data = payload.get("data")
    return data if isinstance(data, dict) else payload


def _seg_data(seg: Any) -> dict[str, Any]:
    if not isinstance(seg, dict):
        return {}
    data = seg.get("data")
    return data if isinstance(data, dict) else {}


def _payload_segments(payload: Any) -> list[Any]:
    """get_msg 返回里的消息段。"""
    data = _unwrap_data(payload)
    for key in ("message", "messages"):
        segments = _as_segments(data.get(key))
        if segments:
            return segments
    return []


def _forward_nodes(payload: Any) -> list[Any]:
    """get_forward_msg 返回里的节点列表。"""
    data = _unwrap_data(payload)
    for key in ("messages", "message", "nodes", "nodeList"):
        nodes = _as_segments(data.get(key))
        if nodes:
            return nodes
    return []


def _node_segments(node: Any) -> list[Any]:
    if not isinstance(node, dict):
        return []
    for key in ("message", "content"):
        segments = _as_segments(node.get(key))
        if segments:
            return segments
    return []


def _seg_image_ref(seg: Any) -> str | None:
    data = _seg_data(seg)
    for key in ("url", "file", "path"):
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _seg_id(seg: Any) -> str | None:
    data = _seg_data(seg)
    for key in ("id", "message_id", "fid"):
        value = data.get(key)
        if isinstance(value, (str, int)) and str(value).strip():
            return str(value).strip()
    return None


def _looks_like_image_component(comp: Any) -> bool:
    """Image 组件，或任何能自行本地化、且不属于音频/文件/视频的组件。"""
    name = _class_name(comp)
    if name == "Image":
        return True
    if name in _NON_IMAGE_LOCALIZABLE:
        return False
    return callable(getattr(comp, "convert_to_file_path", None))


def _component_image_ref(comp: Any) -> str | None:
    for attr in ("url", "file", "path"):
        value = getattr(comp, attr, None)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


class ImageRefCollector:
    """把消息组件 / OneBot 段展开成有序去重的图片引用列表。"""

    def __init__(
        self,
        call_action: Callable[..., Awaitable[Any]] | None = None,
        *,
        max_fetch: int = DEFAULT_MAX_FETCH,
        max_depth: int = DEFAULT_MAX_DEPTH,
    ) -> None:
        self._call_action = call_action if callable(call_action) else None
        self._max_fetch = max(0, int(max_fetch))
        self._max_depth = max(0, int(max_depth))
        self._refs: list[str] = []
        self._seen_refs: set[str] = set()
        self._visited_msgs: set[str] = set()
        self._visited_forwards: set[str] = set()
        self._fetch_count = 0
        self.truncated = False

    @property
    def refs(self) -> list[str]:
        return list(self._refs)

    def _add_ref(self, ref: str | None) -> None:
        if not ref or ref in self._seen_refs:
            return
        self._seen_refs.add(ref)
        self._refs.append(ref)

    async def collect(self, components: Iterable[Any]) -> list[str]:
        await self._walk_components(components, depth=0)
        return self.refs

    # ---------------------------------------------------------- components

    async def _walk_components(self, components: Any, *, depth: int) -> None:
        if depth > self._max_depth:
            self.truncated = True
            return
        for comp in components or []:
            if comp is None:
                continue
            name = _class_name(comp)
            if _looks_like_image_component(comp):
                ref = _component_image_ref(comp)
                if not ref:
                    ref = await self._component_local_path(comp)
                self._add_ref(ref)
            elif name == "Reply":
                chain = (
                    getattr(comp, "chain", None)
                    or getattr(comp, "message", None)
                    or getattr(comp, "origin", None)
                )
                if chain:
                    await self._walk_components(list(chain), depth=depth + 1)
                await self._fetch_msg(getattr(comp, "id", None), depth=depth + 1)
            elif name == "Forward":
                await self._fetch_forward(getattr(comp, "id", None), depth=depth + 1)
            elif name == "Node":
                await self._walk_components(
                    getattr(comp, "content", None) or [], depth=depth + 1
                )
            elif name == "Nodes":
                for node in getattr(comp, "nodes", None) or []:
                    await self._walk_components(
                        getattr(node, "content", None) or [], depth=depth + 1
                    )

    async def _component_local_path(self, comp: Any) -> str | None:
        """组件自身不带 url/file/path 时，退回框架的本地化转换。"""
        convert = getattr(comp, "convert_to_file_path", None)
        if not callable(convert):
            return None
        try:
            path = await convert()
        except Exception:
            logger.debug("[randommeme] convert_to_file_path 失败", exc_info=True)
            return None
        return str(path) if path else None

    # ------------------------------------------------------------ segments

    async def _walk_segments(self, segments: Any, *, depth: int) -> None:
        if depth > self._max_depth:
            self.truncated = True
            return
        for seg in segments or []:
            if not isinstance(seg, dict):
                continue
            seg_type = str(seg.get("type") or "")
            if seg_type in _IMAGE_SEG_TYPES:
                self._add_ref(_seg_image_ref(seg))
            elif seg_type in _FORWARD_SEG_TYPES:
                fid = _seg_id(seg)
                if fid:
                    await self._fetch_forward(fid, depth=depth)
                else:
                    await self._walk_segments(
                        _as_segments(_seg_data(seg).get("content")), depth=depth + 1
                    )
            elif seg_type in _REPLY_SEG_TYPES:
                await self._fetch_msg(_seg_id(seg), depth=depth)

    async def _fetch_msg(self, message_id: Any, *, depth: int) -> None:
        mid = str(message_id).strip() if message_id is not None else ""
        if not mid or depth > self._max_depth:
            return
        if mid in self._visited_msgs:
            return
        self._visited_msgs.add(mid)
        payload = await self._call("get_msg", mid)
        if payload:
            await self._walk_segments(_payload_segments(payload), depth=depth)

    async def _fetch_forward(self, forward_id: Any, *, depth: int) -> None:
        fid = str(forward_id).strip() if forward_id is not None else ""
        if not fid or depth > self._max_depth:
            return
        if fid in self._visited_forwards:
            return
        self._visited_forwards.add(fid)
        payload = await self._call("get_forward_msg", fid)
        if not payload:
            return
        for node in _forward_nodes(payload):
            await self._walk_segments(_node_segments(node), depth=depth + 1)

    # --------------------------------------------------------------- calls

    async def _call(self, action: str, target: str) -> dict[str, Any] | None:
        if self._call_action is None:
            return None
        if self._fetch_count >= self._max_fetch:
            self.truncated = True
            logger.info(
                "[randommeme] 嵌套拉取达到上限 %d 次，停止继续展开", self._max_fetch
            )
            return None
        self._fetch_count += 1

        params_list: list[dict[str, Any]] = [{"message_id": target}, {"id": target}]
        if target.isdigit():
            params_list.insert(1, {"message_id": int(target)})
            params_list.append({"id": int(target)})
        for params in params_list:
            try:
                ret = await self._call_action(action, **params)
            except Exception as exc:
                logger.debug("[randommeme] %s 失败 params=%s: %s", action, params, exc)
                continue
            if isinstance(ret, dict):
                return ret
        return None


async def collect_image_refs(
    event: Any,
    *,
    max_fetch: int = DEFAULT_MAX_FETCH,
    max_depth: int = DEFAULT_MAX_DEPTH,
) -> list[str]:
    """从 event 的当前消息 / 引用 / 合并转发（可嵌套）中收集图片引用。"""
    bot = getattr(event, "bot", None)
    api = getattr(bot, "api", None)
    call_action = getattr(api, "call_action", None)
    collector = ImageRefCollector(
        call_action, max_fetch=max_fetch, max_depth=max_depth
    )
    refs = await collector.collect(iter_event_components(event))
    logger.info(
        "[randommeme] 图片引用收集完成 refs=%d fetches<=%d truncated=%s",
        len(refs),
        max_fetch,
        collector.truncated,
    )
    return refs
