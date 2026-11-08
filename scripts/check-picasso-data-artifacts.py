#!/usr/bin/env python3
"""Check the actual compiled RAM Data provider and FAT handoff; keep audit files.

Run on the macOS build host after kernel + payload. This does not establish that
the device has booted or that its later Data writes fit in physical memory.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import plistlib
import runpy
import stat
import struct
import subprocess
import sys
import tomllib
import uuid
import picasso_target as firmware

ROOT = Path(__file__).resolve().parents[1]


def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def require(value, message):
    if not value:
        raise ValueError(message)


def payload_seed(work, spec, report, base, inspect):
    """Bind the builder's optional Setup copy to the validated original seed."""
    require(type(report.get('skip_setup')) is bool, 'Invalid payload Setup mode')
    if not report['skip_setup']:
        require(report['data_ramdisk_sha256'] == base['packed_sha256'], 'Wrong payload seed')
        return work / 'ram-data/data.dbrdisk', base, None
    require(spec.get('skip_setup_tool') == 'scripts/picasso-seed-skip-setup.py',
            'Unexpected payload Setup tool')
    arguments = [str(arg) for arg in spec.get('skip_setup_args', [])]
    # Match the cache name used by the pinned unixnu.payload.skip_setup_seed.
    key = base['packed_sha256'][:12]
    if arguments:
        key += '-' + hashlib.sha256(' '.join(arguments).encode()).hexdigest()[:8]
    path = work / 'payload' / f'data-skip-setup-{key}.dbr'
    require(path.is_file() and path.with_suffix('.json').is_file(),
            'Missing payload Setup seed or transformation report')
    transform = json.loads(path.with_suffix('.json').read_text())
    # Upstream packed_ramdisk uses SHNGSEED2 above 2 GiB, as RamBlock does.
    # Keep raw_sha256 for full-byte audits; it is not the Setup report identity.
    require(transform['base_sha256'] == base['seed_identity_sha256'], 'Setup seed has the wrong base')
    require(transform['build'] == firmware.BUILD, 'Setup seed has the wrong iOS build')
    require(transform['no_auto_dim'] is ('--no-auto-dim' in arguments),
            'Setup seed dim policy differs from board')
    packed = inspect(path)
    output = transform['output']
    require(output['packed'] is True, 'Setup seed must remain packed')
    for name, field in (('logical_bytes', 'bytes'), ('seed_identity_sha256', 'sha256'),
                        ('packed_bytes', 'encoded_bytes'), ('packed_sha256', 'encoded_sha256')):
        require(packed[name] == output[field], f'Setup seed report mismatch: {name}')
    require(packed['logical_bytes'] == base['logical_bytes'], 'Setup seed changed Data capacity')
    require(report['data_ramdisk_sha256'] == packed['packed_sha256'], 'Wrong payload Setup seed')
    return path, packed, transform


def verify_setup_preferences(target, spec):
    expected = {
        'com.apple.migration': {'LastSystemVersion': firmware.BUILD,
                               'DMUserDataDisposition': {'SyntheticDidUpgrade': False,
                                                        'buildVersion': firmware.BUILD}},
        'com.apple.purplebuddy': {'SetupDone': True, 'SetupFinishedAllSteps': True,
                                 'SetupVersion': 11, 'daemonizeNeedsToRun': False},
        'com.apple.springboard': {'BSUIVibrancyEffectViewDisabled': True},
    }
    arguments = spec.get('skip_setup_args', [])
    if '--statusbar-provider' in arguments:
        require(arguments.count('--statusbar-provider') == 1, 'Duplicate Setup status bar provider')
        index = arguments.index('--statusbar-provider') + 1
        require(index < len(arguments) and arguments[index] == '_UIStatusBarVisualProvider_Pad_ForcedNoCell',
                'Invalid Setup status bar provider')
        expected['com.apple.UIKit'] = {'UIStatusBarVisualProviderClassName': arguments[index],
                                     'StatusBarHidesDate': True}
    if '--no-auto-dim' in arguments:
        expected['com.apple.springboard'].update(SBDisableAutoDim=True,
                                                SBDontDimOrLockOnAC=True, SBDisableIdleSleep=True)
    for name, values in expected.items():
        path = target / 'mobile/Library/Preferences' / (name + '.plist')
        require(path.exists(), f'Missing Setup preference: {name}')
        require(stat.S_ISREG(path.lstat().st_mode), f'Setup preference is not a file: {name}')
        actual = plistlib.loads(path.read_bytes())
        require(all(actual.get(key) == value for key, value in values.items()),
                f'Payload Setup preferences differ: {name}')
    injected = None
    if '--inject-lib' in arguments:
        require(arguments.count('--inject-lib') == 1, 'Duplicate Setup inject library')
        index = arguments.index('--inject-lib') + 1
        require(index < len(arguments), 'Missing Setup inject library path')
        source = Path(arguments[index])
        if not source.is_absolute():
            source = ROOT / source
        path = target / 'picasso/usr-lib/libpicasso-sb.dylib'
        require(all(stat.S_ISDIR(directory.lstat().st_mode) for directory in (target / 'picasso', path.parent)),
                'UI library directories must not be symlinks')
        require(sorted(p.name for p in path.parent.iterdir()) == ['libpicasso-sb.dylib'],
                'UI library view must contain only the owned library')
        require(stat.S_ISREG(path.lstat().st_mode) and stat.S_IMODE(path.lstat().st_mode) == 0o644,
                'Invalid payload SpringBoard library metadata')
        require(digest(path) == digest(source), 'Payload SpringBoard library differs from build output')
        injected = dict(path='picasso/usr-lib/libpicasso-sb.dylib', sha256=digest(path))
    return dict(preferences=list(expected), injected_library=injected)


