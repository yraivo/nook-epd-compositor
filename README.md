# nook-epd-compositor

[中文文档](README_zh.md) · [Hardware & ABI Reference](docs/architecture.md)

Per-pixel E Ink waveform mixing and hardware measurement tools for the **NOOK Simple Touch** (`OMAP3621`: ARM Cortex-A8 + TI C64x+ DSP, `omap3epfb` API `2.7`, stock firmware `1.1.2`).

Unlike later e-reader SoCs with dedicated hardware EPDC blocks (such as NXP `i.MX6SL/SLL/ULL` or `i.MX7D`), TI's `OMAP3611/3621` e-reader platform renders electrophoretic subframes in software on a C64x+ DSP (`1 phase = 1 subframe ≈ 11.8 ms`). However, the stock `omap3epfb` driver—like most traditional Linux framebuffer EPD interfaces—exposes only a **rectangle-level API**: each area `ioctl` takes one bounding box and one waveform mode. Whenever an update combines fast black-and-white content with antialiased 16-gray text, applications hit three practical limits:

1. **Whole-box 16-gray mode (`GU`, 38 phases / ~448 ms) stalls binary pixels**: in the `27–30 °C` waveform table, pure `0 ↔ 15` black/white flips sit on zero-drive hold for the first **20 phases (~236 ms)** before starting to move.
2. **Back-to-back rectangle `ioctl`s stagger across subframes**: submitting separate `DU` (2-level fast) and `GU` (16-gray) rectangles wakes the userspace daemon (`omap-edpd.elf`) on the first rectangle, so the DSP starts subframe 0 before the ARM core finishes converting the second rectangle (`0/20` phase-0 alignment in both `DU→GU` and `A2→GU`).
3. **Fast 1-bit mode (`A2`, 10 phases / ~118 ms) leaves mid-gray ghosts stuck**: across all 14 temperature bins, `A2` drives only `0 → 15` and `15 → 0`; all 252 transitions involving mid-gray `1..14` are zero-filled. Yet the DSP still updates its internal per-pixel state buffer (`_ptm`) to `0` or `15`, so subsequent `DU` retries see `0 → 0` and skip driving until the next full-screen flashing reset (`GC`).

Disassembling `omap-edpd.elf`, `omap3epfb`, and `subframeip_snode_dsp.dll64P` shows that **the C64x+ DSP firmware is already a per-pixel waveform engine**. Every byte in TI's shared back-framebuffer (`bfb`) encodes `[mode:4 | target_gray:4]`, and even adjacent pixels packed into the same 2-bit-per-pixel output byte look up their own waveform tables independently.

`bfb_compositor` unlocks per-pixel mode mixing from a root userspace process **without stopping the stock daemon or editing factory `.wbf` waveform files**. It tracks a `600×800` 4-bit previous-gray shadow buffer on the ARM side, flushes ARMv7 cache aliases through `/dev/DspBridge`, and submits one `bfb` draw descriptor per update.

![Camera trace of per-pixel A2 + GU refresh](artifacts/benchmarks/optics-summary.png)

*Camera reflectance traces (`DN` = 8-bit `0–255` grayscale on perspective-rectified ROIs; orange = left test block, teal = right reference block):*
- **Panel A (`01–04`, ghost lockup vs. state tracking)**: Sending `A2 → black` over mid-gray `8` (orange block) emits zero pulses while overwriting `_ptm` to `0`; two `DU → black` retries match `0 → 0` and stay stuck until `04` (`GC`) clears the panel (dipping the white margin by `44 DN`). Stepping `DU → A2 → A2` (teal block) drives `gray 8 → black → white → black` cleanly.
- **Panel B (`05–08`, whole-box `GU` vs. mixed `A2 + GU`)**: Compare the orange curve at `05` (whole-box `GU`) vs. `07` (mixed `A2 + GU`, while the teal block runs `GU` in both; full ABBA schedule in [`docs/architecture.md`](docs/architecture.md)). Per-pixel `A2` starts driving at phase `0` instead of phase `20` (~`236 ms` earlier electrically; `205–291 ms` earlier at `67 ms`/frame) with white-margin drift `≤ 2 DN`.

