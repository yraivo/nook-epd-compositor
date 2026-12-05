"""Print the NST's selected transitions and a host-only, 12-phase control."""
import argparse
from itertools import accumulate, zip_longest
from pathlib import Path

from wbf import slot_frames, transition_codes


def factory_tracks(blob, temperature):
    tracks = {}
    for mode, slot in (('GC', 2), ('DU', 1)):
        packed = slot_frames(blob, slot, temperature)
        for old, label in ((15, 'W-W'), (0, 'B-W')):
            tracks[f'{mode} {label}'] = transition_codes(packed, old, 15)
    return tracks


def synthetic_tracks():
    # Fixed four-bit gray matrix. Only the B->W cell is active in the baseline.
    baseline = bytearray(12 * 64)
    for phase in range(3, 9):
        baseline[(phase-1)*64 + 60] = 2
    results = {}
    variants = {
        'hold': (),
        'grouped': ((3, 1), (4, 1), (8, 2), (9, 2)),
        'alternating': ((3, 1), (4, 2), (8, 1), (9, 2)),
    }
    for name, edits in variants.items():
        matrix = baseline.copy()
        for phase, code in edits:
            # W->W is the high two bits of the last byte, initially zero.
            matrix[(phase-1)*64 + 63] |= code << 6
        results[name] = transition_codes(matrix, 15, 15)
        if transition_codes(matrix, 0, 15) != transition_codes(baseline, 0, 15):
            raise ValueError('synthetic edit changed the control transition')
    results['B-W control'] = transition_codes(baseline, 0, 15)
    return results


def print_table(tracks):
    print('phase', *tracks, sep='\t')
    for phase, row in enumerate(zip_longest(*tracks.values(), fillvalue='-'), 1):
        print(phase, *row, sep='\t')


def signed_counts(codes):
    step = {0: 0, 1: -1, 2: 1}
    return list(accumulate((step[code] for code in codes), initial=0))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('file', type=Path, help='local factory EpdWaveform backup')
    parser.add_argument('--temperature', default=26, type=int)
    args = parser.parse_args()
    print(f'NST at {args.temperature} C. Codes: 0 hold, 1 toward black, 2 toward white; - ended.')
    print_table(factory_tracks(args.file.read_bytes(), args.temperature))
    print('\nSynthetic W->W variants and common B->W control:')
    synthetic = synthetic_tracks()
    print_table(synthetic)
    for name in ('hold', 'grouped', 'alternating'):
        prefix = signed_counts(synthetic[name])
        print(f'{name}: minimum prefix {min(prefix)}, final {prefix[-1]} unit ticks')
