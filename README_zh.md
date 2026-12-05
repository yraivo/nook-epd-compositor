# nook-epd-compositor

[English](README.md) · [硬件链路与 ABI 手册](docs/architecture.md)

面向 **NOOK Simple Touch**（`OMAP3621`：ARM Cortex-A8 + TI C64x+ DSP，`omap3epfb` API `2.7`，原厂固件 `1.1.2`）的**逐像素 E Ink 墨水屏混刷合成器**与硬件实测工具集。

不同于后来内置专用硬件 EPDC 控制器的电子纸 SoC（如 NXP `i.MX6SL/SLL/ULL`、`i.MX7D`），TI 的 `OMAP3611/3621` 电纸书平台由一颗 C64x+ DSP 用软件实时渲染电泳子帧（`1 相位 = 1 子帧 ≈ 11.8 ms`）。不过，原厂 `omap3epfb` 驱动和大多数传统 Linux 墨水屏接口一样，只向上层暴露了**矩形粒度**的 `ioctl`：每次局部刷新只能给整个外接矩形指定同一种波形模式。只要同屏既有追求快刷的黑白内容、又有少量抗锯齿 16 级灰阶文字，就会卡在三处限制上：

1. **整框走 16 级灰阶模式（`GU`，38 相位 / ~448 ms）会拖慢黑白像素**：在 `27–30 °C` 波形档中，纯黑白翻转（`0 ↔ 15`）在前 **20 个相位（约 236 ms）** 全程输出零保持码，之后才发出首个驱动脉冲；
2. **拆成多个矩形连发 `ioctl` 会跨子帧错位**：第一个矩形一入队就会唤醒用户态守护进程（`omap-edpd.elf`）送交 DSP 开刷第 0 子帧，等第二个矩形在 ARM 侧转换完早已错位（`DU→GU` 与 `A2→GU` 两组各 20 次实测中，第 0 相位同步率均为 `0/20`）；
3. **直接开 1-bit 快刷模式（`A2`，10 相位 / ~118 ms）会把中灰残影锁在屏上**：在全部 14 个温区中，`A2` 仅驱动 `0 → 15` 与 `15 → 0`，全部 252 种涉及中灰 `1..14` 的转换均输出零脉冲；但 DSP 仍会把内部逐像素状态缓冲（`_ptm`）改写为 `0` 或 `15`，导致后续补发 `DU` 时查到 `0 → 0`，在下一次全屏黑闪 `GC` 之前一直跳过驱动。

反汇编 `omap-edpd.elf`、`omap3epfb` 与 `subframeip_snode_dsp.dll64P` 后可见：**C64x+ DSP 固件底层本来就是一台逐像素波形引擎**。TI 共享后备帧缓冲（`bfb`）中的每个字节都按 `[mode:4 | target_gray:4]` 编码；哪怕是打包进同一个 2-bit 驱动输出字节的四个相邻像素，也会各自查各自的波形表、各自递减相位计数。

`bfb_compositor` 在 **Root 用户态进程**中直接打通了这一能力，**无需强杀原厂守护进程，也不修改原厂 `.wbf` 波形文件**：在 ARM 侧维护 `600×800` 的 4-bit 逐像素影子状态表，经 `/dev/DspBridge` 刷写 ARMv7 映射别名缓存，每次更新仅提交单条 `bfb` 绘制描述符。

![NOOK Simple Touch 逐像素 A2 + GU 混刷相机轨迹](artifacts/benchmarks/optics-summary.png)

*相机反射亮度曲线（`DN` 为透视配准 ROI 的 `0–255` 8-bit 灰度值；橙色为左侧被测色块，青色为右侧对照色块）：*
- **Panel A（`01–04`，灰影锁死 vs. 状态追踪）**：对中灰 `8` 直接发 `A2 → 黑`（橙色色块）输出 0 个有效脉冲，却将 `_ptm` 改写为 `0`；随后两次 `DU → 黑` 均命中 `0 → 0` 而停在原灰阶，直至 `04` 全屏 `GC` 清屏（连带使静止白底下跌 `44 DN`）。右侧对照色块（青色）按 `DU → A2 → A2` 状态追踪，干净完成“中灰 8 → 黑 → 白 → 黑”。
- **Panel B（`05–08`，整框 `GU` vs. 逐像素 `A2 + GU`）**：对比步骤 `05`（整框 `GU`）与 `07`（逐像素 `A2 + GU`，两步中青色色块均运行 `GU`；完整 ABBA 步骤表见 [`docs/architecture.md`](docs/architecture.md)）的橙色曲线。混排让黑白块从第 `0` 相位直接起跑（不再空等前 `20` 相位，硬件提前约 `236 ms`，`67 ms` 帧距相机实测提前 `205–291 ms`），且静止白底波动 `≤ 2 DN`。

