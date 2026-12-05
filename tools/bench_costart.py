"""Prepare inputs, collect stock EPD traces, and verify subframe alignment."""

import argparse
from collections import Counter
from datetime import datetime, timezone
from functools import lru_cache
from hashlib import sha256
import json
from pathlib import Path
from queue import Empty, Queue
import statistics
import struct
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import time

from PIL import Image, ImageDraw, ImageFont

from refresh_preflight import stock_gray

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "waveform"))
from gray_cycles import reconstruct_gu
from wbf import read_index, slot_frames, transition_codes

DEVICE_DIR = "/data/local/tmp/nook-run011"
OUT = ROOT / "device" / "out"
OUTPUT = ROOT / "artifacts" / "benchmarks" / "board-costart.json"
TARGETS = ROOT / "artifacts" / "targets"
SIZE = (600, 800)
TITLE = (136, 32, 383, 99)
CHESS = (60, 220, 539, 699)
UPPER = (60, 220, 539, 459)
LOWER = (60, 460, 539, 699)
FOOTER = (136, 720, 383, 787)
TIGHT = (60, 32, 539, 699)
PATCH = (96, 176, 415, 415)
FULL = (0, 0, 599, 799)
REGIONS = (TITLE, UPPER, LOWER, FOOTER)
WATCH_PER_REGION = 6
SINGLE_WATCH = ((192, 260), (216, 260), (112, 192), (540, 708))
A_GROUPS = {
    "GC_SCREEN": (FULL, 0), "GC_AREA": (PATCH, 0), "GU_AREA": (PATCH, 1),
    "DU_AREA": (PATCH, 2), "A2_AREA": (PATCH, 3), "GL_SCREEN": (FULL, 4),
    "GL_AREA": (PATCH, 4), "VU_AREA": (PATCH, 128), "AUTO_PURE_BW": (PATCH, 256),
    "AUTO_STATIC_GRAY_BG": (PATCH, 256), "DU_STATIC_GRAY_BG": (PATCH, 2),
}
B_GROUPS = {
    "TIGHT_GU": [(TIGHT, 1)],
    "DU_GU_0US": [(CHESS, 2), (TITLE, 1)],
    "A2_GU_0US": [(CHESS, 3), (TITLE, 1)],
    "GU_DU_0US": [(TITLE, 1), (CHESS, 2)],
    "EFFECT_DECOMPOSE": [(TIGHT, 1)],
    "MULTI4_0US": [(TITLE, 1), (UPPER, 2), (LOWER, 2), (FOOTER, 1)],
    "DU_GU_CPU_CONTENTION": [(CHESS, 2), (TITLE, 1)],
    "FORCED_SERIAL": [(CHESS, 2), (TITLE, 1)],
}
COUNTS = {**dict.fromkeys(A_GROUPS, 10), **dict.fromkeys(B_GROUPS, 20), "FORCED_SERIAL": 10}
STAT_NAMES = (
    "stm_us", "stm_n", "wtm_us", "wtm_n", "ssubf_us", "ssubf_n", "wsubf_us", "wsubf_n",
    "screen_sequences", "area_updates", "screen_updates", "rejected_updates",
    "total_subframes", "missed_subframes", "max_missed_subframes",
    "pre_blit_latency_us", "full_latency_us",
)
WAVEFORM_SHA256 = "92fb5c1c42c89075f18036f415497782048887fa4f5a793a3d68bbe864848a1f"


def require(condition, message):
    if not condition:
        raise ValueError(message)


def adb_call(adb, *args):
    return subprocess.run([adb, "-d", *args], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=20, check=True).stdout


def rgb565(image):
    values = [(r >> 3) << 11 | (g >> 2) << 5 | (b >> 3) for r, g, b in image.getdata()]
    return struct.pack(f"<{len(values)}H", *values)


def native_xy(x, y):
    return 799 - y, x


def native_box(box):
    x0, y0, x1, y1 = box
    return [799 - y1, x0, 799 - y0, x1]


