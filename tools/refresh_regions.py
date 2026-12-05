"""Offline rectangle plans for the verified 26 °C DU/GU profile."""
from dataclasses import dataclass
from itertools import accumulate

from PIL import Image


PHASES = {'DU': 22, 'GU': 38}


def change_kind(pair):
    old, new = divmod(pair, 16)
    if old == new:
        return 0
    return 1 if new in (0, 15) else 2


# 0 = unchanged, 1 = changed and DU covers it, 2 = changed and needs GU.
CHANGE_KINDS = tuple(change_kind(pair) for pair in range(256))


@dataclass(frozen=True)
class Region:
    mode: str
    box: tuple[int, int, int, int]  # left, top, right (exclusive), bottom (exclusive)

    @property
    def area(self):
        x0, y0, x1, y1 = self.box
        return (x1-x0) * (y1-y0)

    @property
    def pixel_phases(self):
        return self.area * PHASES[self.mode]


def union_box(a, b):
    return min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3])


def line_boxes(changes, axis):
    """Bounding box of the changed pixels on each nonempty row or column."""
    rows = changes if axis == 1 else changes.transpose(Image.Transpose.TRANSPOSE)
    for y, occupied in enumerate(rows.getprojection()[1]):
        if occupied:
            left, _, right, _ = rows.crop((0, y, rows.width, y+1)).getbbox()
            if axis == 1:
                yield left, y, right, y+1
            else:
                yield y, left, y+1, right


def plan_regions(pairs):
    """Best of one tight box and DU/GU pairs separated by one axis-aligned cut."""
    changes = pairs.point(CHANGE_KINDS)
    bounds = changes.getbbox()
    if bounds is None:
        return ()
    gray = changes.point([0, 0, 255] + [0]*253).getbbox()
    if gray is None:
        return (Region('DU', bounds),)

    best = (Region('GU', bounds),)
    best_cost = best[0].pixel_phases
    for axis in (1, 0):
        lines = list(line_boxes(changes, axis))
        prefixes = accumulate(lines, union_box)
        suffixes = list(accumulate(reversed(lines), union_box))
        suffixes.reverse()
        for low, high in zip(prefixes, suffixes[1:]):
            if low[axis+2] <= gray[axis]:
                fast, gray_side = low, high
            elif high[axis] >= gray[axis+2]:
                fast, gray_side = high, low
            else:
                continue
            proposal = (Region('DU', fast), Region('GU', gray_side))
            cost = sum(r.pixel_phases for r in proposal)
            if cost < best_cost:
                best, best_cost = proposal, cost
    return best
