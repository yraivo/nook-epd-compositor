import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import png
from PIL import Image

from refresh_preflight import DU_ACTIVE, DU_HOLD, check_pages, load_levels


class PagePreflightTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)

    def page(self, name, pixels, mode='L'):
        path = self.folder / name
        im = Image.new(mode, (len(pixels), 1))
        im.putdata(pixels)
        im.save(path)
        return path

    def test_static_gray_background_and_gray_to_white(self):
        old = self.page('old.png', [128, 128, 255, 128])
        new = self.page('new.png', [128, 255, 0, 128])
        result = check_pages(old, new)
        self.assertEqual((result.mode, result.changed, result.du_missed), ('DU', 2, 0))

    def test_rgb565_channel_order_and_gray_boundary(self):
        colors = [(255, 0, 0), (0, 255, 0), (0, 0, 255), (127, 127, 127), (128, 128, 128)]
        page = self.page('rgb.png', colors, 'RGB')
        self.assertEqual(load_levels(page).tobytes(), bytes([2, 9, 5, 7, 8]))

    def test_compare_quantized_pixels_on_white(self):
        old = self.page('old.png', [(0, 0, 0, 0), (1, 1, 1, 255)], 'RGBA')
        new = self.page('new.png', [255, 0])
        self.assertEqual(check_pages(old, new).mode, 'SKIP')
        semi = self.page('alpha.png', [(0, 0, 0, 128)], 'RGBA')
        gray = self.page('gray.png', [127])
        self.assertEqual(check_pages(semi, gray).changed, 0)

    def test_palette_and_16bit_transparent_key(self):
        path = self.folder / 'keyed.png'
        with path.open('wb') as stream:
            png.Writer(2, 1, greyscale=True, bitdepth=16, transparent=32768).write(
                stream, [[32768, 32769]])
        pal = Image.new('P', (2, 1))
        pal.putpalette([0, 0, 0, 128, 128, 128])
        pal.putdata([0, 1])
        pal.save(self.folder/'palette.png', transparency=0)
        self.assertEqual(check_pages(path, self.folder/'palette.png').mode, 'SKIP')
        self.assertEqual(load_levels(path).tobytes(), bytes([15, 8]))

    def test_sample_through_cli_and_exclusive_overlay(self):
        script = Path(__file__).with_name('refresh_preflight.py')
        inputs = script.parents[1] / 'artifacts' / 'preflight'
        out = self.folder/'coverage.png'
        args = [sys.executable, str(script), str(inputs/'08.png'), str(inputs/'09.png'),
                '--overlay', str(out)]
        run = subprocess.run(args, capture_output=True, encoding='utf-8', timeout=15)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn('GU', run.stdout)
        original = out.read_bytes()
        with Image.open(out) as overlay:
            pixels = list(overlay.convert('RGB').getdata())
            self.assertEqual(overlay.size, (112, 72))
            self.assertEqual((pixels.count(DU_ACTIVE), pixels.count(DU_HOLD)), (394, 213))
        repeat = subprocess.run(args, capture_output=True, timeout=15)
        self.assertNotEqual(repeat.returncode, 0)
        self.assertEqual(out.read_bytes(), original)
        # An input file is also an existing output path.
        before = (inputs/'08.png').read_bytes()
        result = subprocess.run(args[:-1]+[str(inputs/'08.png')], capture_output=True, timeout=15)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual((inputs/'08.png').read_bytes(), before)

    def test_mismatched_or_animated_pages(self):
        old = self.page('old.png', [0, 0])
        other = self.page('other.png', [255])
        with self.assertRaises(ValueError):
            check_pages(old, other)
        animated = self.folder/'animated.png'
        Image.new('L', (2, 1), 0).save(animated, save_all=True,
                                        append_images=[Image.new('L', (2, 1), 255)])
        with self.assertRaises(ValueError):
            check_pages(old, animated)

    def test_failed_overlay_can_be_retried(self):
        old = self.page('old.png', [0, 255])
        new = self.page('new.png', [128, 255])
        result = check_pages(old, new)
        out = self.folder/'overlay.png'

        def fail_save(_image, staged):
            staged.write_bytes(b'partial PNG')
            raise OSError('simulated output failure')

        with patch.object(Image.Image, 'save', fail_save), self.assertRaises(OSError):
            result.save_overlay(out)
        self.assertEqual(set(self.folder.iterdir()), {old, new})
        result.save_overlay(out)
        with Image.open(out) as overlay:
            overlay.verify()


if __name__ == '__main__':
    unittest.main()