def watch_points(box, pages):
    x0, y0, x1, y1 = box
    pixels = [page.load() for page in pages]
    by_pair = {}
    for y in range(y0 + 2, y1 - 1):
        for x in range(x0 + 2, x1 - 1):
            a, b = (stock_gray(*p[x, y]) for p in pixels)
            if a != b:
                by_pair.setdefault((a, b), []).append((x, y))
    require(by_pair, "watch region has no changed pixels")
    ranked = sorted(by_pair, key=lambda pair: (-len(by_pair[pair]), pair))
    # Keep a sparse sample of the more common transitions and several gray pairs.
    gray = [pair for pair in ranked if any(g not in (0, 15) for g in pair)]
    ranked = list(dict.fromkeys(ranked[:2] + gray + ranked))
    points = []
    for i in range(WATCH_PER_REGION):
        pair = ranked[i % len(ranked)]
        locations = by_pair[pair]
        x, y = locations[min((i + 1) * len(locations) // (WATCH_PER_REGION + 1),
                             len(locations) - 1)]
        px, py = native_xy(x, y)
        points.append({"xy": [x, y], "gray": list(pair), "byte": (py * 800 + px) // 4,
                       "bit_pair": px % 4})
    return points


@lru_cache(maxsize=1)
def fixture():
    payload = bytearray()
    images, footers, full, digests = [], [], [], {}
    manifest = {record["file"]: record["sha256"] for record in
                json.loads((TARGETS / "manifest.json").read_text())["targets"]}
    for i, name in enumerate(("03-checker.png", "04-checker-inverse.png"), start=3):
        source = TARGETS / name
        digests[name] = sha256(source.read_bytes()).hexdigest()
        require(digests[name] == manifest[name], f"target hash mismatch for {name}")
        with Image.open(source) as img:
            require(img.size == SIZE, f"bad target geometry for {name}")
            page = img.convert("RGB")
        images.append(page)
        payload.extend(rgb565(page))
        footer = Image.new("RGB", (248, 68), "white")
        ImageDraw.Draw(footer).text((124, 34), f"{i:02d}", anchor="mm",
                                     fill="black", font=ImageFont.load_default(size=46))
        footers.append(footer)
        reader = page.copy()
        reader.paste(footer, FOOTER[:2])
        full.append(reader)
    for footer in footers:
        payload.extend(rgb565(footer))
    for y in range(CHESS[1], CHESS[3] + 1):
        for x in range(CHESS[0], CHESS[2] + 1):
            a, b = (stock_gray(*p.getpixel((x, y))) for p in images)
            require((a, b) in ((0, 15), (15, 0)), "checker leaves black/white endpoints")
    for page in images:
        require(any(0 < stock_gray(*px) < 15
                    for px in page.crop((136, 32, 384, 100)).getdata()), "title lacks gray")
    points = [point for box in REGIONS for point in watch_points(box, full)]
    payload.extend(struct.pack(f"<{len(points)}I", *(p["byte"] for p in points)))
    return bytes(payload), points, digests


def utc_stamp():
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")


def write_fixture(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=path.parent) as temp:
        staged = Path(temp) / path.name
        staged.write_bytes(payload)
        staged.replace(path)


def stage_probe(adb, binary, targets):
    ready = adb_call(adb, "shell", f"if [ -d {DEVICE_DIR} ] || mkdir {DEVICE_DIR}; then echo ready; fi")
    require("ready" in ready.split(), "could not create the device directory")
    stamp = utc_stamp()
    probe_path = f"{DEVICE_DIR}/co_start_probe"
    targets_path = f"{DEVICE_DIR}/targets.bin"
    probe_upload, targets_upload = (f"{path}.{stamp}.new" for path in (probe_path, targets_path))
    adb_call(adb, "push", str(binary), probe_upload)
    adb_call(adb, "push", str(targets), targets_upload)
    staged = adb_call(adb, "shell", f"chmod 755 {probe_upload} && mv {targets_upload} {targets_path} && "
                      f"mv {probe_upload} {probe_path} && echo staged")
    require("staged" in staged.split(), "could not stage the probe and targets")


