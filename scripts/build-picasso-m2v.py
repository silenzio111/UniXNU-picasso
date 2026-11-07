#!/usr/bin/env python3
"""Build isolated Picasso m2v variants from the existing qualified iOS16 sources.

Original core sources, libraries and gpu72 are read-only inputs. Each variant
gets private runtime/Mesa checkouts, build directories, bundle, trust and addon.
The manifest records the actual source deltas and installed artifact identities.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]


def run(*command, **kwargs):
    return subprocess.run([str(c) for c in command], check=True, **kwargs)


def read(*command):
    return subprocess.check_output([str(c) for c in command], text=True).strip()


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def bridge_sources(path):
    return {str(p.relative_to(path)): sha(p) for p in sorted(path.rglob("*"))
            if p.is_file() and p.suffix in (".rs", ".h")}


def replace_once(text, before, after):
    if text.count(before) != 1:
        raise ValueError("Expected exactly one build-script anchor: " + before[:100])
    return text.replace(before, after)


def source_identity(source):
    delta = subprocess.check_output(["git", "-C", source, "diff", "HEAD", "--binary"])
    extras = read("git", "-C", source, "ls-files", "--others", "--exclude-standard").splitlines()
    return dict(revision=read("git", "-C", source, "rev-parse", "HEAD"),
                diff_sha256=hashlib.sha256(delta).hexdigest(),
                extras={name: sha(source / name) for name in extras})


def snapshot(source, destination):
    revision = read("git", "-C", source, "rev-parse", "HEAD")
    run("git", "clone", "-q", "--shared", "--no-checkout", source, destination)
    sparse = Path(read("git", "-C", source, "rev-parse", "--git-path", "info/sparse-checkout"))
    if not sparse.is_absolute():
        sparse = source / sparse
    if sparse.exists():
        target = destination / ".git/info/sparse-checkout"
        shutil.copyfile(sparse, target)
        run("git", "-C", destination, "config", "core.sparseCheckout", "true")
        cone = subprocess.run(["git", "-C", str(source), "config", "--get", "core.sparseCheckoutCone"],
                              capture_output=True, text=True)
        if cone.returncode == 0:
            run("git", "-C", destination, "config", "core.sparseCheckoutCone", cone.stdout.strip())
    run("git", "-C", destination, "checkout", "-q", "-b", "picasso-m2v", revision)
    delta = subprocess.check_output(["git", "-C", source, "diff", "HEAD", "--binary"])
    if delta:
        run("git", "-C", destination, "apply", "--binary", "-", input=delta)
    for name in read("git", "-C", source, "ls-files", "--others", "--exclude-standard").splitlines():
        target = destination / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source / name, target)


def patch(source, path):
    run("git", "apply", "--unsafe-paths", "--directory=" + str(source), path, cwd="/")


def prepare(core, ios16, output, variant, ycbcr_fast=False, ycbcr_specialize=False):
    manifest = output / "inputs.json"
    inputs = dict(
        variant=variant,
        ycbcr_constant_divisors=ycbcr_fast,
        ycbcr_specialization=ycbcr_specialize,
        builder_sha256=sha(Path(__file__)),
        mesa=source_identity(core / ".cache/mesa-work"),
        runtime=source_identity(core / ".cache/gpu-reference/metal2vulkan"),
        patches={p.name: sha(p) for p in sorted((ROOT / "patches/m2v").glob("*.patch"))},
        core_scripts={name: sha(core / "scripts" / name) for name in
                      ["build-turnip-darwin.py", "build-native-metal-bridge.py", "mesa_patch_identity.py"]},
        frontend={str(p.relative_to(ios16)): sha(p)
                  for name in ["src", "scripts"]
                  for p in sorted((ios16 / name).rglob("*")) if p.is_file() and "__pycache__" not in p.parts},
        bridge={str(p.relative_to(core)): sha(p) for p in sorted((core / "drivers/NativeMetal/bridge").rglob("*"))
                if p.is_file()},
    )
    if manifest.exists():
        if json.loads(manifest.read_text()) != inputs:
            raise ValueError("Inputs changed; choose a new --output to preserve this build's provenance")
        return output / "core", output / "ios16"
    if output.exists():
        raise ValueError("Refuse to reuse an incomplete output directory: " + str(output))
    output.mkdir(parents=True)
    stage = output / "core"
    stage.mkdir()
    (stage / ".cache/gpu-reference").mkdir(parents=True)
    snapshot(core / ".cache/mesa-work", stage / ".cache/mesa-work")
    snapshot(core / ".cache/gpu-reference/metal2vulkan", stage / ".cache/gpu-reference/metal2vulkan")
    for name in ["mesa-tools", "mesa-venv"]:
        (stage / ".cache" / name).symlink_to(core / ".cache" / name, target_is_directory=True)
    shutil.copytree(core / "scripts", stage / "scripts", ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copytree(core / "patches/mesa", stage / "patches/mesa")
    (stage / "drivers").mkdir()
    (stage / "drivers/NativeAdreno").symlink_to(ROOT / "drivers/NativeAdreno", target_is_directory=True)
    shutil.copytree(core / "drivers/NativeMetal", stage / "drivers/NativeMetal",
                    ignore=shutil.ignore_patterns(".git", "__pycache__"))
    (stage / "kits").symlink_to(core / "kits", target_is_directory=True)
    (stage / "build/turnip-smoke").mkdir(parents=True)
    for p in (core / "build/turnip-smoke").iterdir():
        if p.is_file():
            shutil.copyfile(p, stage / "build/turnip-smoke" / p.name)

    qos = variant in ("qos", "optimized", "diagnostic", "alias", "ordered", "profile", "ranges")
    fifo = variant in ("fifo", "optimized", "diagnostic", "alias", "ordered", "profile", "ranges")
    if qos:
        qos_patch = stage / "drivers/NativeMetal/bridge/patches/0009-picasso-ios-qos.patch"
        shutil.copyfile(ROOT / "patches/m2v/ios-qos.patch", qos_patch)
        p = stage / "scripts/build-native-metal-bridge.py"
        p.write_text(replace_once(p.read_text(), "'0008-alias-padded-rows-of-written-textures.patch']]",
                                 "'0008-alias-padded-rows-of-written-textures.patch', '0009-picasso-ios-qos.patch']]"))
    if fifo:
        fifo_patch = stage / "patches/mesa/picasso-a620-fifo.patch"
        shutil.copyfile(ROOT / "patches/m2v/a620-fifo-submit.patch", fifo_patch)
        patch(stage / ".cache/mesa-work", fifo_patch)
        p = stage / "scripts/data/adreno-compiler-inputs.json"
        pins = json.loads(p.read_text())
        pins["patches"].append("patches/mesa/picasso-a620-fifo.patch")
        p.write_text(json.dumps(pins, indent=2) + "\n")
    if variant in ("profile", "ranges"):
        profile_patch = stage / "patches/mesa/picasso-tu-profile.patch"
        shutil.copyfile(ROOT / "patches/m2v/turnip-profile.patch", profile_patch)
        patch(stage / ".cache/mesa-work", profile_patch)
        p = stage / "scripts/data/adreno-compiler-inputs.json"
        pins = json.loads(p.read_text())
        pins["patches"].append("patches/mesa/picasso-tu-profile.patch")
        p.write_text(json.dumps(pins, indent=2) + "\n")
    if variant == "ranges":
        ranges_patch = stage / "patches/mesa/picasso-tu-ranges.patch"
        shutil.copyfile(ROOT / "patches/m2v/turnip-gpu-ranges.patch", ranges_patch)
        patch(stage / ".cache/mesa-work", ranges_patch)
        p = stage / "scripts/data/adreno-compiler-inputs.json"
        pins = json.loads(p.read_text())
        pins["patches"].append("patches/mesa/picasso-tu-ranges.patch")
        p.write_text(json.dumps(pins, indent=2) + "\n")
    if variant in ("alias", "ordered", "profile", "ranges"):
        patch(stage / "drivers/NativeMetal/bridge", ROOT / "patches/m2v/bridge-alias-writes.patch")
    if variant in ("ordered", "profile", "ranges"):
        fetch_patch = stage / "drivers/NativeMetal/bridge/patches/0010-picasso-ordered-fetch.patch"
        shutil.copyfile(ROOT / "patches/m2v/ordered-fetch-only.patch", fetch_patch)
        p = stage / "scripts/build-native-metal-bridge.py"
        p.write_text(replace_once(p.read_text(), "'0009-picasso-ios-qos.patch']]",
                                 "'0009-picasso-ios-qos.patch', '0010-picasso-ordered-fetch.patch']]"))
    if ycbcr_fast:
        conversion_patch = stage / "drivers/NativeMetal/bridge/patches/0011-picasso-ycbcr-divisors.patch"
        shutil.copyfile(ROOT / "patches/m2v/ycbcr-constant-divisors.patch", conversion_patch)
        p = stage / "scripts/build-native-metal-bridge.py"
        p.write_text(replace_once(p.read_text(), "'0010-picasso-ordered-fetch.patch']]",
                                 "'0010-picasso-ordered-fetch.patch', '0011-picasso-ycbcr-divisors.patch']]"))
    if ycbcr_specialize:
        # This explicitly replaces the complete source patch for ycbcr.rs.
        # Do not concatenate overlapping deltas or bypass the canonical guard.
        surfaces = stage / "drivers/NativeMetal/bridge/patches/0007-accept-two-plane-rgb-surfaces.patch"
        runtime = stage / ".cache/gpu-reference/metal2vulkan"
        run("git", "-C", runtime, "apply", "--reverse", surfaces)
        shutil.copyfile(ROOT / "patches/m2v/ycbcr-specialized-surfaces.patch",
                        surfaces)
        run("git", "-C", runtime, "apply", surfaces)
        shutil.copyfile(ROOT / "patches/m2v/ycbcr-specialized-kernel.patch",
                        stage / "drivers/NativeMetal/bridge/patches/0012-picasso-ycbcr-specialized.patch")
        p = stage / "scripts/build-native-metal-bridge.py"
        p.write_text(replace_once(p.read_text(), "'0010-picasso-ordered-fetch.patch']]",
                                 "'0010-picasso-ordered-fetch.patch', '0012-picasso-ycbcr-specialized.patch']]"))
    if variant in ("optimized", "diagnostic", "alias", "ordered", "profile", "ranges"):
        p = stage / "scripts/build-turnip-darwin.py"
        text = replace_once(p.read_text(), "'-Dshader-cache=disabled'", "'-Dshader-cache=enabled'")
        # Include options and compiler in the identity; the path to this private
        # checkout changes source_id but never an install-time dylib timestamp.
        text = replace_once(text, "log = LOGS / ('mesa-tu-%s-configure.log' % args.target)",
                            "options += ['-Dtu-build-id=' + source_id[:40]]\n"
                            "log = LOGS / ('mesa-tu-%s-configure.log' % args.target)")
        p.write_text(text)
    frontend = output / "ios16"
    frontend.mkdir()
    for name in ["src", "scripts"]:
        shutil.copytree(ios16 / name, frontend / name, ignore=shutil.ignore_patterns("__pycache__"))
    if variant in ("alias", "ordered", "profile", "ranges"):
        # The iOS16 frontend carries its own header copy. Keep it paired with
        # the C ABI implemented by the private bridge, not the old snapshot.
        shutil.copyfile(stage / "drivers/NativeMetal/bridge/NativeMetalObjects.h",
                        frontend / "src/NativeMetal/bridge/NativeMetalObjects.h")
    if variant in ("optimized", "diagnostic", "alias", "ordered", "profile", "ranges"):
        patch(frontend, ROOT / "patches/m2v/plugin-settings.patch")
    if variant in ("diagnostic", "alias", "ordered", "profile", "ranges"):
        patch(frontend, ROOT / "patches/m2v/frontend-timing.patch")
    if variant in ("alias", "ordered", "profile", "ranges"):
        patch(frontend, ROOT / "patches/m2v/frontend-shadow-stats.patch")
    if variant in ("profile", "ranges"):
        patch(frontend, ROOT / "patches/m2v/plugin-profile.patch")
    if variant == "ranges":
        patch(frontend, ROOT / "patches/m2v/plugin-gpu-ranges.patch")
    p = frontend / "scripts/build-ios16.py"
    p.write_text(replace_once(p.read_text(),
                             "ROOT = Path('/Users/silenzio/Desktop/development/ios/UniXNU')",
                             "ROOT = Path(" + repr(str(stage)) + ")"))
    p = frontend / "scripts/make-gpu-trust-ios16.py"
    p.write_text(replace_once(p.read_text(),
                             "WORKTREE = Path('/Users/silenzio/Desktop/development/ios/worktrees/ios16-picasso')",
                             "WORKTREE = Path(" + repr(str(ROOT)) + ")"))
    manifest.write_text(json.dumps(inputs, indent=2) + "\n")
    return stage, frontend


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--core-root", type=Path, required=True)
    parser.add_argument("--ios16-root", type=Path, default=ROOT / "temp/gpu-ios16")
    parser.add_argument("--variant", choices=("baseline", "qos", "fifo", "optimized", "diagnostic", "alias", "ordered", "profile", "ranges"), default="optimized")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--component", choices=("prepare", "bridge", "turnip", "bundle", "all"), default="all")
    parser.add_argument("--target", choices=("ios", "host"), default="ios")
    parser.add_argument("--reuse-bridge-from", type=Path,
                        help="reuse an iOS archive only after matching runtime source, bridge source and build script")
    parser.add_argument("--ycbcr-fast", action="store_true",
                        help="use exact literal divisors in the internal YCbCr conversion kernel")
    parser.add_argument("--ycbcr-specialize", action="store_true",
                        help="specialize the YCbCr kernel by immutable format, range and matrix")
    args = parser.parse_args()
    if args.ycbcr_fast and args.variant not in ("ordered", "profile", "ranges"):
        parser.error("--ycbcr-fast requires ordered, profile or ranges")
    if args.ycbcr_specialize and (args.ycbcr_fast or args.variant not in ("ordered", "profile", "ranges")):
        parser.error("--ycbcr-specialize requires ordered, profile or ranges and excludes --ycbcr-fast")
    # Retain the worktree path when completed outputs live behind archive links.
    output = Path(os.path.abspath(args.output or ROOT / ("out/m2v-" + args.variant)))
    if output.resolve() == (ROOT / "out/gpu72").resolve() or not output.is_relative_to(ROOT / "out"):
        parser.error("--output must be a dedicated directory below this worktree's out/")
    stage, frontend = prepare(args.core_root.resolve(), args.ios16_root.resolve(), output, args.variant,
                              args.ycbcr_fast, args.ycbcr_specialize)
    env = dict(os.environ)
    env.setdefault("DEVELOPER_DIR", "/Applications/Xcode.app/Contents/Developer")
    if args.component == "prepare":
        print("PASS: isolated source snapshots and recorded patches:", output)
        return
    if args.component in ("bridge", "all"):
        builder = stage / "scripts/build-native-metal-bridge.py"
        if args.reuse_bridge_from:
            if args.target != "ios":
                parser.error("--reuse-bridge-from supports iOS archives only")
            run(sys.executable, builder, "--manifest-only", env=env)
            previous = args.reuse_bridge_from.resolve()
            inputs = json.loads((previous / "inputs.json").read_text())
            artifacts = json.loads((previous / "artifacts.json").read_text())
            relative = "core/build/native-metal-bridge/ios/libnative_metal_bridge.a"
            archive = previous / relative
            if (artifacts["sources"]["runtime"] != source_identity(stage / ".cache/gpu-reference/metal2vulkan")
                    or inputs["bridge"] != json.loads((output / "inputs.json").read_text())["bridge"]
                    or bridge_sources(previous / "core/drivers/NativeMetal/bridge")
                    != bridge_sources(stage / "drivers/NativeMetal/bridge")
                    or sha(previous / "core/scripts/build-native-metal-bridge.py") != sha(builder)
                    or sha(archive) != artifacts["artifacts"][relative]["sha256"]):
                raise ValueError("Bridge archive/source provenance does not match")
            final = stage / "build/native-metal-bridge/ios/libnative_metal_bridge.a"
            final.parent.mkdir(exist_ok=True)
            shutil.copyfile(archive, final)
            (output / "bridge-reuse.json").write_text(json.dumps(dict(
                from_artifacts=str(previous / "artifacts.json"), manifest_sha256=sha(previous / "artifacts.json"),
                archive_sha256=sha(final)), indent=2) + "\n")
            print("PASS: reused bridge after exact source and archive checks:", final)
        else:
            run(sys.executable, builder, "--target", args.target, env=env)
    if args.component in ("turnip", "all"):
        run(sys.executable, stage / "scripts/build-turnip-darwin.py", "--target", args.target, env=env)
    if args.component in ("bundle", "all") and args.target == "ios":
        run(sys.executable, frontend / "scripts/build-ios16.py", env=env)
        run(sys.executable, frontend / "scripts/make-gpu-trust-ios16.py", env=env)
        addon = frontend / "ngpu-addon-ios16.bin"
        # The packer refuses overwrites. Retain each exact addon by its hash.
        if addon.exists():
            saved = frontend / ("addon-" + sha(addon)[:16] + ".bin")
            if not saved.exists():
                shutil.copyfile(addon, saved)
            addon.unlink()
        run(sys.executable, frontend / "scripts/make-gpu-addon-ios16.py",
            "--publish", "--clients", "backboardd,SpringBoard", addon, env=env)
        run(sys.executable, frontend / "scripts/check-artifacts.py", env=env)
        artifacts = [
            stage / "build/native-metal-bridge/ios/libnative_metal_bridge.a",
            stage / "build/mesa-tu-ios/src/freedreno/vulkan/libvulkan_freedreno.dylib",
            frontend / "NativeAdrenoMetal.bundle/NativeAdrenoMetal",
            frontend / "NativeAdrenoMetal.bundle/libvulkan_freedreno.dylib",
            frontend / "gpu-trust.bundle", addon,
        ]
        result = dict(variant=args.variant, inputs_sha256=sha(output / "inputs.json"),
                      sources={name: source_identity(stage / rel) for name, rel in
                               [("mesa", ".cache/mesa-work"), ("runtime", ".cache/gpu-reference/metal2vulkan")]},
                      artifacts={str(p.relative_to(output)): dict(bytes=p.stat().st_size, sha256=sha(p))
                                 for p in artifacts})
        result["sources"]["bridge"] = bridge_sources(stage / "drivers/NativeMetal/bridge")
        (output / "artifacts.json").write_text(json.dumps(result, indent=2) + "\n")
        print("PASS: isolated m2v bundle, trust, addon and provenance:", output / "artifacts.json")


if __name__ == "__main__":
    main()
