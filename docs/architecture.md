# NOOK Simple Touch display pipeline

The OMAP3621 display path converts a logical framebuffer update on the ARM
Cortex-A8 into a stream of electrophoretic subframes on the TI C64x+ DSP.
The DSP accepts a waveform selector on every pixel in shared memory. The stock
framebuffer interface normally assigns one selector to a rectangle.

## 1. Firmware and kernel binary anchors (SHA-256)

| Binary | Size (B) | SHA-256 | Provenance |
| --- | ---: | --- | --- |
| `/system/bin/omap-edpd.elf` | 34,720 | `b52a575977f40803cc0fae05252bf3e3ad64aad9b5f11e347658965676791320` | Matches the B&N 1.1.2 update ZIP |
| `/system/lib/dsp/subframeip_snode_dsp.dll64P` | 190,232 | `ae3b51abd5d2b7f0173fd6b4fbb34311231e36159ee09da10270d0643d2f8f63` | Matches the B&N 1.1.2 update ZIP |
| `/boot/uImage` on the test unit | 1,878,552 | `382e8593d8cddf4604f5eb11046d96120ef7bf999b03bab3ddf9529b30bc1e3d` | `Linux version 2.6.29-omap1 (mali@mali-pc) #3 PREEMPT Thu May 31 11:00:09 CEST 2012` |
| `kernel` in B&N `nook_1_1_2_update.zip` | 1,841,904 | `f71e8c4f51e5243e589616ba77748bccdc48acb1f68b03af7cd7f4ebc44d2c88` | `#1 PREEMPT Mon Feb 27 13:38:31 PST 2012` |

The build strings abbreviate the kernel banners. The test unit's decompressed
ARM `Image` has SHA-256 prefix `2315154477a51266`. Provenance across other
retail units is unverified.

Unicorn replay of the test unit's `omap3epfb_ioctl` at `0xc01717b0` matched the
stock 1.1.2 ordinary area queueing behavior. Both requests entered `reqq` as
submitted. The replay scheduled zero delayed jobs for those area calls, ruling
out the community Guevor 750 ms / 175 ms throttle on that path.

## 2. Framebuffer ABI and shared memory

The measured `omap3epfb` reports EPD API 2.7 (`0x207`). The active logical
`fb0` page is 600×800 RGB565 with a 1,200 B line stride. It occupies the second
page of the double buffer when `yoffset=800`, as in the compositor benchmark.

The BFB allocation starts at physical `0x80820000` and spans 483,328 B.
Its active raster is 800×600 with a stride of 800 B. The 270° panel rotation
maps logical `(x, y)` to native `(799 - y, x)`. The byte at offset
`x * 800 + (799 - y)` contains `(mode << 4) | gray4`, with black at gray 0
and white at gray 15. Rectangles in the ABI include their right and bottom edges.

| ioctl | Request on the measured build | Argument or result |
| --- | --- | --- |
| `API_VERSION` | `0x80044f80` | 4 B API version |
| `SCREEN_UPDATE` | `0x40044f82` | Mode for the visible page |
| `AREA_UPDATE` | `0xc0184f83` | 24 B `struct area` with a logical box, mode and threshold |
| `BFB_UPDATE` | `0xc0104f8c` | `_IOWR('O', 0x8c, 16)` with a 16 B native `struct box` |
| `GET_BUFFADDRS` | `0x80fc4f94` | 252 B `struct buffers` |
| `BFB_GET_ADDRS` | `0x80144f8b` | 20 B descriptor for BFB |
| `SET_AREA` | `0x40205280` | 32 B `struct effect` with slot index, flags and area |
| `GET_AREA` | `0xc0205281` | 32 B `struct effect`, indexed by slot |
| `RESET_AREA` | `0xc0045282` | Bitmask selecting slots to reset |

`GET_BUFFADDRS` exposes the BFB allocation and the `bfbq` descriptor ring at
offsets `0x00` and `0x14`. Four subframe header/data pairs follow at `0x28`.
Each buffer descriptor contains five 32-bit words for physical address, aligned
address, line count, virtual address and size. The `rd`, `wr`, statistics and
GPMC shared descriptors begin at `0xc8`. The final word gives the shared
control-block size of 128 B.

```text
fb0 -> reqq -> omap-edpd.elf -> bfb and bfbq -> C64x+ DSP -> DSS IRQ 25
```

