"""extract_image_uploads：多图 / 引用 / 合并转发 / 嵌套 / 去重 的端到端用例。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from astrbot_plugin_randommeme.core.images import extract_image_uploads

PNG = b"\x89PNG\r\n\x1a\n" + b"payload"
JPG = b"\xff\xd8\xff" + b"payload"


class Image:
    def __init__(self, path: str) -> None:
        self.url = ""
        self.file = path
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


class FakeBot:
    def __init__(self, responses: dict) -> None:
        self.responses = responses
        self.api = SimpleNamespace(call_action=self._call_action)

    async def _call_action(self, action: str, **params):
        target = str(params.get("message_id") or params.get("id") or "")
        payload = (self.responses.get(action) or {}).get(target)
        if payload is None:
            raise RuntimeError("not found")
        return payload


def make_event(components, responses=None) -> SimpleNamespace:
    return SimpleNamespace(
        get_messages=lambda: list(components),
        message_obj=None,
        bot=FakeBot(responses or {}),
    )


def write(path, content: bytes):
    path.write_bytes(content)
    return str(path)


@pytest.mark.asyncio
async def test_multi_image_message_stores_all(tmp_path):
    a = write(tmp_path / "a.png", PNG)
    b = write(tmp_path / "b.jpg", JPG)
    uploads = await extract_image_uploads(make_event([Image(a), Image(b)]))
    assert len(uploads) == 2
    assert {name.split("_")[-1] for name, _ in uploads} == {"a.png", "b.jpg"}


@pytest.mark.asyncio
async def test_identical_content_collapses_in_one_batch(tmp_path):
    a = write(tmp_path / "a.png", PNG)
    b = write(tmp_path / "copy.png", PNG)
    uploads = await extract_image_uploads(make_event([Image(a), Image(b)]))
    assert len(uploads) == 1


@pytest.mark.asyncio
async def test_quoted_forward_images_are_collected(tmp_path):
    a = write(tmp_path / "q1.png", PNG)
    b = write(tmp_path / "q2.jpg", JPG)
    responses = {
        "get_msg": {
            "901": {"data": {"message": [seg("forward", id="f9")]}},
        },
        "get_forward_msg": {
            "f9": {
                "data": {
                    "messages": [
                        {"sender": {"nickname": "u"}, "message": [seg("image", file=a)]},
                        {"sender": {"nickname": "u"}, "message": [seg("image", file=b)]},
                    ]
                }
            }
        },
    }
    uploads = await extract_image_uploads(make_event([Reply("901")], responses))
    assert len(uploads) == 2


@pytest.mark.asyncio
async def test_nested_forward_inside_forward(tmp_path):
    deep = write(tmp_path / "deep.png", PNG)
    responses = {
        "get_forward_msg": {
            "outer": {
                "data": {
                    "messages": [
                        {"sender": {"nickname": "u"}, "message": [seg("forward", id="inner")]},
                    ]
                }
            },
            "inner": {
                "data": {
                    "messages": [
                        {"sender": {"nickname": "u"}, "message": [seg("image", file=deep)]},
                    ]
                }
            },
        }
    }
    uploads = await extract_image_uploads(make_event([Forward("outer")], responses))
    assert len(uploads) == 1
    assert uploads[0][1] == PNG


@pytest.mark.asyncio
async def test_max_images_cap(tmp_path):
    refs = [write(tmp_path / f"{i}.png", PNG + bytes([i])) for i in range(3)]
    uploads = await extract_image_uploads(
        make_event([Image(p) for p in refs]), max_images=2
    )
    assert len(uploads) == 2


@pytest.mark.asyncio
async def test_unknown_extension_is_sniffed(tmp_path):
    odd = write(tmp_path / "photo.image", PNG)
    uploads = await extract_image_uploads(make_event([Image(odd)]))
    assert uploads[0][0].endswith(".png")


@pytest.mark.asyncio
async def test_bare_file_id_is_resolved_via_get_image(tmp_path):
    local = write(tmp_path / "resolved.png", PNG)

    class ResolvingBot:
        def __init__(self) -> None:
            self.api = SimpleNamespace(call_action=self._call_action)
            self.actions: list[str] = []

        async def _call_action(self, action: str, **params):
            self.actions.append(action)
            if action == "get_image" and params.get("file") == "ABCDEF.image":
                return {"status": "ok", "data": {"url": local}}
            raise RuntimeError("unsupported")

    event = SimpleNamespace(
        get_messages=lambda: [Image("ABCDEF.image")],
        message_obj=None,
        bot=ResolvingBot(),
    )
    uploads = await extract_image_uploads(event)
    assert len(uploads) == 1
    assert uploads[0][1] == PNG
    assert "get_image" in event.bot.actions


@pytest.mark.asyncio
async def test_missing_file_is_skipped(tmp_path):
    uploads = await extract_image_uploads(
        make_event([Image(str(tmp_path / "gone.png"))])
    )
    assert uploads == []

