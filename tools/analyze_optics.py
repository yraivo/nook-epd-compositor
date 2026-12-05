"""Register optical recordings and compare reflectance with the board trace."""

import argparse
from collections import Counter
from itertools import chain, combinations
import json
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
from numpy.lib.stride_tricks import sliding_window_view
from PIL import Image, ImageDraw, ImageFilter


PANEL = np.float32(((0, 0), (599, 0), (599, 799), (0, 799)))
CORNERS = np.float32(((59.5, 59.5), (539.5, 59.5), (539.5, 739.5), (59.5, 739.5)))
ROIS = {
    'left': (130, 312, 249, 447), 'right': (350, 312, 469, 447),
    'black_left': (43, 724, 76, 755), 'black_right': (523, 724, 556, 755),
    'white_left': (155, 666, 249, 743), 'white_right': (350, 666, 444, 743),
    'white_margin': (155, 666, 444, 743),
    'top_mark': (271, 116, 328, 150),
}
RECTIFIED = (120, 160)
MIN_CONTRAST_DN = 16
CASE_MIN_CORRELATION = .82
SIDES = ('left', 'right')
BOARD_FIELDS = ('schema', 'binary_sha256', 'irq', 'time_base', 'setup_gc_irq',
                'actions_end_us', 'hold_until_us', 'restore_complete_us', 'wake_released')
BOARD_ACTION_FIELDS = (
    'step', 'group', 'scheduled_ms', 'submit_us', 'complete_us', 'submit_error_us', 'pair_modes',
    'irq', 'first_irq_us', 'last_irq_us', 'span_us', 'max_poll_gap_us', 'irq_events_us', 'dsp_temp_c',
    'pmic_temp_c', 'subframes', 'active_pulses', 'first_active_phase', 'waveform_phase_offsets',
    'drive_codes', 'wbf_codes', 'wbf_bins_c', 'checks',
)
RESTORATION_FIELDS = ('drain', 'same_page', 'gc', 'gc_irq', 'pixels', 'inactive', 'effects', 'idle', 'ok')


def homography(source, target):
    source = np.asarray(source, dtype=float)
    target = np.asarray(target, dtype=float)
    xy1 = np.column_stack((source, np.ones(len(source))))
    system = np.zeros((8, 8))
    system[::2, :3] = xy1
    system[1::2, 3:6] = xy1
    system[::2, 6:] = -target[:, :1] * source
    system[1::2, 6:] = -target[:, 1:] * source
    return np.append(np.linalg.solve(system, target.ravel()), 1).reshape(3, 3)


def project(transform, points):
    points = np.asarray(points, dtype=float)
    mapped = points @ transform[:, :2].T + transform[:, 2]
    return mapped[:, :2] / mapped[:, 2:]