---

## 实测数据

板端时序与驱动码在已 Root 的 NOOK Simple Touch 真机（`Linux 2.6.29-omap1 #3`，全部测试落入 `27–30 °C` 温区档，读数 `27 °C`）上通过轮询 `DSS IRQ 25` 中断计数与 DSP 2-bit 子帧输出环（`0` = 保持，`1` = 向黑驱动，`2` = 向白驱动）直接采集；屏幕亮度变化由锁曝光、锁增益外部相机（曝光 `11.9 ms`、增益 `5.74 dB`、帧间隔中位数 `67 ms` / 约 15 fps，共 327 帧透视配准图像）独立核验。

### 1. 原厂五档局部波形模式（`27–30 °C` 温区，每组 `N = 10`）

| 模式 | `wvfid` | WBF 槽位 | 相位数 | DSS 中断数¹ | 首末 DSS IRQ 跨度中位数（范围） | 表内含有效驱动脉冲的转换（`old → new`） |
| :--- | ---: | :--- | ---: | ---: | :--- | :--- |
| `GC` | `0` | 槽 2 | `38` | `39` | `447.9 ms` (`446.3–449.3`) | 全部 `256` 种（静止纯白 `15 → 15` 也会黑闪清残影） |
| `GU` | `1` | 槽 2（对角清零） | `38` | `39` | `447.8 ms` (`446.8–448.6`) | `240` 种（`old != new`；16 种同灰阶 `g → g` 保持静止） |
| `GL` | `4` | 槽 5 | `38` | `39` | `447.5 ms` (`447.2–448.8`) | `255` 种（静止纯白 `15 → 15` 保持不动，其余 255 种均驱动） |
| `DU` | `2` | 槽 1 | `18` | `19` | `211.9 ms` (`211.2–214.9`) | `30` 种（`old != new` 且目标为纯黑 `0` 或纯白 `15`） |
| `A2` | `3` | 槽 4 | `10` | `11` | `117.6 ms` (`117.4–118.9`) | **仅 `2` 种**：`0 → 15` 与 `15 → 0`（9 相位驱动 + 1 相位保持） |

¹ *每次刷新结束时驱动会额外送出 1 帧全零收尾子帧，因此 `DSS IRQ` 增量恒为 `相位数 + 1`。*

- **原厂 `AUTO`（`mode = 256`）擦过静止中灰底纹时的选模**：相同的 `48×40` 黑白块翻转在白底上自动选 `DU`（`211.9 ms`），但框内含静止中灰 `8` 底纹时被整框升级为 `GU`（`448.4 ms`）；同一灰底下显式调用原厂 `DU` 区域 `ioctl` 耗时为 `211.7 ms`。
- **跨模式直流平衡（DC Balance）**：记 `D(a, b)` 为向白码数减向黑码数、`H(g) = D(0, g)`（取自 `GC`），在全部 14 个温区中，**`GC`、`GU`、`GL` 及 `DU` 的全部 30 条有效转换严格共用同一个势函数 `D(a, b) = H(b) − H(a)`**（`27–30 °C` 下 `H(15) − H(0) = 17`），因此仅由这四种模式组成的任意逐像素序列（`fast = DU`）净直流偏置恒为零。`A2` 使用较短的 `±9` 脉冲：纯 `A2` 往返翻转自身平衡（`+9 − 9 = 0`），但将 `A2` 与全幅模式混用的闭合环路（`fast = A2`，例如 `15 → A2 → 0 → GU → 8 → DU → 15`）每次会留下 `±8` 的净码数差——这与原厂切换使用 `A2` 时的特性完全一致，`bfb_compositor` 不会额外增加或减少该偏置（定期 `GC` 用于消除光学残影而非抵消净电荷）。

### 2. 多区域与逐像素混刷：原厂路径 vs. `bfb_compositor`

