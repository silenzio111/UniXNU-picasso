# Picasso m2v 的独立构建与验证

`scripts/build-picasso-m2v.py` 将现有 iOS16 前端、已应用补丁的 Mesa 和 metal2vulkan 源码复制到专属输出目录，再构建 bridge、Turnip、插件、信任包和 addon。原始 `temp/gpu-ios16`、旧 UniXNU 库和 `out/gpu72` 均作为只读输入。

本轮作为本地实验性优化保存，不推送远端，也未替换默认 GL 路线。YCbCr 优化已通过逐像素主机测试与当前设备的自动滑动验证，但复杂多 pass 场景仍有长帧，尚未达到稳定 60 fps。

## 构建

```sh
python3 scripts/build-picasso-m2v.py \
  --core-root /Users/silenzio/Desktop/development/ios/UniXNU
```

默认输出在 `out/m2v-optimized/`，核心产物：

- `core/build/native-metal-bridge/ios/libnative_metal_bridge.a`
- `core/build/mesa-tu-ios/src/freedreno/vulkan/libvulkan_freedreno.dylib`
- `ios16/NativeAdrenoMetal.bundle/`
- `ios16/gpu-trust.bundle`
- `ios16/ngpu-addon-ios16.bin`
- `inputs.json`、`artifacts.json`：输入源码、补丁、库和实际装包产物的哈希。

`--component prepare|bridge|turnip|bundle|all` 支持分步执行。`--target host` 构建主机依赖，用于下面的控制流测试。输入变化后应选择新的 `--output out/<name>`；脚本拒绝混用不同输入的输出目录。builder 中的补丁应用、pin 校验和真实依赖构建不能用单独重打 addon 代替。

| `--variant` | 差异 |
| --- | --- |
| `baseline` | 原始前端和依赖的独立重建 |
| `qos` | 只增加 iOS runtime QoS 补丁 |
| `fifo` | 只改变同 FIFO 的提交依赖等待 |
| `optimized` | QoS、FIFO、Turnip disk cache、稳定 pipeline UUID、插件日志与 render-mode 配置 |
| `diagnostic` | optimized，加 GPU timestamp 时长、实际 MSAA 样本数及逐 buffer 的 `E gpu=` 诊断 |
| `alias` | diagnostic，加 shadow-copy 计数和 `m2v-alias=1` 控制的 sysmem AliasWrites，用同一 bundle 做开/关对照 |
| `ordered` | alias 的诊断能力，加 `ordered-fetch-only.patch`：仅真正读取 input attachment 的 pipeline 请求 rasterization-order attachment access |
| `profile` | ordered，加 Turnip 实际 render-mode、sysmem 原因及 ordered/texture-feedback draw 计数；用于定位，不作为性能发布版本 |
| `ranges` | profile，加已完成工作的 GPU 分段时间：command buffer、render pass、draw IB、copy、binning、GMEM load/store；用于定位 |

所有版本均保留请求的 MSAA，不改变 A620 cache coherence 或 GMEM 默认值。`alias` 是单独的实验版本：旧 runtime 虽然已有 AliasWrites 枚举和实现，但原 bridge 未选择该策略；不能把“补丁存在”当作“已在运行”。该策略允许 driver 写回行间 padding，只适用于 padding 不保存其他对象的 compositor surface；当前补丁要求 `m2v-alias=1` 且 `TU_DEBUG` 含有 `sysmem`，GMEM 下保持原策略。`H` 行显示实际启用状态、shadow texture 个数、计划拷贝次数和拷回 texel 数。

诊断版本可以复用已验证的 bridge：

```sh
python3 scripts/build-picasso-m2v.py \
  --core-root /Users/silenzio/Desktop/development/ios/UniXNU \
  --variant diagnostic --output out/m2v-trace \
  --reuse-bridge-from out/m2v-optimized
```

脚本先应用 runtime 补丁并生成 manifest，再核对 runtime 实际源码差异、bridge 文件、构建器和 archive 哈希，记录 `bridge-reuse.json`。`alias` 修改了 bridge，不能复用 optimized archive。输入清单包含 builder 和全部补丁的哈希；修改它们后使用新的输出目录，保留旧实验的 provenance。

`profile` 可复用 `ordered` 的 bridge；示例：`--variant profile --output out/m2v-profile02 --reuse-bridge-from out/m2v-ordered03`。`TU` 行累计 sysmem、GMEM pass 和 sysmem 的 debug/texture-feedback/barrier/other 原因；`TD` 行累计录制 draw、要求 sysmem 顺序访问的 draw 和禁止 GMEM 的 texture-feedback draw。它们是当前进程内录制路径的计数，不代表已完成帧、显示帧或硬件片段数。`TU probe unavailable` 表示没有拿到接口，不能用零计数推断模式。GMEM debug 请求会被 mandatory gate 覆盖，必须用实际计数确认。