---

## Measured Results

Board-level traces were recorded on a rooted NOOK Simple Touch (`Linux 2.6.29-omap1 #3`, all runs in the `27–30 °C` waveform bin at `27 °C`) by polling `DSS IRQ 25` alongside the 2-bit drive codes in the DSP subframe ring (`0` = hold, `1` = drive toward black, `2` = drive toward white). Visible reflectance was checked independently with a fixed-exposure external camera (`11.9 ms` shutter, `5.74 dB` gain, `67 ms` / ~15 fps median frame interval across 327 perspective-rectified frames).

### 1. Stock Area Waveform Modes (`27–30 °C` Bin, `N = 10` per Mode)

| Mode | `wvfid` | WBF Slot | Phases | DSS IRQs¹ | First-to-Last IRQ Span, Median (Range) | Driven Transitions in Table (`old → new`) |
| :--- | ---: | :--- | ---: | ---: | :--- | :--- |
| `GC` | `0` | Slot 2 | `38` | `39` | `447.9 ms` (`446.3–449.3`) | All `256` pairs (flashes stationary `15 → 15` white) |
| `GU` | `1` | Slot 2 (`g→g` zeroed) | `38` | `39` | `447.8 ms` (`446.8–448.6`) | `240` pairs (`old != new`; holds all `16` stationary `g → g` pairs) |
| `GL` | `4` | Slot 5 | `38` | `39` | `447.5 ms` (`447.2–448.8`) | `255` pairs (holds stationary `15 → 15` white; drives the other 255) |
| `DU` | `2` | Slot 1 | `18` | `19` | `211.9 ms` (`211.2–214.9`) | `30` pairs (`old != new` with `new ∈ {0, 15}`) |
| `A2` | `3` | Slot 4 | `10` | `11` | `117.6 ms` (`117.4–118.9`) | **Only `2` pairs**: `0 → 15` and `15 → 0` (9 active + 1 trailing hold) |

¹ *Each update triggers `Phases + 1` DSS interrupts because the driver appends one zero-drive completion subframe.*

- **Stock `AUTO` (`mode = 256`) on static gray backgrounds**: for an identical `48×40` black/white flip, stock `AUTO` selected `DU` (`211.9 ms`) on a white background, but promoted the entire rectangle to `GU` (`448.4 ms`) when surrounded by stationary mid-gray `8` pixels; an explicit stock `DU` area `ioctl` on the same gray background completed in `211.7 ms`.
- **Cross-mode DC balance**: defining net drive count `D(a, b) = (# white codes) − (# black codes)` and `H(g) = D(0, g)` in `GC`, **`GC`, `GU`, `GL`, and all 30 active pairs of `DU` share one exact potential `D(a, b) = H(b) − H(a)`** in all 14 temperature bins (`H(15) − H(0) = 17` at `27–30 °C`), so any per-pixel sequence using only those four modes (`fast = DU`) is strictly DC-balanced. `A2` uses a shorter `±9` impulse: pure `A2` flips balance among themselves (`+9 − 9 = 0`), whereas each closed cycle that mixes `A2` with the full-rail modes (`fast = A2`, e.g. `15 → A2 → 0 → GU → 8 → DU → 15`) leaves a net `±8` code imbalance—matching stock `A2` behavior, which neither adds nor removes net bias compared to stock mode switching (periodic `GC` clears optical ghosting rather than net charge).

### 2. Multi-Region & Per-Pixel Mixing: Stock Path vs. `bfb_compositor`