| 测试场景 | 原厂 `ioctl` / 未追踪基线 | `bfb_compositor` | 校验依据（`artifacts/benchmarks/`） |
| :--- | :--- | :--- | :--- |
| **双区域同相位起跑（`DU + GU` 与 `A2 + GU`）** | 两组各 `0 / 20` 同步（`GU` 固定晚 1 相位，40 IRQ） | 两组各 `20 / 20` 在第 0 相位同步起跑（`[0, 0]`，39 IRQ） | `640 / 640` 条像素相位轨迹²吻合 WBF |
| **阅读器四分区页面**（页眉、上下棋盘、页码） | `0 / 20` 同步；最常见 `[0,1,2,2]`（`18/20`），`472.2 ms` | `20 / 20` 对齐于 `[0,0,0,0]`，`448.3 ms`（39 IRQ） | `560 / 560` 条像素相位轨迹²吻合 WBF |
| **`A2` 黑白棋盘上直接叠加抗锯齿文字** | 单次矩形 `ioctl` 无法逐像素混排（[`effect_array` 对照](docs/architecture.md)） | `20 / 20` 同起跑；同字节 `80 / 80` 对相邻像素吻合 WBF | 同一输出字节内相邻 2-bit 通道逐相位比对 |
| **中灰 `8 → 黑` 后接连续黑白翻转** | 板测 `A2 → DU` 有效脉冲 `[0, 0]`（`10/10`）；相机 `A2 → 2×DU` 无变化直至 `GC` | 板测 `DU → A2 → A2` 有效脉冲 `[10, 9, 9]`（`212.5 → 118.1 → 117.8 ms`） | 子帧环（`N=10`）+ 相机步骤 `01–03` |
| **混刷框内黑白块的起效时间** | 整框 `GU` 空等 20 相位（硬件 `~236 ms` 起动；相机首变帧 `402–443 ms`） | 混排 `A2` 第 0 相位起跑（`0 ms` 起动、`~118 ms` 脉冲结束；相机首变帧 `152–196 ms`）³ | 子帧环 + 单轮 ABBA 相机配对实测 |
| **底边静止白底闪烁幅度（`0–255 DN`）** | 全屏 `GC`：下跌 `44 DN`；整框 `GU`：`≤ 1 DN` | 混排 `A2 + GU`：`≤ 2 DN`（处于 `3 DN` 峰峰值基线底噪内） | 相机步骤 `04` 对照 `05–08` |

² *一条“像素相位轨迹”指单次刷新中某个采样坐标在全部子帧上实测输出的 2-bit 驱动码序列（如 `20 轮 × 2 步 × 16 采样点 = 640 条`）。*  
³ *相机时间戳以主机下发至 ADB 返回窗口的中点为 `t = 0`（主机与 ADB 时钟对齐误差 `±17.4 ms`；原始绝对时刻包含约 `150 ms` 的共有链路延迟，在配对差分中抵消）。在 `67 ms` 帧距下，黑白翻转在单帧间隔内完成（`稳定帧 − 首变帧 = 66–67 ms`），观测首变帧分别提前 `291 ms`（黑 → 白，步骤 `05` 对 `07`）与 `205 ms`（白 → 黑，步骤 `08` 对 `06`），与硬件上 `GU` 前 `20 × 11.8 ms ≈ 236 ms` 空等加 `±67 ms` 帧采样量化吻合。*

---

## 核心原理

### 1. 从结构上消除多矩形唤醒竞态
```text
fb0 ioctl ──► reqq (内核) ──► omap-edpd.elf (ARM) ──► bfb / bfbq (SDRAM) ──► C64x+ DSP (EDMA3 + _ptm) ──► DSS IRQ 25
```
首个矩形进入内核 `reqq` 会立即唤醒 `omap-edpd.elf`，将 RGB565 像素写入 TI 共享后备帧缓冲（`bfb`，`483,328` 字节），并以 16 字节矩形参数调用 `ioctl 0xc0104f8c`（`_IOWR('O', 0x8c, 16)`），由内核向 `bfbq` 描述符环发布一条 32 字节槽位。由于 C64x+ DSP 独立轮询 `bfbq`，它会立刻用二维 EDMA3 拉走第一块区域开刷第 0 子帧，不会等待 ARM 转换完第二块区域。

