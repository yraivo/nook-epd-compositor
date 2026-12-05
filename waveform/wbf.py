"""Summarize the 4-bit WBF layout found on the NST. All operations are local."""
import argparse
import struct
import zlib
from bisect import bisect_left
from pathlib import Path


def checked(condition, message):
    if not condition:
        raise ValueError(message)


def frame_stream(blob, address, limit, end, switch, keep=False):
    pos = address
    literal = False
    size = 0
    decoded = bytearray()
    while pos < limit:
        value = blob[pos]
        pos += 1
        if value == end:
            checked(pos + 1 == limit and sum(blob[address:pos]) % 256 == blob[pos],
                    'bad stream end or checksum')
            checked(size > 0 and size % 64 == 0, 'partial 16-by-16 transition frame')
            return size // 64, decoded
        if value == switch:
            literal = not literal
            continue
        count = 1
        if not literal:
            checked(pos < limit, 'missing run length')
            count += blob[pos]
            pos += 1
        size += count
        if keep:
            checked(size <= 1024 * 1024, 'stream exceeds replay limit')
            decoded.extend(bytes([value]) * count)
    raise ValueError('unterminated stream')


def read_index(blob):
    checked(len(blob) >= 48, 'short WBF header')
    crc, size = struct.unpack_from('<II', blob)
    checked(size == len(blob), 'length mismatch')
    checked(crc == zlib.crc32(bytes(4) + blob[4:]), 'file CRC mismatch')
    checked(blob[35] == 1 and blob[36] == 0 and blob[39] == 0, 'unsupported WBF layout')
    modes, bins = blob[37]+1, blob[38]+1
    end, switch = blob[40:42]
    checked(end != switch, 'ambiguous stream markers')
    checked(48 + bins + 1 < size, 'short temperature table')
    edges = list(struct.unpack_from(f'{bins+1}b', blob, 48))
    checked(all(a < b for a, b in zip(edges, edges[1:])), 'unsorted temperature table')
    checked(sum(edges) % 256 == blob[49+bins], 'temperature checksum mismatch')

    def pointer(at):
        checked(0 <= at <= size-4, 'pointer table outside file')
        word = blob[at:at+4]
        target = int.from_bytes(word[:3], 'little')
        checked(sum(word[:3]) % 256 == word[3] and 0 < target < size, 'invalid pointer')
        return target

    table = int.from_bytes(blob[32:35], 'little')
    checked(table >= 50+bins and table+4*modes <= size, 'invalid mode table')
    rows = []
    for i in range(modes):
        start = pointer(table+4*i)
        checked(start >= table+4*modes and start+4*bins <= size, 'invalid slot table')
        rows.append([pointer(start+4*j) for j in range(bins)])
    offsets = sorted({addr for row in rows for addr in row})
    checked(min(offsets) >= max(pointer(table+4*i)+4*bins for i in range(modes)),
            'stream overlaps pointer table')
    return edges, rows, dict(zip(offsets, offsets[1:]+[size]))


def inspect(blob):
    edges, rows, limits = read_index(blob)
    lengths = {addr: frame_stream(blob, addr, limit, *blob[40:42])[0]
               for addr, limit in limits.items()}
    return edges, [[lengths[addr] for addr in row] for row in rows]


def temperature_index(edges, temperature):
    # The NST DSP checks both ends inclusively and takes the first match.
    return min(bisect_left(edges[1:], temperature), len(edges)-2)


def transition_codes(packed_frames, old, new):
    """Read one source-to-destination pair from each packed 4-bit-gray frame."""
    checked(0 <= old < 16 and 0 <= new < 16, 'gray levels must be 0..15')
    checked(len(packed_frames) > 0 and len(packed_frames) % 64 == 0, 'partial frame')
    offset = new * 4 + old // 4
    shift = 2 * (old % 4)
    return [(word >> shift) & 3 for word in packed_frames[offset::64]]


def slot_frames(blob, slot, temperature):
    edges, rows, limits = read_index(blob)
    checked(0 <= slot < len(rows), 'slot outside mode table')
    address = rows[slot][temperature_index(edges, temperature)]
    _, packed = frame_stream(blob, address, limits[address], *blob[40:42], keep=True)
    return packed


def synthetic_demo():
    # A deliberately uniform transition matrix makes the per-phase sign unambiguous.
    # Each packed byte encodes four two-bit transitions, repeated 64 times per phase.
    for phases in ((1, 2), (1, 1, 2)):
        stream = bytearray()
        for code in phases:
            stream.extend((0x55 * code, 63))
        stream.append(255)
        stream.append(sum(stream) % 256)
        n, decoded = frame_stream(stream, 0, len(stream), 255, 252, keep=True)
        replay = [decoded[i*64] & 3 for i in range(n)]
        checked(tuple(replay) == phases, 'synthetic replay mismatch')
        print(f'codes={replay}  frames={n}  signed ticks (1=-1, 2=+1)={sum(2*x-3 for x in replay)}')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('file', type=Path, nargs='?')
    parser.add_argument('--temperature', type=int, default=23)
    parser.add_argument('--demo', action='store_true')
    args = parser.parse_args()
    if args.demo:
        synthetic_demo()
    if args.file:
        edges, rows = inspect(args.file.read_bytes())
        j = temperature_index(edges, args.temperature)
        print(f'{len(rows)} slots, {len(edges)-1} bins; NST bin {j}, '
              f'table edges {edges[j]} / {edges[j+1]} C')
        for i, row in enumerate(rows):
            print(f'slot {i}: {row[j]} frames')
    if not args.file and not args.demo:
        parser.error('supply a local file or --demo')
