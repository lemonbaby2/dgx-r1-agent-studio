# -*- coding: utf-8 -*-
"""生成 app.ico（256x256，PNG 内嵌），纯标准库，不依赖 PIL。"""
import struct
import zlib
from pathlib import Path

S = 256


def px(x, y):
    """深蓝底 + 中心橙色圆环 + 对角强调，风格贴近 Studio 深色侧栏。"""
    cx = cy = (S - 1) / 2.0
    dx, dy = x - cx, y - cy
    d = (dx * dx + dy * dy) ** 0.5
    # 圆角方块
    r = 44
    inside = (r <= x <= S - 1 - r or r <= y <= S - 1 - r or
              ((min(x, S - 1 - x) - r) ** 2 + (min(y, S - 1 - y) - r) ** 2) <= r * r)
    if not inside:
        return (0, 0, 0, 0)
    # 渐变底
    t = (x + y) / (2.0 * S)
    base = (int(18 + 22 * t), int(28 + 34 * t), int(56 + 62 * t), 255)
    # 外环
    if 86 <= d <= 104:
        return (255, 150, 46, 255)
    # 内圆
    if d <= 52:
        return (int(255), int(196), int(96), 255)
    # 右侧竖条（R1 的一竖）
    if 168 <= x <= 190 and 86 <= y <= 172:
        return (255, 255, 255, 235)
    return base


rows = []
for y in range(S):
    row = bytearray([0])          # filter type 0
    for x in range(S):
        row += bytes(px(x, y))
    rows.append(bytes(row))
raw = b"".join(rows)


def chunk(tag, data):
    return (struct.pack(">I", len(data)) + tag + data +
            struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))


png = (b"\x89PNG\r\n\x1a\n" +
       chunk(b"IHDR", struct.pack(">IIBBBBB", S, S, 8, 6, 0, 0, 0)) +
       chunk(b"IDAT", zlib.compress(raw, 9)) +
       chunk(b"IEND", b""))

ico = (struct.pack("<HHH", 0, 1, 1) +
       struct.pack("<BBBBHHII", 0, 0, 0, 0, 1, 32, len(png), 22) + png)

out = Path(__file__).with_name("app.ico")
out.write_bytes(ico)
print("WROTE", out, len(ico), "bytes")
