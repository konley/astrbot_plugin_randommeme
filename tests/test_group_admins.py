"""Tests for per-group meme admins and the owner-only admin command."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from astrbot_plugin_randommeme.core.group_admins import (
    GroupAdminStore,
    mask_qq,
    normalize_qq,
)
from astrbot_plugin_randommeme.main import HELP_TEXT, RandomMemePlugin


def _make_plugin(conf: dict) -> RandomMemePlugin:
    ctx = SimpleNamespace(register_web_api=lambda *a, **k: None)
    return RandomMemePlugin(ctx, conf)  # type: ignore[arg-type]


class FakeAt:
    def __init__(self, qq):
        self.qq = qq


class FakeEvent:
    def __init__(
        self,
        sender="1000000001",
        group="200000001",
        *,
        admin=False,
        messages=None,
        message_str="/表情 管理员",
        self_id="999999999",
    ):
        self.sender = sender
        self.group = group
        self.admin = admin
        self.messages = messages or []
        self.message_str = message_str
        self.self_id = self_id

    def get_sender_id(self):
        return self.sender

    def get_group_id(self):
        return self.group

    def get_self_id(self):
        return self.self_id

    def get_messages(self):
        return self.messages

    def get_message_str(self):
        return self.message_str

    def is_admin(self):
        return self.admin

    def plain_result(self, text):
        return text


def _base_conf() -> dict:
    return {
        "gif_support": True,
        "exact_match": True,
        "admin_only_manage": True,
        "admin_whitelist_enabled": True,
        "admin_whitelist": ["1000000002", "100000003"],
        "owner_qqs": ["1000000001"],
    }


def test_mask_qq():
    assert mask_qq("1000000002") == "10******02"
    assert mask_qq(100000003) == "10*****03"
    assert mask_qq("12345") == "12*45"
    assert mask_qq("1234") == "****"
    assert mask_qq("") == ""


def test_normalize_qq():
    assert normalize_qq("1000000002") == "1000000002"
    assert normalize_qq(1000000002) == "1000000002"
    assert normalize_qq("QQ: 1000000002") == "1000000002"
    assert normalize_qq("1000000002.0") == "1000000002"
    assert normalize_qq("1234") == ""
    assert normalize_qq("@张三") == ""
    assert normalize_qq(None) == ""


@pytest.mark.asyncio
async def test_group_admin_store_persistence(isolated_plugin_data):
    store = GroupAdminStore()
    await store.load()
    assert await store.add("200000001", "1000000002") is True
    assert await store.add("200000001", "1000000002.0") is False
    assert store.list("200000001") == ["1000000002"]
    assert store.contains("200000001", 1000000002)
    assert store.list("111111111") == []

    reloaded = GroupAdminStore()
    await reloaded.load()
    assert reloaded.list("200000001") == ["1000000002"]
    assert await reloaded.remove("200000001", "1000000002") is True
    assert await reloaded.remove("200000001", "1000000002") is False
    assert reloaded.list("200000001") == []


@pytest.mark.asyncio
async def test_group_admin_command_owner_only(isolated_plugin_data):
    plugin = _make_plugin(_base_conf())
    await plugin.manager.load()
    await plugin.group_admins.load()

    # 白名单管理员不是主人 -> 拒绝
    other_admin = FakeEvent(sender="1000000002")
    results = [r async for r in plugin.cmd_group_admin(other_admin, "")]
    assert results and "仅机器主人可用" in results[0]

    # AstrBot 管理员但不是主人 -> 拒绝
    console_admin = FakeEvent(sender="88888888", admin=True)
    results = [r async for r in plugin.cmd_group_admin(console_admin, "")]
    assert results and "仅机器主人可用" in results[0]

    # 主人查看空列表
    owner = FakeEvent(sender="1000000001")
    results = [r async for r in plugin.cmd_group_admin(owner, "")]
    assert results and "暂无" in results[0]

    # 私聊不可用
    private_owner = FakeEvent(sender="1000000001", group="")
    results = [r async for r in plugin.cmd_group_admin(private_owner, "")]
    assert results and "群聊" in results[0]


@pytest.mark.asyncio
async def test_group_admin_add_view_delete_masked(isolated_plugin_data):
    plugin = _make_plugin(_base_conf())
    await plugin.manager.load()
    await plugin.group_admins.load()

    owner = FakeEvent(sender="1000000001")
    results = [r async for r in plugin.cmd_group_admin(owner, "添加 1000000002")]
    assert results == ["已添加本群表情管理员：10******02"]
    assert "1000000002" not in results[0]

    # 通过 @ 提及添加（机器人自己被 @ 时应忽略）
    at_event = FakeEvent(
        sender="1000000001",
        messages=[FakeAt("999999999"), FakeAt(100000003)],
        message_str="/表情 管理员 添加 [At:100000003]",
    )
    results = [r async for r in plugin.cmd_group_admin(at_event, "添加")]
    assert results == ["已添加本群表情管理员：10*****03"]
    assert plugin.group_admins.list("200000001") == ["1000000002", "100000003"]

    results = [r async for r in plugin.cmd_group_admin(owner, "")]
    assert results
    text = results[0]
    assert "10******02" in text and "10*****03" in text
    assert "1000000002" not in text and "100000003" not in text

    results = [r async for r in plugin.cmd_group_admin(owner, "删除 1000000002")]
    assert results == ["已删除本群表情管理员：10******02"]
    assert plugin.group_admins.list("200000001") == ["100000003"]

    results = [r async for r in plugin.cmd_group_admin(owner, "删除 1000000002")]
    assert "不是本群表情管理员" in results[0]


@pytest.mark.asyncio
async def test_group_admin_can_manage_only_in_own_group(isolated_plugin_data):
    plugin = _make_plugin(_base_conf())
    await plugin.manager.load()
    await plugin.group_admins.load()
    await plugin.group_admins.add("200000001", "3333333333")

    in_group = FakeEvent(sender="3333333333", group="200000001")
    other_group = FakeEvent(sender="3333333333", group="111111111")
    assert plugin._manage_allowed(in_group) is True
    assert plugin._manage_allowed(other_group) is False


def test_help_text_has_admin_commands():
    for phrase in ("表情 管理员", "表情 管理员 添加", "表情 管理员 删除"):
        assert phrase in HELP_TEXT
