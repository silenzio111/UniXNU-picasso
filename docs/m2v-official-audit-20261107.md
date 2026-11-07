# Picasso m2v 与最新官方 GPU 栈的源码审计

日期：2026-11-07（Asia/Shanghai）。

初始源码审计结论：证据不足以把 Picasso 的低帧率主要归因于 `TU_DEBUG=sysmem`。核对的官方版本在 BGRA8 framebuffer 上也默认使用 `sysmem,nocb`，并记录了 GMEM 未带来性能提升的对照实验。提交前 CPU 等待、iOS runtime 线程 QoS，以及纹理拷贝和内存分配值得分别测量。

后续实机分段测量已将常见工作量的主要 GPU 成本定位到内部 YCbCr 转 RGBA；格式专用与对齐 chroma 成对读取使转换平均约 34 → 11.3 ms，无 Mesa 分段 tracing 的 GPU 中位数约 43.1 → 20.6 ms。QoS/FIFO 本身未显示明显稳态收益。完整证据、实验条件与复杂 UI 长帧限制见 [实测记录](m2v-results-20261107.md)；下文保留源码审计的各项候选及其适用前提，不代表每项都有实测收益。

初始审计只读审查源码与已有构建配置。后续已在独立 m2v 镜像上进行 Picasso 实验；官方数字与本机测量必须分别解读。`out/gpu72` 保持原样。下述官方性能数字来自官方源码注释和设备工作记录，未在 Picasso 上复现。

## 1. 核对的 GitHub 版本

对新拉取的官方仓库再次执行了 `git ls-remote <origin> HEAD`，以下本地 HEAD 均与远端 HEAD 一致：

| 官方仓库 | HEAD | 提交时间（+08:00） | 本地审查目录 |
| --- | --- | --- | --- |
| UniXNU-sheng | `689400177f93219a38bd7cf5ae2e9f5782adc594` | 2026-11-07 13:58 | `temp/official-gpu-audit-20261107/UniXNU-sheng` |
| UniXNU-sm8550-common | `97665e28578483082b674e8375a8fa65f4cf49cf` | 2026-11-07 16:54 | `temp/official-gpu-audit-20261107/UniXNU-sm8550-common` |
| Adreno740（原 NativeAdreno） | `6fa7bae2a5b3b523e790eb3e0348af4d98969e4d` | 2026-11-03 15:11 | `temp/official-gpu-audit-20261107/NativeAdreno` |
| AdrenoMetal（原 NativeMetal） | `6d7f73437087c57ee54a41adceb1735daaea405e` | 2026-11-07 13:54 | `temp/official-gpu-audit-20261107/NativeMetal` |
| GopFramebuffer（原 NativeMobileDisplay） | `e47c1b8de169cd2bd0b885c7d85e433010e3cdf2` | 2026-11-03 15:11 | `temp/official-gpu-audit-20261107/NativeMobileDisplay` |
| UniXNU | `b6de3eb11f0b0118dfc14fad6eefc884a3b69737` | 2026-11-07 14:00 | `temp/official-gpu-audit-20261107/UniXNU` |

最新 UniXNU 的三个 GPU/Metal/display gitlink 与上表对应仓库 HEAD 一致。sheng 的 `feeds.toml` 仍选择 SM8550 的 `a9f45dc60c035084b95463781538380f4c3606c9`，所以 SM8550 仓库最新 HEAD 与该设备选择的版本不能混为一谈。

以下将快照根目录 `temp/official-gpu-audit-20261107/` 简写为 `AUDIT/`。实际项目根为 `/Users/silenzio/Desktop/development/ios/worktrees/ios16-picasso`；旧构建根为 `/Users/silenzio/Desktop/development/ios/UniXNU`。

## 2. 必须修正的旧判断：sysmem 不是已确立的主因

官方 `AUDIT/NativeMetal/NativeAdrenoMetalPlugin.mm:216–241`：

