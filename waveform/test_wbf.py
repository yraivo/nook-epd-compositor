from contextlib import redirect_stdout
from io import StringIO
import os
from pathlib import Path
import struct
import unittest
import zlib

from compare_transitions import signed_counts, synthetic_tracks
from gray_cycles import check_temperature_bins
from wbf import frame_stream, inspect, slot_frames, temperature_index, transition_codes


def checksum(blob):
    blob[:4] = bytes(4)
    struct.pack_into('<I', blob, 0, zlib.crc32(blob))
    return blob


def put_pointer(blob, at, target):
    digits = target.to_bytes(3, 'little')
    blob[at:at+4] = digits + bytes([sum(digits) % 256])


def miniature():
    # Pure host fixture: two modes and two temperature bins with distinct timelines.
    blob = bytearray(76)
    blob[32:35] = (52).to_bytes(3, 'little')
    blob[35:42] = bytes([1, 0, 1, 1, 0, 255, 252])
    blob[48:52] = bytes([0, 20, 40, 60])

    for i in range(2):
        put_pointer(blob, 52+4*i, 60+8*i)
        for j in range(2):
            put_pointer(blob, 60+8*i+4*j, len(blob))
            stream = bytearray([0x55, 63] * (1+2*i+j) + [255])
            blob.extend(stream + bytes([sum(stream) % 256]))
    struct.pack_into('<I', blob, 4, len(blob))
    return checksum(blob)


def synthetic_cross_mode_wbf(unbalanced_slot=None):
    modes, bins = 6, 2
    mode_table = 52
    slot_tables = mode_table + 4 * modes
    blob = bytearray(slot_tables + 4 * modes * bins)
    blob[32:35] = mode_table.to_bytes(3, 'little')
    blob[35:42] = bytes([1, 0, modes - 1, bins - 1, 0, 255, 252])
    blob[48:52] = bytes([0, 20, 40, 60])

    for slot in range(modes):
        table = slot_tables + 4 * bins * slot
        put_pointer(blob, mode_table + 4 * slot, table)
        for bin_index in range(bins):
            frames = bytearray(64 * 32)
            for old in range(16):
                for new in range(16):
                    ticks = (new - old) * (bin_index + 1)
                    codes = []
                    if slot in (2, 5) or (slot == 1 and old != new and new in (0, 15)):
                        codes = [2 if ticks > 0 else 1] * abs(ticks)
                        if old == new and (slot == 2 or old < 15):
                            codes = [1, 2]
                    elif slot == 4 and (old, new) in ((0, 15), (15, 0)):
                        codes = [2 if old == 0 else 1]
                    if slot == unbalanced_slot and bin_index == 1 and (old, new) == (0, 15):
                        codes.append(2)
                    for phase, code in enumerate(codes):
                        frames[64 * phase + 4 * new + old // 4] |= code << (2 * (old % 4))
            put_pointer(blob, table + 4 * bin_index, len(blob))
            stream = b'\xfc' + frames + b'\xff'
            blob.extend(stream + bytes([sum(stream) % 256]))
    struct.pack_into('<I', blob, 4, len(blob))
    return checksum(blob)


class PanelFileTests(unittest.TestCase):
    def test_asymmetric_gray_pairs_and_bit_order(self):
        two_frames = bytearray(128)
        two_frames[60] = 0b11000110  # destination 15, all four two-bit codes
        two_frames[3] = 0b01000000  # source 15, destination 0
        two_frames[127] = 0b10000000  # W->W in the second frame
        for old, expected in enumerate([2, 1, 0, 3]):
            self.assertEqual(transition_codes(two_frames, old, 15), [expected, 0])
        self.assertEqual(transition_codes(two_frames, 15, 0), [1, 0])
        self.assertEqual(transition_codes(two_frames, 15, 15), [0, 2])
        with self.assertRaises(ValueError):
            transition_codes(two_frames[:-1], 0, 15)
        with self.assertRaises(ValueError):
            transition_codes(two_frames, 0, 16)

    def test_slot_and_temperature_trace(self):
        self.assertEqual(transition_codes(slot_frames(miniature(), 1, 21), 2, 4), [1]*4)
        with self.assertRaises(ValueError):
            slot_frames(miniature(), -1, 26)

    def test_synthetic_edits(self):
        tracks = synthetic_tracks()
        self.assertEqual(tracks['B-W control'], [0]*2 + [2]*6 + [0]*4)
        for name, minimum in [('hold', 0), ('grouped', -2), ('alternating', -1)]:
            counts = signed_counts(tracks[name])
            self.assertEqual((len(counts), min(counts), counts[-1]), (13, minimum, 0))
        self.assertEqual([i for i, pair in enumerate(zip(tracks['grouped'], tracks['alternating']), 1)
                          if pair[0] != pair[1]], [4, 8])

    def test_selection(self):
        edges, modes = inspect(miniature())
        self.assertEqual(modes, [[1, 2], [3, 4]])
        self.assertEqual([temperature_index(edges, t) for t in (-2, 0, 20, 21, 40, 50)],
                         [0, 0, 0, 1, 1, 1])

    def test_literal_and_run(self):
        stream = bytearray([252, 0x55, 252, 0xaa, 62, 255])
        stream.append(sum(stream) % 256)
        n, data = frame_stream(stream, 0, len(stream), 255, 252, keep=True)
        self.assertEqual((n, data), (1, bytes([0x55])+bytes([0xaa])*63))

    def test_rejects_corruption(self):
        valid = miniature()
        for corrupted in (valid[:-1], valid[:4]+bytes([0])+valid[5:]):
            with self.assertRaises(ValueError):
                inspect(corrupted)
        for index in (52, 75, len(valid)-1):
            changed = bytearray(valid)
            changed[index] ^= 1
            with self.assertRaises(ValueError):
                inspect(checksum(changed))

    def test_synthetic_cross_mode_dc_balance(self):
        summary = StringIO()
        with redirect_stdout(summary):
            check_temperature_bins(synthetic_cross_mode_wbf())
        self.assertEqual(summary.getvalue().count('GC/GU/GL/DU/A2 pass'), 2)
        self.assertIn('H[15] = 15, D_A2(0, 15) = +1', summary.getvalue())
        self.assertIn('H[15] = 30, D_A2(0, 15) = +1', summary.getvalue())
        for slot, mode in ((1, 'DU'), (4, 'A2')):
            with self.subTest(mode=mode), redirect_stdout(StringIO()):
                with self.assertRaisesRegex(ValueError, f'bin 01 .* {mode} '):
                    check_temperature_bins(synthetic_cross_mode_wbf(unbalanced_slot=slot))

    @unittest.skipUnless(os.environ.get('EPD_WBF'), 'set EPD_WBF to test a local EpdWaveform dump')
    def test_factory_wbf_if_configured(self):
        check_temperature_bins(Path(os.environ['EPD_WBF']).read_bytes())


if __name__ == '__main__':
    unittest.main()
