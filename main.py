"""AstrBot 插件：随机表情包（astrbot_plugin_randommeme）。

功能：
- 用户发送关键词从对应组别目录抽一张图片。
- 同一组别内一整轮抽完才洗牌，全局共享抽取池。
- 支持多组别 / 别名 / 每个组别独立设置「需要 @/唤醒」。
- WebUI / Plugin Page 提供组别 CRUD、批量上传等。
- 聊天精简指令组：表情 帮助 / 列表 / 加 / 新 / 别名 / 分割。

注意：不要使用 ``from __future__ import annotations``。
AstrBot 的 ``GreedyStr`` 依赖 ``inspect`` 拿到真实类对象（``is GreedyStr``），
future annotations 会把注解变成字符串，导致只吃第一个参数、后续别名被清空。
"""

import logging
import re
import time
from typing import Optional

from astrbot.api.event import filter
from astrbot.api.star import Context, Star, register
from astrbot.core import AstrBotConfig
from astrbot.core.message.components import Image as CompImage, Reply
from astrbot.core.platform import AstrMessageEvent
from astrbot.core.star.filter.command import GreedyStr
from astrbot.core.star.filter.event_message_type import EventMessageType

from .core.api import WebApiMixin
from .core.group_admins import GroupAdminStore, mask_qq, normalize_qq
from .core.images import extract_image_uploads
from .core.manager import MemeManager
from .core.split_sheet import parse_split_args, split_image_bytes
from .core.storage import is_image_filename

logger = logging.getLogger(__name__)

HELP_TEXT = "\n".join(
    [
        "━━━━━━━━━━━━━━━━━━━━",
        "  🎲 随机表情包 · 帮助",
        "━━━━━━━━━━━━━━━━━━━━",
        "",
        "【出图】",
        "  直接发送 组别名 即可抽一张",
        "  例：摸鱼 / moyu",
        "",
        "【管理 · 仅管理员】",
        "  ▸ 表情 列表               查看所有组别",
        "  ▸ 表情 新 <名称> [别名…]   新建组别",
        "  ▸ 表情 加 <组别> [图片]    向组别添加表情",
        "  ▸ 表情 别名 <组别> <别名…> 修改组别别名",
        "  ▸ 表情 分割 <宫格> <名称> [别名…]  切宫格图入库",
        "",
        "【群管理员 · 仅主人】",
        "  ▸ 表情 管理员              查看本群表情管理员（QQ 打码）",
        "  ▸ 表情 管理员 添加 <QQ/@某人>",
        "  ▸ 表情 管理员 删除 <QQ/@某人>",
        "",
        "【小提示】",
        "  ▸ 图片可随消息发送，也可引用/来自合并转发",
        "  ▸ 重复图片自动跳过；WebUI 可批量管理",
        "  ▸ 出图不受管理员开关影响",
        "  ▸ 发送「表情 帮助」可随时查看本说明",
        "━━━━━━━━━━━━━━━━━━━━",
    ]
)

_UPLOAD_WAIT_SECONDS = 30


def _split_tokens(text: Optional[str]) -> list:
    if not text:
        return []
    return [p for p in str(text).strip().split() if p]


def _message_tail_after_subcommand(event: AstrMessageEvent, subcommand: str) -> str:
    """从完整消息里截取「表情 <子命令>」之后的参数（GreedyStr 失效时的兜底）。"""
    try:
        raw = event.get_message_str() or ""
    except Exception:
        raw = getattr(event, "message_str", "") or ""
    msg = re.sub(r"\s+", " ", raw.strip())
    # 去掉常见唤醒前缀 /
    if msg.startswith("/"):
        msg = msg[1:].lstrip()
    prefixes = (
        f"表情 {subcommand}",
        f"表情{subcommand}",
    )
    for p in prefixes:
        if msg == p:
            return ""
        if msg.startswith(p + " "):
            return msg[len(p) :].strip()
    return ""


