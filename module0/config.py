#!/usr/bin/env python3
"""Generate Debian config fragments and run olddefconfig with the target compiler."""
import argparse
import json
import os
from pathlib import Path
import runpy
import shlex
import shutil
import subprocess
import sys

# Import distro libraries without creating cache files in the source tree.
sys.dont_write_bytecode = True


def toolchain(arch):
    target = {'amd64': 'x86_64-linux-gnu', 'arm64': 'aarch64-linux-gnu'}[arch]
    native = os.uname().machine == target.split('-')[0]
    cross = os.environ.get('CROSS_COMPILE', '' if native else target + '-')
    llvm = os.environ.get('LLVM', '')
    clang = 'clang'
    if llvm.endswith('/'):
        clang = llvm + 'clang'
    elif llvm.startswith('-'):
        clang += llvm
    cc = os.environ.get('CC') or (clang if llvm else cross + 'gcc')
    argv = shlex.split(cc)
    if not argv or not shutil.which(argv[0]):
        raise ValueError(f'compiler not found: {cc}; set CC/CROSS_COMPILE or LLVM')
    version = subprocess.check_output(argv + ['--version'], text=True).splitlines()[0]
    probe = argv + (['--target=' + target] if 'clang' in version.lower() else [])
    machine = subprocess.check_output(probe + ['-dumpmachine'], text=True).strip()
    if not machine.startswith(target.split('-')[0] + '-'):
        raise ValueError(f'{cc} targets {machine}, not {arch}; set CROSS_COMPILE or CC')
    make_args = ['ARCH=' + {'amd64': 'x86', 'arm64': 'arm64'}[arch],
                 'CC=' + cc, 'CROSS_COMPILE=' + cross]
    overrides = {key: os.environ[key] for key in (
        'LLVM', 'LLVM_IAS', 'HOSTCC', 'HOSTCXX', 'LD', 'AS', 'AR', 'NM',
        'OBJCOPY', 'OBJDUMP', 'READELF', 'STRIP', 'CROSS_COMPILE_COMPAT')
        if key in os.environ}
    make_args += [key + '=' + value for key, value in overrides.items()]
    return make_args


def finish(tree, arch, output):
    make_args = toolchain(arch)
    env = os.environ.copy()
    # Keep configuration in this tree, regardless of the caller's build setup.
    for key in ('KBUILD_OUTPUT', 'KCONFIG_CONFIG', 'KCONFIG_ALLCONFIG',
                'MAKEFLAGS', 'MFLAGS', 'MAKEOVERRIDES'):
        env.pop(key, None)
    subprocess.run(['make', '-C', tree, *make_args,
                    'KCONFIG_CONFIG=' + str(Path(output).resolve()),
                    'olddefconfig'], env=env, check=True)


def _kconfig_fragments(config_dirs, relative_paths):
    """Resolve KCONFIG paths the way gencontrol fills makeflags['KCONFIG']."""
    found = []
    for relative in relative_paths:
        for directory in config_dirs:
            path = Path(directory) / relative
            if path.is_file():
                found.append(path)
    return found


def _debian_config_v2(gen, arch, output):
    """Debian config schema used when defines.toml replaced the old merger."""
    from debian_linux.kconfig import KconfigFile

    expected = {'amd64': 'x86', 'arm64': 'arm64'}[arch]
    chosen = None
    for kernelarch in gen.config.kernelarchs:
        for debianarch in kernelarch.debianarchs:
            if debianarch.name != arch:
                continue
            for featureset in debianarch.featuresets:
                if featureset.name != 'none':
                    continue
                for flavour in featureset.flavours:
                    if flavour.name == arch:
                        chosen = flavour
    if chosen is None:
        raise ValueError(f'Debian {arch}: no none/{arch} flavour')
    if chosen.name_kernelarch != expected:
        raise ValueError(f'unexpected Debian kernel-arch: {chosen.name_kernelarch}')
    fragments = _kconfig_fragments(gen.config_dirs, chosen.config)
    relative = []
    for path in chosen.config:
        if any((Path(directory) / path).is_file() for directory in gen.config_dirs):
            relative.append(Path(path).as_posix())
    for required in ('config', f'{arch}/config'):
        if required not in relative:
            raise ValueError(f'missing required Debian config: {required}')
    merged = KconfigFile()
    for fragment in fragments:
        with fragment.open() as stream:
            merged.read(stream)
    if chosen.build.enable_signed and not gen.disable_signed:
        merged.set('MODULE_SIG', 'y')
    localversion = '-' + chosen.name
    if chosen.name_featureset != 'none':
        localversion = '-' + chosen.name_featureset + localversion
    merged.set('BUILD_SALT', json.dumps(gen.abiname + localversion))
    output.write_text(str(merged))


