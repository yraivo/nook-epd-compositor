import random
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from PIL import Image

from refresh_preflight import DU_HOLD, check_pages
from refresh_regions import PHASES, Region, plan_regions


def page(rows):
    # Sample gray pairs: 0->0 unchanged; 0->15 needs DU; 0->8 needs GU.
    levels = {'.': 0, 'b': 15, 'g': 8}
    return Image.frombytes('L', (len(rows[0]), len(rows)),
                           bytes(levels[c] for row in rows for c in row))


class RegionTests(unittest.TestCase):
    def test_pure_modes_and_skip(self):
        self.assertEqual(plan_regions(page(['...'])), ())
        self.assertEqual(plan_regions(page(['.b.'])), (Region('DU', (1, 0, 2, 1)),))
        self.assertEqual(plan_regions(page(['g.g'])), (Region('GU', (0, 0, 3, 1)),))
        self.assertEqual(plan_regions(page(['gbg'])), (Region('GU', (0, 0, 3, 1)),))

    def test_vertical_and_horizontal_cuts_at_touching_edges(self):
        self.assertEqual(plan_regions(page(['bg'])),
                         (Region('DU', (0, 0, 1, 1)), Region('GU', (1, 0, 2, 1))))
        self.assertEqual(plan_regions(page(['g', 'b'])),
                         (Region('DU', (0, 1, 1, 2)), Region('GU', (0, 0, 1, 1))))

    def test_checker_and_cli(self):
        root = Path(__file__).resolve().parents[1]
        targets = root/'artifacts'/'targets'
        old, new = targets/'03-checker.png', targets/'04-checker-inverse.png'
        result = check_pages(old, new)
        plan = plan_regions(result.pairs)
        self.assertEqual(plan, (Region('DU', (60, 220, 540, 700)), Region('GU', (136, 32, 384, 100))))
        self.assertEqual(sum(r.pixel_phases for r in plan), 5709632)
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp)/'regions.png'
            run = subprocess.run([sys.executable, str(root/'tools'/'refresh_preflight.py'),
                                  str(old), str(new), '--regions', '--overlay', str(output)],
                                 capture_output=True, encoding='utf-8', timeout=20)
            self.assertEqual(run.returncode, 0, run.stderr)
            self.assertIn('18,240,000', run.stdout)
            self.assertIn('5,709,632', run.stdout)
            with Image.open(output) as im:
                self.assertEqual(im.size, result.pairs.size)
                self.assertEqual(im.getpixel((60, 220)), (25, 84, 172))
                self.assertEqual(sum(v == DU_HOLD for v in im.getdata()), 146)

    def test_against_brute_force_single_cut(self):
        rng = random.Random(7)
        width, height = 9, 6
        for _ in range(150):
            raw = [rng.choice([0, 0xff, 0, 15, 0xf0, 0x18]) for _ in range(width*height)]
            im = Image.frombytes('L', (width, height), bytes(raw))
            plan = plan_regions(im)
            changed = {(i % width, i // width): v % 16 for i, v in enumerate(raw) if v//16 != v%16}
            for (x, y), target in changed.items():
                hits = [r for r in plan if r.box[0] <= x < r.box[2] and r.box[1] <= y < r.box[3]]
                self.assertEqual(len(hits), 1)
                self.assertTrue(hits[0].mode == 'GU' or target in (0, 15))
            if len(plan) == 2:
                a, b = [r.box for r in plan]
                self.assertTrue(a[2]<=b[0] or b[2]<=a[0] or a[3]<=b[1] or b[3]<=a[1])

            def cost(points):
                xs, ys = zip(*points)
                mode = 'GU' if any(changed[p] not in (0, 15) for p in points) else 'DU'
                return mode, (max(xs)-min(xs)+1)*(max(ys)-min(ys)+1)*PHASES[mode]

            best = cost(changed)[1] if changed else 0
            for axis, extent in enumerate((width, height)):
                for cut in range(1, extent):
                    left = [p for p in changed if p[axis] < cut]
                    right = [p for p in changed if p[axis] >= cut]
                    if left and right:
                        a, b = cost(left), cost(right)
                        if a[0] != b[0]:
                            best = min(best, a[1]+b[1])
            self.assertEqual(sum(r.pixel_phases for r in plan), best)


if __name__ == '__main__':
    unittest.main()
