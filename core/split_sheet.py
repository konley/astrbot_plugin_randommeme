"""宫格表情表切割：将 N 宫 / RxC 大图拆成多张小图。"""

from __future__ import annotations

import io
import re
import time
from typing import Iterable

_GRID_XY_RE = re.compile(r"^(\d+)\s*[xX×*]\s*(\d+)$")


def parse_grid_spec(token: str) -> tuple[int, int]:
    """解析宫格规格。

    支持：
    - ``16`` / ``9`` / ``4``：完全平方数 → 边长开方（4x4 / 3x3 / 2x2）
    - ``4x4`` / ``3*3`` / ``2×3``：显式行×列

    Returns:
        ``(rows, cols)``，均 >= 1。

    Raises:
        ValueError: 非法规格。
    """
    raw = (token or "").strip()
    if not raw:
        raise ValueError("缺少宫格规格（如 16 或 4x4）")

    m = _GRID_XY_RE.match(raw)
    if m:
        rows, cols = int(m.group(1)), int(m.group(2))
        if rows < 1 or cols < 1:
            raise ValueError(f"宫格行列必须 >= 1: {raw}")
        if rows * cols > 256:
            raise ValueError(f"宫格过大（最多 256 格）: {raw}")
        return rows, cols

    if not raw.isdigit():
        raise ValueError(f"无法解析宫格规格: {raw}（示例：16 或 4x4）")
    total = int(raw)
    if total < 1:
        raise ValueError(f"宫格数必须 >= 1: {raw}")
    if total > 256:
        raise ValueError(f"宫格过大（最多 256 格）: {raw}")
    side = int(total**0.5)
    if side * side != total:
        raise ValueError(
            f"宫格数 {total} 不是完全平方，请改用 行x列（如 2x3）或 4/9/16/25"
        )
    return side, side


def parse_split_args(tokens: list[str]) -> tuple[tuple[int, int], str, list[str]]:
    """解析「分割」参数：``<宫格> <名称> [别名…]``。

    别名可用空格或英文逗号分隔，例如 ``核弹,盒盒`` / ``核弹 盒盒``。
    """
    if len(tokens) < 2:
        raise ValueError("用法：表情 分割 <宫格> <名称> [别名…]（需带图或回复带图）")
    grid = parse_grid_spec(tokens[0])
    name = tokens[1].strip()
    if not name:
        raise ValueError("组别名称不能为空")
    aliases = _flatten_aliases(tokens[2:])
    return grid, name, aliases


def _flatten_aliases(parts: Iterable[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for part in parts:
        for piece in re.split(r"[,，]", str(part)):
            alias = piece.strip()
            if not alias:
                continue
            key = alias.casefold()
            if key in seen:
                continue
            seen.add(key)
            out.append(alias)
    return out


def _trim_near_white(im, thr: int = 245, pad: int = 4):
    """裁掉近白/透明边；失败则返回原图。"""
    try:
        from PIL import Image  # noqa: F401
    except ImportError:
        return im

    rgba = im.convert("RGBA")
    w, h = rgba.size
    pixels = rgba.load()
    min_x, min_y, max_x, max_y = w, h, -1, -1
    for y in range(h):
        for x in range(w):
            r, g, b, a = pixels[x, y]
            if a <= 10:
                continue
            if r > thr and g > thr and b > thr:
                continue
            if x < min_x:
                min_x = x
            if y < min_y:
                min_y = y
            if x > max_x:
                max_x = x
            if y > max_y:
                max_y = y
    if max_x < min_x or max_y < min_y:
        return im
    left = max(0, min_x - pad)
    upper = max(0, min_y - pad)
    right = min(w, max_x + 1 + pad)
    lower = min(h, max_y + 1 + pad)
    return rgba.crop((left, upper, right, lower))


def split_image_bytes(
    content: bytes,
    rows: int,
    cols: int,
    *,
    name_prefix: str = "tile",
    trim_white: bool = True,
) -> list[tuple[str, bytes]]:
    """将一张图按 ``rows x cols`` 均分，返回 PNG uploads。

    Raises:
        ValueError: 图片无法打开 / 尺寸过小 / 缺依赖。
    """
    try:
        from PIL import Image
    except ImportError as exc:
        raise ValueError("服务器未安装 Pillow，无法切割宫格图") from exc

    if rows < 1 or cols < 1:
        raise ValueError("宫格行列必须 >= 1")

    try:
        im = Image.open(io.BytesIO(content))
        im.load()
    except Exception as exc:
        raise ValueError(f"无法解析图片: {exc}") from exc

    if getattr(im, "is_animated", False):
        im.seek(0)
    im = im.convert("RGBA")
    w, h = im.size
    if w < cols or h < rows:
        raise ValueError(f"图片尺寸 {w}x{h} 过小，无法切成 {rows}x{cols}")

    cell_w, cell_h = w // cols, h // rows
    if cell_w < 1 or cell_h < 1:
        raise ValueError(f"切割后单格过小: {rows}x{cols} on {w}x{h}")

    safe_prefix = re.sub(r"[^A-Za-z0-9_\-\u4e00-\u9fff]", "_", name_prefix).strip(
        "._"
    ) or "tile"
    ts = int(time.time())
    uploads: list[tuple[str, bytes]] = []
    for r in range(rows):
        for c in range(cols):
            left = c * cell_w
            upper = r * cell_h
            right = left + cell_w if c < cols - 1 else w
            lower = upper + cell_h if r < rows - 1 else h
            tile = im.crop((left, upper, right, lower))
            if trim_white:
                tile = _trim_near_white(tile)
            buf = io.BytesIO()
            tile.save(buf, format="PNG")
            filename = f"{safe_prefix}_{r + 1:02d}_{c + 1:02d}_{ts}.png"
            uploads.append((filename, buf.getvalue()))
    return uploads