`--ycbcr-fast` 可与 `ordered`、`profile`、`ranges` 组合，给内部 YCbCr conversion kernel 应用精确的常数除数补丁，独立记录为输入配置。例如 `--variant ranges --ycbcr-fast --output out/m2v-yuv01`。它改变 runtime，必须重建 bridge；不能复用未带补丁的 `ordered` archive。该开关不改变应用请求的像素格式、chroma filter、矩阵或舍入方式。

实测表明常数除法版没有降低 A620 的转换耗时。`--ycbcr-specialize` 是后续有效的方案，同样适用于 `ordered|profile|ranges`，与 `--ycbcr-fast` 互斥。owned-kernel key 包含 codes、range、matrix 和 chroma 行是否四字节对齐，不包含宽高、地址或行距本身。生成器常量化不可变的格式与色彩事实；对齐的 unpacked 8/10-bit chroma 成对读 Cb/Cr，其他布局保持通用读取。尺寸、offset、pitch 仍从 shape 读取，每次使用仍上传并转换源字节。

例如 `--variant ranges --ycbcr-specialize --output out/m2v-yuv-pair01`。后续关闭 Mesa 分段 tracing 使用 `--variant ordered --ycbcr-specialize`，并可在 exact-source 校验后 `--reuse-bridge-from out/m2v-yuv-pair01`。`ordered` 仍保留每个 Metal buffer 的 GPU timestamp 与 callback 诊断，可用于同版本对照；没有 `TP/TC` 的分段 trace 包。

该方案替换已有 `0007` 的完整 canonical source patch，并增加独立的编译层/owned-cache patch；构建器先将输入快照中的旧 0007 替换为合并版本，然后让原校验器核对完整源码。没有禁用重叠补丁、runtime pin 或 source identity 检查。更换补丁后必须选择新的输出目录。

`ranges` 同样可复用 `ordered` 的 bridge。`TP` 行为 Mesa trace worker 在 fence 完成后处理的累计次数/微秒数：`cb`=Vulkan command buffer，`rp`=render pass，`sy`/`gm`=sysmem/GMEM draw IB，`cp`=copy/blit，`bin`=binning，`ld`/`st`=GMEM load/store，`cl`=clear，`co`=compute（含 indirect），`rs`=resolve。父子范围包含彼此，不能相加成帧时间；用相邻采样的增量分析。每个 GMEM tile 都可能执行一次 draw/load/store 范围，次数不等于 render pass 数。计时包会引入开销，最终性能结论仍需关闭 tracing 的同场景复测。Turnip 默认把 start/end tracepoint 声明为 marker；分段版本显式标注 begin/end range，否则接口存在但所有分段计数始终为零。

`ranges06` 起的 `TC slow=` 通过 Mesa 自带的 tracepoint printer 保存本进程最慢的一次已完成 direct compute（至少 1 ms）的描述，包含 local size、group count 和 `cs_sha1`。该字段沿用生成器名称，当前实际内容是 IR3 机器码的 BLAKE3。描述每 80 字符拆行以适应 CDC 表宽。它只保留最慢样本，不能代表完整 dispatch 分布，也不自动给出 runtime kernel 的语义名称。

## 改动的约束

`patches/m2v/ios-qos.patch` 将原有 macOS QoS 实现扩展到 iOS。完成处理线程使用 user-interactive，编译线程至少 user-initiated。

`patches/m2v/a620-fifo-submit.patch` 对已提交的依赖省去 CPU fence 完成等待；尚未提交的 producer 仍通过 condition variable 等待。该补丁只针对已核对的单 FIFO 路径：A620 内核在 job 末尾发出 `CACHE_FLUSH_TS`，Turnip primary command buffer 开头发出 cache invalidate/WFI、末尾 clean CCU。它不依赖 A740 的 framed prologue，不能直接推广到没有等价保证的多 ring 或外部同步路径。CPU fence wait 的完成语义保持不变。

优化版保持 `TU_DEBUG=sysmem` 默认值，允许 `m2v-tu=<flags>` 覆盖；例如 `m2v-tu=nocb` 仅用于受控 GMEM/binning 实验。pipeline creation journal 默认关闭，`m2vdiag=1` 开启。关闭该 journal 后，旧 telemetry 的 `V vkpipe` 计数依赖 creation log，不能将计数为零解释为没有创建 pipeline。

Turnip shader cache 在优化版编译时启用，pipeline UUID 由源码与构建配置生成，不再依赖安装文件时间。QoS 补丁会改变旧 bridge 构建器的 runtime identity，首次使用新镜像可能重新编译 runtime 缓存；冷启动与预热后的动画应分别测量。

## 主机验证