`bfb_compositor` 每次更新只发布**唯一一条** `bfbq` 描述符，从结构上消除了多描述符竞态：在单个外接矩形内按像素写入 `(mode << 4) | target_gray`（未变化像素填 `(GU << 4) | old_gray`，输出全零保持码）。在 DSP 的 VLIW 内层循环（`subframeip_snode_dsp.dll64P` 中的 `sub_process`）里，每个像素独立按 `(bfb_byte << 4) | ptm_old_gray` 查表并递减各自的相位计数器：`A2` 像素跑完 10 个相位后自动转入保持码，同字节旁边的 `GU` 像素继续走完剩余 28 个相位。

### 2. 逐像素状态追踪（消除 `A2` 中灰残影）
即便开启 ARM 侧二值化阈值（`VU = 128`，原厂二值化标志位），也只能把**新目标值**压成 `0` 或 `15`；DSP 查表依然使用 `_ptm` 状态缓冲中记录的 16 级**旧灰阶**。对灰阶 `8` 请求 `A2 → 0` 时，DSP 输出 10 帧零脉冲（墨水未动），却把 `_ptm` 改写为 `0`，导致后续补发 `DU → 0` 命中 `0 → 0` 保持项，在下次 `GC` 前一直跳过驱动。`bfb_compositor` 在初始 `GC` 同步后维护 `600×800` 的 `uint8_t` `shadow_gray` 数组（`0..15`），结合调用方选定的二值快刷档位（`fast ∈ {DU, A2}`，`fast = DU` 保持严格直流平衡，`fast = A2` 优先 118 ms 极速黑白翻转）逐像素分流：
- 静止像素（`new == old`）：`(GU << 4) | old`（0 脉冲保持）
- 目标为中灰（`new ∈ 1..14`）：`(GU << 4) | new`（38 相位 16 级灰阶过渡）
- 中灰转纯黑白（`old ∈ 1..14`，`new ∈ {0, 15}`）：**`(DU << 4) | new`**（先走 18 相位推到纯黑/纯白，使面板与 `_ptm` 一致）
- 纯黑白互翻（`old, new ∈ {0, 15}`）：**`(fast << 4) | new`**（`A2` 或 `DU`）

### 3. 与原厂守护进程共存及 ARMv7 缓存一致性处理
强杀并重启 `omap-edpd.elf` 会清零共享子帧游标却不重置内核私有的 `rpi` 读索引，并丢失守护进程负责的 DSP 休眠唤醒控制项（`reqq` `0x20000000`）。因此，`bfb_compositor` 保留已注册且阻塞在空 `reqq` 上的 `omap-edpd.elf`，暂存并清空已启用的 `effect_array` 区域模式槽，并在提交前经只读 `/dev/kmem`（先通过 `/proc/kallsyms` 校验全部内核符号地址，不匹配立即退出）复核 `reqq` 与驱动状态。

在本测试机搭载的内核（`2.6.29-omap1 #3`，不同于 B&N 1.1.2 升级包内的 `#1` 构建，跨机器来源未核实；SHA-256 哈希见 [`docs/architecture.md`](docs/architecture.md)）上，`bfb`（物理地址 `0x80820000`）位于 `high_memory` 以下的 `System RAM`，`omap-edpd.elf` 对其持有可缓存（write-back）的 `/dev/mem` 映射。同一物理页同时存在非缓存（`O_SYNC`）与可缓存映射在 ARMv7 下属于属性不匹配别名；为防旧缓存脏行在 EDMA3 读取前覆盖 SDRAM，程序在每次写 `bfb` 前后借用 `/dev/DspBridge` 的 `FlushMemory` 接口（`ioctl 0x15` mode `3` → 触发单核 Cortex-A8 全局 `v7_flush_kern_cache_all` + `DSB` 刷写与失效，`BFB_UPDATE` 提交中位耗时约 `0.7 ms`）。正常退出或收到 `SIGINT`/`SIGTERM`/`SIGHUP` 时，自动等待在途子帧排空、恢复 `fb0` 原页面、执行一次原厂 `GC` 并还原 `effect_array`。

