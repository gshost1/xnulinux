#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Verify one exact offline package-input directory with the strict npm graph gate.

Usage: /usr/bin/python3 verify-package-inputs-strict.py DIRECTORY TRUSTED_SHA256

This entry point runs the unchanged sibling verify-package-inputs.py first and buffers its stdout. It then checks the
global and home npm locks in two separate offline Arborist processes through verify-npm-graph.cjs. Only when all three
checks succeed is the Debian verifier's exact nonempty stdout written here. node and npm are resolved on PATH; npm is
used only as a module-resolution anchor and is never executed. No network, install, package script, lifecycle script,
VM or system-state change is made.

Exit: 0 verified; 1 a trusted input, child verification or npm graph verification fails; 2 wrong usage, unavailable
tooling, invalid input or unsupported input shape.
"""
import argparse
from pathlib import Path
import re
import shutil
import subprocess
import sys

SHA256_RE = re.compile(r'[0-9a-f]{64}')
GRAPH_OK = b'verify-npm-graph: ok\n'


class InputError(Exception):
    pass


class VerificationError(Exception):
    pass


class ChildFailure(Exception):
    def __init__(self, message, status):
        super().__init__(message)
        self.status = status


def first_stderr_line(data):
    text = data.decode('utf-8', 'replace')
    lines = [' '.join(line.split()) for line in text.splitlines() if line.strip()]
    return lines[0] if lines else 'no error output'


def run_buffered(command, label):
    try:
        return subprocess.run(
            command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)
    except OSError as error:
        raise InputError(f'{label}: could not run {command[0]}: {error.strerror or error}') from error


def child_status(result):
    return result.returncode if result.returncode in (1, 2) else 1


def run_source_verifier(root, trusted, script):
    if not script.is_file():
        raise InputError(f'verify-package-inputs.py {script}: missing sibling verifier')
    result = run_buffered(
        ['/usr/bin/python3', str(script), str(root), trusted], 'verify-package-inputs.py')
    if result.returncode:
        raise ChildFailure(
            'verify-package-inputs.py failed (status {0}): {1}'.format(
                result.returncode, first_stderr_line(result.stderr)),
            child_status(result))
    if result.stderr:
        raise VerificationError(
            'verify-package-inputs.py succeeded with unexpected stderr: ' + first_stderr_line(result.stderr))
    if not result.stdout.strip():
        raise VerificationError('verify-package-inputs.py succeeded without its success output')
    return result.stdout


def resolve_tool(name):
    resolved = shutil.which(name)
    if not resolved:
        raise InputError(f'{name}: unavailable on PATH')
    return resolved


def shadow_lock_exists(directory):
    shadow = directory / 'npm-shrinkwrap.json'
    try:
        shadow.lstat()
    except FileNotFoundError:
        return False
    except OSError as error:
        raise InputError(f'npm-shrinkwrap.json {shadow}: {error.strerror or error}') from error
    return True


def run_npm_graph(node, npm, script, directory, label):
    if shadow_lock_exists(directory):
        raise InputError(f'npm-shrinkwrap.json {directory / "npm-shrinkwrap.json"}: shadow lock is unsupported')
    result = run_buffered(
        [node, str(script), str(directory), npm], f'{label} npm graph verifier')
    if result.returncode:
        raise ChildFailure(
            '{0} npm graph verifier failed (status {1}): {2}'.format(
                label, result.returncode, first_stderr_line(result.stderr)),
            child_status(result))
    if result.stderr:
        raise VerificationError(
            f'{label} npm graph verifier succeeded with unexpected stderr: ' + first_stderr_line(result.stderr))
    if result.stdout != GRAPH_OK:
        if not result.stdout.strip():
            raise VerificationError(f'{label} npm graph verifier succeeded without its success output')
        raise VerificationError(f'{label} npm graph verifier success output mismatch')


def fail(message, status):
    print(f'verify-package-inputs-strict: {message}', file=sys.stderr)
    return status


def main(argv=None):
    parser = argparse.ArgumentParser(
        description='verify one exact offline package-input directory with the strict npm graph gate',
        allow_abbrev=False)
    parser.add_argument('directory', type=Path, metavar='DIRECTORY')
    parser.add_argument('trusted_sha256', metavar='TRUSTED_SHA256')
    args = parser.parse_args(argv)

    try:
        if not SHA256_RE.fullmatch(args.trusted_sha256):
            raise InputError('TRUSTED_SHA256 is not a lowercase 64-digit hexadecimal digest')
        root = args.directory
        if not root.is_dir():
            raise InputError(f'DIRECTORY {root}: not a directory')
        node = resolve_tool('node')
        npm = resolve_tool('npm')
        here = Path(__file__).resolve().parent
        source_stdout = run_source_verifier(root, args.trusted_sha256, here / 'verify-package-inputs.py')
        graph_script = here / 'verify-npm-graph.cjs'
        if not graph_script.is_file():
            raise InputError(f'verify-npm-graph.cjs {graph_script}: missing sibling verifier')
        for label in ('global', 'home'):
            run_npm_graph(node, npm, graph_script, root / label, label)
    except ChildFailure as error:
        return fail(error, error.status)
    except InputError as error:
        return fail(error, 2)
    except VerificationError as error:
        return fail(error, 1)

    sys.stdout.buffer.write(source_stdout)
    return 0


if __name__ == '__main__':
    sys.exit(main())