| Workload | Stock `ioctl` / Unmanaged Baseline | `bfb_compositor` | Verification Basis (`artifacts/benchmarks/`) |
| :--- | :--- | :--- | :--- |
| **2-region co-start (`DU + GU` and `A2 + GU`)** | `0 / 20` aligned per group (`GU` starts 1 phase late; 40 IRQs) | `20 / 20` aligned at phase 0 per group (`[0, 0]`; 39 IRQs) | `640 / 640` pixel phase tracks² match WBF |
| **4-region reader page** (header, upper/lower checker, footer) | `0 / 20` aligned; `[0,1,2,2]` most common (`18/20`), `472.2 ms` | `20 / 20` aligned at `[0,0,0,0]`, `448.3 ms` (39 IRQs) | `560 / 560` pixel phase tracks² match WBF |
| **Antialiased glyph over `A2` checkerboard** | Single area `ioctl` cannot mix modes per pixel ([`effect_array` notes](docs/architecture.md)) | `20 / 20` aligned; `80 / 80` same-byte neighbor pairs match WBF | Adjacent 2-bit lanes in one DSP output byte |
| **Mid-gray `8 → black`, then 1-bit flips** | Board `A2 → DU`: `[0, 0]` active pulses (`10/10`); camera `A2 → 2×DU` stuck until `GC` | Board `DU → A2 → A2`: `[10, 9, 9]` pulses (`212.5 → 118.1 → 117.8 ms`) | Subframe ring (`N=10`) + camera steps `01–03` |
| **Binary block inside mixed `A2 + GU` box** | Whole-box `GU` holds 20 phases (`~236 ms` electrical start; camera onset `402–443 ms`) | Mixed `A2` starts at phase 0 (`0 ms` start, `~118 ms` drive end; camera onset `152–196 ms`)³ | Subframe ring + paired ABBA camera run |
| **Stationary white-margin dip (`0–255 DN`)** | Full-screen `GC`: `44 DN` drop; whole-box `GU`: `≤ 1 DN` | Mixed `A2 + GU`: `≤ 2 DN` (within `3 DN` peak-to-peak baseline noise) | Camera steps `04` vs. `05–08` |

² *One pixel phase track is the captured sequence of 2-bit drive codes across all subframes of an update at one watched coordinate (e.g., `20 trials × 2 steps × 16 coordinates = 640 tracks`).*  
³ *Camera timestamps are measured from `t = 0` at the midpoint of the host-to-ADB submission window (`±17.4 ms`; raw values include ~`150 ms` of shared pipeline latency that cancels in paired differences). At `67 ms`/frame, the binary jump finishes within one frame step (`settled − onset = 66–67 ms`), advancing observed onset by `291 ms` (`black → white`, steps `05` vs. `07`) and `205 ms` (`white → black`, steps `08` vs. `06`)—consistent with the `20 × 11.8 ms ≈ 236 ms` `GU` hold plus `±67 ms` frame quantization.*

---

## How It Works

### 1. Eliminating the Multi-Rectangle Wakeup Race by Construction
```text
fb0 ioctl ──► reqq (kernel) ──► omap-edpd.elf (ARM) ──► bfb / bfbq (SDRAM) ──► C64x+ DSP (EDMA3 + _ptm) ──► DSS IRQ 25
```
Pushing the first rectangle into `reqq` wakes `omap-edpd.elf`, which converts RGB565 pixels into TI's shared back-framebuffer (`bfb`, `483,328` B) and calls `ioctl 0xc0104f8c` (`_IOWR('O', 0x8c, 16)`) with a 16-byte rectangle—causing the kernel to publish a 32-byte slot into the `bfbq` descriptor ring. Because the C64x+ DSP polls `bfbq` independently, it DMAs the first rectangle via 2D EDMA3 and starts subframe 0 before the ARM daemon finishes converting the second rectangle.