def warp_gray(image, size, output_to_input, fill=0):
    width, height = size
    rows, cols = np.indices((height, width))
    mapped = project(output_to_input, np.column_stack((cols.ravel(), rows.ravel())))
    # Use 1/32-pixel bilinear weights and round to the nearest digital count.
    scale = 32
    origins, fractions = np.divmod(np.rint(mapped * scale).astype(int), scale)
    x0, y0 = origins.T
    xf, yf = fractions.T
    weighted = np.zeros(len(x0), dtype=int)
    for dy, wy in ((0, scale - yf), (1, yf)):
        for dx, wx in ((0, scale - xf), (1, xf)):
            x, y = x0 + dx, y0 + dy
            inside = (x >= 0) & (x < image.shape[1]) & (y >= 0) & (y < image.shape[0])
            pixels = np.full(len(x), fill, dtype=np.uint8)
            pixels[inside] = image[y[inside], x[inside]]
            weighted += pixels * wx * wy
    return ((weighted + scale**2 // 2) // scale**2).astype(np.uint8).reshape(height, width)


def signed_area(quad):
    x, y = quad.T
    return .5 * (x @ np.roll(y, -1) - y @ np.roll(x, -1))


def dark_masks(image):
    # Combine global Otsu separation with a local Gaussian threshold for uneven lighting.
    histogram = np.bincount(image.ravel(), minlength=256)
    count = histogram.cumsum()
    moments = (histogram * np.arange(256)).cumsum()
    valid = (count > 0) & (count < image.size)
    between = np.zeros(256)
    delta = moments[-1] * count[valid] - image.size * moments[valid]
    between[valid] = delta.astype(float)**2 / (count[valid] * (image.size - count[valid]))
    offsets = np.arange(-7, 8)
    weights = np.exp(-.5 * (offsets / 2.6)**2)
    weights /= weights.sum()
    local = image
    for axis, padding in enumerate((((7, 7), (0, 0)), ((0, 0), (7, 7)))):
        window = sliding_window_view(np.pad(local, padding, mode='edge'), 15, axis=axis)
        local = np.einsum('ijk,k->ij', window, weights)
    return image <= between.argmax(), image <= np.rint(local) - 5


def small_contours(mask, holes):
    padded = np.pad(mask, 1)
    stride = padded.shape[1]
    remaining = set(np.flatnonzero(padded).tolist())
    adjacent = (-stride, -1, 1, stride)
    clockwise = (-1, -stride - 1, -stride, -stride + 1, 1, stride + 1, stride, stride - 1)
    neighbors = adjacent if holes else clockwise
    while remaining:
        component = [remaining.pop()]
        # Appending to this list schedules each newly discovered pixel for the same walk.
        for pixel in component:
            for offset in neighbors:
                neighbor = pixel + offset
                if neighbor in remaining:
                    remaining.remove(neighbor)
                    component.append(neighbor)
        if len(component) > 18 * 18 or (not holes and len(component) < 3):
            continue
        pixels = set(component)
        if holes:
            # A hole's contour follows the dark pixels next to the light component.
            pixels = {pixel + offset for pixel in component for offset in adjacent
                      if pixel + offset not in pixels}
        outline = trace_contour(pixels, clockwise)
        if not outline:
            continue
        rows, columns = np.divmod(outline, stride)
        yield np.column_stack((columns - 1, rows - 1))


def trace_contour(pixels, clockwise):
    start = min(pixels)
    point, back = start, start - 1
    outline = []
    first_next = None
    # Each pixel can be entered from at most eight positions before a state repeats.
    for _ in range(8 * len(pixels) + 1):
        offset = clockwise.index(back - point)
        for step in range(1, 9):
            neighbor = point + clockwise[(offset + step) % 8]
            if neighbor in pixels:
                break
        else:
            return [point]
        if first_next is None:
            first_next = neighbor
        elif point == start and neighbor == first_next:
            return outline
        outline.append(point)
        back = point + clockwise[(offset + step - 1) % 8]
        point = neighbor
    return []


def candidates(image):
    found = []
    for dark in dark_masks(image):
        for contour in chain(small_contours(dark, holes=False), small_contours(~dark, holes=True)):
            x, y = contour.min(axis=0)
            w, h = contour.max(axis=0) - (x, y) + 1
            if not (3 <= w <= 18 and 3 <= h <= 18 and .52 <= w / h <= 1.92):
                continue
            if x < 2 or y < 2 or x+w+2 > image.shape[1] or y+h+2 > image.shape[0]:
                continue
            following = np.roll(contour, -1, axis=0)
            cross = contour[:, 0] * following[:, 1] - contour[:, 1] * following[:, 0]
            area2 = cross.sum()
            if abs(area2) < .64 * w * h:
                continue
            surround = image[y-2:y+h+2, x-2:x+w+2]
            rim = np.concatenate((surround[:2].ravel(), surround[-2:].ravel(),
                                  surround[2:-2, :2].ravel(), surround[2:-2, -2:].ravel()))
            contrast = float(np.percentile(rim, 65)) - np.median(image[y:y+h, x:x+w])
            if contrast >= 9:
                center = ((contour + following) * cross[:, None]).sum(axis=0) / (3 * area2)
                found.append((contrast, center))

    distinct = []
    for _, center in sorted(found, key=lambda p: (p[0], p[1][1], p[1][0]), reverse=True):
        if all(np.linalg.norm(center - prior) >= 2 for prior in distinct):
            distinct.append(center)
    return np.array(distinct, dtype=np.float32).reshape(-1, 2)


def screen_pose(image, quad):
    edges = np.roll(quad, -1, axis=0) - quad
    sides = np.linalg.norm(edges, axis=1)
    cross = edges[:, 0] * np.roll(edges[:, 1], -1) - edges[:, 1] * np.roll(edges[:, 0], -1)
    width, height = np.mean(sides[::2]), np.mean(sides[1::2])
    if not (width >= 31 and height >= 44 and .44 <= width / height <= 1.07 and
            min(sides[::2])/max(sides[::2]) >= .55 and min(sides[1::2])/max(sides[1::2]) >= .55 and
            (np.all(cross > 0) or np.all(cross < 0))):
        return None
    pose = homography(CORNERS, quad)
    # The top mark gives the vertical orientation. One upper corner can catch glare.
    probes = [*CORNERS, (159.5, 59.5), (439.5, 59.5), (439.5, 739.5), (159.5, 739.5),
              *((x, y) for y in (132, 195) for x in (284.5, 299.5, 314.5))]
    pixels = np.rint(project(pose, probes)).astype(int)
    x, y = pixels.T
    if x.min() < 0 or x.max() >= image.shape[1] or y.min() < 0 or y.max() >= image.shape[0]:
        return None
    levels = image[y, x].astype(float)
    corners = levels[4:8] - levels[:4]
    top_mark = np.median(levels[11:]) - np.median(levels[8:11])
    if min(corners[2:]) < MIN_CONTRAST_DN or max(corners[:2]) < MIN_CONTRAST_DN or top_mark < MIN_CONTRAST_DN:
        return None
    return pose, min(corners[2:]) + np.median(corners) + top_mark


def find_screen(image, marks, mirrored=None):
    best = None
    # Area pruning keeps the search small even with dark texture outside the Nook.
    for four in combinations(marks[:20], 4):
        quad = np.float32(four)
        if np.prod(np.ptp(quad, axis=0)) < 1250:
            continue
        delta = quad - quad.mean(axis=0)
        quad = quad[np.argsort(np.arctan2(delta[:, 1], delta[:, 0]))]
        if abs(signed_area(quad)) < 1100:
            continue
        for reversed_order, winding in ((False, quad), (True, quad[::-1])):
            if mirrored is not None and reversed_order != mirrored:
                continue
            for shift in range(4):
                ordered = np.roll(winding, shift, axis=0)
                match = screen_pose(image, ordered)
                if match is not None and (best is None or match[1] > best[2]):
                    best = (ordered, *match)
    return best


def case_template(image, pose):
    screen = np.rint(project(pose, PANEL)).astype(np.int32)
    left, top = np.maximum(screen.min(axis=0) - 13, (0, 0))
    right, bottom = np.minimum(screen.max(axis=0) + 14, (image.shape[1], image.shape[0]))
    template = image[top:bottom, left:right]
    mask_image = Image.new('L', (right - left, bottom - top), 255)
    ImageDraw.Draw(mask_image).polygon(list(map(tuple, screen - (left, top))), fill=0)
    mask = np.asarray(mask_image.filter(ImageFilter.MinFilter(5))) != 0
    background = template[mask].astype(np.float32)
    if len(background) < 100 or background.std() < 3:
        return None
    background -= background.mean()
    return background, mask, left, top


def track_case(image, model):
    if model is None:
        return None
    background, mask, left, top = model
    radius = 13
    padded = np.pad(image, radius, mode='symmetric')
    h, w = mask.shape
    search = padded[top:top+h+2*radius, left:left+w+2*radius]
    samples = sliding_window_view(search, mask.shape)[:, :, mask].astype(np.float32)
    samples -= samples.mean(axis=-1, keepdims=True)
    numerators = np.einsum('ijk,k->ij', samples, background)
    norms = np.sqrt(np.einsum('ijk,ijk->ij', samples, samples)) * np.linalg.norm(background)
    corr = np.divide(numerators, norms, out=np.full_like(numerators, -1), where=norms > 0)
    y, x = np.unravel_index(corr.argmax(), corr.shape)
    score = float(corr[y, x])
    if score >= CASE_MIN_CORRELATION:
        return np.float32((x - radius, y - radius)), min(1., score)
    return None


def measure_image(image, pose):
    bounds = [(u, v) for x0, y0, x1, y1 in ROIS.values() for u, v in ((x0, y0), (x0, y1), (x1, y0), (x1, y1))]
    pixels = project(pose, bounds)
    lo, hi = pixels.min(axis=0), pixels.max(axis=0)
    if np.any(lo < 1) or np.any(hi >= (image.shape[1]-1, image.shape[0]-1)):
        return None, None

    scale = np.diag((600/RECTIFIED[0], 800/RECTIFIED[1], 1.))
    rectified = warp_gray(image, RECTIFIED, pose @ scale)
    medians = {name: float(np.median(rectified[(y0+4)//5:y1//5+1, (x0+4)//5:x1//5+1]))
               for name, (x0, y0, x1, y1) in ROIS.items()}
    result = {f'{name}_dn': dn for name, dn in medians.items()}
    black = (medians['black_left'] + medians['black_right']) / 2
    white = medians['white_margin']
    result.update(black_dn=black, white_dn=white, reference_contrast_dn=white - black)
    for side in SIDES:
        local_black = medians[f'black_{side}']
        span = medians[f'white_{side}'] - local_black
        result[f'{side}_reference_contrast_dn'] = span
        result[side] = round((medians[side] - local_black) / span, 4) if span >= MIN_CONTRAST_DN else None
    return result, rectified


def register_frames(frames, first_action_ms):
    reference = None
    for ts, image in frames:
        if ts >= first_action_ms - 150:
            break
        reference = find_screen(image, candidates(image))
        if reference is not None:
            break
    if reference is None:
        raise ValueError('cannot identify the Nook fiducials in the initial plateau')
    anchor, pose, _ = reference
    mirrored = bool(signed_area(anchor) < 0)
    prior = anchor
    model = case_template(image, pose)
    registrations = []
    for _, image in frames:
        marks = candidates(image)
        geometry = None
        if len(marks) >= 4:
            distances = np.linalg.norm(prior[:, None] - marks[None], axis=2)
            nearest = distances.argmin(axis=1)
            if len(set(nearest)) == 4 and np.max(distances[np.arange(4), nearest]) <= 10:
                quad = marks[nearest]
                match = screen_pose(image, quad)
                if match is not None:
                    geometry = (quad, *match)
        tracking = 'corners'
        correlation = None
        if geometry is None:
            tracked = track_case(image, model)
            if tracked is not None:
                translation, correlation = tracked
                prior = anchor + translation
                tracking = 'case'
            else:
                geometry = find_screen(image, marks, mirrored=mirrored)
                if geometry is None:
                    registrations.append((None, 'missing', None))
                    continue
        if geometry is not None:
            anchor, pose, _ = geometry
            prior = anchor
            model = case_template(image, pose)
        registrations.append((prior, tracking, correlation))
    return registrations, mirrored


def measure_frames(frames, registrations, flip=False):
    rows, panels = [], []
    for (timestamp, image), (quad, tracking, correlation) in zip(frames, registrations):
        measurement, panel = None, None
        if quad is not None:
            if flip:
                quad = quad[[1, 0, 3, 2]]
            pose = homography(CORNERS, quad)
            measurement, panel = measure_image(image, pose)
        if measurement is None:
            rows.append({'camera_ms': timestamp, 'registration': 'missing'})
            panels.append(None)
            continue
        rows.append({'camera_ms': timestamp, 'registration': tracking,
                     'case_correlation': round(correlation, 4) if correlation is not None else None,
                     'fiducials_camera_px': quad.astype(float).round(2).tolist(), **measurement})
        panels.append(panel)
    return rows, panels


def median_in(rows, field, start, stop):
    values = [r[field] for r in rows if start <= r['camera_ms'] < stop and r.get(field) is not None]
    if len(values) < 4:
        raise ValueError(f'insufficient {field} samples for the plateau at {start:.0f}–{stop:.0f} ms')
    median = float(np.median(values))
    return median, float(np.median(np.abs(np.array(values) - median)))


def swapped_sides(rows, times):
    # The fiducial layout is bilaterally symmetric. Steps 1–3 put the right block
    # through black, white, black while the left block stays at its initial gray.
    swings = []
    for side in SIDES:
        black, white, black_again = (median_in(rows, side, at + 890, end - 230)[0]
                                    for at, end in zip(times[:3], times[1:4]))
        swings.append(white - max(black, black_again))
    if max(swings) < .25 or abs(swings[0] - swings[1]) < .25:
        raise ValueError('steps 1–3 do not distinguish the right block from the left')
    return swings[0] > swings[1]


def region_change(rows, side, at, end, *, gc):
    dn_field = f'{side}_dn'
    field = dn_field if gc else side
    before, noise = median_in(rows, field, at - 720, at - 160)
    after, after_noise = median_in(rows, field, at + 890, end)
    before_dn, _ = median_in(rows, dn_field, at - 720, at - 160)
    after_dn, _ = median_in(rows, dn_field, at + 890, end)
    noise_floor = 3.
    if not gc:
        valid = [row for row in rows if row.get(side) is not None]
        span, _ = median_in(valid, f'{side}_reference_contrast_dn', at - 720, at - 160)
        noise_floor = max(.035, 3. / span)
    usable = [r for r in rows if at - 160 <= r['camera_ms'] < end and r.get(field) is not None]
    during = [r for r in usable if at - 120 <= r['camera_ms'] < at + 890]
    amplitude = after - before
    tolerance = max(noise_floor, .10 * abs(amplitude), 4 * noise, 4 * after_noise)
    above = [abs(r[field] - before) > tolerance for r in during]
    onset = next((i for i in range(len(above)-1) if above[i] and above[i+1] and
                  during[i+1]['camera_ms'] - during[i]['camera_ms'] <= 160), None)
    first = during[onset]['camera_ms'] if onset is not None else None
    earlier = max((r['camera_ms'] for r in usable if first is not None and r['camera_ms'] < first and
                   abs(r[field]-before) <= tolerance), default=None)
    unsettled = [r['camera_ms'] for r in usable if first is not None and r['camera_ms'] >= first and
                 abs(r[field]-after) > tolerance]
    settled = [r['camera_ms'] for r in usable if first is not None and r['camera_ms'] >= first and
               (not unsettled or r['camera_ms'] > unsettled[-1])]
    settle = settled[0] if len(settled) >= 2 and abs(amplitude) > tolerance else None
    earlier_settle = max((r['camera_ms'] for r in usable if settle is not None and r['camera_ms'] < settle and
                          abs(r[field]-after) > tolerance), default=None)
    return {
        'basis': 'plateau_dn' if gc else 'same_side_reference',
        'before': round(before, 4), 'after': round(after, 4), 'change': round(amplitude, 4),
        'before_dn': before_dn, 'after_dn': after_dn, 'change_dn': after_dn - before_dn,
        'tolerance': round(tolerance, 4),
        'peak_excursion': round(max((abs(r[field]-before) for r in during), default=0), 4),
        'peak_excursion_dn': max((abs(r[dn_field]-before_dn) for r in during), default=0),
        'onset_camera_ms': first,
        'onset_sample_interval_camera_ms': [earlier, first] if first is not None else None,
        'settle_camera_ms': settle,
        'settle_sample_interval_camera_ms': [earlier_settle, settle] if settle is not None else None,
        'onset_after_submit_ms': round(first - at, 2) if first is not None else None,
        'settle_after_submit_ms': round(settle - at, 2) if settle is not None else None,
    }


def measure_actions(rows, actions, times):
    results = []
    for i, (action, at) in enumerate(zip(actions, times)):
        end = (times[i+1] if i+1 < len(times) else rows[-1]['camera_ms']) - 230
        usable = [r for r in rows if at <= r['camera_ms'] < at + 890 and 'white_margin_dn' in r]
        invalid = sum(any(row[side] is None for side in SIDES) for row in usable)
        gc = action['group'] == 'OPTICS_GC'
        if len(usable) < 6 or (not gc and len(usable) - invalid < 6):
            raise ValueError(f"insufficient frames during action {action['step']}")
        pre_white, white_noise = median_in(rows, 'white_margin_dn', at - 720, at - 160)
        contrast, _ = median_in(rows, 'reference_contrast_dn', at - 720, at - 160)
        during = [r['white_margin_dn'] for r in usable]
        peak = max(abs(dn-pre_white) for dn in during)
        limit = max(3., .035 * contrast, 4 * white_noise)
        results.append({
            'step': action['step'], 'group': action['group'], 'submit_camera_ms': round(at, 2),
            **{side: region_change(rows, side, at, end, gc=gc) for side in SIDES},
            'white_margin_before_dn': pre_white, 'white_margin_peak_delta_dn': round(peak, 2),
            'white_margin_max_drop_dn': round(max(0., pre_white-min(during)), 2),
            'white_margin_noise_limit_dn': limit, 'white_margin_within_noise': peak <= limit,
            'reference_invalid_frames': invalid,
        })
    return results


def compare_actions(actions):
    comparisons = []
    for direction, gu, mixed in (('black_to_white', 5, 7), ('white_to_black', 8, 6)):
        ordinary, bfb = actions[gu-1], actions[mixed-1]
        gains = {}
        for event in ('onset', 'settle'):
            gains[f'sampled_{event}_gain_ms'] = {}
            for side in SIDES:
                a = ordinary[side][f'{event}_after_submit_ms']
                b = bfb[side][f'{event}_after_submit_ms']
                gains[f'sampled_{event}_gain_ms'][side] = round(a - b, 2) if a is not None and b is not None else None
        comparisons.append({'direction': direction, 'tight_gu_step': gu, 'bfb_step': mixed,
                            **gains})
    return comparisons


def plot_summary(result, panels, path):
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.figure import Figure
    from matplotlib.lines import Line2D
    from matplotlib.ticker import MultipleLocator

    figure = Figure(figsize=(15.5, 8.7), dpi=150, layout='constrained')
    FigureCanvasAgg(figure)
    paper = '#f7f7f2'
    figure.set_facecolor(paper)
    figure.suptitle('NOOK Simple Touch (OMAP3621) — Camera Trace of Per-Pixel A2 + GU Refresh',
                    fontsize=17, fontweight='bold', color='#212a2a')
    grid = figure.add_gridspec(3, 2, height_ratios=[2.25, .85, 1.75])
    rows, actions = result['frames'], result['actions']
    at = [action['submit_camera_ms'] for action in actions]
    seconds = np.array([row['camera_ms'] for row in rows]) / 1000
    samples = {row['camera_ms']: row for row in rows}
    colors = {'left_dn': '#aa4529', 'right_dn': '#126981', 'white_margin_dn': '#505b58'}
    descriptions = ('A2 / DU', 'DU / A2', 'DU / A2', 'GC reset',
                    'TIGHT_GU', 'BFB_A2_GU', 'BFB_A2_GU', 'TIGHT_GU')
    groups = (('Panel A (01–04)  A2 ghost lockup and DU → A2 state tracking',
               0, (at[3] + 990) / 1000, actions[:4]),
              ('Panel B (05–08)  Whole-box GU and per-pixel A2 + GU',
               (at[4] - 550) / 1000, (at[7] + 1460) / 1000, actions[4:]))
    top_dn = max(row.get(field, 0) for row in rows for field in ('left_dn', 'right_dn'))
    margin_dn = max(row.get('white_margin_dn', 0) for row in rows)
    for col, (title, start, stop, selected) in enumerate(groups):
        ax = figure.add_subplot(grid[0, col])
        margin = figure.add_subplot(grid[1, col], sharex=ax)
        for field, label in (('left_dn', 'Left block'), ('right_dn', 'Right block'),
                             ('white_margin_dn', 'White margin')):
            axis = margin if field == 'white_margin_dn' else ax
            axis.plot(seconds, [row.get(field, np.nan) for row in rows],
                      color=colors[field], lw=1.7, label=label)
        for action in selected:
            step = action['step']
            submit = action['submit_camera_ms'] / 1000
            for axis in (ax, margin):
                axis.axvline(submit, color='#867e72', lw=.85, linestyle='--', zorder=1)
            label = f'{step:02d}  {descriptions[step - 1]}'
            if col == 1:
                for side in SIDES:
                    field = f'{side}_dn'
                    for event, marker, filled in (('onset', 'o', True), ('settle', 's', False)):
                        timestamp = action[side][f'{event}_camera_ms']
                        if timestamp is not None:
                            ax.plot(timestamp / 1000, samples[timestamp][field], marker=marker, ms=4.5,
                                    color=colors[field], mfc=colors[field] if filled else paper,
                                    linestyle='none', zorder=4)
                phases = result['board']['actions'][step - 1].get('first_active_phase')
                if phases:
                    label += f'\nLeft drive phase {phases[0]}'
            ax.text(submit + .04, .97, label, va='top', ha='left', fontsize=8.5,
                    transform=ax.get_xaxis_transform(), color='#302c2a')
        ax.set_title(title, loc='left', fontweight='bold', fontsize=12, pad=9)
        ax.set_ylabel('Block brightness (DN)')
        ax.set_xlim(start, stop)
        ax.set_ylim(0, 1.22 * top_dn)
        ax.tick_params(labelbottom=False)
        if col == 0:
            marks = [Line2D([], [], color='#505b58', marker=marker, ms=4.5, mfc=fill,
                            linestyle='none', label=label)
                     for marker, fill, label in (('o', '#505b58', 'First change'), ('s', paper, 'Settled'))]
            ax.legend(handles=[*ax.lines[:2], *marks], loc='upper left', bbox_to_anchor=(0, .87),
                      fontsize=8.2, frameon=False, ncol=4)
        margin.set_ylabel('White margin (DN)')
        margin.set_xlabel('Camera time (s)')
        margin.set_ylim(0, 1.22 * margin_dn)
        margin.xaxis.set_major_locator(MultipleLocator(1))
        drop = max(action['white_margin_max_drop_dn'] for action in selected)
        margin.text(.012, .07, f'Maximum white-margin drop: {drop:g} DN', transform=margin.transAxes,
                    va='bottom', fontsize=8.5, color='#505b58')
        for axis in (ax, margin):
            axis.set_facecolor('#fffefb')
            axis.spines[['top', 'right']].set_visible(False)
            axis.grid(axis='y', alpha=.22)

    snapshots = [('Initial gray', None, 700), ('01  A2 / DU', 0, 730), ('02  DU / A2', 1, 730),
                 ('03  DU / A2', 2, 730), ('04  GC reset', 3, 850),
                 ('05  TIGHT_GU', 4, 300), ('07  BFB_A2_GU', 6, 300), ('08  Final plateau', 7, 900)]
    strip = grid[2, :].subgridspec(1, len(snapshots))
    valid = [i for i, panel in enumerate(panels) if panel is not None]
    indices = [min(valid, key=lambda i: abs(rows[i]['camera_ms'] - (delay if step is None else at[step] + delay)))
               for _, step, delay in snapshots]
    display_white = max(1, np.percentile([panels[i][50:115, 15:-15] for i in indices], 99))
    for col, ((label, step, _), index) in enumerate(zip(snapshots, indices)):
        ax = figure.add_subplot(strip[0, col])
        ax.imshow(panels[index][2:-2, 2:-2], cmap='gray', vmin=0, vmax=display_white, interpolation='bilinear')
        timestamp = rows[index]['camera_ms']
        caption = f'{timestamp / 1000:.2f} s' if step is None else f'+{timestamp - at[step]:.0f} ms'
        ax.set_title(f'{label}\n{caption}', fontsize=8.8, pad=5)
        ax.set_axis_off()
    figure.savefig(path, facecolor=figure.get_facecolor(), metadata={'Software': None})


def analyze_recording(frames, board, sync, output):
    actions = board['actions']
    if [a['step'] for a in actions] != list(range(1, 9)) or not board['restoration']['ok']:
        raise ValueError('recording has no verified eight-action board trace')
    lower, upper = sync['nook_start_camera_ms']
    elapsed = sync['camera_end_marker_elapsed_ms']
    if not (0 <= lower <= upper < 1000 and upper-lower <= 250 and 21_750 <= elapsed <= 23_000):
        raise ValueError('recording synchronization markers are incomplete')
    offset = (lower + upper) / 2
    if board['hold_until_us'] / 1000 + upper < frames[-1][0]:
        raise ValueError('Nook released the final plateau before the last camera frame')
    times = [a['submit_us'] / 1000 + offset for a in actions]
    images = [(timestamp, np.asarray(image, dtype=np.uint8)) for timestamp, image in frames]
    registrations, mirrored = register_frames(images, times[0])
    rows, panels = measure_frames(images, registrations)
    registration = Counter(row['registration'] for row in rows)
    if registration['missing'] > .10 * len(rows):
        raise ValueError('more than 10% of camera frames lost panel registration')
    if swapped_sides(rows, times):
        rows, panels = measure_frames(images, registrations, flip=True)
        mirrored = not mirrored
    measured = measure_actions(rows, actions, times)
    intervals = np.diff([timestamp for timestamp, _ in frames])
    public_board = {key: board[key] for key in BOARD_FIELDS if key in board}
    public_board['benchmark'] = 'optics'
    public_board['actions'] = [{key: a[key] for key in BOARD_ACTION_FIELDS if key in a} for a in actions]
    public_board['restoration'] = {key: board['restoration'][key] for key in RESTORATION_FIELDS
                                   if key in board['restoration']}
    result = {
        'schema': 2, 'benchmark': 'optics', 'camera': {'size': [160, 120], 'frame_count': len(frames),
            'camera_mirrored': mirrored,
            'median_interval_ms': float(np.median(intervals)), 'max_interval_ms': int(np.max(intervals)),
            'registration': dict(registration), 'minimum_reference_contrast_dn': MIN_CONTRAST_DN,
            **{field: sync[field] for field in ('exposure_us', 'gain_db') if field in sync}},
        'synchronization': {'nook_start_camera_ms': round(offset, 3), 'host_marker_bracket_ms': [lower, upper],
            'camera_end_marker_elapsed_ms': elapsed,
            'basis': 'Camera snapshot timestamps and the host receipt of CAPTURE_START. The bracket spans '
                     'the host go write and optics_start receipt. Serial marker transit is additional.'},
        'roi_logical_px': ROIS, 'board': public_board, 'actions': measured, 'abba': compare_actions(measured),
        'ptm_left_within_noise': [s['left']['peak_excursion'] <= s['left']['tolerance'] for s in measured[:3]],
        'frames': rows,
    }
    output.mkdir(exist_ok=True, parents=True)
    with TemporaryDirectory(dir=output) as temp:
        plot = Path(temp) / 'optics-summary.png'
        data = Path(temp) / 'optics.json'
        plot_summary(result, panels, plot)
        data.write_text(json.dumps(result, indent=2, allow_nan=False) + '\n', encoding='utf-8')
        plot.replace(output / plot.name)
        data.replace(output / data.name)
    print(f'Analyzed {len(frames)} frames. Wrote optics.json and optics-summary.png.', flush=True)
    return result


def main():
    from optics_bench import OUTPUT, load_recording

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('recording', type=Path, help='recording directory or its frames.pack')
    parser.add_argument('--waveform', type=Path, help='recheck driver.jsonl against a local factory WBF')
    parser.add_argument('--output-dir', type=Path, default=OUTPUT)
    args = parser.parse_args()
    analyze_recording(*load_recording(args.recording, args.waveform), args.output_dir)


if __name__ == '__main__':
    main()
