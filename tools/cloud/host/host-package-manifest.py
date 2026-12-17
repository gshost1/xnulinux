#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Write or check the observed versions of the host's direct package inputs.

Resolve comments, blank lines and @KERNEL@ as in host-packages.sh. An offline inventory cannot verify a local
kernel build tree, so every listed package must be present, including any listed linux-headers-RELEASE package.
The inventory is dpkg-query output as package, architecture and version fields separated by tabs, with no header. Only the
direct packages in the list are emitted, sorted by package name, one name, architecture and exact version per line.
This is an observation of those direct inputs, not a lock of their dependencies or of the installation process.

Exit: 0 written, or --check found no drift; 1 --check found drift; 2 wrong usage, invalid input or a missing file.
"""
import argparse
from pathlib import Path
import re
import sys

NAME_RE = re.compile(r'[a-z0-9][a-z0-9+.-]+')
ARCH_RE = re.compile(r'[a-z][a-z0-9-]*')
VERSION_RE = re.compile(r'[0-9][A-Za-z0-9.+:~-]*')
RELEASE_RE = re.compile(r'[0-9][0-9A-Za-z.+_-]*')


class InputError(Exception):
    pass


def lines_of(text):
    lines = text.split('\n')
    if lines[-1] == '':
        lines.pop()
    return lines


def read_text(path, label):
    try:
        data = path.read_bytes()
    except OSError as error:
        raise InputError(f'{label} {path}: {error.strerror or error}') from error
    try:
        return data.decode('utf-8')
    except UnicodeDecodeError as error:
        raise InputError(f'{label} {path}: not UTF-8 text') from error


def read_rows(path, label):
    text = read_text(path, label)
    rows = []
    for number, line in enumerate(lines_of(text), 1):
        fields = line.split('\t')
        if len(fields) != 3:
            raise InputError(f'{label} {path}:{number}: expected package, architecture and version fields')
        name, arch, version = fields
        if not NAME_RE.fullmatch(name):
            raise InputError(f'{label} {path}:{number}: invalid package name {name!r}')
        if not ARCH_RE.fullmatch(arch):
            raise InputError(f'{label} {path}:{number}: invalid architecture {arch!r}')
        if not VERSION_RE.fullmatch(version):
            raise InputError(f'{label} {path}:{number}: invalid version {version!r}')
        rows.append((number, name, arch, version))
    if not rows:
        raise InputError(f'{label} {path}: no package rows')
    return rows


def read_inventory(path):
    by_name = {}
    seen = {}
    for number, name, arch, version in read_rows(path, 'inventory'):
        key = (name, arch)
        if key in seen:
            raise InputError(
                f'inventory {path}:{number}: duplicate {name} {arch} (first on line {seen[key]})')
        seen[key] = number
        by_name.setdefault(name, []).append((arch, version))
    return by_name


def read_required(path, kernel):
    text = read_text(path, 'package list')
    required = []
    for number, line in enumerate(lines_of(text), 1):
        if not line.strip() or line.lstrip().startswith('#'):
            continue
        package = line.replace('@KERNEL@', kernel)
        if not NAME_RE.fullmatch(package):
            raise InputError(f'package list {path}:{number}: not a package name: {line}')
        required.append(package)
    if not required:
        raise InputError(f'package list {path} names no package')
    return sorted(set(required))


def observed_rows(required, inventory, inventory_path):
    rows = {}
    missing = []
    ambiguous = []
    for package in required:
        found = inventory.get(package, [])
        if not found:
            missing.append(package)
        elif len(found) > 1:
            forms = ', '.join(f'{arch} {version}' for arch, version in sorted(found))
            ambiguous.append(f'{package} ({forms})')
        else:
            rows[package] = found[0]
    problems = []
    if missing:
        problems.append(
            'missing required package input' + ('s' if len(missing) > 1 else '') + ': ' + ', '.join(missing))
    if ambiguous:
        problems.append(
            'ambiguous required package input' + ('s' if len(ambiguous) > 1 else '') + ': ' + ', '.join(ambiguous))
    if problems:
        raise InputError(f'inventory {inventory_path}: ' + '; '.join(problems))
    return rows


def read_manifest(path):
    rows = {}
    for number, name, arch, version in read_rows(path, 'manifest'):
        if name in rows:
            raise InputError(f'manifest {path}:{number}: duplicate package {name}')
        rows[name] = (arch, version)
    return rows


def drift(expected, observed):
    result = []
    for name in sorted(expected.keys() | observed.keys()):
        if name not in observed:
            arch, version = expected[name]
            result.append(f'missing {name}: expected {arch} {version}')
        elif name not in expected:
            arch, version = observed[name]
            result.append(f'extra {name}: observed {arch} {version}')
        else:
            expected_arch, expected_version = expected[name]
            observed_arch, observed_version = observed[name]
            if expected_arch != observed_arch:
                result.append(f'arch drift {name}: expected {expected_arch}, observed {observed_arch}')
            if expected_version != observed_version:
                result.append(
                    f'version drift {name}: expected {expected_version}, observed {observed_version}')
    return result


def fail(message):
    print(f'host-package-manifest: {message}', file=sys.stderr)
    return 2


def main(argv=None):
    parser = argparse.ArgumentParser(
        description='write or check the observed versions of the direct host package inputs', allow_abbrev=False)
    parser.add_argument('--kernel', required=True, metavar='RELEASE', help='kernel release replacing @KERNEL@')
    parser.add_argument('--inventory', required=True, type=Path, metavar='FILE', help='dpkg TSV inventory')
    parser.add_argument('--check', type=Path, metavar='MANIFEST', help='compare with a canonical manifest')
    parser.add_argument('--packages', type=Path, metavar='FILE',
                        default=Path(__file__).resolve().with_name('host-packages.txt'),
                        help='package list (default: host-packages.txt next to this script)')
    args = parser.parse_args(argv)

    if not RELEASE_RE.fullmatch(args.kernel):
        return fail(f'invalid kernel release {args.kernel!r}')
    try:
        required = read_required(args.packages, args.kernel)
        inventory = read_inventory(args.inventory)
        observed = observed_rows(required, inventory, args.inventory)
        if args.check is None:
            sys.stdout.write(''.join(
                f'{name}\t{arch}\t{version}\n' for name, (arch, version) in sorted(observed.items())))
            return 0
        expected = read_manifest(args.check)
    except InputError as error:
        return fail(error)

    differences = drift(expected, observed)
    if differences:
        for line in differences:
            print(f'host-package-manifest: {line}', file=sys.stderr)
        return 1
    print(f'host-package-manifest: ok ({len(observed)} packages)')
    return 0


if __name__ == '__main__':
    sys.exit(main())