- 默认关闭 concurrent binning：`nocb`。其记录的原因是 BV/BR 相互等待，sysmem 下也曾触发。
- BGRA8 framebuffer 默认 `sysmem,nocb`，其他 framebuffer 默认 `nocb`，由 Turnip 选择 render mode。
- GMEM load/store 色序修正后的官方 A/B：GMEM command-buffer GPU 时间均值 17.8 ms、p95 56.1 ms；sysmem 为 17.1 ms、p95 52.1 ms。GMEM 仍有个别主屏帧红蓝交换。
- 支持 `/private/var/ngpu/tu_debug` 和 `sheng-tu-debug=` 覆盖默认值。

这不证明 A620 上 sysmem 最优，但足以否定“用了 sysmem 就一定损失了大部分性能”。`nocb` 关闭 concurrent binning，与禁止所有硬件 binning 的 `nobin` 不同。

Picasso 插件两处 `setenv("TU_DEBUG", "sysmem", 1)` 还会强制覆盖外部设置。应将其变为可控实验参数，但不能先承诺打开 GMEM 就能接近 GL。过去 `CP_SET_MARKER RM6_ENDVIS` 的停顿要作为 A620 的正确性问题单独验证，不能直接等同于官方 A740 的 BV/BR 停顿。

## 3. 高优先级差异：旧后端提交前等待 GPU 完成

旧实际构建源：

`/Users/silenzio/Desktop/development/ios/UniXNU/.cache/mesa-work/src/freedreno/vulkan/tu_knl_darwin.cc:887–900`

每个提交依赖都调用 `darwin_sync_wait_submitting(..., UINT64_MAX)`。该函数最终在 `DARWIN_SYNC_FENCE` 状态调用 `dw_wait_fence_locked_free`（同文件 751–755），等待依赖完成，之后才把后续工作交给内核。

最新官方：

`AUDIT/UniXNU/patches/mesa/turnip-darwin-kmd.patch:1597–1615`

对已解析为 ring fence 的依赖不做 CPU 完成等待；仅对尚未提交的依赖等待 producer 提交。其前提是同一个内核 FIFO 保证顺序，且每个 job prologue 负责必要的 GPU cache flush/invalidate 和 idle。

这是可确认的实现差异。它可能把本应连续排队的 GPU 工作拆成“完成—唤醒 CPU—再提交”，增加队列空隙；但实际影响取决于 Picasso 提交的依赖数量和等待时间。

优先考虑有针对性地移植这一变化，而非更换整个 A620 内核驱动。移植前必须核对 FIFO、提交与 signal 发布顺序、prologue 和 sync 类型；跨 ring/外部依赖不能凭这一结论直接省略。

## 4. 高优先级差异：旧 runtime 的 QoS 在 iOS 上没有生效

旧源：

`/Users/silenzio/Desktop/development/ios/UniXNU/.cache/gpu-reference/metal2vulkan/crates/metal2vulkan-runtime/src/exit_guard.rs:767–794`

QoS 实现受 `target_os="macos"` 限制，在 iOS 上对应函数为空。

官方补丁：

`AUDIT/NativeMetal/bridge/patches/0023-quality-of-service-on-ios.patch`

把 iOS 纳入适用平台，让 completion/scheduler/handler 线程使用 user-interactive QoS，编译线程至少使用 user-initiated。官方构建脚本 `AUDIT/UniXNU/scripts/build-adreno-metal-bridge.py:62–64` 记录：此前 iPad 线程处于 default QoS，唤醒最晚延迟到约 50 ms。

这是官方设备上的观察，不能直接算成 Picasso 能节省的时间。但它解释了一个必须测量的路径：GPU 已完成，runtime/合成器却还没收到可继续工作的通知。回调延迟不能当作纯 GPU 时间。

## 5. 每帧内存成本：原位写、复用、去掉不需要的重放记录

官方 `AUDIT/NativeMetal/bridge/NativeMetalObjects.rs:248–275`：

- `HostPageTexturePolicy::InPlaceWrites`：尽量让 IOSurface 和带行间距的 host-page texture 直接映射原有字节，避免每个 pass 复制进出 shadow image。
- `device.refuse_rebinds()`：前端没有 rebind/detach 操作，因此省去为这些操作保留的 encoder 重放记录和逐命令 buffer 持有。
- 为 shadow texture 记录原因，便于确认哪些资源仍走拷贝路径。

