"""Rehearse, capture, or replay the NOOK optical refresh benchmark."""

import argparse
import base64
from contextlib import contextmanager
from hashlib import sha256
from io import BytesIO
import json
import math
import os
from pathlib import Path
from queue import Empty, Queue
import shutil
import struct
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import time

from PIL import Image

import verify_compositor as bfb

stock = bfb.stock
require = stock.require
ROOT = stock.ROOT
sys.path.insert(0, str(ROOT))
DEVICE = '/data/local/tmp/nook-run013'
PROGRAM = f'{DEVICE}/bfb_compositor'
OUTPUT = ROOT / 'artifacts' / 'benchmarks'
CAPTURE_MS = 22_000
END_MS = 19_600
MAX_PACK_BYTES = 16 * 1024 * 1024
TIGHT = (105, 280, 494, 479)
BLOCK_PIXELS = 170 * 200
GC, GU, DU, A2 = 0, bfb.GU, bfb.DU, bfb.A2
MODES = ('GC', 'GU', 'DU', 'A2')
LEFT = ((160, 326), (235, 430))
RIGHT = ((370, 326), (440, 430))
GAP = ((297, 326), (305, 430))
REFS = ((300, 61, 'white', 15), (300, 130, 'black', 0), (300, 711, 'white_margin', 15))
# The old values below are PTM levels. The left block still shows gray 8 after steps 1–3.
ACTIONS = (
    (1600, 'PTM_A2_DU', (8, 0, A2), (8, 0, DU)),
    (3800, 'PTM_DU_A2', (0, 0, DU), (0, 15, A2)),
    (6000, 'PTM_DU_A2', (0, 0, DU), (15, 0, A2)),
    (8200, 'OPTICS_GC', (0, 0, GC), (0, 3, GC)),
    (10800, 'TIGHT_GU', (0, 15, GU), (3, 12, GU)),
    (13000, 'BFB_A2_GU', (15, 0, A2), (12, 3, GU)),
    (15200, 'BFB_A2_GU', (0, 15, A2), (3, 12, GU)),
    (17400, 'TIGHT_GU', (15, 0, GU), (12, 3, GU)),
)


def action_spec(step, phases):
    _, group, left, right = ACTIONS[step - 1]
    is_gc = group == 'OPTICS_GC'
    gap_mode = A2 if step <= 3 else GC if is_gc else GU
    transitions = ((LEFT, 'left', left), (RIGHT, 'right', right),
                   (GAP, 'gap', (15, 15, gap_mode)))
    points = [bfb.Point(x, y, name, old, new, mode, old)
              for coords, name, (old, new, mode) in transitions for x, y in coords]
    counts = [0] * 5
    if is_gc:
        points.extend(bfb.Point(x, y, name, level, level, GC, level) for x, y, name, level in REFS)
        counts[GC] = bfb.PIXELS
    else:
        counts[left[2]] += BLOCK_PIXELS
        counts[right[2]] += BLOCK_PIXELS
        counts[gap_mode] += 50 * 200
    return bfb.Pattern(stock.FULL if is_gc else TIGHT, tuple(points), tuple(counts), phases)


def read_waveform(args):
    local = args.waveform or os.environ.get('EPD_WBF')
    if local:
        return waveform_bins(Path(local).read_bytes())
    with TemporaryDirectory(prefix='nook-optics-') as temp:
        path = Path(temp) / 'EpdWaveform'
        try:
            bfb.adb_call(args.adb, 'pull', '/rom/devconf/EpdWaveform', str(path))
        except subprocess.CalledProcessError as error:
            raise ValueError('cannot read the factory WBF; supply a backup with --waveform') from error
        return waveform_bins(path.read_bytes())


def waveform_bins(waveform):
    require(sha256(waveform).hexdigest() == stock.WAVEFORM_SHA256, 'unexpected factory waveform')
    return [(limits, {**curves, GC: stock.slot_frames(waveform, 2, limits[1])})
            for limits, curves in bfb.waveforms(waveform)]


