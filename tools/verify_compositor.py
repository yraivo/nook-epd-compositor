"""Build inputs, run the Nook compositor, and check DSP codes against the stock WBF."""

import argparse
from collections import Counter
from dataclasses import dataclass
from functools import lru_cache
from hashlib import sha256
import json
from pathlib import Path
from queue import Empty, Queue
import struct
import subprocess
from threading import Thread
import time

from PIL import Image, ImageDraw, ImageFont

import bench_costart as stock
from bench_costart import adb_call
from refresh_preflight import GRAY

DEVICE_DIR = "/data/local/tmp/nook-run012"
OUT = stock.OUT
OUTPUT = stock.ROOT / "artifacts" / "benchmarks" / "bfb-compositor.json"
W, H = stock.SIZE
PIXELS = W * H
WATCHES = 32
GU, DU, A2 = 1, 2, 3
MIXES = ("BFB_DU_GU", "BFB_A2_GU", "BFB_MULTI4", "BFB_SUBWORD_OVERLAY")
NAIVE = "NAIVE_GRAY8_A2_DU"
FUNNEL = "FUNNEL_GRAY8_DU_A2_A2"
COUNTS = dict.fromkeys(MIXES, 20) | {NAIVE: 10, FUNNEL: 10}
STEPCOUNT = dict.fromkeys(MIXES, 1) | {NAIVE: 2, FUNNEL: 3}
PTM_BOX = (180, 272, 259, 319)
SIGNALS = {"INT": 2, "TERM": 15, "HUP": 1}
START_REGIONS = {
    MIXES[0]: ("title", "checker"), MIXES[1]: ("title", "checker"),
    MIXES[2]: ("title", "upper_checker", "lower_checker", "footer"),
    MIXES[3]: ("overlay_gray", "overlay_binary"),
}


@dataclass(frozen=True)
class Point:
    x: int
    y: int
    region: str
    old: int
    new: int
    mode: int
    lut_old: int

    @property
    def pixel(self):
        return self.y * W + self.x

    @property
    def drive_byte(self):
        x, y = stock.native_xy(self.x, self.y)
        return (y * H + x) // 4

    @property
    def lane(self):
        return (H - 1 - self.y) % 4


@dataclass(frozen=True)
class Pattern:
    bbox: tuple
    points: tuple
    counts: tuple
    phases: int
    pairs: tuple = ()


def mode_for(old, new, binary):
    if new == old or 0 < new < 15:
        return GU
    return DU if 0 < old < 15 else binary


def rgb565_levels(blob):
    return bytes(GRAY[(234 * ((v >> 11) << 3) + 1202 * ((v >> 3) & 252) +
                       612 * ((v & 31) << 3)) >> 11] for (v,) in struct.iter_unpack("<H", blob))


def reader_page(page, footer):
    x0, y0, x1, y1 = stock.FOOTER
    changed = bytearray(page)
    width = x1 - x0 + 1
    for i, y in enumerate(range(y0, y1 + 1)):
        changed[y*W+x0:y*W+x1+1] = footer[i*width:(i+1)*width]
    return bytes(changed)