配套补丁包括 `0014`、`0015`、`0020` 的原位写，以及 `0021`、`0027`、`0030` 的图像 backing 复用与 room worker。官方记录了大型图像反复分配、wire 和 shadow merge 的成本；这些数字属于 A740/iPadOS 场景，不是 Picasso 的实测值。

旧 Picasso runtime 已有 padded-row `AliasWrites` 枚举和实现，但旧 bridge 没有选择该策略；仅有补丁不能证明运行时已原位写。后续独立 `alias` 版本增加显式开关和实际启用计数，再统计 shadow texture、计划拷贝次数和拷回 texel 数。计数不是实际硬件带宽，也不证明所有表面都可安全使用 padding。

原位写与 GMEM 正确性有关：`AUDIT/UniXNU/patches/mesa/turnip-render-mode-for-attachment-memory.patch:26–41` 让不满足整 tile-block 大小的线性导入图像，只在实际 texel 范围内 load/store，避免越过 owner 的行边界。不能只复制 runtime 的 policy 设置而遗漏 Turnip 前提。

另一个容易误判的点：新版有 sysmem 下禁用 lazy BO 的修复，但旧 Picasso 后端已经 `device->has_lazy_bos=false`（旧 `tu_knl_darwin.cc:1105`）。不能把官方某次 lazy attachment 分配停顿直接归到当前 Picasso。

## 6. MSAA：明确的策略差异，尚未证实是当前负担

官方 `AUDIT/NativeMetal/NativeBridgeMetalFrontend.mm:1121–1141` 和 `:3516` 默认把纹理与 pipeline 样本数压到 1；`NATIVE_METAL_SINGLE_SAMPLE=0` 可保留请求的样本数。resolve 路径也有配套处理（同文件 2990–3055）。

旧 Picasso 前端 `temp/gpu-ios16/src/NativeMetal/NativeBridgeMetalFrontend.mm:213`、`:1408` 保留 `sampleCount` 和 `rasterSampleCount`。

这是官方主动减少渲染工作量的策略，涉及画质和正确性取舍。尚无当前 Picasso 每帧实际 samples>1 的统计，不能声称它已知承担了 4×MSAA，也不能承诺单采样必有明显收益。

## 7. 缓存：确有构建缺口，但要区分冷启动与稳态

旧构建脚本 `/Users/silenzio/Desktop/development/ios/UniXNU/scripts/build-turnip-darwin.py:44` 指定 `-Dshader-cache=disabled`。实际 Meson 配置 `/Users/silenzio/Desktop/development/ios/UniXNU/build/mesa-tu-ios/meson-info/intro-buildoptions.json` 同样是 disabled；同时配置为 release、optimization=3、b_ndebug=true。

因此旧交接中“Mesa IR3 disk cache 已编入”的说法不受当前构建配置支持。`MESA_SHADER_CACHE_DIR` 或 `shader-cache-default=true` 不能启用一个编译时关闭的功能。m2v 自身的缓存命中也不等于 Turnip IR3 缓存已启用。

官方 `AUDIT/UniXNU/scripts/build-turnip-darwin.py:44` 启用 shader cache，并在 99 行起以编译器源码生成稳定 pipelineCacheUUID，避免仅因 dylib 重建时间变化就使缓存失效。

启用缓存值得做，主要帮助首次启动、进入新界面和新 pipeline。它不能单独解释所有 pipeline 已预热后的持续低 FPS。

## 8. 内核优化：硬件验证后再迁移

官方 `AUDIT/UniXNU-sheng/package/GpuPowerProbe.cpp:1132–1141` 对 A740 的 CPU→GPU、GPU→CPU cache coherence 做双向验证，通过才启用 coherent fast path，省去每次提交的大范围 clean/invalidate。官方记录的约 12 ms 是其旧 A740 路径的代价。

Picasso 共享 `NativeAdrenoVm.cpp` 已有 coherentMapping、importedUntouched 和 publish/acquire 跳过逻辑；缺口不能简单描述为“没有实现 cache fast path”。A620 的硬件能力和板级映射还需单独验证，不能直接把 coherent 标志置 1。