def collect(adb, log, groups, notification_timeout_seconds):
    # Wait for the superuser toast before the first framebuffer snapshot.
    steps = ["sleep 6", f"cd {DEVICE_DIR}"]
    steps.extend(f"./co_start_probe {name} {count}" for name, count in groups)
    command = 'su -c "' + " && ".join(steps) + '"'
    process = subprocess.Popen([adb, "-d", "shell", command], stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                               errors="replace", bufsize=1)
    records = Queue()

    def read_lines():
        for line in process.stdout:
            records.put(line.strip())
        records.put(None)

    Thread(target=read_lines, daemon=True).start()
    stopped = False
    ready = restored = None
    done = 0
    seen = 0
    name, count = groups[0]
    deadline = time.monotonic() + 110
    heartbeat = time.monotonic() + notification_timeout_seconds
    try:
        while True:
            now = time.monotonic()
            if now >= heartbeat:
                print(f"{name} {seen}/{count}", flush=True)
                heartbeat = now + notification_timeout_seconds
            if now >= deadline:
                raise TimeoutError(f"{name} timed out")
            try:
                line = records.get(timeout=1)
            except Empty:
                continue
            if line is None:
                stopped = True
                break
            if not line:
                continue
            print(line, file=log, flush=True)
            if not line.startswith("{"):
                continue
            row = json.loads(line)
            if row["type"] == "ready":
                require(row["group"] == name and ready is None, "unexpected device group")
                ready = row
            elif row["type"] == "sample":
                seen += 1
                print(f"{name} {seen}/{count} IRQ={row['irq']} "
                      f"PMIC={row['temp_c']} DSP={row['dsp_temp_c']}", flush=True)
            elif row["type"] == "restore":
                restored = row
            elif row["type"] == "error":
                print(f"{name} {row['stage']} errno={row['errno']}", flush=True)
            elif row["type"] == "exit":
                require(ready and restored and restored["ok"] and
                        row["rc"] == row["signal"] == 0 and seen == count,
                        f"{name} lacked complete samples or verified restore")
                done += 1
                ready = restored = None
                seen = 0
                if done < len(groups):
                    name, count = groups[done]
                    deadline = time.monotonic() + 110
    finally:
        if not stopped and process.poll() is None:
            if ready and ready["pid"] > 1:
                pid = int(ready["pid"])
                subprocess.run([adb, "-d", "shell",
                                f'su -c "kill -TERM {pid}"'], capture_output=True, timeout=8)
            process.wait(timeout=10)
    require(process.wait() == 0 and done == len(groups), f"{name} ended before completion")


def run_board(args):
    names = args.groups or list(COUNTS)
    require(len(names) == len(set(names)), "duplicate group")
    focus = subprocess.run(
        [args.adb, "-d", "shell",
         "dumpsys window windows | grep -i currentfocus; "
         "dumpsys activity activities | grep -i mResumedActivity; "
         "dumpsys power | grep mPowerState; "
         "cat /sys/class/graphics/fb0/pan /sys/class/graphics/fb0/pgflip_refresh "
         "/sys/class/graphics/fb0/rotate /sys/class/graphics/fb0/epd_disable"],
        capture_output=True, text=True, timeout=15, check=True,
    ).stdout
    require("mCurrentFocus" in focus and "WidgetTest" not in focus, "unstable or unknown foreground")
    targets = OUT / "targets.bin"
    if not targets.is_file():
        write_fixture(targets, fixture()[0])
    binary = OUT / "co_start_probe"
    if binary.is_file():
        stage_probe(args.adb, binary, targets)
    kind = "pilot" if args.trials else "board"
    dst = ROOT / "reports" / f"board-costart-{kind}-{utc_stamp()}.jsonl"
    dst.parent.mkdir(parents=True, exist_ok=True)
    print(dst.relative_to(ROOT), flush=True)
    with dst.open("x", encoding="utf-8", buffering=1) as log:
        print(json.dumps({"type": "host", "foreground": focus.splitlines(), "groups": names}),
              file=log, flush=True)
        collect(args.adb, log, [(name, args.trials or COUNTS[name]) for name in names],
                args.notification_timeout_seconds)