`bfb_compositor` eliminates that race by construction: there is only one `bfbq` descriptor per update. Inside the bounding box, each byte is written as `(mode << 4) | target_gray`—with unchanged pixels encoded as `(GU << 4) | old_gray` (all-zero hold). In the DSP's inner loop (`sub_process` in `subframeip_snode_dsp.dll64P`), each pixel independently indexes its waveform LUT via `(bfb_byte << 4) | ptm_old_gray` and decrements its own phase counter: fast `A2` pixels finish after phase 10 and emit hold codes while neighboring `GU` pixels continue through phase 38, even within the same 4-pixel output byte.

### 2. Per-Pixel State Tracking (`A2` Ghost Prevention)
Even when ARM-side thresholding (`VU = 128`, stock binary-threshold flag) binarizes the *new* target nibble to `0` or `15`, the DSP still indexes the waveform LUT with the 16-level *previous* gray stored in `_ptm`. Requesting `A2 → 0` on a `gray 8` pixel emits 10 hold frames without moving the pigment, while `_ptm` updates to `0`—causing follow-up `DU → 0` updates to look up `0 → 0` hold and skip driving until the next `GC`. After an initial `GC` sync, `bfb_compositor` maintains a `600×800` `uint8_t` `shadow_gray` array (`0..15`) and selects per-pixel modes given a caller-chosen binary fast mode (`fast ∈ {DU, A2}`, where `fast = DU` preserves strict DC balance and `fast = A2` prioritizes 118 ms binary flips):
- Unchanged (`new == old`): `(GU << 4) | old` (0 pulses)
- Mid-gray target (`new ∈ 1..14`): `(GU << 4) | new` (38-phase 16-gray update)
- Mid-gray to binary (`old ∈ 1..14`, `new ∈ {0, 15}`): **`(DU << 4) | new`** (18-phase step to black/white so pigment and `_ptm` match)
- Binary to binary (`old, new ∈ {0, 15}`): **`(fast << 4) | new`** (`A2` or `DU`)

### 3. Coexisting with the Stock Daemon & ARMv7 Cache Maintenance
Killing and restarting `omap-edpd.elf` zeroes shared subframe cursors without resetting the kernel's private `rpi` read index and loses the daemon's DSP sleep/wake handler (`reqq` control item `0x20000000`). Instead, `bfb_compositor` keeps `omap-edpd.elf` registered and blocked on an empty `reqq`, saves and clears active `effect_array` regional mode slots, and rechecks `reqq` and driver state read-only via `/dev/kmem` (guarded by `/proc/kallsyms` symbol verification) before submitting.

On our test unit's kernel (`2.6.29-omap1 #3`, distinct from the `#1` build in B&N's 1.1.2 update zip; provenance across other units unverified—see [`docs/architecture.md`](docs/architecture.md) for SHA-256 hashes), physical `bfb` (`0x80820000`) lies in `System RAM` below `high_memory`, where `omap-edpd.elf` holds a write-back cached `/dev/mem` mapping. Mapping the same physical RAM page uncached (`O_SYNC`) alongside a live cached mapping creates mismatched memory attributes on ARMv7; to prevent stale dirty cache lines from overwriting SDRAM before EDMA3 reads it, `bfb_compositor` invokes `/dev/DspBridge` `FlushMemory` (`ioctl 0x15`, mode `3` → `v7_flush_kern_cache_all` + `DSB`, a full single-core Cortex-A8 D-cache clean+invalidate) before and after each `bfb` write (`BFB_UPDATE` submission median `~0.7 ms`). On normal exit or `SIGINT`/`SIGTERM`/`SIGHUP`, it waits for both rings to drain, restores `fb0`, runs a stock `GC` refresh, and restores `effect_array`.