The kernel wakes the ARM daemon when it queues the first area. The daemon
dequeues through `0x80184f90`, selects the RGB565 page, converts the logical
rectangle to native tagged bytes and submits its native bounds. The kernel's
`BFB_UPDATE` handler expands the 16 B `box` into a 32 B `struct blit` with a
sequence word, a sleep flag and two reserved words, then publishes it in `bfbq`.

| Shared ring | Capacity | Producer cursor | Consumer cursor |
| --- | ---: | --- | --- |
| `bfbq` | 16 slots | `rd + 0x50` | `wr + 0x1c` |
| DSP subframes | 4 slots | `wr + 0x00` | `rd + 0x00` |

The cursors run modulo 32 and 8 respectively, including one wrap bit. Drawing
descriptors carry pixel rectangles. The ring also carries sleep descriptors.
The board tools sample these rings and the cumulative DSS IRQ 25 count. One
completion subframe follows ordinary drive phases.

The framebuffer mode values are `GC=0`, `GU=1`, `DU=2`, `A2=3`, `GL=4` and
`AUTO=256`. `AUTO` lets the stock path choose a mode for the area. `VU=128`
(`0x80`) is the binary-thresholding flag in `omap-edpd.elf`. It binarizes the
new pixel on the ARM. The DSP still indexes the transition with all 16 old
gray levels in `_ptm`, so A2 after VU can still encounter an old mid-gray.

## 3. Stock regional controls and single-BFB mixing

The ARM daemon and DSP are independently scheduled. If the DSP polls after
the first `bfbq` publish, it can start the first rectangle before the daemon
converts and publishes the second one. The watched drive histories establish
phase offsets by matching complete WBF traces, including leading holds.

| Submission | Phase-0 aligned | DSS IRQs | Result |
| --- | ---: | ---: | --- |
| `DU_GU_0US` | 0/20 | 40 | GU starts 1 phase after DU |
| `A2_GU_0US` | 0/20 | 40 | GU starts 1 phase after A2 |
| `GU_DU_0US` | 0/20 | 39 | DU starts 2 phases after GU |
| `EFFECT_DECOMPOSE` | 20/20 | 40 | 3 drawing descriptors, 459.8 ms median |
| `DU_GU_CPU_CONTENTION` | 20/20 | 39 | Stock back-to-back calls with ARM contention |
| `bfb_compositor` | 20/20 per mixing group | 39 | 1 drawing descriptor, about 448 ms |

The stock decomposition control programs two `effect_array` slots with
`SET_AREA` and `flags=1`, then submits a single stock update covering the
regions. The control uses a GU bounding-box call. The eight slots describe
non-overlapping rectangles, so the daemon's output follows the geometry of the
regions and their remainder. The CPU-contention control changes the wakeup
schedule and shows how separate stock calls can arrive in the same DSP batch.
[Stock board traces](../artifacts/benchmarks/board-costart.json)

The compositor places every changed pixel and the necessary hold pixels in
one native bounding box. The DSP starts the tags from that descriptor in the
same batch. The antialiased glyph control verified 80/80 pairs whose two
pixels occupy different 2-bit lanes of the same subframe byte.
[Compositor board traces](../artifacts/benchmarks/bfb-compositor.json)

After a stock GC synchronizes the page, `shadow_gray` records every logical
pixel's last target. The default composition rule uses GU for holds and for
mid-gray targets. A mid-gray source transitioning to an endpoint uses DU.
Binary-to-binary flips use the requested fast mode, DU or A2. The DU step
gives pigment and `_ptm` a common black or white state before an A2 flip.

## 4. DSP inner loop and WBF slot routing

In `subframeip_process`, `0x4868` compares the read and write cursors for
`bfbq`. Each drawing rectangle costs `(w + 20) * h + 1000` in native pixels.
The batch total must be `<= 497000`. The budget checks are at
`0x46b0–0x46d2` and `0x4970–0x49a4`. The DSP uses 2D EDMA3 to copy each
accepted rectangle and advances the ring cursor. An empty queue or a rectangle
beyond the remaining budget ends intake for the current render pass. The
compositor uses a 493,000 budget guard for its own submitted boxes.