def read_campaign(paths):
    collected = {}
    run = None
    for path in paths:
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            if not line.strip():
                continue
            row = json.loads(line)
            kind = row["type"]
            if kind == "host":
                require(run is None, f"unfinished group before {path.name}")
            elif kind == "ready":
                require(run is None, f"missing previous exit in {path.name}")
                require(row["api"] == 0x207 and row["yoffset"] in (0, 800) and
                        row["pgflip_refresh"] == row["rotate"] == row["hwstate"] ==
                        row["idle_irq"] == 0 and row["panel_rotation"] == 270 and row["tap"],
                        "preflight did not pass")
                run = {"name": row["group"], "samples": []}
            elif kind == "sample":
                require(run and row["group"] == run["name"], "sample outside its group")
                run["samples"].append(row)
            elif kind == "restore":
                require(run and "restore" not in run and row["ok"] and
                        all(row[field] == 1 for field in (
                            "effects", "baseline_effects", "drain", "same_page", "gc",
                            "idle", "pixels", "inactive")) and row["gc_irq"] > 0,
                        "restore check failed")
                run["restore"] = {key: value for key, value in row.items() if key != "type"}
            elif kind == "exit":
                require(run and "restore" in run and row["rc"] == row["signal"] == 0,
                        "group did not exit cleanly")
                name = run.pop("name")
                require(name in COUNTS and name not in collected, f"unexpected or duplicate group {name}")
                collected[name] = run
                run = None
            else:
                require(kind == "effect_initial", f"unaccepted board record {kind} in {path.name}")
        require(run is None, f"incomplete group in {path.name}")
    require(set(collected) == set(COUNTS),
            "missing groups: " + ", ".join(sorted(set(COUNTS) - collected.keys())))
    return collected


def distribution(values):
    clean = [value for value in values if value is not None]
    return {"min": min(clean), "median": statistics.median(clean), "max": max(clean)} if clean else None


def histogram(values):
    return dict(sorted(Counter(value for value in values if value is not None).items()))


def wave_tracks(blob, points):
    edges, _, _ = read_index(blob)
    tracks = {}
    for i, upper in enumerate(edges[1:]):
        packed = {mode: slot_frames(blob, slot, upper)
                  for mode, slot in ((1, 2), (2, 1), (3, 4))}
        packed[1] = reconstruct_gu(packed[1])
        for mode, wave in packed.items():
            for reverse in (0, 1):
                for region in range(len(REGIONS)):
                    point_slice = points[region*WATCH_PER_REGION:(region+1)*WATCH_PER_REGION]
                    transitions = [p["gray"][::-1] if reverse else p["gray"] for p in point_slice]
                    trace = list(zip(*(transition_codes(wave, *pair) for pair in transitions)))
                    tracks[i, mode, reverse, region] = trace
    return edges, tracks


def fit_offset(observed, expected, complete):
    a = [i for i, vector in enumerate(observed) if any(vector)]
    b = [i for i, vector in enumerate(expected) if any(vector)]
    if not a or not b:
        return None
    start = a[0] - b[0]
    if start < 0 or (complete and start + len(expected) > len(observed)):
        return None
    zero = (0,) * len(expected[0])
    padded = ([zero] * start + expected + [zero] * len(observed))[:len(observed)]
    return start if padded == observed else None


def intact_prefix(sample):
    increments = [delta for _, delta in sample["events"]]
    if sum(delta > 1 for delta in increments) != 1 or increments[-1] == 1:
        return 0
    # The final coalesced IRQ read follows an uninterrupted run of one-IRQ reads.
    return min(len(increments)-1, len(sample["frames"])-sample["lost_frames"])


def starts_for_sample(name, sample, points, edges, tracks):
    # Decode the pixel drive codes already published in the DSP subframe ring.
    if not sample["frames"]:
        return {"k": None, "reason": "unreadable DSP frames"}
    complete = not sample["lost_frames"] and sample["phase_irq_check"]
    n = len(sample["frames"]) if complete else intact_prefix(sample)
    if n < 6:
        return {"k": None, "reason": "unreadable DSP frames"}
    raw = [bytes.fromhex(encoded) for _, encoded in sample["frames"][:n]]
    require(all(len(frame) == len(points) for frame in raw), "wrong drive byte count")
    observed = []
    for region in range(len(REGIONS)):
        start = region * WATCH_PER_REGION
        stop = start + WATCH_PER_REGION
        observed.append([tuple((frame[j] >> (2*points[j]["bit_pair"])) & 3
                               for j in range(start, stop)) for frame in raw])
    modes = (1, 3, 3) if name == "A2_GU_0US" else (1, 2, 2)
    if name == "TIGHT_GU":
        modes = (1, 1, 1)
    elif name == "MULTI4_0US":
        modes = (1, 2, 2, 1)
    candidates = []
    for i in range(len(edges)-1):
        offsets = [fit_offset(observed[r], tracks[i, mode, sample["from"], r], complete)
                   for r, mode in enumerate(modes)]
        if None not in offsets and (len(modes) == 4 or not any(map(any, observed[3]))):
            candidates.append((i, offsets, list(modes)))
    if name == "EFFECT_DECOMPOSE" and not candidates:
        for i in range(len(edges)-1):
            alternate = (1, 1, 1)
            offsets = [fit_offset(observed[r], tracks[i, mode, sample["from"], r], complete)
                       for r, mode in enumerate(alternate)]
            if None not in offsets and not any(map(any, observed[3])):
                candidates.append((i, offsets, list(alternate)))
    if not candidates:
        return {"k": None, "reason": "drive profile does not match a whole WBF trace"}
    values = {tuple(offsets) for _, offsets, _ in candidates}
    bins = [i for i, _, _ in candidates]
    if len(values) != 1:
        return {"k": None, "temperature_bins": bins, "offset_candidates": sorted(values),
                "reason": "more than one offset matches the drive profile"}
    offsets = list(values.pop())
    applied = candidates[0][2]
    return {"k": max(offsets) - min(offsets), "offsets": offsets, "observed_modes": applied,
            "temperature_bins": bins, "gu_minus_chess": offsets[0] - offsets[1],
            "requested_mix": applied == list(modes),
            "observed_frames": n, "complete_frame_trace": complete}