```sh
python3 scripts/build-picasso-m2v.py \
  --core-root /Users/silenzio/Desktop/development/ios/UniXNU \
  --component turnip --target host
python3 scripts/check-picasso-m2v-host.py \
  --core-root /Users/silenzio/Desktop/development/ios/UniXNU
```

测试将软件 GPU completion 保持在未完成状态，提交 producer 和依赖它的 consumer，检查：

1. consumer 在 completion 仍被保持时进入内核 FIFO；
2. CPU fence 查询仍返回 `VK_TIMEOUT`；
3. 释放 completion 后 fence 正常完成。

软件 KMD fixture 来自指定旧 core 的 host fixture，不是 Picasso 的实际硬件。它证明 Vulkan 后端的同步行为，不执行 shader，也不验证 A620 cache packet 的硬件效果。

## 独立启动镜像

沿用当前内核、原 Data seed 和 DPU 设置：

```sh
GRID=0 WF_DROP_LOGO_HOLD=1 \
DATA_RAMDISK=out/picasso/payload/data-skip-setup-c2a722e5fbe0-8f9c624a.dbr \
WF_ADDON=out/m2v-optimized/ios16/ngpu-addon-ios16.bin \
OWNER_TRUST=out/m2v-optimized/ios16/gpu-trust.bundle \
UNIQUE_CHIP_ID=41a551c0dec0de01 \
scripts/build-wf-payload.sh m2v-opt02 \
  out/m2v-optimized/ios16/ngpu-addon-ios16.bin \
  sheng-dpu-scanout=2 sheng-gpu-perf-index=4 \
  sheng-brightness=1023 offline-hid-swipe=8
```

亮度参数仅用于沿用已有实验条件，不作为板级默认值变更。镜像通过 `fastboot boot` 启动，不刷写；`gpu72` 是现有 GL 回滚镜像。

受控自动手势实验设置 `WF_TOUCH_STAGE=0`，避免物理触摸提前终止自动输入；正常交互镜像省略此变量，默认仍为 4。`WF_TOUCH_STAGE` 只选择现有触摸初始化阶段，不改变默认值。不要将关闭物理触摸的实验镜像当作日常版本。

## 采样

先运行保持 CDC 打开的 capture：

```sh
python3 scripts/capture-picasso-usb-console.py --reconnect \
  --output temp/runs/m2v-session.log --no-stdout
```

另一个终端采样：

```sh
python3 scripts/sample-picasso-m2v.py \
  --capture-log temp/runs/m2v-session.log \
  --output temp/runs/m2v-samples.jsonl --duration 180
```

采样器每隔四秒发送一个 `gpu-table`，每八次改采 `ps`，记录主机时间和 capture 文件偏移。不要一次写入多条 CDC 命令，设备的命令处理可能合并或丢弃它们。

`K` 行保留 Metal commit 的设备时间和 commit-to-callback 延迟，不能将它当作纯 GPU 执行时间或显示 FPS。diagnostic/alias 的 `E` 行带对应 commit 的 `gpu=` 时长；`GT` 是累计 GPU 时长和 MSAA 统计。runtime 无校准 host clock 时仍用 GPU timestamp 差值计算时长，但若日志报告 host-derived fallback，则不能将其当作 GPU timestamp。

`DPU_FRAME period_us` 是最近一次 flip 间隔；显示吞吐应结合 flip 计数和时间窗口判断。自动手势的计划执行时间由 `PICASSO_HID plan armed` 加默认 125 秒确定，后续间隔约 60 秒；物理输入会停止自动手势。`--after-first-gesture` 只按计划时间过滤，不证明手势实际执行，必须同时检查 `completed_auto_swipes` 和停止原因。

分析器以最后一个 `Darwin Kernel Version` banner 分隔 boot。USB 断开时末尾 `reset begin` 可能丢失，不应以它作为唯一边界。逐 workload 的 draws/passes 相同仍不能证明具体像素、shader、纹理和交互状态完全相同。

`exact_workloads` 另外按 passes、draws、viewport kpx、scissor kpx、binds 和 switches 分组，方便只比较相同计数的样本；这仍不是逐像素一致性的证明。没有 kernel banner 且 capture 结束在 reboot 命令时，分析器保留 reboot 之前的完成 boot，不将末尾 reset 行当作空的新 boot。

## 外接盘存储

2026-11-07 的 YCbCr 实验目录已迁至 `/Volumes/ios-archive/moved-20261107/picasso-m2v-ycbcr-2116/`，原 `out/`、`temp/` 路径保留绝对符号链接。`ios-archive` 是 `/Volumes/SanDisk/ios-archive.sparsebundle` 中已挂载的 APFS 卷；使用构建、主机测试和后续启动镜像前须保持该卷挂载。迁移记录在该目录的 `migration.jsonl`，逐文件 SHA-256、类型、链接目标和权限核对后才切换原路径。未删除实验结果或失败日志。