### 定位与局限说明（Proof of Concept）
- **独立实机验证程序，非 Android 系统框架补丁**：`bfb_compositor` 直接读取预量化的测试页（`targets.bin`，由 `tools/bench_costart.py` 从 `artifacts/targets/` 生成），并未挂钩 `SurfaceFlinger` / `libui.so`。运行需 `root` 权限（访问 `/dev/mem`、只读 `/dev/kmem`、`/dev/DspBridge`）且要求前台停在静止锁屏页（`Keyguard`），以免其他 Android 进程并发写 `fb0` 使 `shadow_gray` 失步。
- **同步排空策略与周期性清屏**：混刷框内的 `A2` 黑白像素虽然提前约 `200–290 ms` 完成显影，但 `bfb_compositor` 当前采用同步安全守卫，会等待整框 `38` 相位（约 `448 ms`）`GU` 周期及两级环排空后再提交下一帧（未测试在途 `GU` 像素未走完时的跨帧抢占）。长期使用 `A2` 同样需要周期性执行 `GC` 消除光学残影。

---

## 快速上手

### 1. 离线合成波形演示、PNG 预检与单元测试（Python 3.10+，无需 `.wbf` 文件）
使用原厂 RGB565 转 4-bit 阈值对比任意两张同尺寸 PNG（`08.png` 与 `09.png` 为自生成的 `112×72` 抗锯齿数字图）。全部离线命令与单元测试均使用内存自生成的合成波形夹具，不内嵌也不依赖专有 `.wbf` 数据。离线规划器默认按 `26 °C` 相位数计算（`DU = 22`、`GU = 38` 相位），上方真机实测则落在 `27–30 °C` 档（`DU = 18` 相位）：

```sh
python -m pip install -r requirements.txt
python waveform/wbf.py --demo
python tools/refresh_preflight.py artifacts/preflight/08.png artifacts/preflight/09.png
python tools/refresh_preflight.py artifacts/targets/03-checker.png artifacts/targets/04-checker-inverse.png --regions

# 运行全部离线单元测试（合成 WBF 解析、跨模式直流平衡、区域切分、同字节打包、光学透视配准）
python -m unittest discover -s waveform -p 'test_*.py' -v
python -m unittest discover -s tools -p 'test_*.py' -v
```

![离线区域切分示例](artifacts/benchmarks/checker-regions.png)

### 2. 原厂波形表校验与真机实测（需已 Root 的 NOOK Simple Touch）
前置条件：通过 USB `adb` 连接处于静止锁屏（`Keyguard`）的已 Root NOOK Simple Touch（固件 `1.1.2`，内核 `2.6.29-omap1 #3`，`EPD API 2.7`），并准备 ARMv7 Android 交叉工具链（实测使用 `android-ndk-r5b`；`android-5` Bionic sysroot 可直接兼容 Android 2.1 / API 7）：

```sh
make -C device ARM_CC="$ARM_CC" ANDROID_SYSROOT="$ANDROID5_SYSROOT"
```

首次运行前从真机拉取原厂波形文件 `adb pull /rom/devconf/EpdWaveform ./EpdWaveform`（已在 `.gitignore` 忽略；切勿提交 `/rom/devconf` 下的其他文件，其中包含设备序列号与 MAC 地址），随后可校验 14 温区原厂表或运行板端测试集：

```sh
python waveform/gray_cycles.py ./EpdWaveform
python tools/bench_costart.py run
python tools/verify_compositor.py run --signal-checks
python tools/optics_bench.py dry-run --waveform ./EpdWaveform
```

> **外部相机测量说明**：任何能手动锁定曝光、增益并关闭局部色调映射（Local Tone Mapping / 自动 HDR）的拍摄设备均可使用（如 USB 工业相机、架稳拍摄专业慢动作的手机，或 `camera/` 目录下附带的 `OV2640` 串口采帧脚本）。`67 ms`（约 15 fps）帧率足以验证中灰残影锁死与 `A2` 相比 `GU` 两百毫秒以上的起效提前；若要分辨单相位（`~11.8 ms`）内的反射率波形，需 `≥ 120 fps`、快门 `< 8 ms` 且具备硬件同步。
>
> **面板安全、专有文件与商标声明**：在单像素粒度上，`bfb_compositor` 发出的每条驱动脉冲序列都是原厂驱动对 `1×1` 同模式区域本就能发出的未修改出厂波形，唯一改变的是不同像素之间的相对起跑时刻。原机分区镜像、闭源二进制与 `.wbf` 波形文件不包含在本仓库中。本项目为独立互操作性研究；*NOOK* 为 Barnes & Noble 商标，*E Ink* 为 E Ink Corporation 的注册商标，本项目与其无关联。

## 开源协议

[MIT](LICENSE)
