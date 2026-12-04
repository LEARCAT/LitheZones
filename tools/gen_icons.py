#!/usr/bin/env python3
"""托盘图标 = 0.5.67 启动器图标（蓝色底板 + 白色空心描边四宫格）的高清重绘。

启动器图标本身（assets/lithezones.svg + assets/app-icons/*.png）保持
0.5.67 原版，直接从 deb 提取，本脚本不覆盖。托盘位图沿用同一套几何，
按 16 倍超采样逐档原生绘制，14~128px 都有独立点阵，不缩放低分辨率图。

用法：python3 tools/gen_icons.py
"""
from pathlib import Path

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "assets" / "argb"
SIZES = (14, 16, 22, 24, 32, 48, 64, 96, 128)

# assets/lithezones.svg（0.5.67 启动器）的 64x64 几何。
SVG_SIZE = 64.0
BLUE = (47, 111, 237, 255)      # #2f6fed
WHITE = (255, 255, 255, 255)
SS = 16                         # 每档 16 倍超采样后缩小，小尺寸边缘更利落


def draw_icon(size):
    """按 0.5.67 启动器 SVG 几何逐尺寸重绘，不缩放任何低分辨率位图。"""
    canvas = size * SS
    scale = canvas / SVG_SIZE
    p = lambda v: int(round(v * scale))
    im = Image.new("RGBA", (canvas, canvas), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)

    # 蓝色圆角底板：viewBox 0 0 64 64，rx=14。
    d.rounded_rectangle((0, 0, canvas - 1, canvas - 1),
                        radius=p(14), fill=BLUE)

    # 四个白色空心方块。SVG 里是 18x18 路径 + 4px 居中描边：
    # 外沿扩 2px（11-2=9）、内沿缩 2px（11+2=13），用外白内蓝两层还原，
    # 比直接用 PIL outline 更贴近 SVG 视觉。
    for x, y in ((11, 11), (35, 11), (11, 35), (35, 35)):
        d.rounded_rectangle((p(x - 2), p(y - 2), p(x + 20) - 1, p(y + 20) - 1),
                            radius=p(5), fill=WHITE)
        d.rounded_rectangle((p(x + 2), p(y + 2), p(x + 16) - 1, p(y + 16) - 1),
                            radius=p(1), fill=BLUE)
    return im.resize((size, size), Image.Resampling.LANCZOS)


def write_argb(im, path):
    px = im.load()
    with open(path, "wb") as f:
        for y in range(im.height):
            for x in range(im.width):
                r, g, b, a = px[x, y]
                f.write(bytes((b, g, r, a)))  # QImage ARGB32 小端 = BGRA


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    for theme in ("light", "dark"):
        for size in SIZES:
            im = draw_icon(size)
            im.save(OUT / f"status-{theme}-{size}.png")
            write_argb(im, OUT / f"status-{theme}-{size}.argb")
    print("已生成 %d 档托盘 PNG/ARGB（0.5.67 启动器空心几何，16 倍超采样）" %
          (len(SIZES) * 2))


if __name__ == "__main__":
    main()
