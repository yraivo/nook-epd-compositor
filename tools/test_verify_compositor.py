import unittest

from verify_compositor import A2, DU, GU, MIXES, Pattern, Point, check_codes, check_ring, mode_for


def waveform(old, new, codes):
    data = bytearray(64 * len(codes))
    for i, code in enumerate(codes):
        data[64*i + 4*new + old//4] = code << (2*(old % 4))
    return data


class CompositorTest(unittest.TestCase):
    def test_per_pixel_policy(self):
        for fast in (DU, A2):
            for old in range(16):
                for new in range(16):
                    expected = GU if new == old or new not in (0, 15) else (
                        fast if old in (0, 15) else DU)
                    self.assertEqual(mode_for(old, new, fast), expected, (old, new, fast))

    def test_one_wrong_lane_breaks_the_subword_match(self):
        gray = Point(10, 403, "overlay_gray", 0, 8, GU, 0)
        binary = Point(10, 402, "overlay_binary", 0, 15, A2, 0)
        spec = Pattern((10, 402, 10, 403), (gray, binary), (0, 1, 0, 1, 0), 38, ((0, 1),))
        gu = [0, 2, 1] + [0]*35
        a2 = [2]*9 + [0]
        waves = [((27, 30), {GU: waveform(0, 8, gu), A2: waveform(0, 15, a2)})]
        packed = [(a | (b << 2)) for a, b in zip(gu, a2 + [0]*28)]
        row = {"group": MIXES[3], "dsp_temp_c": [27, 27],
               "frames": [[int(i == 37), bytes([v, v]).hex()] for i, v in enumerate(packed)]}
        result = check_codes(row, spec, waves)
        self.assertEqual(result["phase_offsets"], [0, 0])
        self.assertEqual(result["subword_pairs_match"], [True])

        row["frames"][10][1] = "0808"
        result = check_codes(row, spec, waves)
        self.assertEqual(result["point_match"], [True, False])
        self.assertEqual(result["subword_pairs_match"], [False])

    def test_ring_wrap_keeps_the_drawing_and_power_entries_distinct(self):
        spec = Pattern((10, 402, 10, 403), (), (0, 0, 0, 2, 0), 10)
        row = {
            "queue_before": [31, 31, 0xfffffff0, 7, 7], "queue_after": [1, 1, 16, 1, 1],
            "reqq": [0xffffffff, 0xffffffff, 0, 0], "wake_requests": 1, "poll_active": 0,
            "blits": [[396, 10, 397, 10, 0, 0], [0, 0, 0, 0, 16, 1]],
        }
        self.assertTrue(check_ring(row, spec))
        row["blits"][1] = [396, 10, 397, 10, 16, 0]
        self.assertFalse(check_ring(row, spec))

    def test_inactive_du_tag_can_share_a_short_a2_submit(self):
        left = Point(159, 403, 'left', 0, 0, DU, 0)
        right = Point(382, 402, 'right', 0, 15, A2, 0)
        spec = Pattern((159, 402, 382, 403), (left, right), (0, 0, 1, 1, 0), 10)
        du = waveform(0, 0, [0] * 18)
        a2 = waveform(0, 15, [2] * 9 + [0])
        waves = [((27, 30), {DU: du, A2: a2})]
        row = {'group': 'PTM_DU_A2', 'dsp_temp_c': [27, 27],
               'frames': [[0, '0008'] for _ in range(9)] + [[1, '0000']]}
        self.assertEqual(check_codes(row, spec, waves)['point_match'], [False, True])
        self.assertEqual(check_codes(row, spec, waves, omit_inactive_phases=True)['point_match'], [True, True])

        waves[0][1][DU] = waveform(0, 0, [0] * 17 + [1])
        self.assertEqual(check_codes(row, spec, waves, omit_inactive_phases=True)['point_match'], [False, True])


if __name__ == "__main__":
    unittest.main()