def verify_sample(name, row, index):
    require(row["trial"] == index and row["from"] == ((index-1) & 1) and row["setup_irq"] > 0 and
            row["pretrial_idle_us"] >= 160000 and row["pretrial_irq"] == row["hwstate"] == 0,
            f"{name} trial {index} failed start-state or sampling check")
    submitted = [(tuple(box[:4]), box[4]) for box in row["submits"]]
    want = [A_GROUPS[name]] if name in A_GROUPS else B_GROUPS[name]
    require(submitted == want and
            all(0 <= command[5] <= command[6] and not command[7] for command in row["submits"]),
            f"{name} trial {index} submission differs")
    events = row["events"]
    require(sum(delta for _, delta in events) == row["irq"] and
            all(d > 0 and 0 <= t and (j == 0 or events[j-1][0] < t)
                for j, (t, d) in enumerate(events)) and
            row["first_us"] == (events[0][0] if events else -1) and
            row["last_us"] == (events[-1][0] if events else -1),
            f"{name} trial {index} invalid IRQ trace")
    require(len(row["stats_before"]) == len(row["stats_after"]) == len(STAT_NAMES), "bad stats ABI")
    stats = dict(zip(STAT_NAMES, (b-a for a, b in zip(row["stats_before"], row["stats_after"]))))
    require(0 <= stats["missed_subframes"] <= row["irq"] and
            0 <= stats["screen_sequences"] <= row["irq"] and
            0 <= row["polls"][1] <= row["polls"][0] and row["polls"][0] > 0,
            f"{name} trial {index} impossible counters")
    require((row["split_irq"] > 0) == (name == "FORCED_SERIAL"), "bad serial split marker")
    raw = {key: value for key, value in row.items() if key != "type" and key != "group"}
    raw["span_us"] = row["last_us"] - row["first_us"] if events else None
    raw["stats_delta"] = stats
    raw["drawing_rects_native"] = [box[2:6] for box in row["blits"] if not box[7]]
    traces = [bytes.fromhex(encoded) for _, encoded in row["frames"]]
    require(all(len(v) == (len(SINGLE_WATCH) if name in A_GROUPS else len(REGIONS)*WATCH_PER_REGION)
                for v in traces), "bad drive bytes")
    expected_phases = row["irq"] - stats["screen_sequences"] - stats["missed_subframes"]
    raw["captured_frames"] = len(traces)
    raw["dss_phase_count"] = expected_phases
    raw["phase_irq_check"] = expected_phases == len(traces)
    if name in A_GROUPS:
        raw["bfb_mode_tags"] = [pixel >> 4 for pixel in row["bfb_patch"]]
        raw["active_drive_frames"] = [
            sum(((v[i] >> (2*(native_xy(*point)[0] % 4))) & 3) in (1, 2) for v in traces)
            for i, point in enumerate(SINGLE_WATCH)
        ]
    return raw


