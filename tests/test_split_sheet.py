"""Tests for grid sheet split helpers and manage split flow."""

from __future__ import annotations

import io
from types import SimpleNamespace

import pytest
from PIL import Image

from astrbot_plugin_randommeme.core.split_sheet import (
    parse_grid_spec,
    parse_split_args,
    split_image_bytes,
)
from astrbot_plugin_randommeme.main import HELP_TEXT, RandomMemePlugin


def test_parse_grid_spec_square_and_explicit():
    assert parse_grid_spec("16") == (4, 4)
    assert parse_grid_spec("9") == (3, 3)
    assert parse_grid_spec("4x4") == (4, 4)
    assert parse_grid_spec("2*3") == (2, 3)
    assert parse_grid_spec("2×3") == (2, 3)


def test_parse_grid_spec_rejects_bad():
    with pytest.raises(ValueError):
        parse_grid_spec("15")
    with pytest.raises(ValueError):
        parse_grid_spec("")
    with pytest.raises(ValueError):
        parse_grid_spec("0")


def test_parse_split_args_aliases_comma():
    grid, name, aliases = parse_split_args(["16", "黄豆", "核弹,盒盒"])
    assert grid == (4, 4)
    assert name == "黄豆"
    assert aliases == ["核弹", "盒盒"]

    grid, name, aliases = parse_split_args(["4x4", "黄豆", "核弹", "盒盒"])
    assert grid == (4, 4)
    assert aliases == ["核弹", "盒盒"]


def _make_grid_png(rows: int = 4, cols: int = 4, cell: int = 32) -> bytes:
    im = Image.new("RGB", (cols * cell, rows * cell), (255, 255, 255))
    # paint distinct color per cell
    for r in range(rows):
        for c in range(cols):
            color = ((r * 40 + 20) % 256, (c * 50 + 30) % 256, 120)
            for y in range(r * cell + 2, (r + 1) * cell - 2):
                for x in range(c * cell + 2, (c + 1) * cell - 2):
                    im.putpixel((x, y), color)
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def test_split_image_bytes_16():
    content = _make_grid_png()
    tiles = split_image_bytes(content, 4, 4, name_prefix="黄豆")
    assert len(tiles) == 16
    for name, data in tiles:
        assert name.endswith(".png")
        assert data.startswith(b"\x89PNG")
        assert "黄豆" in name


def _make_plugin(conf: dict) -> RandomMemePlugin:
    ctx = SimpleNamespace(register_web_api=lambda *a, **k: None)
    return RandomMemePlugin(ctx, conf)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_cmd_split_create_and_append(isolated_plugin_data):
    conf = {"gif_support": True, "admin_only_manage": False}
    plugin = _make_plugin(conf)
    await plugin.manager.load()

    png = _make_grid_png()

    class ImageComp:
        def __init__(self, data: bytes):
            self._data = data
            self.path = ""
            self.url = ""
            self.file = ""

        async def convert_to_file_path(self) -> str:
            p = isolated_plugin_data / "sheet.png"
            p.write_bytes(self._data)
            return str(p)

    event = SimpleNamespace(
        plain_result=lambda s: s,
        is_admin=lambda: True,
        get_messages=lambda: [ImageComp(png)],
        message_obj=None,
        get_message_str=lambda: "/表情 分割 16 黄豆 核弹,盒盒",
    )

    results = []
    async for r in plugin.cmd_split(event, "16 黄豆 核弹,盒盒"):
        results.append(r)
    assert any("新建" in str(x) for x in results)
    g = plugin.manager.get_group("黄豆")
    assert g is not None
    assert g.aliases == ["核弹", "盒盒"]
    assert plugin.manager.image_count("黄豆") == 16

    # 主键已存在 → 追加，不改别名
    results = []
    async for r in plugin.cmd_split(event, "16 黄豆 别的别名"):
        results.append(r)
    assert any("追加" in str(x) for x in results)
    g = plugin.manager.get_group("黄豆")
    assert g is not None
    assert g.aliases == ["核弹", "盒盒"]
    assert plugin.manager.image_count("黄豆") == 32


def test_help_mentions_split():
    assert "表情 分割" in HELP_TEXT
