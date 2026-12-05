"""Check the factory waveform's cross-mode signed drive balance offline."""
import argparse
from pathlib import Path

from compare_transitions import print_table
from wbf import frame_stream, read_index, slot_frames, transition_codes


def reconstruct_gu(gc):
    """Apply the 1.1.2 DSP's same-gray mask to a private copy of slot 2."""
    gu = bytearray(gc)
    for gray in range(16):
        offset = 4 * gray + gray // 4
        mask = 255 ^ (3 << (2 * (gray % 4)))
        for pos in range(offset, len(gu), 64):
            gu[pos] &= mask
    return gu


def net_count(codes):
    if any(code not in (0, 1, 2) for code in codes):
        raise ValueError('this counting convention covers codes 0, 1, 2 only')
    return codes.count(2) - codes.count(1)


def check_temperature_bins(blob):
    edges, rows, limits = read_index(blob)
    if len(rows) <= 2:
        raise ValueError('WBF lacks GC slot 2')
    full_layout = len(rows) >= 6
    slots = {'GC': 2, 'DU': 1, 'A2': 4, 'GL': 5} if full_layout else {'GC': 2}
    pairs = [(old, new) for old in range(16) for new in range(16)]
    for index, (lower, upper) in enumerate(zip(edges, edges[1:])):
        label = f'bin {index:02d} ({lower}–{upper} °C)'
        frames = {}
        for mode, slot in slots.items():
            address = rows[slot][index]
            _, frames[mode] = frame_stream(blob, address, limits[address], *blob[40:42], keep=True)
        frames['GU'] = reconstruct_gu(frames['GC'])
        potential = [net_count(transition_codes(frames['GC'], 0, g)) for g in range(16)]
        for old, new in pairs:
            pair = f'{old}->{new}'
            expected = potential[new] - potential[old]
            gc = transition_codes(frames['GC'], old, new)
            gu = transition_codes(frames['GU'], old, new)
            if net_count(gc) != expected:
                raise ValueError(f'{label}: GC {pair} violates the gray potential')
            if gu != ([0] * len(gc) if old == new else gc) or net_count(gu) != expected:
                raise ValueError(f'{label}: GU {pair} violates the diagonal mask or gray potential')
            if not full_layout:
                continue

            gl = transition_codes(frames['GL'], old, new)
            if net_count(gl) != expected or (old == new == 15 and any(gl)):
                raise ValueError(f'{label}: GL {pair} violates the white hold or gray potential')
            du = transition_codes(frames['DU'], old, new)
            du_active = old != new and new in (0, 15)
            if du_active and net_count(du) != expected:
                raise ValueError(f'{label}: DU {pair} violates the gray potential')
            if not du_active and any(du):
                raise ValueError(f'{label}: inactive DU {pair} contains drive codes')

            a2 = transition_codes(frames['A2'], old, new)
            if any(a2) != ((old, new) in ((0, 15), (15, 0))):
                raise ValueError(f'{label}: A2 {pair} violates binary-only drive')

        summary = f'{label}: GC/GU pass, H[15] = {potential[15]}'
        if full_layout:
            forward = net_count(transition_codes(frames['A2'], 0, 15))
            reverse = net_count(transition_codes(frames['A2'], 15, 0))
            if forward + reverse != 0:
                raise ValueError(f'{label}: A2 binary pair is unbalanced ({forward:+d}, {reverse:+d})')
            summary = (f'{label}: GC/GU/GL/DU/A2 pass, H[15] = {potential[15]}, '
                       f'D_A2(0, 15) = {forward:+d}')
        print(summary)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('file', type=Path, help='local factory EpdWaveform backup')
    blob = parser.parse_args().file.read_bytes()
    check_temperature_bins(blob)
    gc = slot_frames(blob, 2, 26)
    gu = reconstruct_gu(gc)
    tracks = {'GC 8->8': transition_codes(gc, 8, 8),
              'GU 8->8': transition_codes(gu, 8, 8),
              'GC/GU 8->7': transition_codes(gc, 8, 7),
              'GC/GU 7->8': transition_codes(gc, 7, 8)}
    print_table(tracks)

    # Change the 8->7 trace in memory. Leave the 7->8 return leg alone.
    original = tracks['GC/GU 8->7']
    return_leg = tracks['GC/GU 7->8']
    if (original[0], original[12], original[13]) != (0, 2, 1):
        raise ValueError('unexpected reference phases for the edit')
    one_edit = original.copy()
    one_edit[0] = 2
    swapped = original.copy()
    swapped[12], swapped[13] = swapped[13], swapped[12]
    for name, trace in [('factory', original), ('one edit', one_edit), ('swap', swapped)]:
        differences = [i for i, (a, b) in enumerate(zip(original, trace), 1) if a != b]
        print(f'{name}: changed phases {differences}; '
              f'8->7->8 net count = {net_count(trace) + net_count(return_leg)}')


if __name__ == '__main__':
    main()