`sub_process` (`0x245c–0x2900`) combines the tagged target with the saved gray
at `0x245c` and `0x24ac` to form `(bfb_byte << 4) | ptm_old_gray`. Each lane
selects its own waveform transition. Instructions at `0x27b4` and `0x280c`
update the `_ptm` phase and gray state. At `0x2900`, four 2-bit drive codes
are packed into a subframe byte. Code 0 holds, 1 drives toward black and 2
drives toward white. A shorter waveform can finish while adjacent lanes
continue to drive.

| Mode | Factory WBF slot | Transition behavior |
| --- | ---: | --- |
| GC | 2 | All 256 gray pairs may drive, including white-to-white |
| GU | 2 | All 16 `g → g` traces masked to zero |
| DU | 1 | 30 active transitions to a different binary endpoint |
| A2 | 4 | `0 → 15` and `15 → 0` only |
| GL | 5 | 255 active pairs with `15 → 15` all-zero hold |

The factory WBF layout and the Header 2 dispatch in `omap-edpd.elf`
(`0x75e4–0x7654`) identify the slot routing. At 27–30 °C, GC, GU and GL have
38 phases, DU has 18 and A2 has 10. At roughly 11.8 ms per phase, GU holds a
binary flip for about 236 ms before its first pulse at phase 20. A2 can drive
the same flip at phase 0. For A2 with an old mid-gray, the waveform is all
hold even though `_ptm` advances to the binary target.

## 5. Kernel guard, read-only `/dev/kmem` and cache aliases

`open_reqq()` in `device/bfb_compositor.c` verifies three symbol addresses
through `/proc/kallsyms` before opening `/dev/kmem` with `O_RDONLY`.

| Symbol | Required address |
| --- | --- |
| `omap3epfb_ioctl` | `0xc01717b0` |
| `omap3epfb_reqq_pop_front_sync` | `0xc0172068` |
| `registered_fb` | `0xc03dd14c` |

From the registered framebuffer, it reads the driver-private pointer at
`info + 0x270` and verifies `bfb.phys` at `par + 0x34` against the ioctl
result. It also reads the cache operation entry at `0xc03ad388` and requires
`flush_entry == 0xc0036c94` (`v7_flush_kern_cache_all`). A symbol, BFB or
flush-entry mismatch returns `ENOTSUP` before composition.

`sleeping_writer()` checks the registration state at `par + 0x18`, the `reqq`
cursor pair at `par + 0x184`, the ready ioctl and the daemon's pid, start time
and wait channel. It requires equal cursors and a daemon sleeping in
`omap3epfb_reqq_pop_front_sync`. A busy or changed writer state returns
`EBUSY`. Kernel reads also establish that BFB lies in `System RAM` below
`high_memory` with the expected stock daemon mapping.

The daemon retains a write-back mapping of the BFB pages at `0x80820000`.
The compositor maps the same RAM through `/dev/mem` with `O_SYNC`. Dirty
lines in the cached alias could otherwise overwrite SDRAM used by EDMA3.
`flush_bfb()` calls `/dev/DspBridge` `FlushMemory` (`ioctl 0x15`, mode `3`)
on the 480,000 B active raster before and after the writes. For a range of at
least 128 KiB this build takes `v7_flush_kern_cache_all`, a data-cache clean
and invalidate followed by `DSB`. The userspace wrapper brackets the ioctl
with barriers and issues another `DSB` before publishing the descriptor.

The compositor checks that the framebuffer pages, regional effects, rings,
request queue and IRQ count stayed stable before it submits. The stock daemon
stays registered and services its usual wake and sleep requests. Restoration
drains outstanding work, restores the saved page with a stock GC and
reinstates the saved `effect_array` slots.

### Fixtures

The two board programs each read `targets.bin` from their own device working
directory. The host tools derive both layouts from `artifacts/targets/` and
verify the source PNG hashes against `manifest.json`.

```sh
python tools/bench_costart.py prepare device/out/targets.bin
python tools/verify_compositor.py prepare device/out/bfb-targets.bin
```

The stock probe's fixture is a headerless little-endian stream of two 600×800
RGB565 pages, two 248×68 RGB565 footers and 24 `u32` subframe watch-byte
offsets. The compositor fixture begins with `FIXTURE_MAGIC = 0x32424642`
(`BFB2`), followed by six 600×800 pages with one 0–15 level per byte. Its last
eight records each contain a `u32` count and 32 `u32` logical pixel indices.
Each tool can generate its fixture on `run` and stages the matching stream
under the device filename `targets.bin`.

