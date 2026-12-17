#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""scripts/kc-amfi-platform.py: it changes a kernel collection only as asked. With no flag the file stays as it is
(it need not even be a collection); the old positional form `KC VERSION` is refused; on a stand-in collection made here
(a Mach-O header, three segments, AMFI's two messages, its platform-version accessor and the version-restriction check
written as numbers, at a kernel's addresses) `--platform` changes the global only and `--allow-version-restriction` the
check's tbnz only. --platform takes 1 to 99 and nothing else, shortened options are refused, and the texts that call
the kit's collection vm-xnu-rebuild.sh's say for which AMFI settings. --status says which state each of the two places
is in (and the word at the check's fast path) without changing the file, even a read-only one; a tbnz there reads as
enforced only when it jumps past the fast path's ret, always-allows when it lands on mov w0, #1, not-found when it
lands on the ret, jumps to itself or backward; with --require-unpatched N it exits 1 unless both are unpatched for N.

    python3 tests/tools/test_kc_amfi_platform.py
"""
import hashlib
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', '..')
TOOL = os.path.join(ROOT, 'scripts', 'kc-amfi-platform.py')
TEXT, EXEC, DATA = 0xfffffff007004000, 0xfffffff007f9c000, 0xfffffff008100000  # file offsets 0, 0x4000, 0x8000
MESSAGE = b'%s: platformVersion %u is lower than expected version %u.'
VR_MESSAGE = b'%s: %s disallowed without correct com.apple.private.amfi.version-restriction entitlement version'
MESSAGE_AT, VR_MESSAGE_AT = TEXT + 0x400, TEXT + 0x480
GLOBAL = DATA + 0x2c8
START = EXEC + 0xc20
BTI_C, NOP, RET = 0xd503245f, 0xd503201f, 0xd65f03c0
TBNZ_W1 = 0x37d00061                                    # tbnz w1, #26, .+12: the fast path in macOS 27.2


def at(i):
    return START + 4 * i


def bl(i, target):
    return 0x94000000 | ((target - at(i)) >> 2 & (1 << 26) - 1)


def adrp(i, rd, target):
    pages = ((target & ~0xfff) - (at(i) & ~0xfff)) >> 12 & (1 << 21) - 1
    return 0x90000000 | (pages & 3) << 29 | (pages >> 2) << 5 | rd


def add(rd, rn, imm):
    return 0x91000000 | imm << 10 | rn << 5 | rd


ACCESSOR, CHECK = at(0), at(4)                          # the two functions the callers below reach


def code():
    return [
        BTI_C, adrp(1, 8, GLOBAL), 0xb9400100 | (GLOBAL & 0xfff) // 4 << 10, RET,     # ldr w0, [x8, #off]
        BTI_C, TBNZ_W1, 0x52800020, RET,                                               # mov w0, #1
        bl(8, ACCESSOR), NOP, adrp(10, 3, MESSAGE_AT), add(3, 3, MESSAGE_AT & 0xfff),
        bl(12, CHECK), 0x37000040, adrp(14, 3, VR_MESSAGE_AT), add(3, 3, VR_MESSAGE_AT & 0xfff),  # tbnz w0, #0
    ]


def collection(path, version=26):
    segs = [(b'__TEXT', TEXT, 0), (b'__TEXT_EXEC', EXEC, 0x4000), (b'__DATA', DATA, 0x8000)]
    cmds = b''.join(struct.pack('<II16s4Q4I', 0x19, 72, name, va, 0x4000, off, 0x4000, 5, 5, 0, 0)
                    for name, va, off in segs)
    d = bytearray(0xc000)
    d[0:32 + len(cmds)] = struct.pack('<8I', 0xfeedfacf, 0x100000c, 2, 12, len(segs), len(cmds), 0, 0) + cmds
    for va, s in ((MESSAGE_AT, MESSAGE), (VR_MESSAGE_AT, VR_MESSAGE)):
        d[va - TEXT:va - TEXT + len(s) + 1] = s + b'\0'
    words = code()
    d[0x4c20:0x4c20 + 4 * len(words)] = struct.pack(f'<{len(words)}I', *words)
    struct.pack_into('<I', d, 0x8000 + GLOBAL - DATA, version)
    with open(path, 'wb') as f:
        f.write(d)
    return bytes(d)


def run(*args):
    return subprocess.run([sys.executable, TOOL] + list(args), capture_output=True, text=True)


class KcAmfiPlatform(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)
        self.kc = os.path.join(self.dir, 'kc')

    def changed(self, before):
        """The file offsets of the 32-bit words that differ from before, and the words now there."""
        after = Path(self.kc).read_bytes()
        self.assertEqual(len(after), len(before))
        return {o: struct.unpack_from('<I', after, o)[0]
                for o in range(0, len(after), 4) if after[o:o + 4] != before[o:o + 4]}

    def test_nothing_asked_leaves_any_file_as_it_is(self):
        before = bytes(range(256)) * 7
        with open(self.kc, 'wb') as f:
            f.write(before)
        r = run(self.kc)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout, f'kc-amfi-platform: nothing asked: {self.kc} left as it is\n')
        self.assertEqual(Path(self.kc).read_bytes(), before)

    def test_the_old_positional_version_is_refused(self):
        before = collection(self.kc)
        r = run(self.kc, '27')
        self.assertEqual(r.returncode, 2)
        self.assertIn('usage:', r.stderr)
        self.assertEqual(Path(self.kc).read_bytes(), before)

    def test_platform_changes_the_global_only(self):
        before = collection(self.kc)
        r = run(self.kc, '--platform', '27')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout, 'kc-amfi-platform: AMFI expected platform version at %#x: 26 -> 27\n' % GLOBAL)
        self.assertEqual(self.changed(before), {0x8000 + GLOBAL - DATA: 27})

    def test_allow_version_restriction_changes_the_tbnz_only(self):
        before = collection(self.kc)
        r = run(self.kc, '--allow-version-restriction')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout,
                         'kc-amfi-platform: AMFI version-restriction check at %#x: always allows\n' % (CHECK + 4))
        self.assertEqual(self.changed(before), {0x4000 + CHECK + 4 - EXEC: NOP})

    def test_both_asked_changes_both(self):
        before = collection(self.kc)
        r = run(self.kc, '--platform', '27', '--allow-version-restriction')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.changed(before), {0x8000 + GLOBAL - DATA: 27, 0x4000 + CHECK + 4 - EXEC: NOP})

    def test_platform_outside_1_to_99_or_not_a_number_is_refused(self):
        before = collection(self.kc)
        for n in ('0', '-1', '100', 'abc'):
            with self.subTest(n=n):
                r = run(self.kc, '--platform', n)
                self.assertEqual(r.returncode, 2)
                self.assertEqual(r.stderr, f"kc-amfi-platform: --platform is an integer from 1 to 99, not '{n}'\n")
                self.assertEqual(Path(self.kc).read_bytes(), before)

    def test_platform_1_and_99_are_written(self):
        for n in (1, 99):
            with self.subTest(n=n):
                before = collection(self.kc)
                r = run(self.kc, '--platform', str(n))
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual(self.changed(before), {0x8000 + GLOBAL - DATA: n})

    def test_shortened_options_are_refused(self):
        before = collection(self.kc)
        for args in (('--plat', '26'), ('--allow',)):
            with self.subTest(args=args):
                r = run(self.kc, *args)
                self.assertEqual(r.returncode, 2)
                self.assertIn('unrecognized arguments', r.stderr)
                self.assertEqual(Path(self.kc).read_bytes(), before)


class KcAmfiStatus(unittest.TestCase):
    STATES = {  # how the collection is made from a fresh one (platform 27) -> the status it then has
        'fresh': ((), 27, 'enforced', '0x%08x' % TBNZ_W1),
        'platform 26': (('--platform', '26'), 26, 'enforced', '0x%08x' % TBNZ_W1),
        'allowed': (('--allow-version-restriction',), 27, 'always-allows', '0x%08x' % NOP),
        'both': (('--platform', '26', '--allow-version-restriction'), 26, 'always-allows', '0x%08x' % NOP),
        'no check': (None, 27, 'not-found', '-'),
    }
    SLOT = 0x4000 + CHECK + 4 - EXEC

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)
        self.kc = os.path.join(self.dir, 'kc')

    def make(self, state):
        collection(self.kc, 27)
        args = self.STATES[state][0]
        if args is None:  # without the version-restriction message the check is not found
            with open(self.kc, 'r+b') as f:
                f.seek(VR_MESSAGE_AT - TEXT)
                f.write(bytes(len(VR_MESSAGE)))
        elif args:
            r = run(self.kc, *args)
            self.assertEqual(r.returncode, 0, r.stderr)
        os.utime(self.kc, ns=(1_000_000_000_000_000_000, 1_000_000_000_000_000_000))

    def fingerprint(self):
        st = os.stat(self.kc)
        with open(self.kc, 'rb') as f:
            return hashlib.sha256(f.read()).hexdigest(), st.st_mtime_ns, st.st_mode

    def test_status_names_each_state_and_changes_nothing(self):
        for state, (_args, n, restriction, w) in self.STATES.items():
            with self.subTest(state=state):
                self.make(state)
                before = self.fingerprint()
                r = run(self.kc, '--status')
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual(r.stdout,
                                 f'kc-amfi-platform: status: platform={n} version_restriction={restriction} word={w}\n')
                self.assertEqual(r.stderr, '')
                self.assertEqual(self.fingerprint(), before)

    def test_require_unpatched_passes_only_the_fresh_collection(self):
        differs = {'platform 26': 'platform=26, not 27',
                   'allowed': 'version_restriction=always-allows, not enforced',
                   'both': 'platform=26, not 27; version_restriction=always-allows, not enforced',
                   'no check': 'version_restriction=not-found, not enforced'}
        for state, (_args, n, restriction, w) in self.STATES.items():
            with self.subTest(state=state):
                self.make(state)
                before = self.fingerprint()
                r = run(self.kc, '--status', '--require-unpatched', '27')
                self.assertEqual(r.stdout,
                                 f'kc-amfi-platform: status: platform={n} version_restriction={restriction} word={w}\n')
                if state == 'fresh':
                    self.assertEqual((r.returncode, r.stderr), (0, ''))
                else:
                    self.assertEqual(r.returncode, 1)
                    self.assertEqual(r.stderr,
                                     f'kc-amfi-platform: differs from the unpatched state for platform 27: '
                                     f'{differs[state]}\n')
                self.assertEqual(self.fingerprint(), before)

    def test_require_unpatched_with_the_wrong_n_fails(self):
        self.make('fresh')
        r = run(self.kc, '--status', '--require-unpatched', '26')
        self.assertEqual(r.returncode, 1)
        self.assertEqual(r.stderr,
                         'kc-amfi-platform: differs from the unpatched state for platform 26: platform=27, not 26\n')

    def test_a_tbnz_past_the_ret_is_enforced(self):
        self.slot_reads({  # word at the fast path -> status, and whether --require-unpatched 27 passes
            0x37d00061: ('enforced', True),         # tbnz w1, #26, .+12: macOS 27.2's word, just past the ret
            0x37180081: ('enforced', True),         # tbnz w1, #3, .+16: another bit, a farther forward target
            0x372bffe1: ('enforced', True),         # tbnz w1, #5, .+0x7ffc: the largest forward offset
            0xb7000061: ('enforced', True),         # tbnz x1, #32, .+12: the 64-bit form
        })

    def test_a_tbnz_onto_the_allow_path_itself_or_backward_is_not_enforced(self):
        self.slot_reads({
            0x37280021: ('always-allows', False),   # tbnz w1, #5, .+4: falls through to mov w0, #1 like the nop
            0x37280041: ('not-found', False),       # tbnz w1, #5, .+8: lands on the ret, skipping mov w0, #1
            0x37280001: ('not-found', False),       # tbnz w1, #5, .: jumps to itself
            0x372fffe1: ('not-found', False),       # tbnz w1, #5, .-4: backward, out of the function
            0x372c0001: ('not-found', False),       # tbnz w1, #5, .-0x8000: the most negative offset
        })

    def slot_reads(self, cases):
        for w, (restriction, passes) in cases.items():
            with self.subTest(word=hex(w)):
                self.make('fresh')
                with open(self.kc, 'r+b') as f:
                    f.seek(self.SLOT)
                    f.write(struct.pack('<I', w))
                before = self.fingerprint()
                r = run(self.kc, '--status', '--require-unpatched', '27')
                self.assertEqual(r.stdout, 'kc-amfi-platform: status: platform=27 '
                                           f'version_restriction={restriction} word=0x{w:08x}\n')
                if passes:
                    self.assertEqual((r.returncode, r.stderr), (0, ''))
                else:
                    self.assertEqual(r.returncode, 1)
                    self.assertEqual(r.stderr, 'kc-amfi-platform: differs from the unpatched state for platform 27: '
                                               f'version_restriction={restriction}, not enforced\n')
                self.assertEqual(self.fingerprint(), before)

    def test_status_reads_a_read_only_file(self):
        self.make('fresh')
        os.chmod(self.kc, 0o444)
        before = self.fingerprint()
        r = run(self.kc, '--status', '--require-unpatched', '27')
        self.assertEqual((r.returncode, r.stderr), (0, ''))
        self.assertEqual(r.stdout,
                         'kc-amfi-platform: status: platform=27 version_restriction=enforced word=0x%08x\n' % TBNZ_W1)
        self.assertEqual(self.fingerprint(), before)

    def test_require_unpatched_outside_1_to_99_is_refused(self):
        self.make('fresh')
        for n in ('0', '100', 'abc'):
            with self.subTest(n=n):
                r = run(self.kc, '--status', '--require-unpatched', n)
                self.assertEqual(r.returncode, 2)
                self.assertEqual(r.stdout, '')
                self.assertEqual(r.stderr,
                                 f"kc-amfi-platform: --require-unpatched is an integer from 1 to 99, not '{n}'\n")

    def test_refused_combinations_neither_read_nor_write(self):
        self.make('fresh')
        before = self.fingerprint()
        for args in (('--status', '--platform', '26'), ('--status', '--allow-version-restriction'),
                     ('--require-unpatched', '27'), ('--platform', '26', '--require-unpatched', '27')):
            with self.subTest(args=args):
                r = run(self.kc, *args)
                self.assertEqual(r.returncode, 2)
                self.assertEqual(r.stdout, '')
                self.assertIn('kc-amfi-platform: ', r.stderr)
                self.assertEqual(self.fingerprint(), before)
        r = run(os.path.join(self.dir, 'missing'), '--status', '--platform', '26')  # refused before the file is opened
        self.assertEqual(r.returncode, 2)
        self.assertIn('--status changes nothing', r.stderr)

    def test_shortened_switches_are_refused(self):
        self.make('fresh')
        for args in (('--stat',), ('--status', '--require', '27')):
            with self.subTest(args=args):
                r = run(self.kc, *args)
                self.assertEqual(r.returncode, 2)
                self.assertIn('unrecognized arguments', r.stderr)

    def test_status_fails_as_the_write_mode_does(self):
        collection(self.kc, 27)
        with open(self.kc, 'r+b') as f:  # without the platform version message
            f.seek(MESSAGE_AT - TEXT)
            f.write(bytes(len(MESSAGE)))
        for args in (('--status',), ('--status', '--require-unpatched', '27'), ('--platform', '26')):
            with self.subTest(args=args):
                r = run(self.kc, *args)
                self.assertEqual(r.returncode, 1)
                self.assertEqual(r.stderr, 'kc-amfi-platform: AMFI platform version message not found\n')
        collection(self.kc, 7)
        for args in (('--status',), ('--platform', '26')):
            with self.subTest(args=args):
                r = run(self.kc, *args)
                self.assertEqual(r.returncode, 1)
                self.assertEqual(r.stderr,
                                 'kc-amfi-platform: implausible expected platform version 7 at %#x\n' % GLOBAL)


class KitCollectionTexts(unittest.TestCase):
    """link.sh patches AMFI's two words always, vm-xnu-rebuild.sh only when asked: a text that calls the kit's
    collection vm-xnu-rebuild.sh's says that holds with AMFI_VERSION_RESTRICTION=off (and the kit's AMFI_PLATFORM)."""

    def test_each_claim_names_the_amfi_settings(self):
        for rel in ('scripts/apple-kc/link.sh', 'scripts/apple-kc/package.sh', 'docs/free-kc.md'):
            with self.subTest(rel=rel):
                text = ' '.join(' '.join(line.lstrip('#').split()) for line in Path(ROOT, rel).read_text().splitlines())
                claims = [c for c in re.split(r'(?<=\.) ', text)
                          if 'vm-xnu-rebuild.sh' in c and ('byte for byte' in c or 'same collection' in c)]
                self.assertTrue(claims)
                for c in claims:
                    self.assertIn('AMFI_PLATFORM=', c)
                    self.assertIn('AMFI_VERSION_RESTRICTION=off', c)


if __name__ == '__main__':
    unittest.main()
