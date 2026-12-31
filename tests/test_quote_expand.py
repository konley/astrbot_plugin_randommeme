"""引用 / 合并转发 / 嵌套展开的收集器单测（不依赖 AstrBot 运行时）。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from astrbot_plugin_randommeme.core.quote_expand import (
    ImageRefCollector,
    collect_image_refs,
)


class Image:
    def __init__(self, ref: str) -> None:
        self.url = ref
        self.file = ""
        self.path = ""


class Reply:
    def __init__(self, mid: str, chain=None) -> None:
        self.id = mid
        self.chain = list(chain or [])


class Forward:
    def __init__(self, fid: str) -> None:
        self.id = fid


def seg(seg_type: str, **data) -> dict:
    return {"type": seg_type, "data": data}


def msg_payload(*segments) -> dict:
    return {"status": "ok", "data": {"message": list(segments)}}


def forward_payload(*node_messages) -> dict:
    return {
        "status": "ok",
        "data": {
            "messages": [
                {"sender": {"nickname": f"u{i}"}, "message": list(segs)}
                for i, segs in enumerate(node_messages)
            ]
        },
    }


class FakeBot:
    def __init__(self, responses: dict) -> None:
        self.responses = responses
        self.calls: list[tuple[str, str]] = []
        self.api = SimpleNamespace(call_action=self._call_action)

    async def _call_action(self, action: str, **params):
        target = str(params.get("message_id") or params.get("id") or "")
        self.calls.append((action, target))
        payload = (self.responses.get(action) or {}).get(target)
        if payload is None:
            raise RuntimeError(f"{action} {target} 未找到")
        return payload


def make_event(components, responses=None) -> SimpleNamespace:
    return SimpleNamespace(
        get_messages=lambda: list(components),
        message_obj=None,
        bot=FakeBot(responses or {}),
    )


@pytest.mark.asyncio
async def test_collects_images_in_current_message():
    event = make_event([Image("http://cdn/1.png"), Image("http://cdn/2.png")])
    assert await collect_image_refs(event) == ["http://cdn/1.png", "http://cdn/2.png"]


@pytest.mark.asyncio
async def test_collects_images_embedded_in_reply_chain():
    event = make_event([Reply("900", [Image("http://cdn/embedded.png")])])
    refs = await collect_image_refs(event)
    assert refs == ["http://cdn/embedded.png"]


@pytest.mark.asyncio
async def test_reply_without_chain_fetches_quoted_message():
    responses = {"get_msg": {"901": msg_payload(seg("text", text="hi"), seg("image", url="http://cdn/q.png"))}}
    event = make_event([Reply("901")], responses)
    assert await collect_image_refs(event) == ["http://cdn/q.png"]


@pytest.mark.asyncio
async def test_reply_chain_can_nest_another_reply():
    responses = {"get_msg": {"10": msg_payload(seg("image", url="http://cdn/lvl1.png"))}}
    inner = Reply("10")
    middle = Reply("11", [inner, Image("http://cdn/lvl1b.png")])
    event = make_event([middle], responses)
    assert sorted(await collect_image_refs(event)) == [
        "http://cdn/lvl1.png",
        "http://cdn/lvl1b.png",
    ]


@pytest.mark.asyncio
async def test_forward_message_is_expanded():
    responses = {
        "get_forward_msg": {
            "f1": forward_payload(
                [seg("image", url="http://cdn/a.png"), seg("image", url="http://cdn/b.png")],
            )
        }
    }
    event = make_event([Forward("f1")], responses)
    assert await collect_image_refs(event) == [
        "http://cdn/a.png",
        "http://cdn/b.png",
    ]


@pytest.mark.asyncio
async def test_nested_forward_inside_forward_node():
    responses = {
        "get_forward_msg": {
            "f1": forward_payload([seg("text", text="outer"), seg("forward", id="f2")]),
            "f2": forward_payload([seg("image", url="http://cdn/deep.png")]),
        }
    }
    event = make_event([Forward("f1")], responses)
    assert await collect_image_refs(event) == ["http://cdn/deep.png"]


@pytest.mark.asyncio
async def test_nested_reply_inside_forward_node():
    responses = {
        "get_forward_msg": {"f1": forward_payload([seg("reply", id="902")])},
        "get_msg": {"902": msg_payload(seg("image", url="http://cdn/inner.png"))},
    }
    event = make_event([Forward("f1")], responses)
    assert await collect_image_refs(event) == ["http://cdn/inner.png"]


@pytest.mark.asyncio
async def test_reply_cycle_terminates():
    responses = {"get_msg": {"903": msg_payload(seg("reply", id="903"))}}
    event = make_event([Reply("903")], responses)
    assert await collect_image_refs(event) == []
    assert event.bot.calls.count(("get_msg", "903")) == 1


@pytest.mark.asyncio
async def test_fetch_cap_limits_nested_expansion():
    responses = {
        "get_forward_msg": {
            "f1": forward_payload([seg("forward", id="f2")]),
            "f2": forward_payload([seg("image", url="http://cdn/never.png")]),
        }
    }
    event = make_event([Forward("f1")], responses)
    assert await collect_image_refs(event, max_fetch=1) == []


@pytest.mark.asyncio
async def test_depth_zero_only_reads_current_message():
    event = make_event([Reply("904")], {"get_msg": {"904": msg_payload(seg("image", url="http://cdn/x.png"))}})
    assert await collect_image_refs(event, max_depth=0) == []
    assert event.bot.calls == []


@pytest.mark.asyncio
async def test_refs_deduplicate():
    event = make_event(
        [Image("http://cdn/same.png"), Reply("905", [Image("http://cdn/same.png")])],
    )
    assert await collect_image_refs(event) == ["http://cdn/same.png"]


@pytest.mark.asyncio
async def test_component_without_ref_falls_back_to_convert(tmp_path):
    class LazyImage:
        url = ""
        file = ""
        path = ""

        async def convert_to_file_path(self) -> str:
            target = tmp_path / "lazy.png"
            target.write_bytes(b"png")
            return str(target)

    event = make_event([LazyImage()])
    assert await collect_image_refs(event) == [str(tmp_path / "lazy.png")]


@pytest.mark.asyncio
async def test_no_bot_degrades_to_embedded_components():
    event = SimpleNamespace(
        get_messages=lambda: [Reply("906", [Image("http://cdn/only.png")])],
        message_obj=None,
    )
    assert await collect_image_refs(event) == ["http://cdn/only.png"]

