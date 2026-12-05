import ast
import io
import json
from pathlib import Path
import struct
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

import numpy as np
from PIL import Image

from analyze_optics import homography, warp_gray
from optics_bench import ROOT, unpack_frames


TIMES = (1600, 3800, 6000, 8200, 10800, 13000, 15200, 17400)
GROUPS = ('PTM_A2_DU', 'PTM_DU_A2', 'PTM_DU_A2', 'OPTICS_GC',
          'TIGHT_GU', 'BFB_A2_GU', 'BFB_A2_GU', 'TIGHT_GU')


def synthetic_frame(timestamp, rng, mirrored):
    patch = np.full((160, 120), 202, dtype=np.uint8)
    left, right = 112, 112
    targets = ((112, 35, 0, 110), (112, 202, 0, 45), (112, 35, 0, 45), (35, 66, 170, 185),
               (202, 169, 235, 103), (35, 66, 55, 159), (202, 169, 55, 103), (35, 66, 235, 159))
    for at, (new_left, new_right, delay_left, delay_right) in zip(TIMES, targets):
        if timestamp >= at + delay_left + 8:
            left = new_left
        if timestamp >= at + delay_right + 8:
            right = new_right
    patch[56:96, 21:55] = left
    patch[56:96, 65:99] = right
    for y in (5, 141):
        for x in (5, 101):
            patch[y:y+14, x:x+14] = 35
    patch[21:33, 50:70] = 35
    if 8300 <= timestamp < 8550:
        # The GC control briefly erases the black/white contrast but leaves the case visible.
        patch[:] = 110
    if mirrored:
        patch = (patch * np.linspace(1.06, .86, patch.shape[1])).astype(np.uint8)
        # A reflection lifts the top reference and one corner above the lower reference whites.
        patch[23:31, 49:74] = np.clip(patch[23:31, 49:74].astype(int) + 165, 0, 255)
        patch[8:15, 103:113] = np.clip(patch[8:15, 103:113].astype(int) + 135, 0, 255)
    patch = np.clip(patch.astype(int) + round(2*np.sin(timestamp/630)), 0, 255).astype(np.uint8)

    # Asymmetric case detail and a perspective view with subpixel handheld motion.
    bezel = np.full((184, 144), 43, dtype=np.uint8)
    bezel[12:172, 12:132] = patch
    bezel[35:101, 3:6] = 77
    bezel[123:158, 136:141] = 67
    bezel[176:180, 50:77] = 98
    bezel[5:8, 19:66] = 61
    source = np.float32(((0, 0), (143, 0), (143, 183), (0, 183)))
    quad = np.float32(((23, 3), (114, 5), (126, 115), (15, 117)))
    shift = np.float32((4*np.sin(timestamp/530), 1.2*np.sin(timestamp/260)))
    quad += shift
    quad[1, 0] += np.sin(timestamp/350)*1.5
    camera = warp_gray(bezel, (160, 120), homography(quad, source), fill=82)
    if mirrored:
        camera = camera[:, ::-1]
    return np.clip(camera + rng.normal(0, 1.4, camera.shape), 0, 255).astype(np.uint8)


def add_frame(stream, timestamp, pixels):
    payload = io.BytesIO()
    Image.fromarray(pixels).save(payload, format='JPEG', quality=60)
    data = payload.getvalue()
    stream.write(struct.pack('<II', timestamp, len(data)) + data)