def analyze(args):
    data = read_campaign(args.logs)
    payload, points, png_hashes = fixture()
    blob = args.waveform.read_bytes()
    require(sha256(blob).hexdigest() == WAVEFORM_SHA256, "unexpected original waveform hash")
    edges, tracks = wave_tracks(blob, points)
    groups = {}
    for name in COUNTS:
        entry = data[name]
        require(len(entry["samples"]) == COUNTS[name], f"{name} sample count")
        samples = [verify_sample(name, row, i) for i, row in enumerate(entry["samples"], start=1)]
        entry["samples"] = samples
        if name in B_GROUPS:
            for row in samples:
                row["costart"] = starts_for_sample(name, row, points, edges, tracks)
        entry["summary"] = {
            key: distribution([None if key in ("first_us", "last_us") and row[key] == -1
                               else row[key] for row in samples])
            for key in ("irq", "first_us", "last_us", "span_us", "captured_frames",
                        "dss_phase_count", "max_poll_gap_us")
        }
        entry["summary"]["irq_histogram"] = histogram([row["irq"] for row in samples])
        entry["summary"]["temperature_c"] = distribution([t for row in samples for t in row["temp_c"]])
        entry["summary"]["dsp_temperature_c"] = distribution(
            [t for row in samples for t in row["dsp_temp_c"]])
        entry["summary"]["stats_delta"] = {
            key: distribution([row["stats_delta"][key] for row in samples]) for key in STAT_NAMES
        }
        if name in B_GROUPS:
            offsets = [row["costart"]["k"] for row in samples]
            correct = [row["costart"]["k"] for row in samples if row["costart"].get("requested_mix")]
            hits = correct.count(0)
            unknown = offsets.count(None)
            entry["summary"]["costart"] = {
                "k": distribution(offsets), "k_histogram": histogram(offsets),
                "classified": len(samples)-unknown,
                "requested_mode_samples": len(correct), "same_start_count": hits,
                "same_start_rate": hits / len(samples) if not unknown else None,
                "same_start_rate_bounds": [hits / len(samples), (hits + unknown) / len(samples)],
                "offset_vectors": [
                    {"offsets": list(vector), "count": count}
                    for vector, count in sorted(Counter(
                        tuple(row["costart"]["offsets"]) for row in samples
                        if row["costart"].get("requested_mix")).items())
                ],
                "gu_minus_chess_histogram": histogram(
                    [row["costart"].get("gu_minus_chess") for row in samples]),
            }
        groups[name] = entry
    result = {
        "schema": 1, "benchmark": "board-costart", "groups": groups, "targets": png_hashes,
        "fixture_sha256": sha256(payload).hexdigest(), "watch_points": points,
        "single_mode_watch_points": SINGLE_WATCH,
        "waveform_sha256": sha256(blob).hexdigest(), "waveform_temperature_edges_c": edges,
        "logical_size": SIZE, "native_size": [800, 600], "panel_rotation": 270,
        "poll_target_us": 1500, "time_base": "CLOCK_MONOTONIC",
        "native_dsp_budget": (800 + 20)*600 + 1000,
        "multi4_dsp_cost": sum((b[3]-b[1]+21)*(b[2]-b[0]+1)+1000 for b, _ in B_GROUPS["MULTI4_0US"]),
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"{sum(COUNTS.values())} samples, {len(groups)} clean restores")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    build = sub.add_parser("prepare")
    build.add_argument("output", type=Path)
    run = sub.add_parser("run")
    run.add_argument("--adb", default="adb")
    run.add_argument("--groups", nargs="+", choices=COUNTS)
    run.add_argument("--trials", type=int, choices=range(1, 21))
    run.add_argument("--notification-timeout-seconds", type=int, default=180)
    check = sub.add_parser("analyze")
    check.add_argument("logs", type=Path, nargs="+")
    check.add_argument("--waveform", type=Path, required=True)
    check.add_argument("--output", type=Path, default=OUTPUT)
    args = parser.parse_args()
    if args.command == "prepare":
        blob, points, _ = fixture()
        write_fixture(args.output, blob)
        print(f"{len(blob)} bytes, {len(points)} DSP watch points, SHA-256 {sha256(blob).hexdigest()}")
    elif args.command == "run":
        require(180 <= args.notification_timeout_seconds <= 600, "heartbeat must be 180–600 s")
        run_board(args)
    elif args.command == "analyze":
        analyze(args)


if __name__ == "__main__":
    main()