### Scope & Limitations (Proof of Concept)
- **Standalone verification binary, not an Android framework hook**: `bfb_compositor` reads pre-quantized test pages (`targets.bin`, generated from `artifacts/targets/` by `tools/bench_costart.py`) rather than intercepting `SurfaceFlinger` / `libui.so`. It requires `root` (`/dev/mem`, read-only `/dev/kmem`, `/dev/DspBridge`) and an idle foreground (`Keyguard` lock screen) so Android apps do not concurrently write `fb0` and invalidate `shadow_gray`.
- **Synchronous bounding-box drain & periodic `GC`**: While `A2` pixels inside a mixed `A2 + GU` box finish visibly ~200–290 ms earlier, `bfb_compositor`'s synchronous guard waits for the full `38`-phase (`~448 ms`) `GU` cycle and rings to drain before submitting the next frame (pipelining over in-flight `GU` pixels was not tested). Sustained `A2` use also requires periodic `GC` refreshes to clear optical ghosting.

---

## Quick Start

### 1. Offline Synthetic Waveform Demo, PNG Preflight & Unit Tests (Python 3.10+, No `.wbf` Needed)
Compare any two same-size PNGs through the stock RGB565-to-4-bit thresholds (`08.png` and `09.png` are synthetic `112×72` antialiased digits). All offline commands and unit tests use self-contained synthetic waveform fixtures—no proprietary `.wbf` data is embedded or required. Defaults model the `26 °C` phase counts (`DU = 22`, `GU = 38` phases), whereas the live board traces above fell in the `27–30 °C` bin (`DU = 18` phases):

```sh
python -m pip install -r requirements.txt
python waveform/wbf.py --demo
python tools/refresh_preflight.py artifacts/preflight/08.png artifacts/preflight/09.png
python tools/refresh_preflight.py artifacts/targets/03-checker.png artifacts/targets/04-checker-inverse.png --regions

# Run all offline unit tests (synthetic WBF parser, cross-mode DC balance, region planner, sub-byte packing, optical registration)
python -m unittest discover -s waveform -p 'test_*.py' -v
python -m unittest discover -s tools -p 'test_*.py' -v
```

![Region preflight example](artifacts/benchmarks/checker-regions.png)

### 2. Factory WBF Verification & Running on a Rooted NOOK Simple Touch
Prerequisites: USB `adb` connection to a rooted NOOK Simple Touch (`1.1.2`, kernel `2.6.29-omap1 #3`, `EPD API 2.7`) sitting on the static lock screen (`Keyguard`), plus an ARMv7 Android toolchain (tested with `android-ndk-r5b`; the `android-5` Bionic sysroot links cleanly on Android 2.1 / API 7):

```sh
make -C device ARM_CC="$ARM_CC" ANDROID_SYSROOT="$ANDROID5_SYSROOT"
```

Pull `/rom/devconf/EpdWaveform` once to `./EpdWaveform` (gitignored; do **not** commit `/rom/devconf` files, which also include device serial/MAC data in neighboring files), then verify the 14-bin factory tables or run the on-device suites:

```sh
python waveform/gray_cycles.py ./EpdWaveform
python tools/bench_costart.py run
python tools/verify_compositor.py run --signal-checks
python tools/optics_bench.py dry-run --waveform ./EpdWaveform
```

> **Camera Note:** Any camera with locked exposure, fixed gain, and disabled local tone mapping can record reflectance traces (industrial USB camera, smartphone high-fps manual video on a stand, or the minimal `OV2640` serial script in `camera/`). A `67 ms` (~15 fps) rate resolves stuck ghosts and ~200+ ms `A2` vs. `GU` onset shifts; resolving individual `~11.8 ms` subframes requires `≥ 120 fps` with shutter `< 8 ms` and hardware sync.
>
> **Panel Safety, Proprietary Files & Trademarks:** Per pixel, every drive sequence issued by `bfb_compositor` is an unmodified factory waveform that the stock driver can already emit via a `1×1` area update in the same mode; only relative start times across pixels change. Proprietary firmware binaries, partition images, and `.wbf` files are excluded. Independent interoperability research; *NOOK* is a trademark of Barnes & Noble, and *E Ink* is a registered trademark of E Ink Corporation (not affiliated).

## License

[MIT](LICENSE)