def verify_payload_policy(path, packed, preparation, identity, spec, jobs, policy, output):
    """Expand only validated extents, then audit the actual boot copy read-only."""
    raw = output.with_suffix('.payload-data.cdr')
    blob = path.read_bytes()
    count = packed['extent_count']
    cursor = 32 + count * 16
    with raw.open('xb') as stream:
        stream.truncate(packed['logical_bytes'])
        for index in range(count):
            offset, length = struct.unpack_from('<QQ', blob, 32 + index * 16)
            stream.seek(offset)
            require(stream.write(blob[cursor:cursor + length]) == length, 'Short payload Data expansion')
            cursor += length
    require(preparation['inspect_packed'](path, raw=raw) == packed, 'Payload Data expansion mismatch')
    mountpoint = output.with_suffix('.payload-policy-mount')
    with preparation['mounted'](raw, mountpoint, readonly=True) as info:
        require(str(uuid.UUID(info['VolumeUUID'])).upper() == identity, 'Payload Data UUID mismatch')
        actual = preparation['verify_offline_policy'](mountpoint, jobs)
        require(actual == policy, 'Payload Data offline policy differs from base seed')
        settings = verify_setup_preferences(mountpoint, spec)
    return actual, settings


def check(work, tree, output):
    board = tomllib.loads((ROOT / 'board.toml').read_text(encoding='utf-8'))
    spec = board['payload']
    preparation = runpy.run_path(str(ROOT / 'scripts/prepare-picasso-ram-data.py'))
    require(spec['size_mib'] == 60, 'Picasso payload must be 60 MiB')
    require(spec['adt'].get('packed_data_ramdisk') is True, 'Packed Data ADT mode required')
    require(spec['adt'].get('persistent_data') is True and spec['adt'].get('unprotected_developer_data') is True,
            'Require explicit unprotected developer Data')
    require('sheng-data-persist=2' in spec['kernel_args'] and 'picasso-data-init-blank=1' in spec['kernel_args'],
            'Missing persistent Data policy')
    capacity_args = [arg.partition('=')[2] for arg in spec['kernel_args']
                     if arg.startswith('picasso-data-max-gib=')]
    require(len(capacity_args) == 1 and capacity_args[0].isdigit() and
            int(capacity_args[0]) >= preparation['DATA_GIB'],
            'UFS Data capacity cap is below the selected seed size')
    require(spec['kernel_args'].count('picasso-data-replace=1') == 1 and
            'picasso-data-replace-20g=1' not in spec['kernel_args'],
            'Require the geometry-bound per-boot Data replacement policy')
    for argument in spec['kernel_args']:
        require(argument.split('=')[0] not in ('sheng-data-reset', 'sheng-log'),
                'Reset and legacy unguarded log are forbidden')

    seed_dir = work / 'ram-data'
    seed = json.loads((seed_dir / 'seed.json').read_text())
    inspect = preparation['inspect_packed']
    packed = inspect(seed_dir / 'data.dbrdisk')
    require(seed['schema'] == 'picasso-ram-data-v1', 'Unknown Data report')
    for key in ('logical_bytes', 'packed_bytes', 'packed_sha256', 'raw_sha256',
                'page_size', 'extent_count', 'seed_identity_sha256'):
        require(seed[key] == packed[key], f'Data report mismatch: {key}')
    require(packed['logical_bytes'] == preparation['DATA_BYTES'],
            f'Expected {preparation["DATA_GIB"]} GiB sparse logical disk')
    require(packed['packed_bytes'] <= 4 * 1024**2, 'Packed seed exceeds its memory/payload budget')
    require(seed['persistent'] is False and seed['ownership_preserved'] is True
            and seed['os_inputs_modified'] is False, 'Unsafe seed provenance')
    require(seed['source_launchd_sha256'] == firmware.LAUNCHD_SHA256,
            f'Data seed launchd does not match {firmware.BUILD}')
    require(seed['source_sha256'] == firmware.OS_SHA256,
            f'Data seed OS image does not match {firmware.BUILD}')
    require(digest(seed_dir / 'source-var-manifest.json') == seed['source_manifest_sha256'],
            'Source manifest hash mismatch')
    jobs = preparation['offline_jobs'](spec)
    linux_inputs = None
    if sys.platform.startswith('linux') or os.environ.get('PICASSO_LINUX_INPUTS'):
        from picasso_linux_inputs import validate
        os_inputs = os.environ.get('PICASSO_LINUX_INPUTS')
        require(os_inputs,
                'Linux Data verification requires audited Compose inputs')
        linux_inputs = validate(Path(os_inputs), tree)
        require(linux_inputs['packed'] == packed and linux_inputs['seed'] == seed,
                'Linux base seed differs from the audited Compose seed')
        policy = linux_inputs['audit']['offline_launch_policy']
    else:
        with preparation['mounted'](seed_dir / 'data.cdr', output.with_suffix('.policy-mount'), readonly=True):
            policy = preparation['verify_offline_policy'](output.with_suffix('.policy-mount'), jobs)
    require(seed.get('offline_launch_policy') == policy, 'Actual APFS offline policy differs from report')
    identity = str(uuid.UUID(seed['volume_uuid'])).upper()
    require(uuid.UUID(identity).int != 0, 'Zero Data UUID')
    config = (work / '.config').read_text()
    for name in ('NATIVE_UFS', 'NATIVE_RAM_BLOCK', 'OWNER_DATA_MOUNT', 'OWNER_BOOT_MANIFEST'):
        require(config.splitlines().count(f'CONFIG_XNU_{name}=y') == 1, f'Missing {name}')
    require(config.splitlines().count(f'CONFIG_XNU_OWNER_DATA_VOLUME_UUID="{identity}"') == 1,
            'Config does not select this Data seed')
    header = (tree / 'build/xnu/owner-data-volume.h').read_text()
    require(f'#define XNU_OWNER_DATA_VOLUME_UUID "{identity}"' in header,
            'Compiled Data UUID header mismatch')

    kernel = work / 'kernel/kernel.macho'
    plan = json.loads(kernel.with_suffix('.json').read_text())
    require(digest(kernel) == plan['candidate_sha256'], 'Prelink report kernel hash mismatch')
    require('com.apple.iokit.IOStorageFamily' in plan['components'], 'Missing original IOStorage')
    image = kernel.read_bytes()
    require(identity.encode() + b'\0' in image, 'Kernel lacks the actual Data volume UUID')
    require(b"'IOMatchCategory' = NativeRamBlock;" in image, 'Missing independent RAM match category')
    symbols = {}
    for line in subprocess.check_output(['llvm-nm', '--defined-only', str(kernel)]).decode().splitlines():
        fields = line.split()
        if len(fields) == 3:
            symbols[fields[2]] = int(fields[0], 16)
    require('_native_ram_block_volume_seed' in symbols, 'Kernel lacks the RAM volume provider')
    require('_native_ufs_store_open' in symbols, 'Kernel lacks its UFS provider')
    require('_picasso_data_init_begin' in symbols and '_picasso_data_init_finish' in symbols,
            'Kernel lacks the per-boot large-Data initialization journal')
    ram = tree / 'build/native-ram-block'
    ufs = tree / 'build/native-ufs'
    imports = json.loads((ram / 'storage-imports.json').read_text())
    for path, key in ((ram / 'NativeRamBlock.o', 'object_sha256'),
                      (tree / 'drivers/NativeRamBlock/NativeRamBlock.cpp', 'source_sha256'),
                      (ufs / 'storage-bindings.json', 'bindings_sha256'),
                      (ufs / 'storage-bindings.o', 'binding_object_sha256')):
        require(digest(path) == imports[key], f'Stale RAM ABI audit: {path.name}')
    require(int(imports['slide'], 0) == int(board['kernel']['prelink']['slide'], 0),
            'RAM storage slide mismatch')
    require(bool(imports['imports']), 'Empty RAM storage import audit')
    for name, target in imports['imports'].items():
        address = int(target, 0)
        require(symbols.get(name) == address, f'Wrong linked storage target: {name}')
        require(any(e['module'] == 'com.apple.iokit.IOStorageFamily'
                    and e['va'] <= address < e['va'] + e['size'] for e in plan['extents']),
                f'Storage target outside original component: {name}')

    payload = work / 'payload/payload.img'
    require(payload.stat().st_size == 60 * 1024**2, 'Incorrect FAT payload size')
    payload_report = json.loads(payload.with_suffix('.json').read_text())
    require(payload_report['payload_sha256'] == digest(payload), 'Stale payload report')
    data_path, payload_packed, transformation = payload_seed(work, spec, payload_report, packed, inspect)
    payload_policy, setup_settings = policy, None
    if transformation is not None:
        if linux_inputs:
            require(payload_packed == linux_inputs['setup'] and
                    transformation == linux_inputs['audit']['payload_seed_transformation'],
                    'Linux payload does not use the audited iOS16 Setup seed')
            payload_policy = linux_inputs['audit']['payload_offline_launch_policy']
            setup_settings = linux_inputs['audit']['payload_setup_settings']
        else:
            payload_policy, setup_settings = verify_payload_policy(
                data_path, payload_packed, preparation, identity, spec, jobs, policy, output)
    require(payload_report['kernel_args'] == ' '.join(spec['kernel_args']), 'Unexpected boot arguments')
    extracted = output.with_suffix('.files')
    extracted.mkdir(parents=True, exist_ok=False)
    subprocess.run(['mcopy', '-i', str(payload), '-s', '::/EFI', str(extracted)], check=True)
    directory = extracted / 'EFI/UniXNU'
    files = directory / 'Payloads'
    require(digest(files / 'scratch-data.img') == payload_packed['packed_sha256'], 'FAT Data bytes mismatch')
    require(digest(files / 'kernel.macho') == digest(kernel), 'FAT kernel bytes mismatch')
    require(digest(files / 'kernel.macho.trustcache') == payload_report['trust_cache_sha256'],
            'FAT trust cache bytes mismatch')
    from picasso_ui_trust import accepted_payload_bundle
    ui_trust = accepted_payload_bundle((files / 'kernel.macho.trustcache').read_bytes(),
                                      spec['owned_trust_library'], ROOT)
    require(setup_settings and setup_settings['injected_library'] and
            setup_settings['injected_library']['sha256'] == ui_trust['library']['sha256'],
            'Trusted UI library differs from the actual Data seed')
    entries = tomllib.loads((directory / 'unixnu.toml').read_text())['entry']
    entry = next(e for e in entries if e['id'] == 'xnu')
    require(entry['initrd'] == 'Payloads/scratch-data.img', 'Loader lacks Data initrd')
    require(entry['args'] == payload_report['kernel_args'], 'FAT boot arguments mismatch')
    adt_check = runpy.run_path(str(ROOT / 'scripts/check-picasso-adt.py'))
    nodes = adt_check['decode']((files / 'kernel.macho.adt').read_bytes())
    owned = adt_check['check_owned_memory'](nodes, int(str(spec['adt']['owned_memory_size']), 0))
    memory_map = nodes['/chosen/memory-map']
    require(memory_map.get('PackedRAMDisk') == bytes(16) and 'RAMDisk' not in memory_map,
            'ADT must use exactly one packed placeholder')
    require(nodes['/chosen'].get('picasso-unprotected-data') == struct.pack('<I', 1),
            'ADT does not declare unprotected persistent Data')
    content = sum(p.stat().st_size for p in extracted.rglob('*') if p.is_file())
    require(content * 100 <= payload.stat().st_size * 95, 'FAT content exceeds 95% budget')
    report = dict(scope='Actual build artifacts; no device execution or peak RAM qualification',
                  volume_uuid=identity, packed=packed, payload_bytes=payload.stat().st_size,
                  content_bytes=content, content_budget_bytes=payload.stat().st_size * 95 // 100,
                  kernel_sha256=digest(kernel), storage_imports=imports['imports'],
                  owned_memory_request_bytes=owned,
                  ui_trust=ui_trust,
                  offline_launch_policy=policy,
                  payload_packed=payload_packed, payload_seed_transformation=transformation,
                  payload_offline_launch_policy=payload_policy, payload_setup_settings=setup_settings,
                  persistent=True, encrypted=False, hardware_tested=False)
    output.write_text(json.dumps(report, indent=2) + '\n')
    return report


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--tree', type=Path, required=True)
    parser.add_argument('--work', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(check(args.work.resolve(), args.tree.resolve(), args.output.resolve()), indent=2))