def debian_config(tree, arch, output):
    """Follow this release's gencontrol KCONFIG selection without packaging."""
    tree = Path(tree).resolve()
    output = Path(output).resolve()
    os.chdir(tree)
    sys.path.insert(0, str(tree / 'debian/lib/python'))
    gen = runpy.run_path(str(tree / 'debian/bin/gencontrol.py'))['Gencontrol']()
    if not hasattr(gen.config, 'merge'):
        _debian_config_v2(gen, arch, output)
        return
    from debian_linux.kconfig import KconfigFile

    config = gen.config
    featureset, flavour = 'none', arch
    base = config.merge('base', arch, featureset, flavour)
    if featureset not in config.merge('base', arch).get('featuresets', []):
        raise ValueError(f'Debian {arch}: no {featureset} featureset')
    if flavour not in config.merge('base', arch, featureset).get('flavours', []):
        raise ValueError(f'Debian {arch}: no {flavour} flavour')
    expected = {'amd64': 'x86', 'arm64': 'arm64'}[arch]
    if base['kernel-arch'] != expected:
        raise ValueError(f'unexpected Debian kernel-arch: {base["kernel-arch"]}')
    fragments = []

    def add(default, required=False, *entry):
        override = config.get(('image',) + entry, {}).get('configs')
        for relative in override if override is not None else [default]:
            candidates = [Path(d) / relative for d in gen.config_dirs[::-1]]
            found = next((p for p in candidates if p.is_file()), None)
            if found is not None:
                fragments.append(found)
            elif required or override is not None:
                raise ValueError(f'missing required Debian config: {relative}')

    add('config', True)
    add(f'kernelarch-{expected}/config')
    add(f'{arch}/config', True, arch)
    add(f'{arch}/config.{flavour}', False, arch, None, flavour)
    add(f'featureset-{featureset}/config', False, None, featureset)
    add(f'{arch}/{featureset}/config', False, arch, featureset)
    add(f'{arch}/{featureset}/config.{flavour}', False, arch, featureset, flavour)
    merged = KconfigFile()
    for fragment in fragments:
        with fragment.open() as stream:
            merged.read(stream)
    build = config.merge('build', arch, featureset, flavour)
    if build.get('debug-info') and not gen.disable_debug:
        merged.set('DEBUG_INFO', 'y')
    if build.get('signed-code') and not gen.disable_signed:
        merged.set('MODULE_SIG', 'y')
    abi_part = gen.abiname_part
    if gen.version.linux_modifier is None:
        arch_abi = config.get(('abi', arch), {}).get('abiname')
        if arch_abi is not None:
            abi_part = '-' + arch_abi
    merged.set('BUILD_SALT', json.dumps(gen.abiname_version + abi_part + '-' + flavour))
    output.write_text(str(merged))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=['debian', 'finish'])
    parser.add_argument('tree')
    parser.add_argument('arch', choices=['amd64', 'arm64'])
    parser.add_argument('output')
    args = parser.parse_args()
    if args.command == 'debian':
        debian_config(args.tree, args.arch, args.output)
    else:
        finish(args.tree, args.arch, args.output)


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, KeyError, ImportError, subprocess.CalledProcessError) as exc:
        sys.exit(f'config: {exc}')