def verify_board(rows, waves, digest):
    session = {}
    samples = []
    for row in rows:
        kind = row['type']
        if kind == 'sample':
            samples.append(row)
        else:
            if kind == 'bfb_mapping':
                kind = 'mapping'
            require(kind not in session, f'duplicate board event {kind}')
            session[kind] = row
    bfb.verify_session(session)
    require(session['ready']['mode'] == 'optics' and session['exit']['signal'] == 0 and
            session['exit']['cache_flushes'] == 15, 'wrong board mode, signal, or cache flush count')
    ready, start, done, release, restore = (
        session[k] for k in ('optics_ready', 'optics_start', 'optics_done', 'optics_release', 'restore'))
    epoch = start['mono_us']
    require(0 < ready['mono_us'] <= epoch and ready['gc_irq'] == 39 and ready['quiet_irq'] == 0,
            'setup GC did not settle before the start')
    require(END_MS * 1000 <= done['mono_us'] - epoch < 20_500_000 and
            done['mono_us'] <= release['mono_us'] <= restore['start_mono_us'] < restore['complete_mono_us'] and
            done['quiet_irq'] == release['quiet_irq'] == 0 and restore['drain_irq'] == 0,
            'sequence length or final hold failed')
    require(len(samples) == len(ACTIONS), 'expected eight board actions')

    checked = []
    previous = epoch
    reqq_end = None
    queue_end = None
    irq_end = None
    for step, row in enumerate(samples, 1):
        at_ms, group, left, right = ACTIONS[step - 1]
        submit, complete = row['submit_mono_us'], row['complete_mono_us']
        error_us = submit - epoch - at_ms * 1000
        require((row['trial'], row['step'], row['group']) == (1, step, group), f'wrong action {step}')
        require(previous < submit < complete <= done['mono_us'] and 0 <= error_us <= 80_000 and
                submit + row['events'][-1][0] <= complete, f'action {step} missed its monotonic deadline')
        require((queue_end is None or queue_end == row['queue_before']) and
                (reqq_end is None or reqq_end == row['reqq'][:2]), f'queues changed between actions at {step}')
        irq_before, irq_after = row['irq25_before_after']
        require((irq_end is None or irq_end == irq_before) and irq_after-irq_before == row['irq'],
                f'DSS IRQ 25 changed between actions at {step}')
        irq_end = irq_after
        previous, reqq_end, queue_end = complete, row['reqq'][2:], row['queue_after']
        # Test the possible temperature bins independently. Track lengths and labels then
        # decide whether each bin predicts the observed trace, including padding by hold codes.
        candidates = []
        mismatches = []
        low, high = row['dsp_temp_c']
        for limits, waveform in waves:
            if not limits[0] <= low <= high <= limits[1]:
                continue
            active = [stock.transition_codes(waveform[mode], old, new) for old, new, mode in (left, right)]
            phases = max((len(codes) for codes in active if any(codes)), default=0)
            if phases == 0:
                continue
            spec = action_spec(step, phases)
            result = bfb.verify_sample(row, spec, [(limits, waveform)],
                                       stock_update=group in ('OPTICS_GC', 'TIGHT_GU'),
                                       start_regions=('left', 'right') if step >= 5 else (),
                                       omit_inactive_phases=step in (2, 3))
            if result['pass']:
                candidates.append(result)
            else:
                mismatches.append([name for name, passed in result['checks'].items() if not passed])
        require(candidates, f'action {step} has no exact IRQ, ring and WBF match: {mismatches}')
        proof = candidates[0]
        pulses = proof['active_pulses']
        starts = [next((i for i, code in enumerate(track) if code in '12'), None)
                  for track in proof['drive_codes']]
        if step <= 3:
            require(pulses[:2] == [0, 0] and pulses[2:4] == [10 if step == 1 else 9] * 2 and
                    pulses[4:6] == [0, 0], f'wrong PTM/funnel pulses in action {step}')
        if step >= 5:
            left_start = starts[0] == starts[1] and starts[0] is not None and (
                starts[0] >= 16 if group == 'TIGHT_GU' else starts[0] == 0)
            require(left_start and
                    starts[2] == starts[3] and starts[2] is not None and pulses[4:6] == [0, 0],
                    f'wrong ABBA starting phases in action {step}')
        checked.append({
            'step': step, 'group': group, 'scheduled_ms': at_ms, 'submit_us': submit - epoch,
            'complete_us': complete - epoch, 'submit_error_us': error_us,
            'pair_modes': [MODES[left[2]], MODES[right[2]]], 'irq': proof['irq'],
            'first_irq_us': proof['first_irq_us'], 'last_irq_us': proof['last_irq_us'],
            'span_us': proof['span_us'], 'max_poll_gap_us': proof['max_poll_gap_us'],
            'irq_events_us': proof['events'], 'dsp_temp_c': proof['dsp_temp_c'], 'pmic_temp_c': proof['temp_c'],
            'subframes': proof['frames'], 'active_pulses': pulses, 'first_active_phase': starts,
            'waveform_phase_offsets': proof['phase_offsets'],
            'drive_codes': proof['drive_codes'], 'wbf_codes': proof['wbf_codes'],
            'wbf_bins_c': [c['wbf_bins_c'][0] for c in candidates], 'checks': proof['checks'],
        })
    require(restore['drained_queue'] == queue_end, 'display queue changed during the hold')
    require(all(checked[a-1]['drive_codes'][2:4] == checked[b-1]['drive_codes'][2:4]
                for a, b in ((5, 7), (6, 8))), 'ABBA right-block GU controls differ in the same direction')
    return {'schema': 1, 'benchmark': 'optics', 'binary_sha256': digest, 'irq': 25,
            'time_base': 'CLOCK_MONOTONIC', 'setup_gc_irq': ready['gc_irq'], 'actions': checked,
            'actions_end_us': done['mono_us'] - epoch, 'hold_until_us': release['mono_us'] - epoch,
            'restore_complete_us': restore['complete_mono_us'] - epoch,
            'restoration': {key: restore[key] for key in
                            ('drain', 'same_page', 'gc', 'gc_irq', 'pixels', 'inactive', 'effects',
                             'idle', 'ok')}, 'wake_released': session['exit']['wake_released']}