class OpticsTest(unittest.TestCase):
    def test_analyze_cli_with_handheld_jpeg_sequence(self):
        self.check_optics_sequence(mirrored=False)

    def test_analyze_cli_with_mirrored_jpegs_and_glare(self):
        self.check_optics_sequence(mirrored=True)

    def test_camera_scripts_parse(self):
        for name in ('serial_repl.py', 'ov2640_capture.py'):
            with self.subTest(script=name):
                path = ROOT / 'camera' / name
                self.assertTrue(path.is_file())
                ast.parse(path.read_text(encoding='utf-8'), filename=name)

    def check_optics_sequence(self, mirrored):
        rng = np.random.default_rng(13)
        with TemporaryDirectory() as temp:
            root = Path(temp)
            pack = root / 'frames.pack'
            with pack.open('wb') as stream:
                for timestamp in range(37, 22_017, 67):
                    add_frame(stream, timestamp, synthetic_frame(timestamp, rng, mirrored))
            board = {'benchmark': 'optics', 'restoration': {'ok': 1}, 'hold_until_us': 22_110_000,
                     'capture_directory': temp,
                     'actions': [{'step': i, 'group': group, 'submit_us': at*1000, 'private_label': 'test-only'}
                                 for i, (at, group) in enumerate(zip(TIMES, GROUPS), 1)]}
            sync = {'nook_start_camera_ms': [2, 14], 'camera_end_marker_elapsed_ms': 22_057}
            (root / 'board.json').write_text(json.dumps(board), encoding='utf-8')
            (root / 'sync.json').write_text(json.dumps(sync), encoding='utf-8')
            out = root / 'artifacts'
            cli = [str(ROOT / 'tools' / 'analyze_optics.py')] if mirrored else [
                str(ROOT / 'tools' / 'optics_bench.py'), 'analyze']
            result = subprocess.run([sys.executable, '-B', *cli,
                                     str(pack), '--output-dir', str(out)], capture_output=True, text=True, timeout=45)
            self.assertEqual(result.returncode, 0, result.stderr)
            report = json.loads((out / 'optics.json').read_text(encoding='utf-8'))
            with Image.open(out / 'optics-summary.png') as figure:
                self.assertEqual(figure.format, 'PNG')
                self.assertGreater(figure.width, 1600)
                self.assertEqual(figure.text, {})
            self.assertEqual(report['camera']['median_interval_ms'], 67)
            self.assertEqual(report['camera']['camera_mirrored'], mirrored)
            self.assertGreater(report['camera']['registration']['case'], 0)
            self.assertEqual(report['camera']['registration'].get('missing', 0), 0)
            self.assertEqual(report['ptm_left_within_noise'], [True, True, True])
            first = report['frames'][0]
            tl, tr, br, bl = first['fiducials_camera_px']
            self.assertEqual(tl[0] > tr[0], mirrored)
            self.assertLess(max(tl[1], tr[1]), min(br[1], bl[1]))
            if mirrored:
                self.assertGreater(first['top_mark_dn'], 120)
                self.assertLess(first['black_dn'], 45)
            actions = report['actions']
            for action in actions[:3]:
                left = action['left']
                self.assertIsNone(left['onset_after_submit_ms'])
                self.assertIsNone(left['settle_after_submit_ms'])
                self.assertLessEqual(abs(left['change_dn']), 5)
            self.assertLess(actions[0]['right']['after'], .06)
            self.assertGreater(actions[1]['right']['after'], .94)
            self.assertLess(actions[2]['right']['after'], .06)
            self.assertGreater(actions[1]['right']['change_dn'], 120)
            self.assertLess(actions[3]['left']['after_dn'], 44)
            self.assertEqual(actions[3]['left']['basis'], 'plateau_dn')
            self.assertGreater(actions[3]['white_margin_max_drop_dn'], 70)
            self.assertGreater(actions[3]['reference_invalid_frames'], 0)
            self.assertTrue(all(a['white_margin_within_noise'] for i, a in enumerate(actions) if i != 3))
            for comparison in report['abba']:
                self.assertGreater(comparison['sampled_onset_gain_ms']['left'], 100)
                self.assertGreater(comparison['sampled_settle_gain_ms']['left'], 100)
                self.assertLess(abs(comparison['sampled_onset_gain_ms']['right']), 80)
            self.assertNotIn('capture_directory', report['board'])
            self.assertNotIn('private_label', report['board']['actions'][0])

    def test_short_jpeg_or_repeated_timestamp_is_rejected(self):
        with TemporaryDirectory() as temp:
            pack = Path(temp) / 'broken.pack'
            pixels = np.zeros((120, 160), dtype=np.uint8)
            with pack.open('wb') as stream:
                add_frame(stream, 33, pixels)
                add_frame(stream, 33, pixels)
            with self.assertRaisesRegex(ValueError, 'invalid timestamp'):
                list(unpack_frames(pack))
            with pack.open('wb') as stream:
                add_frame(stream, 33, pixels)
            pack.write_bytes(pack.read_bytes()[:-7])
            with self.assertRaisesRegex(ValueError, 'truncated or invalid JPEG'):
                list(unpack_frames(pack))


if __name__ == '__main__':
    unittest.main()