@register(
    "astrbot_plugin_randommeme",
    "konley",
    "随机抽图表情包插件：关键词触发，按组别从不重复池中抽取一张图片发送",
    version="1.5.0",
)
class RandomMemePlugin(Star, WebApiMixin):
    """Top-level Star registering the plugin with AstrBot."""

    def __init__(self, context: Context, config: AstrBotConfig) -> None:
        super().__init__(context)
        self.conf = config
        gif_support = bool(self.conf.get("gif_support", True))
        exact_match = bool(self.conf.get("exact_match", False))
        self.manager = MemeManager(gif_support=gif_support, exact_match=exact_match)
        self.group_admins = GroupAdminStore()
        self._last_trigger = {}  # type: dict
        self._upload_wait = {}  # type: dict
        self._split_wait = {}  # type: dict
        self._register_web_apis()

    # --------------------------------------------------------- lifecycle

    async def initialize(self) -> None:
        await self.manager.load()
        await self.group_admins.load()
        logger.info(
            "[astrbot_plugin_randommeme] initialized; groups=%d limits: max_images_per_add=%d max_nested_fetch=%d",
            len(self.manager.list_groups()),
            self._max_images_per_add(),
            self._max_nested_fetch(),
        )

    async def terminate(self) -> None:
        logger.info("[astrbot_plugin_randommeme] terminated")

    # --------------------------------------------------------- config helpers

    def _cooldown_seconds(self) -> int:
        return int(self.conf.get("cooldown_seconds", 0))

    def _reply_mode(self) -> bool:
        return bool(self.conf.get("reply_mode", False))

    def _admin_only_manage(self) -> bool:
        """开启后聊天管理指令仅管理员可用；出图不受影响。WebUI 始终可用。"""
        return bool(self.conf.get("admin_only_manage", True))

    def _admin_whitelist_enabled(self) -> bool:
        return bool(self.conf.get("admin_whitelist_enabled", True))

    def _admin_whitelist(self) -> set:
        raw = self.conf.get("admin_whitelist", []) or []
        if isinstance(raw, str):
            raw = [raw]
        ids = set()
        for item in raw:
            s = str(item).strip()
            if s:
                ids.add(s)
                digits = re.sub(r"\D", "", s)
                if digits:
                    ids.add(digits)
        return ids

    def _owner_ids(self) -> set:
        """超级管理员（仅主人）QQ 号；只有这些人能管理「本群管理员」列表。"""
        raw = self.conf.get("owner_qqs")
        if raw is None:
            raw = ["1000000001"]
        if isinstance(raw, str):
            raw = [raw]
        ids = set()
        for item in raw:
            q = normalize_qq(item)
            if q:
                ids.add(q)
        return ids

    def _sender_id_str(self, event: AstrMessageEvent) -> str:
        try:
            sid = event.get_sender_id()
        except Exception:
            sid = None
        if sid is None:
            sid = getattr(event, "sender_id", None) or getattr(
                getattr(event, "sender", None), "id", ""
            )
        return str(sid).strip() if sid is not None else ""

    def _in_admin_whitelist(self, event: AstrMessageEvent) -> bool:
        """白名单 QQ 号视作本插件管理员（独立于 AstrBot 控制台管理员）。"""
        if not self._admin_whitelist_enabled():
            return False
        wl = self._admin_whitelist()
        if not wl:
            return False
        sid = self._sender_id_str(event)
        if not sid:
            return False
        if sid in wl:
            return True
        digits = re.sub(r"\D", "", sid)
        return bool(digits) and digits in wl

    def _group_id(self, event: AstrMessageEvent) -> str:
        """当前群号；私聊返回空字符串。"""
        try:
            gid = event.get_group_id()
        except Exception:
            gid = ""
        if not gid:
            origin = str(getattr(event, "unified_msg_origin", "") or "")
            parts = origin.split(":")
            if len(parts) >= 3 and "group" in parts[1].lower():
                gid = parts[2]
        return str(gid).strip() if gid else ""

    def _is_owner(self, event: AstrMessageEvent) -> bool:
        """是否机器主人：只有主人能用「表情 管理员」增删本群管理员。"""
        ids = self._owner_ids()
        sid = self._sender_id_str(event)
        if not ids or not sid:
            return False
        if sid in ids:
            return True
        digits = re.sub(r"\D", "", sid)
        return bool(digits) and digits in ids

    def _in_group_admins(self, event: AstrMessageEvent) -> bool:
        """当前发送者是否本群的表情包管理员。"""
        gid = self._group_id(event)
        sid = self._sender_id_str(event)
        if not gid or not sid:
            return False
        ids = self.group_admins.list(gid)
        if not ids:
            return False
        if sid in ids:
            return True
        digits = re.sub(r"\D", "", sid)
        return bool(digits) and digits in ids

    def _manage_allowed(self, event: AstrMessageEvent) -> bool:
        if self._in_admin_whitelist(event) or self._in_group_admins(event):
            return True
        if not self._admin_only_manage():
            return True
        try:
            return bool(event.is_admin())
        except Exception:
            return False

    def _deny_manage_msg(self) -> str:
        return (
            "管理指令仅管理员可用（AstrBot 管理员、插件白名单或本群管理员）。"
            "需要权限请联系机器主人在插件配置或「表情 管理员」里添加。出图不受影响。"
        )

    def _max_images_per_add(self) -> int:
        raw = self.conf.get("max_images_per_add", 200)
        try:
            return max(1, int(raw))
        except (TypeError, ValueError):
            return 200

    def _max_nested_fetch(self) -> int:
        raw = self.conf.get("max_nested_fetch", 32)
        try:
            return max(0, int(raw))
        except (TypeError, ValueError):
            return 32

    async def _collect_uploads(self, event: AstrMessageEvent, *, first_only: bool = False):
        return await extract_image_uploads(
            event,
            max_images=1 if first_only else self._max_images_per_add(),
            max_fetch=self._max_nested_fetch(),
        )

    def _user_key(self, event: AstrMessageEvent) -> str:
        session = getattr(event, "session_id", "") or ""
        sender = ""
        try:
            sender = event.get_sender_id() or ""
        except Exception:
            sender = ""
        return f"{session}_{sender}"

    # --------------------------------------------------------- 抽图 + 等图入库

    @filter.event_message_type(EventMessageType.ALL)
    async def on_message(self, event: AstrMessageEvent):
        async for result in self._try_consume_split_wait(event):
            yield result
            return

        async for result in self._try_consume_upload_wait(event):
            yield result
            return

        text = (getattr(event, "message_str", "") or "").strip()
        if not text or not self._should_handle(event, text):
            return

        keyword = self._strip_prefix(text)
        if keyword == "表情" or keyword.startswith("表情 "):
            return

        group = self.manager.match_group(keyword)
        if not group:
            return

        if group.require_wake and not self._is_woken(event, text):
            yield event.plain_result(f"触发 {group.name} 需要 @机器人 或唤醒前缀")
            return

        cd = self._cooldown_seconds()
        if cd > 0:
            origin = getattr(event, "unified_msg_origin", "") or ""
            now = time.time()
            last = self._last_trigger.get(origin, 0.0)
            elapsed = now - last
            if elapsed < cd:
                remain = int(cd - elapsed)
                yield event.plain_result(f"冷却中，请 {remain} 秒后再试")
                return
            self._last_trigger[origin] = now

        picked = await self.manager.draw(group.name)
        if not picked:
            yield event.plain_result(
                f"组别 {group.name} 里还没有图片，"
                f"先用「表情 加 {group.name}」或 WebUI 上传"
            )
            return

        logger.info("[astrbot_plugin_randommeme] picked %s for %s", picked, group.name)
        chain = self._build_image_chain(
            picked, event=event if self._reply_mode() else None
        )
        if chain is not None:
            yield event.chain_result(chain)
        else:
            yield event.plain_result(f"图片路径不合法: {picked}")

    async def _try_consume_upload_wait(self, event: AstrMessageEvent):
        key = self._user_key(event)
        state = self._upload_wait.get(key)
        if not state:
            return
        if time.time() > float(state.get("expire", 0)):
            self._upload_wait.pop(key, None)
            return
        uploads = await self._collect_uploads(event)
        if not uploads:
            return

        group_name = str(state.get("group") or "")
        self._upload_wait.pop(key, None)
        async for result in self._do_add_images(event, group_name, uploads=uploads):
            yield result

    async def _try_consume_split_wait(self, event: AstrMessageEvent):
        key = self._user_key(event)
        state = self._split_wait.get(key)
        if not state:
            return
        if time.time() > float(state.get("expire", 0)):
            self._split_wait.pop(key, None)
            return
        source_uploads = await self._collect_uploads(event, first_only=True)
        if not source_uploads:
            return

        self._split_wait.pop(key, None)
        rows = int(state.get("rows") or 0)
        cols = int(state.get("cols") or 0)
        name = str(state.get("name") or "")
        aliases = list(state.get("aliases") or [])
        async for result in self._do_split_import(
            event,
            rows=rows,
            cols=cols,
            name=name,
            aliases=aliases,
            source_uploads=source_uploads,
        ):
            yield result

    # --------------------------------------------------------- 指令组：表情

    @filter.command_group("表情")
    def meme_cmd(self):
        """随机表情包指令组"""
        pass

    @meme_cmd.command("帮助", alias={"help", "?"})
    async def cmd_help(self, event: AstrMessageEvent):
        yield event.plain_result(HELP_TEXT)

    @meme_cmd.command("列表", alias={"list", "ls"})
    async def cmd_list(self, event: AstrMessageEvent):
        groups = self.manager.list_groups()
        if not groups:
            yield event.plain_result(
                "还没有任何组别。用「表情 新 <名称>」创建，或去 WebUI。"
            )
            return
        lines = ["组别列表:"]
        for g in groups:
            count = self.manager.image_count(g.name)
            alias_text = ", ".join(g.aliases) if g.aliases else "-"
            status = "启用" if g.enabled else "禁用"
            wake = "(需唤醒)" if g.require_wake else ""
            lines.append(
                f"- {g.name}{wake} [{status}] 图:{count} | 别名:{alias_text}"
            )
        yield event.plain_result("\n".join(lines))

    # --------------------------------------------------------- 本群管理员（仅主人）

    def _at_targets(self, event: AstrMessageEvent) -> list:
        """从消息链里提取被 @ 的 QQ 号（排除机器人自己和 @全体）。"""
        self_id = ""
        try:
            self_id = str(event.get_self_id() or "")
        except Exception:
            self_id = ""
        try:
            comps = event.get_messages() or []
        except Exception:
            comps = []
        out = []
        for comp in comps:
            qq = getattr(comp, "qq", None)
            if qq is None:
                continue
            s = str(qq).strip()
            if not s.isdigit() or s == self_id:
                continue
            q = normalize_qq(s)
            if q and q not in out:
                out.append(q)
        return out

    def _admin_targets(self, event: AstrMessageEvent, tokens: list) -> list:
        """解析目标 QQ：@提及 + 纯数字 QQ 号。"""
        targets = self._at_targets(event)
        for token in tokens:
            s = str(token).strip()
            if not s.isdigit():
                continue
            q = normalize_qq(s)
            if q and q not in targets:
                targets.append(q)
        return targets

    def _format_group_admins(self, group_id: str) -> str:
        admins = self.group_admins.list(group_id)
        if not admins:
            return (
                "本群暂无表情管理员。\n"
                "用「表情 管理员 添加 <QQ号/@某人>」添加；"
                "添加后该成员可在本群使用表情管理指令。"
            )
        masked = [mask_qq(q) for q in admins]
        return "\n".join(
            [
                f"本群表情管理员（共 {len(admins)} 人，QQ 已打码）:",
                *[f"  ▸ {m}" for m in masked],
            ]
        )

    @meme_cmd.command("管理员", alias={"admin"})
    async def cmd_group_admin(self, event: AstrMessageEvent, rest: GreedyStr = ""):
        """仅主人可用：查看/添加/删除当前群的表情管理员。"""
        if not self._is_owner(event):
            yield event.plain_result("该指令仅机器主人可用。")
            return
        gid = self._group_id(event)
        if not gid:
            yield event.plain_result("「表情 管理员」仅支持在群聊中使用。")
            return
        tokens = _split_tokens(
            self._resolve_cmd_tail(event, rest, "管理员", "admin")
        )
        if not tokens:
            yield event.plain_result(self._format_group_admins(gid))
            return
        action = tokens[0]
        if action in ("添加", "加", "add"):
            targets = self._admin_targets(event, tokens[1:])
            if not targets:
                yield event.plain_result("用法：表情 管理员 添加 <QQ号/@某人>")
                return
            added, existed = [], []
            for qq in targets:
                if await self.group_admins.add(gid, qq):
                    added.append(mask_qq(qq))
                else:
                    existed.append(mask_qq(qq))
            logger.info(
                "[astrbot_plugin_randommeme] group-admin add group=%s added=%d existed=%d",
                gid,
                len(added),
                len(existed),
            )
            parts = []
            if added:
                parts.append("已添加本群表情管理员：" + "、".join(added))
            if existed:
                parts.append("已是本群表情管理员：" + "、".join(existed))
            yield event.plain_result("\n".join(parts))
            return
        if action in ("删除", "移除", "删", "remove", "del"):
            targets = self._admin_targets(event, tokens[1:])
            if not targets:
                yield event.plain_result("用法：表情 管理员 删除 <QQ号/@某人>")
                return
            removed, missing = [], []
            for qq in targets:
                if await self.group_admins.remove(gid, qq):
                    removed.append(mask_qq(qq))
                else:
                    missing.append(mask_qq(qq))
            logger.info(
                "[astrbot_plugin_randommeme] group-admin remove group=%s removed=%d missing=%d",
                gid,
                len(removed),
                len(missing),
            )
            parts = []
            if removed:
                parts.append("已删除本群表情管理员：" + "、".join(removed))
            if missing:
                parts.append("该成员不是本群表情管理员：" + "、".join(missing))
            yield event.plain_result("\n".join(parts))
            return
        yield event.plain_result(
            "用法：\n"
            "表情 管理员（查看本群管理员）\n"
            "表情 管理员 添加 <QQ号/@某人>\n"
            "表情 管理员 删除 <QQ号/@某人>"
        )

    @meme_cmd.command("加", alias={"add"})
    async def cmd_add(self, event: AstrMessageEvent, group: str = ""):
        if not self._manage_allowed(event):
            yield event.plain_result(self._deny_manage_msg())
            return
        name = (group or "").strip()
        if not name:
            yield event.plain_result(
                "用法：表情 加 <组别>（同条带多张图，或回复/引用带图消息，含合并转发）"
            )
            return
        matched = self.manager.get_group(name) or self.manager.match_group(name)
        if not matched:
            yield event.plain_result(
                f"未找到组别：{name}。先用「表情 新 {name}」创建。"
            )
            return
        target = matched.name

        uploads = await self._collect_uploads(event)
        if uploads:
            async for result in self._do_add_images(event, target, uploads=uploads):
                yield result
            return

        key = self._user_key(event)
        self._upload_wait[key] = {
            "group": target,
            "expire": time.time() + _UPLOAD_WAIT_SECONDS,
        }
        yield event.plain_result(
            f"请在 {_UPLOAD_WAIT_SECONDS} 秒内发送要加入「{target}」的图片"
            f"（可多张，也可回复/引用一条带图消息或合并转发）。"
        )

    def _resolve_cmd_tail(self, event: AstrMessageEvent, rest, *subcommands: str) -> str:
        """合并 GreedyStr 与原文截取，取更完整的参数串。

        AstrBot 若未识别 GreedyStr（例如 future annotations 把注解变成字符串），
        只会把第一个词赋给 rest，后面的别名会丢。此时必须从 message_str 兜底。
        """
        from_rest = str(rest or "").strip()
        from_msg = ""
        for sub in subcommands:
            from_msg = _message_tail_after_subcommand(event, sub)
            if from_msg:
                break
        if len(_split_tokens(from_msg)) > len(_split_tokens(from_rest)):
            return from_msg
        return from_rest or from_msg

    @meme_cmd.command("新", alias={"new", "新建"})
    async def cmd_new(self, event: AstrMessageEvent, rest: GreedyStr = ""):
        if not self._manage_allowed(event):
            yield event.plain_result(self._deny_manage_msg())
            return
        tokens = _split_tokens(self._resolve_cmd_tail(event, rest, "新", "new", "新建"))
        if not tokens:
            yield event.plain_result("用法：表情 新 <名称> [别名1 别名2 …]")
            return
        group_name = tokens[0]
        aliases = tokens[1:]
        try:
            g = await self.manager.create_group(group_name, aliases=aliases)
        except ValueError as exc:
            yield event.plain_result(str(exc))
            return
        alias_text = ", ".join(g.aliases) if g.aliases else "无"
        yield event.plain_result(f"已创建组别「{g.name}」，别名：{alias_text}")

    @meme_cmd.command("别名", alias={"alias"})
    async def cmd_aliases(self, event: AstrMessageEvent, rest: GreedyStr = ""):
        if not self._manage_allowed(event):
            yield event.plain_result(self._deny_manage_msg())
            return
        tokens = _split_tokens(self._resolve_cmd_tail(event, rest, "别名", "alias"))
        if len(tokens) < 2:
            yield event.plain_result(
                "用法：表情 别名 <组别> <别名1> [别名2 …]（覆盖该组别全部别名）"
            )
            return
        group_name = tokens[0]
        aliases = tokens[1:]
        if not self.manager.get_group(group_name):
            yield event.plain_result(f"未找到组别：{group_name}")
            return
        try:
            g = await self.manager.update_group(group_name, aliases=aliases)
        except ValueError as exc:
            yield event.plain_result(str(exc))
            return
        alias_text = ", ".join(g.aliases) if g.aliases else "（已清空）"
        yield event.plain_result(f"「{g.name}」别名已更新：{alias_text}")

    @meme_cmd.command("分割", alias={"split", "切图", "宫格"})
    async def cmd_split(self, event: AstrMessageEvent, rest: GreedyStr = ""):
        """管理：把当前/回复的宫格大图切成多张并入库。

        格式：``表情 分割 <宫格> <名称> [别名…]``
        例：``/表情 分割 16 黄豆 核弹,盒盒``
        组名已存在时只追加切好的图，不改别名。
        """
        if not self._manage_allowed(event):
            yield event.plain_result(self._deny_manage_msg())
            return
        tokens = _split_tokens(
            self._resolve_cmd_tail(event, rest, "分割", "split", "切图", "宫格")
        )
        try:
            (rows, cols), name, aliases = parse_split_args(tokens)
        except ValueError as exc:
            yield event.plain_result(str(exc))
            return

        uploads = await self._collect_uploads(event, first_only=True)
        if uploads:
            async for result in self._do_split_import(
                event,
                rows=rows,
                cols=cols,
                name=name,
                aliases=aliases,
                source_uploads=uploads,
            ):
                yield result
            return

        key = self._user_key(event)
        self._upload_wait.pop(key, None)
        self._split_wait[key] = {
            "rows": rows,
            "cols": cols,
            "name": name,
            "aliases": aliases,
            "expire": time.time() + _UPLOAD_WAIT_SECONDS,
        }
        alias_hint = f"，别名：{', '.join(aliases)}" if aliases else ""
        yield event.plain_result(
            f"请在 {_UPLOAD_WAIT_SECONDS} 秒内发送要切割的 {rows}x{cols} 宫格图"
            f"（将入库「{name}」{alias_hint}）。也可回复一张图后重发本指令。"
        )

    # --------------------------------------------------------- 旧指令兼容（帮助不再主推）

    @filter.command("随机meme", alias={"随机表情", "包帮助"})
    async def cmd_help_legacy(self, event: AstrMessageEvent):
        yield event.plain_result(HELP_TEXT)

    @filter.command("随机meme列表", alias={"meme列表"})
    async def cmd_list_legacy(self, event: AstrMessageEvent):
        async for r in self.cmd_list(event):
            yield r

    @filter.command("随机meme详情", alias={"meme详情", "表情详情"})
    async def cmd_group_detail(self, event: AstrMessageEvent, name: str = ""):
        if not name:
            yield event.plain_result(
                "用法：随机meme详情 <组别名>（也可直接 表情 列表）"
            )
            return
        g = self.manager.get_group(name)
        if not g:
            yield event.plain_result(f"未找到组别: {name}")
            return
        yield event.plain_result(
            "\n".join(
                [
                    f"组别: {g.name}",
                    f"别名: {', '.join(g.aliases) or '-'}",
                    f"状态: {'启用' if g.enabled else '禁用'}",
                    f"需唤醒: {'是' if g.require_wake else '否'}",
                    f"图片数: {self.manager.image_count(g.name)}",
                ]
            )
        )

    @filter.command("随机meme重置", alias={"meme重置", "表情重置"})
    async def cmd_reset_group(self, event: AstrMessageEvent, name: str = ""):
        if not self._manage_allowed(event):
            yield event.plain_result(self._deny_manage_msg())
            return
        if name:
            g = self.manager.get_group(name)
            if not g:
                yield event.plain_result(f"未找到组别: {name}")
                return
            await self.manager.reset_history(g.name)
            yield event.plain_result(f"已重置 {g.name} 的抽取序列。")
            return
        count = await self.manager.reset_history(None)
        yield event.plain_result(f"已重置全部 {count} 个组别的抽取序列。")

    @filter.command("随机meme禁用", alias={"meme禁用", "禁用表情"})
    async def cmd_disable_group(self, event: AstrMessageEvent, name: str = ""):
        if not self._manage_allowed(event):
            yield event.plain_result(self._deny_manage_msg())
            return
        if not name:
            yield event.plain_result("用法:随机meme禁用 <组别名>")
            return
        try:
            g = await self.manager.update_group(name, enabled=False)
        except ValueError as exc:
            yield event.plain_result(str(exc))
            return
        yield event.plain_result(f"已禁用 {g.name}")

    @filter.command("随机meme启用", alias={"meme启用", "启用表情"})
    async def cmd_enable_group(self, event: AstrMessageEvent, name: str = ""):
        if not self._manage_allowed(event):
            yield event.plain_result(self._deny_manage_msg())
            return
        if not name:
            yield event.plain_result("用法:随机meme启用 <组别名>")
            return
        try:
            g = await self.manager.update_group(name, enabled=True)
        except ValueError as exc:
            yield event.plain_result(str(exc))
            return
        yield event.plain_result(f"已启用 {g.name}")

    # --------------------------------------------------------- helpers

    async def _do_add_images(
        self,
        event: AstrMessageEvent,
        group_name: str,
        uploads=None,
    ):
        if uploads is None:
            uploads = await self._collect_uploads(event)
        if not uploads:
            yield event.plain_result(
                "没有识别到图片：请带图发送，或回复/引用一条带图消息"
                "（合并转发及其中嵌套的图片也支持）。"
            )
            return
        try:
            result = await self.manager.add_images(
                group_name, uploads, skip_duplicates=True
            )
        except ValueError as exc:
            yield event.plain_result(str(exc))
            return
        total = self.manager.image_count(group_name)
        if not result.stored:
            if result.skipped:
                yield event.plain_result(
                    f"这 {result.skipped} 张都已存在「{group_name}」里，已全部跳过。"
                    f"当前共 {total} 张。"
                )
            else:
                yield event.plain_result("没有可保存的图片（扩展名不支持或内容为空）。")
            return
        extra = f"，跳过重复 {result.skipped} 张" if result.skipped else ""
        logger.info(
            "[astrbot_plugin_randommeme] add-images group=%s stored=%d skipped=%d total=%d",
            group_name,
            len(result.stored),
            result.skipped,
            total,
        )
        yield event.plain_result(
            f"已添加 {len(result.stored)} 张到「{group_name}」{extra}，当前共 {total} 张。"
        )

    async def _do_split_import(
        self,
        event: AstrMessageEvent,
        *,
        rows: int,
        cols: int,
        name: str,
        aliases=None,
        source_uploads=None,
    ):
        if aliases is None:
            aliases = []
        if source_uploads is None:
            source_uploads = await self._collect_uploads(event, first_only=True)
        if not source_uploads:
            yield event.plain_result("没有识别到图片，请带图发送或回复一张宫格图。")
            return

        # 同条多图时只切第一张宫格表
        src_name, src_bytes = source_uploads[0]
        try:
            tiles = split_image_bytes(
                src_bytes,
                rows,
                cols,
                name_prefix=name,
                trim_white=True,
            )
        except ValueError as exc:
            logger.warning(
                "[astrbot_plugin_randommeme] split failed name=%s grid=%sx%s: %s",
                name,
                rows,
                cols,
                exc,
            )
            yield event.plain_result(str(exc))
            return

        existed = self.manager.get_group(name) is not None
        if not existed:
            try:
                await self.manager.create_group(name, aliases=list(aliases))
            except ValueError as exc:
                yield event.plain_result(str(exc))
                return
            action = "新建"
        else:
            action = "追加"

        try:
            stored = await self.manager.add_images(
                name, tiles, skip_duplicates=False
            )
        except ValueError as exc:
            yield event.plain_result(str(exc))
            return
        total = self.manager.image_count(name)
        if not stored.stored:
            yield event.plain_result("切割成功但没有可保存的图片。")
            return

        g = self.manager.get_group(name)
        alias_text = ", ".join(g.aliases) if g and g.aliases else "无"
        logger.info(
            "[astrbot_plugin_randommeme] split import action=%s group=%s grid=%sx%s "
            "tiles=%d stored=%d total=%d src=%s",
            action,
            name,
            rows,
            cols,
            len(tiles),
            len(stored.stored),
            total,
            src_name,
        )
        yield event.plain_result(
            f"已{action}「{name}」：{rows}x{cols} 切出 {len(tiles)} 张，"
            f"入库 {len(stored.stored)} 张，当前共 {total} 张；别名：{alias_text}"
        )

    def _is_woken(self, event: AstrMessageEvent, text: str) -> bool:
        extra = str(self.conf.get("extra_prefix") or "")
        if extra and text.startswith(extra):
            return True
        return bool(getattr(event, "is_at_or_wake_command", False))

    def _should_handle(self, event: AstrMessageEvent, text: str) -> bool:
        if self._is_woken(event, text):
            return True
        if not bool(self.conf.get("need_prefix", True)):
            return True
        return False

    def _strip_prefix(self, text: str) -> str:
        extra = str(self.conf.get("extra_prefix") or "")
        if extra and text.startswith(extra):
            return text[len(extra) :].strip()
        return text

    def _build_image_chain(self, path, event=None):
        if not is_image_filename(path, gif_support=self.manager.gif_support):
            return None
        chain = [CompImage.fromFileSystem(path)]
        if event is not None:
            msg_id = getattr(event.message_obj, "message_id", "")
            if msg_id:
                chain.insert(0, Reply(id=str(msg_id)))
        return chain