class Nook:
    def __init__(self, adb, log):
        # Let the superuser toast clear before checking fb0.
        command = f'su -c "umask 077 && sleep 6 && exec {PROGRAM} optics"'
        self.adb = adb
        self.proc = subprocess.Popen([adb, '-d', 'shell', command], stdin=subprocess.DEVNULL,
                                     stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        self.messages = Queue()
        self.rows = []
        self.reader = Thread(target=self.read, args=(log,), daemon=True)
        self.reader.start()

    def read(self, log):
        try:
            with self.proc.stdout:
                for raw in self.proc.stdout:
                    when = time.monotonic_ns()
                    line = raw.decode('utf-8', errors='replace').strip()
                    if not line:
                        continue
                    print(line, file=log, flush=True)
                    if not line.startswith('{'):
                        continue
                    row = json.loads(line)
                    self.rows.append(row)
                    self.messages.put((row, when))
                    if row['type'] == 'sample':
                        print(f"Nook {row['step']}/8 {row['group']} ({row['irq']} IRQ)", flush=True)
        finally:
            self.messages.put(None)

    def wait(self, kind, timeout):
        deadline = time.monotonic() + timeout
        while True:
            try:
                item = self.messages.get(timeout=max(0, deadline - time.monotonic()))
            except Empty:
                raise TimeoutError(f'Nook did not report {kind}') from None
            if item is None:
                raise RuntimeError(f'Nook stopped before {kind}')
            row, when = item
            if row['type'] == 'error':
                raise RuntimeError(f"Nook failed at {row['stage']} (errno {row['errno']})")
            if row['type'] == kind:
                return row, when

    def send(self, command):
        require(command in ('go', 'finish', 'quit'), 'invalid Nook command')
        sent = bfb.adb_call(self.adb, 'shell', f': > {DEVICE}/active/{command} && echo queued')
        require('queued' in sent.split(), f'Nook did not queue {command}')

    def close(self):
        try:
            if self.proc.poll() is None:
                try:
                    self.send('quit')
                except (OSError, ValueError, subprocess.SubprocessError):
                    pass
                try:
                    self.proc.wait(timeout=27)
                except subprocess.TimeoutExpired:
                    self.proc.terminate()
                    self.proc.wait(timeout=5)
        finally:
            self.reader.join(timeout=3)


def stage_program(args):
    digest = sha256(args.binary.read_bytes()).hexdigest()

    def matches():
        path = f'{DEVICE}/bfb_compositor'
        current = bfb.adb_call(args.adb, 'shell', f'if [ -x {path} ]; then '
                               f'/system/xbin/busybox sha256sum {path}; fi').split()
        return bool(current) and current[0] == digest

    if not matches():
        incoming = f'{PROGRAM}.new'
        bfb.adb_call(args.adb, 'push', str(args.binary.resolve()), incoming)
        staged = bfb.adb_call(args.adb, 'shell', f'chmod 700 {incoming} && mv {incoming} {PROGRAM} && echo staged')
        require('staged' in staged.split() and matches(), 'staged Nook program failed hash verification')
    return digest


@contextmanager
def nook_session(args, dest, keep_program):
    before = bfb.foreground(args.adb)
    lock = f'{DEVICE}/active'
    claimed = bfb.adb_call(args.adb, 'shell', f'umask 077; '
                           f'if [ -d {DEVICE} ] || mkdir {DEVICE}; then '
                           f'[ ! -e {DEVICE}/restore.bin ] && mkdir {lock} && echo claimed; fi')
    require('claimed' in claimed.split(), 'Nook workspace is busy or contains a recovery snapshot')
    nook = None
    success = False
    try:
        digest = stage_program(args)
        with (dest / 'driver.jsonl').open('x', encoding='utf-8', buffering=1) as log:
            nook = Nook(args.adb, log)
            try:
                yield nook, digest
            finally:
                nook.close()
        after = bfb.foreground(args.adb)
        require(after[1:] == before[1:], 'Nook framebuffer page changed')
        success = True
    finally:
        # An interrupted or failed restore may have left the only recovery snapshot.
        exited = nook is None or (nook.proc.poll() is not None and
                                  any(row['type'] == 'exit' for row in nook.rows))
        if exited:
            remove = f'if [ -e {PROGRAM}.new ]; then rm {PROGRAM}.new; fi; '
            for name in ('go', 'finish', 'quit'):
                remove += f'if [ -e {lock}/{name} ]; then rm {lock}/{name}; fi; '
            if not (success and keep_program):
                remove += f'if [ -e {PROGRAM} ]; then rm {PROGRAM}; fi; '
            finish = '' if success and keep_program else f' && rmdir {DEVICE}'
            cleaned = bfb.adb_call(args.adb, 'shell', f'if [ ! -e {DEVICE}/restore.bin ]; then '
                                   f'{remove}rmdir {lock}{finish} && echo cleaned; fi')
            if 'cleaned' not in cleaned.split():
                if success:
                    raise RuntimeError('Nook cleanup failed; see the restore record')
                print('Nook workspace preserved; see the restore record.', flush=True)
        else:
            print('Nook session did not confirm exit; device workspace preserved.', flush=True)


def end_nook(nook, timeout):
    nook.send('finish')
    nook.wait('optics_release', timeout)
    nook.wait('exit', 9)
    require(nook.proc.wait(timeout=5) == 0, 'Nook ADB process failed')


def write_json(path, data):
    path.write_text(json.dumps(data, indent=2, allow_nan=False) + '\n', encoding='utf-8')


def new_report(kind):
    dest = ROOT / 'reports' / f'optics-{kind}-{stock.utc_stamp()}'
    dest.mkdir(parents=True)
    print(dest.relative_to(ROOT), flush=True)
    return dest


def dry_run(args):
    waves = read_waveform(args)
    dest = new_report('dry-run')
    with nook_session(args, dest, keep_program=True) as (nook, digest):
        nook.wait('optics_ready', 20)
        nook.send('go')
        nook.wait('optics_done', 22)
        end_nook(nook, 3)
        proof = verify_board(nook.rows, waves, digest)
        write_json(dest / 'board.json', proof)
    print(f"8/8 verified in {proof['actions_end_us'] / 1e6:.3f} s. Verified restore. Staged {PROGRAM}", flush=True)


def unpack_frames(path):
    previous = -1
    require(0 < path.stat().st_size < MAX_PACK_BYTES, 'unexpected pack size')
    with path.open('rb') as stream:
        while header := stream.read(8):
            require(len(header) == 8, 'truncated frame header')
            timestamp, size = struct.unpack('<II', header)
            require(previous < timestamp <= CAPTURE_MS + 250 and 4 <= size <= 160 * 120 * 2,
                    f'invalid timestamp or size at camera ms {timestamp}')
            payload = stream.read(size)
            require(len(payload) == size and payload.startswith(b'\xff\xd8') and payload.endswith(b'\xff\xd9'),
                    f'truncated or invalid JPEG at camera ms {timestamp}')
            with Image.open(BytesIO(payload)) as frame:
                require(frame.format == 'JPEG' and frame.mode == 'L' and frame.size == (160, 120),
                        f'unexpected JPEG format at camera ms {timestamp}')
                yield timestamp, frame.copy()
            previous = timestamp


def pack_duration(timestamps):
    require(len(timestamps) >= 2 and timestamps[0] <= 250 and
            timestamps[-1] >= CAPTURE_MS - 250, 'camera pack did not cover 22 seconds')


def preview(repl, nook, seconds):
    if seconds == 0:
        nook.wait('optics_ready', 20)
        return

    def live(ms):
        return ('aim_start=time.ticks_ms()\n'
                f'while time.ticks_diff(time.ticks_ms(),aim_start)<{ms}:\n'
                ' lcd.display(sensor.snapshot())\n'
                "print('AIM_END',time.ticks_diff(time.ticks_ms(),aim_start))\n")

    print('Camera preview. Keep all four Nook corner marks in the viewfinder.', flush=True)
    result = repl.execute('import sensor,lcd,time\nsensor.reset()\n'
                          'sensor.set_pixformat(sensor.RGB565)\nsensor.set_framesize(sensor.QVGA)\n'
                          'sensor.run(1)\nlcd.init()\n' + live(seconds * 1000), seconds + 12)
    end = time.monotonic_ns()
    require(not result['stderr'], result['stderr'])
    duration = next(l.split()[1] for l in result['stdout'].splitlines() if l.startswith('AIM_END '))
    _, ready = nook.wait('optics_ready', 20)
    extra = math.ceil(seconds * 1000 - min(int(duration), (end - ready) / 1e6))
    if extra > 0:
        # Continue the already lit viewfinder if the setup GC consumed part of the aim interval.
        result = repl.execute(live(extra), extra / 1000 + 4)
        require(not result['stderr'], result['stderr'])


def download_pack(repl, sd, path, expected, heartbeat, start_code, finish_code):
    code = ('import ubinascii\nwith open(' + repr(sd) + ", 'rb') as f:\n"
            ' while True:\n  b=f.read(768)\n  if not b: break\n'
            '  print(ubinascii.b2a_base64(b).strip().decode())\n')
    start_code(repl, code)
    received = 0
    deadline = time.monotonic() + 30 + expected / 5500
    next_report = time.monotonic() + heartbeat
    last_reported = 0
    with path.open('xb') as stream:
        while received < expected:
            require(time.monotonic() < deadline, 'serial download exceeded its deadline')
            chunk = base64.b64decode(repl.read_until(b'\n', 5, 4096).strip(), validate=True)
            require(0 < len(chunk) <= expected - received, 'serial transfer length mismatch')
            stream.write(chunk)
            received += len(chunk)
            if received - last_reported >= 131072 or time.monotonic() >= next_report:
                print(f'Camera download {received}/{expected} bytes', flush=True)
                last_reported = received
                next_report = time.monotonic() + heartbeat
        stream.flush()
        os.fsync(stream.fileno())
    require(repl.read_until(b'\x04', 4) == b'\x04', 'unexpected serial data after pack')
    finish_code(repl)


def capture(args):
    # Import serial and instantiate RawRepl only from this explicit subcommand.
    from camera.serial_repl import RawRepl, finish_code, start_code

    waves = read_waveform(args)
    dest = new_report('capture')
    sd = f'/sd/{dest.name}.frames'
    with nook_session(args, dest, keep_program=False) as (nook, digest):
        repl = RawRepl(args.port)
        try:
            repl.open()
            preview(repl, nook, args.aim_seconds)
            code = f'capture_path={sd!r}\nduration_ms={CAPTURE_MS}\n'
            code += (ROOT / 'camera' / 'ov2640_capture.py').read_text(encoding='utf-8')
            start_code(repl, code)
            opening = repl.read_until(b'CAPTURE_START', 12) + repl.read_until(b'\n', 1)
            marker = time.monotonic_ns()
            sending = time.monotonic_ns()
            nook.send('go')
            _, started = nook.wait('optics_start', 3)
            print('Recording for 22 seconds.', flush=True)
            rest = repl.read_until(b'\x04', 27)[:-1]
            ended = time.monotonic_ns()
            (dest / 'camera.txt').write_bytes(opening + rest)
            finish_code(repl)
            board_error = None
            try:
                end_nook(nook, 6)
                proof = verify_board(nook.rows, waves, digest)
                write_json(dest / 'board.json', proof)
            except (ValueError, RuntimeError, TimeoutError, subprocess.SubprocessError) as error:
                board_error = error
            _, count, size = next(l for l in rest.splitlines() if l.startswith(b'CAPTURE_END ')).split()
            count, size = int(count), int(size)
            require(0 < count <= 2000 and 0 < size < MAX_PACK_BYTES, 'unexpected camera capture length')
            _, exposure, gain = next(l for l in opening.splitlines() if l.startswith(b'LOCK ')).split()
            exposure, gain = int(exposure), float(gain)
            require(0 < exposure < 22_000 and math.isfinite(gain), 'invalid camera exposure or gain readback')
            sync = {'nook_start_camera_ms': [(sending - marker) / 1e6, (started - marker) / 1e6],
                    'camera_end_marker_elapsed_ms': (ended - marker) / 1e6,
                    'exposure_us': exposure, 'gain_db': gain}
            write_json(dest / 'sync.json', sync)
            print(f'Downloading {count} JPEGs ({size} bytes) from the camera.', flush=True)
            pending = dest / 'frames.pack.partial'
            download_pack(repl, sd, pending, size, args.notification_timeout_seconds, start_code, finish_code)
            timestamps = [ts for ts, _ in unpack_frames(pending)]
            require(len(timestamps) == count, 'camera frame count does not match the pack')
            pack_duration(timestamps)
            pending.rename(dest / 'frames.pack')
            result = repl.execute('import os\nos.remove(' + repr(sd) + ')\n')
            require(not result['stderr'], result['stderr'])
            if board_error is not None:
                raise board_error
        finally:
            repl.close(True)
    analyze(dest, args.output_dir)


def load_recording(path, waveform=None):
    pack = path if path.is_file() else path / 'frames.pack'
    board = json.loads((pack.parent / 'board.json').read_text(encoding='utf-8'))
    sync = json.loads((pack.parent / 'sync.json').read_text(encoding='utf-8'))
    if waveform is not None:
        waves = waveform_bins(waveform.read_bytes())
        with (pack.parent / 'driver.jsonl').open(encoding='utf-8') as log:
            rows = [json.loads(line) for line in log if line.startswith('{')]
        board = verify_board(rows, waves, board['binary_sha256'])
    require([a['group'] for a in board['actions']] == [a[1] for a in ACTIONS],
            'recording has an unexpected optical action sequence')
    frames = list(unpack_frames(pack))
    pack_duration([ts for ts, _ in frames])
    return frames, board, sync


def analyze(path, output, waveform=None):
    from analyze_optics import analyze_recording

    analyze_recording(*load_recording(path, waveform), output)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    dry = commands.add_parser('dry-run', help='rehearse over USB ADB and leave the verified binary staged')
    shot = commands.add_parser('capture', help='record once after aiming, then analyze the verified pack')
    shot.add_argument('--port', required=True)
    shot.add_argument('--aim-seconds', type=int, default=20, metavar='0–60')
    shot.add_argument('--output-dir', type=Path, default=OUTPUT)
    for device in (dry, shot):
        device.add_argument('--adb', default='adb')
        device.add_argument('--binary', type=Path, default=bfb.OUT / 'bfb_compositor')
        device.add_argument('--waveform', type=Path, help='use a local copy of the Nook factory WBF')
        device.add_argument('--notification-timeout-seconds', type=int, default=180)
    replay = commands.add_parser('analyze', help='reanalyze a recording directory or its frames.pack')
    replay.add_argument('recording', type=Path)
    replay.add_argument('--output-dir', type=Path, default=OUTPUT)
    replay.add_argument('--waveform', type=Path, help='recheck driver.jsonl against a local factory WBF')
    args = parser.parse_args()
    if args.command != 'analyze':
        args.adb = shutil.which(args.adb) or args.adb
    if args.command != 'analyze' and not 180 <= args.notification_timeout_seconds <= 600:
        parser.error('notification timeout must be between 180 and 600 seconds')
    if args.command == 'capture' and not 0 <= args.aim_seconds <= 60:
        parser.error('aim-seconds must be between 0 and 60')
    if args.command == 'dry-run':
        dry_run(args)
    elif args.command == 'capture':
        capture(args)
    else:
        analyze(args.recording, args.output_dir, args.waveform)


if __name__ == '__main__':
    main()