## 6. Cross-mode DC balance and optical ABBA protocol

Define `D(a, b)` as the number of white drive codes minus black drive codes
for a transition from `a` to `b`. Take `H(g) = D_GC(0, g)`. In all 14
factory temperature bins, `GC`, `GU` and `GL` satisfy
`D(a, b) = H(b) - H(a)` on all 256 pairs. The same identity holds for all
30 active DU pairs. The 226 inactive DU pairs contain only holds.

The potential differences telescope to zero over a closed sequence of valid
GC, GU, GL and DU transitions. A2 is self-balanced over its binary pair, with
`D_A2(0, 15) = +9` and `D_A2(15, 0) = -9` at 27–30 °C. At that temperature,
`H(15) = 17`. Each A2 leg substituted for an otherwise full-rail transition
contributes an 8-code difference. The cycle `15 → A2 → 0 → GU → 8 → DU → 15`
leaves `+8`, and the reverse substitution leaves `-8`. A GC refresh clears
optical ghosting while following the same full-rail potential.

Before the optical sequence, a stock GC paints both blocks gray 8 on a white
field with fixed black fiducials. The table gives the old gray used in the DSP
lookup and the new target. The left block can retain a different visible gray
from its stored `_ptm` value during the ghost-lockup control.

| Step | Name | At (ms) | Submission | Left (orange) | Right (teal) | Test |
| --- | --- | ---: | --- | --- | --- | --- |
| 01 | `PTM_A2_DU` | 1,600 | Single BFB | `8 → 0` A2 | `8 → 0` DU | A2 holds pigment at gray 8 while DU reaches black |
| 02 | `PTM_DU_A2` | 3,800 | Single BFB | `0 → 0` DU | `0 → 15` A2 | First DU retry holds the ghost and the right block flips white |
| 03 | `PTM_DU_A2` | 6,000 | Single BFB | `0 → 0` DU | `15 → 0` A2 | Second DU retry holds the ghost and the right block flips black |
| 04 | `OPTICS_GC` | 8,200 | Stock full-screen GC | `0 → 0` GC | `0 → 3` GC | GC clears the stuck gray and provides the white-margin flash control |
| 05 | `TIGHT_GU` | 10,800 | Stock tight-box GU | `0 → 15` GU | `3 → 12` GU | A reference for the black-to-white flip |
| 06 | `BFB_A2_GU` | 13,000 | Single BFB | `15 → 0` A2 | `12 → 3` GU | B mixed-mode white-to-black flip |
| 07 | `BFB_A2_GU` | 15,200 | Single BFB | `0 → 15` A2 | `3 → 12` GU | B mixed-mode black-to-white flip paired with 05 |
| 08 | `TIGHT_GU` | 17,400 | Stock tight-box GU | `15 → 0` GU | `12 → 3` GU | A reference paired with 06 |

The ABBA ordering pairs 05 with 07 in one direction and 08 with 06 in the
other. The right block uses the same GU drive in each pair. The gap and
surround provide stationary controls. The board trace verifies exact
per-pixel drive codes, queue continuity and the display restore.

The camera records locked-exposure 160×120 grayscale JPEGs with snapshot
timestamps. At the host, `t = 0` is the midpoint of the ADB `go` write to
`optics_start` receipt window. Its half-width was ±17.4 ms in the benchmark.
The analyzer maps the board's monotonic submit times into camera time from
that midpoint. The camera's serial start marker has its own transit delay.

A homography maps the four black corner fiducials to logical panel
coordinates. The top mark resolves vertical orientation and the right block's
black–white–black response in 01–03 resolves reflection, including mirrored
sensors. Case tracking carries the registration through the brief loss of
fiducial contrast during GC. The analysis measures median 8-bit grayscale
digital counts (DN) in rectified block and reference regions.

For local updates, the analyzer measures each block against its own white and
black references. GC uses raw block DN while those references flash. Onset
is the first of two consecutive usable samples beyond the pre-update noise
threshold, with a gap of at most 160 ms. Settled is the first usable sample
after the last excursion outside the final plateau tolerance, with at least
two stable samples and a detectable net change. Both timings are sampled
bounds. At the median 67 ms frame interval, the paired onset gains were
291 ms and 205 ms.
[Optical report](../artifacts/benchmarks/optics.json) · [Camera trace](../artifacts/benchmarks/optics-summary.png)