官方还实现 IRQ 唤醒 fence waiter、双 ring 优先级/preemption，以及 GMU keepalive、AHB-fenced write 重试等。它们对交互延迟有意义，但比用户态 QoS/FIFO 调整更依赖硬件。

Picasso `Adreno620Cp.cpp` 发布 clock 的 `idle=nullptr`；IRQ 屏蔽受 `sheng-gpu-mask-irqs=1` 控制，不能说源码无条件默认屏蔽。共享 `NativeAdrenoPublish.cpp:768–825` 已有锁外 `IOSleep(1)` 等待，不能再把它描述为全程忙轮询。应先测 polling/唤醒开销，再决定板级 IRQ 工作优先级。

## 9. 最新实验不等于应该打开

`sheng-metal-flow=1` 启用 lowering worker、commit submission 和 pipeline warm pass，但最新官方默认关闭。

`AUDIT/UniXNU-sheng/porting.toml:279` 的官方对照记录：

- off：平均 72.1、68.2 FPS；低值 41.5、35.2。
- on：平均 67.4、73.2 FPS；低值 30.5、32.3。
- 另一次 on 启动未到桌面：约 81 s 时 backboardd 停在 4 commits，warm pass 1271 records；无 panic、无栈，原因未定。
- 这些 on 实验的 warm pass 未增加 driver data。

因此不推荐把该开关作为默认性能修复。它与 QoS 修复、原位写等可以分别评估。

## 10. 构建来源必须先锁定

`temp/gpu-ios16/scripts/build-ios16.py:16–29` 硬编码旧构建根，使用：

- 本 worktree 的前端源；
- `/Users/silenzio/Desktop/development/ios/UniXNU/build/native-metal-bridge/ios/libnative_metal_bridge.a`；
- `/Users/silenzio/Desktop/development/ios/UniXNU/build/mesa-tu-ios/src/freedreno/vulkan/libvulkan_freedreno.dylib`。

修改前端、设置环境变量、重新打 addon，不代表 Rust runtime 和 Turnip 已经更新。下次实验必须记录实际装包三者的版本/哈希，并显式重建相应依赖。当前配置与源码证据不替代实机加载产物的身份核对。

## 11. 建议执行顺序与判据

1. 在当前内核上建立独立 m2v 基线，记录真实显示帧、CPU、GPU 时间和装包身份，确认 DPU direct scanout。保留 gpu72。
2. 单独移植 iOS QoS 修复，观察 fence 完成到 runtime callback/后续提交的延迟是否下降。
3. 核对同 FIFO 前提后，单独移植提交依赖处理，记录 sync wait、submit call、ring space wait 和 GPU 队列空隙。
4. 统计 shadow copy、分配字节和实际 MSAA 样本数。先选择证据最明显的一项；原位写、内存复用需要成套 runtime/Turnip 兼容性验证。
5. 重建并启用 Turnip cache，分开比较冷启动、新 pipeline 和预热后的连续动画。
6. 若 cache maintenance 或 GPU pass 仍占主导，再推进 A620 coherence、IRQ、GMEM/binning；保留每项独立开关。

测量链应能区分：Metal encode/commit → runtime 录制与调度 → Vulkan submit 等待 → 内核接收/执行 → fence 完成 → callback → DPU latch。没有 GPU timestamp 时，提交到 fence 的跨度仍含排队，不能当成单独 GPU 执行时间。

旧数据使用时还要注意：

- command-buffer 提交数不等于显示 FPS；
- completion callback latency 包含排队、执行和通知；
- `PICASSO_DPU_FRAME` 虽每 30 flips 打印，`period_us` 是最近一次 flip 间隔，不是这 30 帧的平均值；应以有时标的 flip 计数差求区间吞吐，并额外统计逐帧间隔；
- viewport/scissor 面积统计不等于实际 fragment 或精确 overdraw；
- 不同工作负载的 GL/m2v cache-maintenance 数字不能直接相减作为收益预测。

通过标准应是相同场景下显示帧吞吐与长帧改善、画面正确、稳定性不退步，并用分段时间解释收益。GMEM 是否开启本身不是性能完成标准。