def paint_overlay(page):
    mask = Image.new("L", stock.SIZE)
    font = ImageFont.load_default(size=160)
    ImageDraw.Draw(mask).text((300, 460), "Aa", font=font, fill=255, anchor="mm")
    alpha = mask.tobytes()
    return bytes((g * (255-a) + 7*a + 127) // 255 for g, a in zip(page, alpha)), alpha


def region_points(box, old, new, region, binary, midgray=False, count=6):
    x0, y0, x1, y1 = box
    locations = {}
    for y in range(y0, y1 + 1):
        for x in range(x0, x1 + 1):
            i = y * W + x
            a, b = old[i], new[i]
            if a != b and (not midgray or 0 < b < 15):
                locations.setdefault((a, b), []).append((x, y))
    stock.require(locations, f"no transitions in {region}")
    kinds = sorted(locations, key=lambda k: (-len(locations[k]), k))
    points = []
    for i in range(count):
        a, b = kinds[i % len(kinds)]
        choices = locations[a, b]
        x, y = choices[len(choices)*(i+1)//(count+1)]
        points.append(Point(x, y, region, a, b, mode_for(a, b, binary), a))
    return points


def overlay_points(old, new, alpha):
    points, pairs = [], []
    for (a, lane) in ((0, 0), (15, 0), (0, 2), (15, 2)):
        selected = None
        for y in range(379, 540):
            for x in range(180, 420):
                i = y * W + x
                if old[i] != a or not (0 < alpha[i] < 255 and 0 < new[i] < 15):
                    continue
                native_x = H - 1 - y
                if native_x % 4 != lane:
                    continue
                j = i - W
                if alpha[j] or new[j] != 15 - old[j] or old[j] != a:
                    continue
                word_top = H - 1 - (native_x & ~3)
                if any(p.x == x and word_top-3 <= p.y <= word_top for p in points):
                    continue
                selected = x, word_top
                break
            if selected:
                break
        stock.require(selected, f"no overlay edge for old={a}, lane={lane}")
        x, word_top = selected
        pairs.append((len(points)+lane, len(points)+lane+1))
        for k in range(4):
            y = word_top - k
            i = y*W+x
            region = "overlay_gray" if k == lane else "overlay_binary" if k == lane+1 else "same_byte"
            points.append(Point(x, y, region, old[i], new[i], mode_for(old[i], new[i], A2), old[i]))
    return points, tuple(pairs)


def pattern(old, new, binary, points, pairs=()):
    x0, y0, x1, y1 = W, H, 0, 0
    for y in range(H):
        start = y * W
        if old[start:start+W] == new[start:start+W]:
            continue
        changes = [x for x in range(W) if old[start+x] != new[start+x]]
        x0, y0, x1, y1 = min(x0, changes[0]), min(y0, y), max(x1, changes[-1]), y
    counts = [0] * 5
    for y in range(y0, y1 + 1):
        for x in range(x0, x1 + 1):
            i = y*W+x
            counts[mode_for(old[i], new[i], binary)] += 1
    stock.require(all(x0 <= p.x <= x1 and y0 <= p.y <= y1 for p in points), "watch outside bbox")
    return Pattern((x0, y0, x1, y1), tuple(points), tuple(counts), 38, pairs)


@lru_cache(maxsize=1)
def fixture():
    source, _, hashes = stock.fixture()
    p = 2 * PIXELS
    f = 2 * 248 * 68
    checker = [rgb565_levels(source[i*p:(i+1)*p]) for i in range(2)]
    reader = [reader_page(page, rgb565_levels(source[2*p+i*f:2*p+(i+1)*f]))
              for i, page in enumerate(checker)]
    overlay = [paint_overlay(page) for page in checker]
    payload = bytearray(struct.pack("<4s", b"BFB2"))
    payload.extend(b"".join(checker + reader + [p for p, _ in overlay]))
    patterns = {}
    for group in MIXES:
        binary = A2 if group in (MIXES[1], MIXES[3]) else DU
        for state in range(2):
            old = (reader if group == MIXES[2] else checker)[state]
            new = (reader if group == MIXES[2] else checker)[1-state]
            pairs = ()
            if group == MIXES[3]:
                new, mask = overlay[1-state]
                points, pairs = overlay_points(old, new, mask)
            else:
                points = region_points(stock.TITLE, old, new, "title", binary, midgray=True)
                if group == MIXES[2]:
                    for box, region in ((stock.UPPER, "upper_checker"), (stock.LOWER, "lower_checker"),
                                        (stock.FOOTER, "footer")):
                        points += region_points(box, old, new, region, binary, midgray=region == "footer")
                else:
                    points += region_points(stock.CHESS, old, new, "checker", binary)
            for x, y in ((300, 192), (315, 210), (104, 144), (456, 144)):
                i = y * W + x
                stock.require(old[i] == new[i], "chosen hold point changed")
                points.append(Point(x, y, "hold", old[i], new[i], GU, old[i]))
            spec = pattern(old, new, binary, points, pairs)
            patterns[group, state] = spec
            indices = [p.pixel for p in points]
            stock.require(len(indices) <= WATCHES, "too many watch points")
            payload.extend(struct.pack(f"<{WATCHES+1}I", len(indices), *indices,
                                       *([0] * (WATCHES - len(indices)))))
    return bytes(payload), patterns, hashes


def prepare(output):
    payload, _, _ = fixture()
    stock.write_fixture(output, payload)
    print(f"{len(payload)} bytes, SHA-256 {sha256(payload).hexdigest()}", flush=True)


def ptm_pattern(group, step):
    transitions = (((8, 0, A2, 8), (15, 0, A2, 15)), ((0, 0, DU, 0), (0, 15, DU, 0))) \
        if group == NAIVE else (
            ((8, 0, DU, 8), (15, 0, A2, 15)),
            ((0, 15, A2, 0), (0, 15, A2, 0)),
            ((15, 0, A2, 15), (15, 0, A2, 15)),
        )
    points = tuple(Point(x, 296, region, *transition)
                   for x, region, transition in zip((196, 244), ("gray_patch", "binary_control"),
                                                    transitions[step-1]))
    counts = [0] * 5
    for p in points:
        counts[p.mode] += 40 * 48
    return Pattern(PTM_BOX, points, tuple(counts), 18 if counts[DU] else 10)


def foreground(adb):
    status = adb_call(adb, "shell", "dumpsys window windows | grep mCurrentFocus; "
                      "cat /sys/class/graphics/fb0/pan /sys/class/graphics/fb0/pgflip_refresh")
    lines = [line.strip() for line in status.splitlines() if line.strip()]
    stock.require(len(lines) == 3 and "mCurrentFocus" in lines[0] and "Keyguard" in lines[0] and
                  lines[1] in ("0,0", "0,800") and lines[2] == "0", "Nook foreground or page changed")
    return lines


def collect(args, steps, log, interactive):
    # One superuser session for the campaign and its signal checks.
    command = 'su -c "' + " && ".join(["umask 077", "sleep 6", f"cd {DEVICE_DIR}", *steps]) + '"'
    process = subprocess.Popen([args.adb, "-d", "shell", command],
                               stdin=None if interactive else subprocess.DEVNULL,
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                               encoding="utf-8", errors="replace", bufsize=1)
    messages = Queue()

    def reader():
        try:
            for line in process.stdout:
                messages.put(line.strip())
        finally:
            messages.put(None)

    Thread(target=reader, daemon=True).start()
    expires = time.monotonic() + 320
    heartbeat = time.monotonic() + args.notification_timeout_seconds
    progress = "waiting for board"
    finishes = []
    try:
        while True:
            now = time.monotonic()
            if now >= heartbeat:
                print(progress, flush=True)
                heartbeat = now + args.notification_timeout_seconds
            if now >= expires:
                raise TimeoutError("Nook campaign exceeded the host deadline")
            try:
                line = messages.get(timeout=1)
            except Empty:
                continue
            if line is None:
                break
            if not line:
                continue
            print(line, file=log, flush=True)
            if not line.startswith("{"):
                print(line, flush=True)
                continue
            row = json.loads(line)
            if row["type"] == "exit":
                finishes.append(row)
            if row["type"] == "sample":
                span = row["events"][-1][0] - row["events"][0][0]
                progress = (f"{row['group']} #{row['trial']} step {row['step']} "
                            f"{row['irq']} IRQ, {span / 1000:.1f} ms")
                print(progress, flush=True)
            elif row["type"] in ("ready", "error", "restore", "signal_sent", "camera_ready"):
                print(line, flush=True)
    finally:
        # The board alarm also covers a stalled host connection.
        if process.poll() is None:
            try:
                process.wait(timeout=12)
            except subprocess.TimeoutExpired:
                process.terminate()
                process.wait(timeout=8)
        process.stdout.close()
    return process.returncode, finishes


def remove_device_dir(adb):
    files = [f"{DEVICE_DIR}/{name}" for name in ("bfb_compositor", "targets.bin")]
    remove = " && ".join(f"( [ ! -e {path} ] || rm {path} )" for path in files)
    result = adb_call(adb, "shell", f"if [ ! -e {DEVICE_DIR}/restore.bin ]; then "
                      f"{remove} && "
                      f"rmdir {DEVICE_DIR} && [ ! -e {DEVICE_DIR} ] && echo removed; fi")
    return "removed" in result.split()


def run_board(args):
    stock.require(180 <= args.notification_timeout_seconds <= 600, "heartbeat must be 180–600 seconds")
    interactive = args.command == "camera"
    signal_checks = not interactive and (args.trials is None or args.signal_checks)
    if interactive:
        steps = [f"./bfb_compositor camera {args.group}"]
        kind = "camera"
    else:
        steps = ["./bfb_compositor bench"]
        if args.trials:
            steps[0] += f" {args.trials}"
        if args.group:
            stock.require(args.trials, "a group filter requires --trials")
            steps[0] += f" {args.group}"
        if signal_checks:
            steps.extend(f"./bfb_compositor signal {name}" for name in SIGNALS)
        kind = "pilot" if args.trials else "board"

    before = foreground(args.adb)
    stock.require(args.binary.is_file(), "compile the device binary before running")
    payload, _, _ = fixture()
    targets = OUT / "bfb-targets.bin"
    if not targets.is_file() or targets.read_bytes() != payload:
        stock.write_fixture(targets, payload)
    path = stock.ROOT / "reports" / f"bfb-compositor-{kind}-{stock.utc_stamp()}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    created = adb_call(args.adb, "shell", f"umask 077; mkdir {DEVICE_DIR} && echo created")
    stock.require("created" in created.split(), "device directory already exists")
    print(path.relative_to(stock.ROOT), flush=True)
    with path.open("x", encoding="utf-8", buffering=1) as log:
        print(json.dumps({"type": "host", "foreground": before, "fixture_sha256": sha256(payload).hexdigest(),
                          "binary_sha256": sha256(args.binary.read_bytes()).hexdigest(),
                          "kind": kind}), file=log, flush=True)
        safe_to_remove = True
        try:
            adb_call(args.adb, "push", str(args.binary.resolve()), f"{DEVICE_DIR}/bfb_compositor")
            adb_call(args.adb, "push", str(targets.resolve()), f"{DEVICE_DIR}/targets.bin")
            executable = adb_call(args.adb, "shell",
                                  f"chmod 700 {DEVICE_DIR}/bfb_compositor && echo executable")
            stock.require("executable" in executable.split(), "device binary permissions")
            safe_to_remove = False
            status, finishes = collect(args, steps, log, interactive)
            safe_to_remove = True
            stock.require(status == 0 and len(finishes) == len(steps) and
                          all(row["rc"] == 0 and row["wake_released"] == 1 for row in finishes),
                          "device campaign ended early or restoration failed")
            after = foreground(args.adb)
            stock.require(after[1:] == before[1:], "display page changed")
            print(json.dumps({"type": "host_after", "foreground": after}), file=log, flush=True)
        finally:
            # A failed process may have left its recovery snapshot on the board.
            removed = safe_to_remove and remove_device_dir(args.adb)
            print(json.dumps({"type": "cleanup", "removed": removed}), file=log, flush=True)
        stock.require(removed, "device cleanup did not finish")


def read_campaign(path):
    campaign, sessions, current = {}, [], None
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        if not line.startswith("{"):
            continue
        row = json.loads(line)
        kind = row.pop("type")
        if kind == "bfb_mapping":
            stock.require(current is None, "overlapping board sessions")
            current = {"mapping": row, "trial": {}, "sample": {}}
        elif kind == "exit":
            stock.require(current is not None, "exit before mapping")
            current[kind] = row
            sessions.append(current)
            current = None
        elif kind in ("trial", "sample"):
            index = (row["group"], row["trial"])
            if kind == "sample":
                index += (row["step"],)
            stock.require(index not in current[kind], f"duplicate {kind} {index}")
            current[kind][index] = row
        else:
            section = campaign if current is None else current
            stock.require(kind not in section, f"duplicate {kind}")
            section[kind] = row
    stock.require(current is None and sessions, "campaign did not reach verified exit")
    return campaign, sessions


def verify_session(session):
    ready, exit_row, restore = (session[key] for key in ("ready", "exit", "restore"))
    stock.require(session["mapping"]["stock_dev_mem"] == session["mapping"]["v7_flush_all"] == 1 and
                  session["bridge_attach"]["handle"] == 1 and
                  ready["api"] == 0x207 and ready["yoffset"] in (0, H) and ready["pgflip_refresh"] == 0 and
                  ready["quiet_us"] == 160000 and ready["quiet_irq"] == 0 and
                  ready["reqq"][0] == ready["reqq"][1] and
                  all(restore[k] == 1 for k in ("drain", "same_page", "gc", "pixels", "inactive",
                                                "effects", "idle", "ok")) and restore["gc_irq"] == 39 and
                  restore["effect_mask"] == session["effects_paused"]["mask"] and
                  exit_row["wake_released"] == 1 and exit_row["rc"] == 0, "board restore or preflight proof")
    stock.require("error" not in session, "board session reported an error")


def waveforms(blob):
    edges, _, _ = stock.read_index(blob)
    waves = []
    for upper in edges[1:]:
        waves.append({
            GU: stock.reconstruct_gu(stock.slot_frames(blob, 2, upper)),
            DU: stock.slot_frames(blob, 1, upper),
            A2: stock.slot_frames(blob, 4, upper),
        })
    return list(zip(zip(edges, edges[1:]), waves))


def check_ring(row, spec, *, stock_update=False):
    w0, r0, seq0, sfw0, sfr0 = row["queue_before"]
    w1, r1, seq1, sfw1, sfr1 = row["queue_after"]
    req_r0, req_w0, req_r1, req_w1 = row["reqq"]
    descriptors = row["blits"]
    draws = [entry for entry in descriptors if entry[5] == 0]
    requests = (req_r1 - req_r0) % (1 << 32)
    request_ok = (1 <= requests <= 2 and row["stock_requests"] == requests if stock_update else
                  row["wake_requests"] == requests <= 1)
    return (
        row["poll_active"] == 0 and w0 == r0 and w1 == r1 == (w0+len(descriptors)) % 32 and
        sfw0 == sfr0 and sfw1 == sfr1 == (sfw0+spec.phases) % 8 and
        seq1 == (seq0+16*len(descriptors)) % (1 << 32) and
        all(b[4] == (seq0+16*(i+1)) % (1 << 32) for i, b in enumerate(descriptors)) and
        len(draws) == 1 and draws[0][:4] == stock.native_box(spec.bbox) and
        all(b[5] == 0 or b[:4] == [0, 0, 0, 0] and b[5] == 1 for b in descriptors) and
        req_r0 == req_w0 and req_r1 == req_w1 and request_ok
    )


def check_codes(row, spec, waves, *, start_regions=None, omit_inactive_phases=False):
    frames = [bytes.fromhex(data) for _, data in row["frames"]]
    stock.require(all(len(frame) == len(spec.points) for frame in frames), "invalid subframe trace width")
    tracks = [[(frame[i] >> (2*p.lane)) & 3 for frame in frames]
              for i, p in enumerate(spec.points)]
    matches = []
    for (low, high), lut in waves:
        slow, fast = row["dsp_temp_c"]
        if not low <= slow <= fast <= high:
            continue
        expected = [stock.transition_codes(lut[p.mode], p.lut_old, p.new) for p in spec.points]
        offsets = []
        exact = []
        for codes, want in zip(tracks, expected):
            # The scheduler can drop a mode whose entire transition is a hold.
            if omit_inactive_phases and len(want) > len(codes) and not any(want):
                want = want[:len(codes)]
            offsets.append(stock.fit_offset([(c,) for c in codes], [(c,) for c in want], True))
            exact.append(len(want) <= len(codes) and codes == want + [0]*(len(codes)-len(want)))
        matches.append({"bin": [low, high], "exact": exact, "offsets": offsets, "expected": expected})
    stock.require(matches, "DSP temperature outside the WBF table")
    best = max(matches, key=lambda m: sum(m["exact"]))
    starts = []
    if start_regions is None:
        start_regions = START_REGIONS.get(row["group"], ())
    for region in start_regions:
        values = {offset for point, offset in zip(spec.points, best["offsets"]) if point.region == region}
        starts.append(next(iter(values)) if len(values) == 1 else None)
    k = max(starts) - min(starts) if starts and None not in starts else None
    pairs = [
        spec.points[a].drive_byte == spec.points[b].drive_byte and
        abs(spec.points[a].lane - spec.points[b].lane) == 1 and
        all(frame[a] == frame[b] for frame in frames) and
        best["exact"][a] and best["exact"][b] and best["offsets"][a] == best["offsets"][b] == 0 and
        tracks[b][:9] in ([1]*9, [2]*9) and not any(tracks[b][9:])
        for a, b in spec.pairs
    ]
    return {
        "wbf_bins_c": [m["bin"] for m in matches if all(m["exact"])],
        "exact_tracks": sum(best["exact"]),
        "tracks": len(tracks),
        "phase_offsets": starts,
        "k": k,
        "point_offsets": best["offsets"],
        "point_match": best["exact"],
        "drive_codes": ["".join(map(str, codes)) for codes in tracks],
        "wbf_codes": ["".join(map(str, codes)) for codes in best["expected"]],
        "active_pulses": [sum(c in (1, 2) for c in codes) for codes in tracks],
        "subword_pairs_match": pairs,
    }


def verify_sample(row, spec, waves, *, stock_update=False, start_regions=None, omit_inactive_phases=False):
    decoded = check_codes(row, spec, waves, start_regions=start_regions,
                          omit_inactive_phases=omit_inactive_phases)
    checks = {
        "single_descriptor_and_empty_rings": check_ring(row, spec, stock_update=stock_update),
        "pixel_labels": tuple(row["bbox"]) == spec.bbox and tuple(row["label_counts"]) == spec.counts and
                        bytes.fromhex(row["bfb"]) == bytes(p.mode*16+p.new for p in spec.points),
        "irq_and_phases": row["irq"] == spec.phases + 1 and row["lost_frames"] == 0 and
                          row["stats_delta"][8] == 1 and row["stats_delta"][13] == 0 and
                          [last for last, _ in row["frames"]] == [0]*(spec.phases-1) + [1] and
                          sum(delta for _, delta in row["events"]) == row["irq"] and
                          all(delta > 0 and t > 0 and (i == 0 or t > row["events"][i-1][0])
                              for i, (t, delta) in enumerate(row["events"])),
        "wbf": decoded["exact_tracks"] == decoded["tracks"],
        "phase_zero": all(offset == 0 for offset in decoded["phase_offsets"]),
        "subword": all(decoded["subword_pairs_match"]),
    }
    start, end = row["events"][0][0], row["events"][-1][0]
    keys = ("trial", "step", "bbox", "irq", "ioctl_us", "max_poll_gap_us", "temp_c", "dsp_temp_c",
            "lost_frames", "queue_before", "queue_after", "wake_requests", "label_counts", "reqq",
            "poll_active", "blits", "stats_delta", "events")
    return {**{k: row[k] for k in keys}, **decoded, "first_irq_us": start, "last_irq_us": end,
            "span_us": end-start, "frames": len(row["frames"]), "checks": checks,
            "pass": all(checks.values())}


def summarize(samples):
    return {
        "samples": len(samples), "passed": sum(s["pass"] for s in samples),
        "irq": stock.histogram([s["irq"] for s in samples]),
        "span_us": stock.distribution([s["span_us"] for s in samples]),
        "max_poll_gap_us": stock.distribution([s["max_poll_gap_us"] for s in samples]),
        "exact_tracks": sum(s["exact_tracks"] for s in samples),
        "tracks": sum(s["tracks"] for s in samples),
    }


def describe_pattern(spec):
    return {
        "bbox": spec.bbox, "phases": spec.phases, "label_counts": spec.counts, "pairs": spec.pairs,
        "points": [{"xy": [p.x, p.y], "native_xy": stock.native_xy(p.x, p.y), "role": p.region,
                    "gray": [p.old, p.new], "wbf_old": p.lut_old, "label": p.mode,
                    "drive_byte": p.drive_byte, "lane": p.lane} for p in spec.points],
    }


def verify_signal(session, name):
    verify_session(session)
    sent, restore, end = (session[key] for key in ("signal_sent", "restore", "exit"))
    w, r, seq, sfw, sfr = restore["drained_queue"]
    stock.require(session["ready"]["mode"] == "signal" and sent["signal"] == end["signal"] == SIGNALS[name] and
                  sent["poll_busy"] == 1 and sent["bqwi_after"] == (sent["bqwi_before"]+1) % 32 and
                  w == r == (sent["bqwi_after"]+1) % 32 and seq == (sent["sequence"]+16) % (1 << 32) and
                  sfw == sfr and 0 < restore["drain_irq"] <= 39 and end["cache_flushes"] == 4 and
                  not session["sample"], f"{name} did not restore an interrupted BFB update")
    return {"signal": name, "published_while_active": True, "drained_irq": restore["drain_irq"],
            "gc_irq": restore["gc_irq"], "active_page_restored": True, "inactive_page_equal": True,
            "effect_mask": restore["effect_mask"], "poll_active": 0, "cache_flushes": 4}


def analyze(args):
    campaign, sessions = read_campaign(args.log)
    payload, patterns, hashes = fixture()
    is_full = args.trials is None
    if is_full:
        stock.require(campaign["host"]["kind"] == "board" and campaign["cleanup"]["removed"] and
                      campaign["host"]["fixture_sha256"] == sha256(payload).hexdigest() and
                      campaign["host"]["foreground"][1:] == campaign["host_after"]["foreground"][1:],
                      "formal campaign did not finish and clean up")
    bench, *signal_sessions = sessions
    verify_session(bench)
    stock.require(bench["ready"]["mode"] == "bench" and bench["exit"]["signal"] == 0, "wrong bench session")
    signals = []
    if signal_sessions or is_full:
        stock.require(len(signal_sessions) == len(SIGNALS) and
                      all(s["ready"]["daemon_pid"] == bench["ready"]["daemon_pid"] for s in signal_sessions),
                      "signal sessions or stock daemon continuity")
        signals = [verify_signal(session, name) for session, name in zip(signal_sessions, SIGNALS)]

    blob = args.waveform.read_bytes()
    stock.require(sha256(blob).hexdigest() == stock.WAVEFORM_SHA256, "unexpected original waveform hash")
    waves = waveforms(blob)
    groups, expected_trials, expected_samples = {}, set(), set()
    for name in ((args.group,) if args.group else COUNTS):
        trials = min(args.trials or COUNTS[name], COUNTS[name])
        samples = []
        for trial in range(1, trials + 1):
            key = name, trial
            expected_trials.add(key)
            setup = bench["trial"][key]
            state = (trial-1) % 2
            stock.require(setup["from"] == state and setup["gc_irq"] == 39 and
                          setup["quiet_us"] == 160000 and setup["quiet_irq"] == 0, f"{key} GC setup")
            previous = None
            for step in range(1, STEPCOUNT[name] + 1):
                sample_key = (*key, step)
                expected_samples.add(sample_key)
                spec = patterns[name, state] if name in MIXES else ptm_pattern(name, step)
                row = verify_sample(bench["sample"][sample_key], spec, waves)
                if previous is not None:
                    continuous = (row["queue_before"] == previous["queue_after"] and
                                  row["reqq"][:2] == previous["reqq"][2:])
                    row["checks"]["ptm_sequence"] = continuous
                    row["pass"] = row["pass"] and continuous
                row["from"] = state
                samples.append(row)
                previous = row
        summary = summarize(samples)
        if name in MIXES:
            summary["same_start"] = sum(s["k"] == 0 and s["checks"]["phase_zero"] for s in samples)
            summary["offset_vectors"] = [
                {"offsets": offsets, "count": count} for offsets, count in
                Counter(tuple(s["phase_offsets"]) for s in samples).items()]
            summary["subword_pairs"] = sum(len(s["subword_pairs_match"]) for s in samples)
            summary["subword_pairs_matched"] = sum(sum(s["subword_pairs_match"]) for s in samples)
            specs = [describe_pattern(patterns[name, state]) for state in range(2)]
            groups[name] = {"summary": summary, "offset_order": START_REGIONS[name],
                            "patterns_by_direction": specs, "samples": samples}
        else:
            steps = []
            for step in range(1, STEPCOUNT[name]+1):
                selected = [s for s in samples if s["step"] == step]
                steps.append({**summarize(selected), "step": step, "pattern": describe_pattern(ptm_pattern(name, step)),
                              "tested_patch_pulses": stock.histogram([s["active_pulses"][0] for s in selected])})
            groups[name] = {"summary": {**summary, "rounds": trials}, "steps": steps, "samples": samples}

    stock.require(set(bench["trial"]) == expected_trials and set(bench["sample"]) == expected_samples,
                  "unexpected samples or rounds")
    flushes = len(expected_trials) + 2*len(expected_samples) + 1
    stock.require(bench["exit"]["cache_flushes"] == flushes, "missing mode 3 cache flush")
    total, passed = len(expected_samples), sum(g["summary"]["passed"] for g in groups.values())
    if NAIVE in groups and FUNNEL in groups:
        groups["PTM_DESYNC_VS_FUNNEL"] = {name: groups.pop(name) for name in (NAIVE, FUNNEL)}
    result = {
        "schema": 1, "benchmark": "bfb-compositor", "formal": is_full, "pass": total == passed,
        "groups": groups, "targets": hashes, "fixture_sha256": sha256(payload).hexdigest(),
        "waveform_sha256": sha256(blob).hexdigest(), "logical_size": [W, H], "native_size": [H, W],
        "irq": 25, "poll_target_us": 1000, "quiet_us": 160000, "time_base": "CLOCK_MONOTONIC",
        "board": {**bench["mapping"], "api": bench["ready"]["api"], "yoffset": bench["ready"]["yoffset"],
                  "pgflip_refresh": 0, "bridge_attach_status": bench["bridge_attach"]["status"]},
        "normal_restore": bench["restore"], "normal_cache_flushes": flushes, "signal_restores": signals,
        "device_dir_removed": campaign.get("cleanup", {}).get("removed", False),
    }
    if "host" in campaign:
        result["binary_sha256"] = campaign["host"]["binary_sha256"]
    output = args.output or (OUTPUT if is_full else stock.ROOT / "reports" / "bfb-compositor-pilot-result.json")
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"{passed}/{total} BFB samples, {len(signals)} signal restores", flush=True)
    return 0 if total == passed else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    prep = sub.add_parser("prepare")
    prep.add_argument("output", type=Path, nargs="?", default=OUT / "bfb-targets.bin")
    run = sub.add_parser("run")
    run.add_argument("--trials", type=int, choices=range(1, 21))
    run.add_argument("--group", choices=COUNTS)
    run.add_argument("--signal-checks", action="store_true")
    camera = sub.add_parser("camera")
    camera.add_argument("group", choices=MIXES)
    for device in (run, camera):
        device.add_argument("--adb", default="adb")
        device.add_argument("--binary", type=Path, default=OUT / "bfb_compositor")
        device.add_argument("--notification-timeout-seconds", type=int, default=180)
    check = sub.add_parser("analyze")
    check.add_argument("log", type=Path)
    check.add_argument("--waveform", required=True, type=Path)
    check.add_argument("--output", type=Path)
    check.add_argument("--trials", type=int, choices=range(1, 21))
    check.add_argument("--group", choices=COUNTS)
    args = parser.parse_args()
    if args.command == "prepare":
        prepare(args.output)
    elif args.command in ("run", "camera"):
        run_board(args)
    else:
        stock.require(args.trials or not args.group, "a group filter requires --trials")
        return analyze(args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
