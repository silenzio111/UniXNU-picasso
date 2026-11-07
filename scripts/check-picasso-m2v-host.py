#!/usr/bin/env python3
"""Check the isolated Turnip FIFO optimization against an existing software KMD.

The software peer is built from --core-root's host fixture and ABI. It proves
semaphore/fence behavior only; it does not validate A620 packets or pixels.
"""
import argparse
import os
from pathlib import Path
import subprocess

ROOT = Path(__file__).resolve().parents[1]


def run(command, **kwargs):
    return subprocess.run([str(c) for c in command], check=True, **kwargs)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--core-root", required=True, type=Path)
    parser.add_argument("--build-root", type=Path, default=ROOT / "out/m2v-optimized")
    args = parser.parse_args()
    core = args.core_root.resolve()
    build = args.build_root.resolve()
    library = build / "core/build/mesa-tu/src/freedreno/vulkan/libvulkan_freedreno.dylib"
    if not library.exists():
        parser.error("Build the variant's Turnip with --target host first")
    out = build / "fifo-host-test"
    out.mkdir(exist_ok=True)
    kit = core / "drivers/NativeAdreno"
    sim = kit / "tests/hostsim"
    smmu = core / "kits/ArmSmmu4K"
    includes = out / "include"
    for name in ["IOKit/IOTypes.h", "IOKit/IOReturn.h", "IOKit/IOBufferMemoryDescriptor.h",
                 "IOKit/IOLib.h", "kern/task.h"]:
        p = includes / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text('#include "XnuMemoryFixture.h"\n')
    objects = []
    for name in ["ArmSmmu4KContext", "ArmSmmu4KProgram", "ArmSmmu4KLive", "ArmSmmu4KStreams", "ArmSmmu4KMmio"]:
        obj = out / (name + ".o")
        run(["xcrun", "clang", "-std=c11", "-O1", "-fPIC", "-c", smmu / (name + ".c"), "-o", obj])
        objects.append(obj)
    pm4 = core / "kits/AdrenoPM4"
    obj = out / "AdrenoPM4.o"
    run(["xcrun", "clang", "-std=c11", "-O1", "-fPIC", "-c", pm4 / "AdrenoPM4.c", "-o", obj])
    objects.append(obj)
    for name in ["NativeAdrenoMemory", "NativeAdrenoSmmuMemory", "NativeAdrenoVm", "NativeAdrenoRing",
                 "NativeAdrenoSubmit", "NativeAdrenoUserClient", "NativeAdrenoTimer",
                 "NativeAdrenoSmmuContext", "NativeAdrenoGpuContext", "host_gpu_service"]:
        obj = out / (name + ".o")
        source = sim / (name + ".cpp") if name == "host_gpu_service" else kit / (name + ".cpp")
        run(["xcrun", "clang++", "-std=c++23", "-O1", "-fPIC",
             "-I", includes, "-I", sim.parent, "-I", kit, "-I", smmu, "-I", pm4, "-c", source, "-o", obj])
        objects.append(obj)
    obj = out / "host_iokit_shim.o"
    run(["xcrun", "clang++", "-std=c++17", "-O1", "-fPIC", "-c", sim / "host_iokit_shim.cpp", "-o", obj])
    objects.append(obj)
    shim = out / "libhostiokit.dylib"
    run(["xcrun", "clang++", "-dynamiclib", "-o", shim, *objects,
         "-framework", "IOKit", "-framework", "CoreFoundation"])
    test = out / "fifo-submit"
    run(["xcrun", "clang++", "-std=c++20", "-O2", "-Wall", "-Wextra", "-Werror",
         "-Wno-missing-field-initializers", "-I", core / ".cache/mesa-work/include",
         ROOT / "scripts/tests/m2v-fifo-submit.cpp", "-o", test])
    result = run([test, library], env=dict(os.environ, DYLD_INSERT_LIBRARIES=str(shim)),
                 capture_output=True, text=True, timeout=10)
    (out / "result.log").write_text(result.stdout + result.stderr)
    print(result.stdout, end="")
    print(result.stderr, end="")


if __name__ == "__main__":
    main()
