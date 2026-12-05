"""Compare two static PNGs for the NST 1.1.2 normal RGB565 path at 26 °C."""
import argparse
import os
import struct
import sys
import tempfile
import zlib
from bisect import bisect_left
from dataclasses import dataclass
from pathlib import Path

import png
from PIL import Image, ImageChops, ImageDraw

from refresh_regions import CHANGE_KINDS, PHASES, Region, plan_regions


# Inclusive upper thresholds in the stock daemon's gray lookup (0xc524–0xc5d4).
LIMITS = (9, 18, 36, 54, 72, 90, 108, 127, 145, 163, 180, 197, 215, 233, 244)
GRAY = bytes(bisect_left(LIMITS, value) for value in range(256))
DU_ACTIVE = (22, 108, 109)
DU_HOLD = (228, 93, 47)


def stock_gray(red, green, blue):
    # Framebuffer red/green/blue use 5/6/5 bits. The stock LUT uses these weights.
    value = (234 * (red & 248) + 1202 * (green & 252) + 612 * (blue & 248)) >> 11
    return GRAY[value]


def load_levels(path, expected_size=None):
    with path.open('rb') as stream:
        with Image.open(stream, formats=['PNG']) as header:
            if header.is_animated:
                raise ValueError(f'{path.name} 是动画，请提供单帧 PNG')
            if expected_size is not None and header.size != expected_size:
                raise ValueError(f'两张图尺寸不同：旧图 {expected_size}，新图 {header.size}')
        stream.seek(0)
        # Expand the palette and transparency key at the original bit depth
        # before reducing to RGBA8, including for 16-bit PNGs.
        width, height, rows, _ = png.Reader(file=stream).asRGBA8()
        levels = bytearray()
        for row in rows:
            if len(row) != width * 4:
                raise ValueError(f'{path.name} 的像素行长度有误')
            for r, g, b, alpha in struct.iter_unpack('4B', bytes(row)):
                if alpha != 255:
                    white = 255 * (255 - alpha) + 127
                    r = (r * alpha + white) // 255
                    g = (g * alpha + white) // 255
                    b = (b * alpha + white) // 255
                levels.append(stock_gray(r, g, b))
        if len(levels) != width * height:
            raise ValueError(f'{path.name} 的像素数量有误')
        return Image.frombytes('L', (width, height), bytes(levels))


@dataclass
class Preflight:
    pairs: Image.Image  # high nibble: previous device gray; low nibble: new gray
    changed: int
    du_missed: int

    @property
    def mode(self):
        if self.changed == 0:
            return 'SKIP'
        return 'GU' if self.du_missed else 'DU'

    def save_overlay(self, path, regions=()):
        palette = []
        for pair in range(256):
            new = pair % 16
            kind = CHANGE_KINDS[pair]
            if regions:
                color = (17 * new,) * 3
            elif kind == 0:
                color = (225 + 2 * new,) * 3
            else:
                color = DU_ACTIVE if kind == 1 else DU_HOLD
            palette.extend(color)
        image = Image.frombytes('P', self.pairs.size, self.pairs.tobytes())
        image.putpalette(palette)
        if regions:
            image = image.convert('RGB')
            draw = ImageDraw.Draw(image)
            for region in regions:
                x0, y0, x1, y1 = region.box
                color = '#1954AC' if region.mode == 'DU' else '#963D8A'
                draw.rectangle((x0, y0, x1-1, y1-1), outline=color)
            # Keep even the missed pixels that coincide with a rectangle edge visible.
            misses = self.pairs.point([255 if k == 2 else 0 for k in CHANGE_KINDS])
            image.paste(DU_HOLD, mask=misses)
        # Publish a complete PNG without replacing an input or another run's output.
        with tempfile.TemporaryDirectory(dir=path.parent) as folder:
            ready = Path(folder) / 'overlay.png'
            image.save(ready)
            if os.name == 'nt':
                ready.rename(path)  # Windows rename fails if the destination exists.
            else:
                os.link(ready, path)


def check_pages(old_path, new_path):
    old = load_levels(old_path)
    new = load_levels(new_path, expected_size=old.size)
    pairs = ImageChops.add(old.point(lambda gray: min(255, gray * 16)), new)
    _, covered, missed = pairs.point(CHANGE_KINDS).histogram()[:3]
    return Preflight(pairs, covered + missed, missed)


def print_region_plan(result, regions):
    if not regions:
        print('区域方案：没有变化像素，0 次请求。')
        return
    print('区域候选（原图坐标，右、下边界不含）：')
    for region in regions:
        counts = result.pairs.crop(region.box).point(CHANGE_KINDS).histogram()
        print(f'  {region.mode} {region.box}  矩形 {region.area:,} 像素，'
              f'需变化 {counts[1]+counts[2]:,}，其中需 GU {counts[2]:,}')
    whole = Region('GU', (0, 0, *result.pairs.size))
    tight = Region(result.mode, result.pairs.point(CHANGE_KINDS).getbbox())
    print('方案 / 请求数 / 矩形面积和 / 面积×模式相位数之和 / 串行名义相位数')
    comparisons = [('整页 GU', (whole,)), ('单个紧框', (tight,))]
    if len(regions) == 2:
        comparisons.append(('同样两框均用 GU', tuple(Region('GU', r.box) for r in regions)))
    for name, plan in [*comparisons, ('区域候选', regions)]:
        print(f'  {name}  {len(plan)}  {sum(r.area for r in plan):,}  '
              f'{sum(r.pixel_phases for r in plan):,}  {sum(PHASES[r.mode] for r in plan)}')
    print('候选按矩形面积×相位数挑选。实际耗时和能耗仍待测。')


def main():
    if sys.platform == 'win32':
        for stream in (sys.stdout, sys.stderr):
            if not stream.isatty():
                stream.reconfigure(encoding='utf-8')
    parser = argparse.ArgumentParser(description='Nook 1.1.2 页面刷新预检（26 °C，透明处合成到白底）')
    parser.add_argument('old', type=Path, help='已正确显示的旧页 PNG')
    parser.add_argument('new', type=Path, help='同尺寸的目标页 PNG')
    parser.add_argument('--overlay', type=Path, metavar='PNG', help='保存像素标记图到新文件')
    parser.add_argument('--regions', action='store_true', help='比较整页 GU 与最多两个不重叠的刷新矩形')
    args = parser.parse_args()
    try:
        result = check_pages(args.old, args.new)
        regions = plan_regions(result.pairs) if args.regions else ()
        if args.overlay:
            result.save_overlay(args.overlay, regions)
    except FileExistsError:
        parser.exit(2, f'标记图路径已存在：{args.overlay}\n')
    except (OSError, ValueError, zlib.error, png.Error, Image.DecompressionBombError) as exc:
        parser.exit(2, f'预检失败：{exc}\n')
    width, height = result.pairs.size
    label = '单模式建议' if args.regions else '建议'
    print(f'{label} {result.mode}  |  {width}×{height}  |  需变化 {result.changed} 个像素')
    print(f'DU 有驱动码 {result.changed - result.du_missed}，全保持 {result.du_missed}；'
          f'GU 有驱动码 {result.changed}（仅统计需变化像素）。')
    if args.regions:
        print_region_plan(result, regions)
    if args.overlay:
        if regions:
            print(f'区域图 {args.overlay}（背景为目标灰阶；蓝框 DU，紫框 GU，橙点为需要 GU 的变化像素）')
        else:
            print(f'标记图 {args.overlay}（橙：DU 全保持，青：DU 有驱动，浅灰/白：未变）')


if __name__ == '__main__':
    main()
