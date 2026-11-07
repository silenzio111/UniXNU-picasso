# Picasso m2v YCbCr 优化交接

日期：2026-11-07，Asia/Shanghai。详细测量见 [实测记录](m2v-results-20261107.md)，独立构建见 [构建说明](picasso-m2v-build.md)，官方源码核对见 [审计](m2v-official-audit-20261107.md)。

## 当前结论

- sysmem/binning 不是当前约 45 ms GPU 工作的主因。原版 GMEM 已实际启用，compute 占约 34 ms。
- 机器码 hash 精确定位该 compute 为内部 YCbCr 转 RGBA。它不出现在应用可见的 Metal dispatch 计数里；`cs0` 不代表没有内部 compute。
- 字面量除法版指令减少，但实机仍约 34 ms，作为失败对照保留。
- 按 codes/range/matrix 生成 shader，再对四字节对齐的 unpacked chroma 合并读取 Cb/Cr，compute 降到约 11.3 ms。色彩、滤波、舍入、尺寸、MSAA 与同步未降低或跳过。
- 无分段 tracing 的最终窗口有 671 个完成 GPU 样本：GPU 中位数 20.574 ms、p95 20.960 ms；callback 中位数 28.647 ms、p95 29.414 ms。原版 440 个样本的 GPU 中位数为 43.127 ms。匹配常见 workload 后为 43.115 → 20.551 ms，减少 52.334%。复杂多 pass UI 仍有长帧，尚不能称为稳定 60 fps；此轮作为实验性优化保留。

## 设备和当前镜像

- fastboot serial：`52cc791d`。CDC：`/dev/cu.usbmodemPICASSO011`。
- 最终镜像：`out/m2v-yf01/picasso/boot/m2v-yf01.img`。只通过 `fastboot boot` 启动，无刷写。
- bundle：`out/m2v-yuv-final01/ios16/`；`--variant ordered --ycbcr-specialize`，无 TP/TC tracing。
- DPU mode 2、GPU perf index 4、`m2v-tu=gmem,nocb`、默认触摸 stage 4。
- 测量用 8 次自动滑动已全部完成，没有 automatic-input-stop；计划已跑完。默认物理触摸 stage 4 已恢复并核对打包参数，未人工验证物理触摸。
- 最终观察到 DPU 至少 5280 flips，mapfails/fallbacks/latch_timeouts 均为零，无 panic。
- 当前 capture：`temp/runs/m2v-yf01.log`；raw reader 为 `temp/capture-picasso-no-control.py`，不配置 termios/DTR。
- 采样时间与原始 offset：`temp/runs/m2v-yf01-samples01.jsonl`、`samples02.jsonl`。分析：`out/m2v-yuv-final01/yf01-results.json`。
- GL 回归镜像 `out/m2v-gl-regress01/picasso/boot/m2v-gl-regress01.img` 正常显示，DPU 2640 flips 时 mapfails/fallbacks/latch_timeouts 均为零，无 panic。保留原 `out/gpu72`。

## 修改和验证

- `patches/m2v/ycbcr-specialized-kernel.patch`：编译层常量化、对齐 chroma 成对读、owned-kernel key、generic/specialized 的逐像素测试。
- `patches/m2v/ycbcr-specialized-surfaces.patch`：原 0007 的完整合并替代 patch，保留 `_RB4`，增加 runtime key 参数。
- `scripts/build-picasso-m2v.py`：独立源快照、严格 pin/canonical diff、`--ycbcr-specialize`、实际 artifact/source 哈希。没有放松 provenance 检查。
- 17 项 YCbCr 测试全部通过：`temp/runs/m2v-yuv-pair-tests01.log`。包括 unpacked/packed、8/10-bit、所有 subsampling、range/matrix、sRGB、全部 luma code 和 Metal probe goldens。
- 分析器 9 项测试通过；增加 exact-workload 分组及 capture 尾部 reboot 的覆盖。
- `scripts/build-wf-payload.py` 只增加实验性的 `WF_TOUCH_STAGE` 参数，默认仍为 4。共享 GPU/DPU/GL 驱动源码未改。

## 产物和外接盘

全部本轮大构建/测试目录及启动镜像在 `/Volumes/ios-archive/moved-20261107/picasso-m2v-ycbcr-2116/`，本地原路径为符号链接。15 个目录约 29.03 GiB，逐文件 SHA-256、类型、链接目标和权限校验后切换，未清理实验或失败产物。记录：该目录 `migration.jsonl`。

APFS 卷来自 `/Volumes/SanDisk/ios-archive.sparsebundle`。保持 `ios-archive` 挂载；共享 Git objects 的绝对路径通过原链接继续解析。后续 source/builder/patch 变化需用新的 output，保留已有输入 manifest。

## 后续优先级

1. 最终完整样本与 matched workloads 已核对，结果在 `yf01-results.json`、`control-final-matched.json`；继续保留复杂 16/17-pass 长帧，勿把 shader 加速等同于显示 FPS。对照为触摸 stage 0，最终版为 stage 4，并非所有条件完全相同。
2. 剩余包含式范围约 9 ms copy/blit、11 ms conversion；优先拆解 shadow/上传/回写的具体成本。不要绕过 IOSurface CPU 可无通知写入的约束来缓存纹理内容。
3. callback 比 GPU span 多约 7–8 ms，还需进一步拆 CPU 录制、调度与通知。
4. alias 原位写此前只改善约 3 ms，仍为 opt-in；未经 owner/padding 正确性验证不能默认开启。
5. 如再次测试，先切换 reader 到新日志，再发 reboot 命令，避免 boot 前缀分散到前一个文件。无 termios 的 reader 可稳定跨断连；不使用会抢读的 CDC 发送脚本。
