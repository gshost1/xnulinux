#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""scripts/trustcache-edit.py on small trust cache modules made here (v1 and v2, no Apple data): what list and has
print, what add writes (Apple's entries byte-identical, ours sorted in with the listed hash type, flags 0, category 0,
a new uuid) and every input it refuses without writing OUT; the cdhash, hash type and slice name cdhash prints for
synthetic signed Mach-O, fat and dyld cache files, and the reason it gives for each malformed one; a closed stdout
without a traceback.

    python3 tests/tools/test_trustcache_edit.py
"""
import hashlib
import json
import os
import re
import struct
import subprocess
import sys
import tempfile
import unittest

TOOL = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', '..', 'scripts', 'trustcache-edit.py')
UUID = bytes(range(16))


def h(byte):
    return bytes([byte]) * 20


def module(version, entries, uid=UUID):
    """entries: [(cdhash, hash_type, flags, category)], written in the order given."""
    body = b''.join(c + bytes([t, f]) + (bytes([cat, 0]) if version == 2 else b'') for c, t, f, cat in entries)
    return struct.pack('<I16sI', version, uid, len(entries)) + body


def parse(data):
    version, uid, count = struct.unpack_from('<I16sI', data, 0)
    size = 24 if version == 2 else 22
    assert len(data) == 24 + count * size, (len(data), count)
    return version, uid, [data[24 + i * size:24 + (i + 1) * size] for i in range(count)]


OLD = [(h(0x20), 1, 0, 3), (h(0x40), 2, 1, 0), (h(0x60), 2, 0, 5)]

ARM64, X86_64 = 0x100000c, 0x1000007
PTRAUTH_ABI = 0x80000000
SIG_AT = 0x1000


def code_dir(hash_type, ident=b'com.example.tool'):
    """A CodeDirectory blob: the 44-byte header, the identifier and one made-up code slot hash."""
    size = {1: 20, 2: 32, 3: 20, 4: 48}[hash_type]
    body = ident + b'\0' + bytes([hash_type]) * size
    return struct.pack('>9I4BI', 0xfade0c02, 44 + len(body), 0x20400, 0, 44 + len(ident) + 1, 44, 0, 1, 0x1000,
                       size, hash_type, 0, 12, 0) + body


def cdh(blob, alg='sha256'):
    return hashlib.new(alg, blob).digest()[:20].hex()


def super_blob(*slots):
    """An embedded signature SuperBlob of slots: [(slot type, blob)]."""
    index, off = b'', 12 + 8 * len(slots)
    for slot, blob in slots:
        index += struct.pack('>II', slot, off)
        off += len(blob)
    return struct.pack('>III', 0xfade0cc0, off, len(slots)) + index + b''.join(b for _, b in slots)


def macho(sig, cputype=ARM64, signed=True):
    """A thin 64-bit Mach-O: an LC_UUID, then an LC_CODE_SIGNATURE for sig at SIG_AT."""
    cmds = struct.pack('<II16s', 0x1b, 24, bytes(16))
    if signed:
        cmds += struct.pack('<IIII', 0x1d, 16, SIG_AT, len(sig))
    head = struct.pack('<8I', 0xfeedfacf, cputype, 0, 2, 2 if signed else 1, len(cmds), 0, 0) + cmds
    return head.ljust(SIG_AT, b'\0') + (sig if signed else b'')


def fat(magic, *slices):
    """A fat file of slices: [(cputype, thin Mach-O[, cpusubtype])], each at a 0x4000 boundary."""
    table, body, off = b'', b'', 0x4000
    for cputype, data, *subtype in slices:
        subtype = subtype[0] if subtype else 0
        if magic == 0xcafebabe:
            table += struct.pack('>IIIII', cputype, subtype, off, len(data), 14)
        else:
            table += struct.pack('>IIQQII', cputype, subtype, off, len(data), 14, 0)
        body += data.ljust(0x4000, b'\0')
        off += 0x4000
    return (struct.pack('>II', magic, len(slices)) + table).ljust(0x4000, b'\0') + body


def dyld(sig, off=0x4000, size=None):
    """A dyld shared cache header with codeSignatureOffset and codeSignatureSize set, sig at off."""
    head = b'dyld_v1  arm64e\0'.ljust(0x28, b'\0') + struct.pack('<QQ', off, len(sig) if size is None else size)
    return head.ljust(0x4000, b'\0') + sig


class TrustCacheEdit(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = self.tmp.name

    def tearDown(self):
        self.tmp.cleanup()

    def path(self, name, data=None):
        p = os.path.join(self.dir, name)
        if data is not None:
            with open(p, 'wb' if isinstance(data, bytes) else 'w') as f:
                f.write(data)
        return p

    def run_tool(self, *args, stdin=None, cwd=None):
        return subprocess.run([sys.executable, TOOL, *args], input=stdin, capture_output=True, text=True, cwd=cwd)

    def closed_stdout(self, *args, cwd=None):
        """Run the tool with its stdout a pipe whose reader is gone before it writes a byte."""
        read, write = os.pipe()
        os.close(read)
        try:
            return subprocess.run([sys.executable, TOOL, *args], stdout=write, stderr=subprocess.PIPE, text=True,
                                  cwd=cwd)
        finally:
            os.close(write)

    def refused(self, *args, stdin=None):
        before = set(os.listdir(self.dir))
        r = self.run_tool(*args, stdin=stdin)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertEqual(len(r.stderr.strip().splitlines()), 1, r.stderr)
        self.assertEqual(set(os.listdir(self.dir)), before)       # no OUT, no temporary file
        return r

    def test_list_v1_v2(self):
        for version in (1, 2):
            p = self.path(f'v{version}.bin', module(version, OLD))
            r = self.run_tool('list', p)
            self.assertEqual(r.returncode, 0, r.stderr)
            cat = (lambda c: f' cat={c}') if version == 2 else (lambda c: '')
            self.assertEqual(r.stdout.splitlines(), [
                f'trust cache v{version} uuid {UUID.hex()} 3 entries',
                f'{"20" * 20} type=1 flags=0{cat(3)}',
                f'{"40" * 20} type=2 flags=1{cat(0)}',
                f'{"60" * 20} type=2 flags=0{cat(5)}'])
            r = self.run_tool('list', '--count', p)
            self.assertEqual(r.stdout, f'trust cache v{version} uuid {UUID.hex()} 3 entries\n')

    def test_has(self):
        p = self.path('v2.bin', module(2, OLD))
        r = self.run_tool('has', p, '40' * 20, 'AA' * 20)
        self.assertEqual((r.returncode, r.stdout), (1, f'{"40" * 20} yes\n{"aa" * 20} no\n'))
        r = self.run_tool('has', p, '20' * 20, '60' * 20)
        self.assertEqual((r.returncode, r.stdout), (0, f'{"20" * 20} yes\n{"60" * 20} yes\n'))
        self.refused('has', p, '20' * 19)

    def add_three(self, version):
        src = module(version, OLD)
        inp = self.path('in.bin', src)
        out = self.path('out.bin')
        hashes = self.path('hashes.txt', f'# ours\n\n{"50" * 20} Library/A.dylib\n{"40" * 20} already/there\n'
                                         f'{"0A" * 20}   upper case  label\n{"ff" * 20} Library/Z\n')
        r = self.run_tool('add', '--manifest', self.path('m.json'), inp, out, hashes)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.splitlines(), [
            f'added {"50" * 20} Library/A.dylib',
            f'present {"40" * 20} already/there',
            f'added {"0a" * 20} upper case  label',
            f'added {"ff" * 20} Library/Z',
            f'{inp}: 3 entries -> {out}: 6 entries (3 added)'])
        with open(out, 'rb') as f:
            v, uid, entries = parse(f.read())
        self.assertEqual(v, version)
        self.assertNotEqual(uid, UUID)
        self.assertEqual([e[:20] for e in entries], [h(0x0a), h(0x20), h(0x40), h(0x50), h(0x60), h(0xff)])
        _, _, old = parse(src)
        self.assertEqual([entries[1], entries[2], entries[4]], old)
        tail = b'\x02\x00' + (b'\x00\x00' if version == 2 else b'')
        for e in (entries[0], entries[3], entries[5]):
            self.assertEqual(e[20:], tail)
        with open(self.path('m.json')) as f:
            self.assertEqual(json.load(f), [{'cdhash': '50' * 20, 'hash_type': 2, 'label': 'Library/A.dylib'},
                                            {'cdhash': '0a' * 20, 'hash_type': 2, 'label': 'upper case  label'},
                                            {'cdhash': 'ff' * 20, 'hash_type': 2, 'label': 'Library/Z'}])
        self.assertEqual(sorted(os.listdir(self.dir)), ['hashes.txt', 'in.bin', 'm.json', 'out.bin'])

    def test_add_v1(self):
        self.add_three(1)

    def test_add_v2(self):
        self.add_three(2)

    def test_add_into_empty_from_stdin(self):
        inp = self.path('in.bin', module(2, []))
        out = self.path('out.bin')
        r = self.run_tool('add', inp, out, '-', stdin=f'{"33" * 20} b\n{"11" * 20} a\n{"33" * 20} b again\n')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.splitlines()[-1], f'{inp}: 0 entries -> {out}: 2 entries (2 added)')
        with open(out, 'rb') as f:
            v, _, entries = parse(f.read())
        self.assertEqual((v, entries), (2, [h(0x11) + b'\x02\x00\x00\x00', h(0x33) + b'\x02\x00\x00\x00']))

    def test_refused_inputs(self):
        good = module(2, OLD)
        out = self.path('out.bin')
        hashes = self.path('hashes.txt', f'{"50" * 20} x\n')
        for name, data in [('v3.bin', module(3, [])), ('v0.bin', module(0, [])), ('short.bin', good[:20]),
                           ('trailing.bin', good + b'\x00'), ('cut.bin', good[:-1]),
                           ('unsorted.bin', module(2, [OLD[1], OLD[0]])),
                           ('dup.bin', module(2, [OLD[0], OLD[0]])), ('v1as2.bin', module(1, OLD)[:4] + module(2, OLD)[4:])]:
            self.refused('add', self.path(name, data), out, hashes)
            os.unlink(self.path(name))
            self.refused('list', self.path(name, data))
        inp = self.path('in.bin', good)
        for name, text in [('short.txt', f'{"50" * 19} x\n'), ('long.txt', f'{"50" * 21} x\n'),
                           ('nonhex.txt', f'{"5g" * 20} x\n'), ('glued.txt', f'{"50" * 20}x label\n'),
                           ('empty.txt', ''), ('comments.txt', '# nothing\n\n   \n')]:
            self.refused('add', inp, out, self.path(name, text))
        self.refused('add', inp, out, '-', stdin='')
        r = self.run_tool('add', '--man', self.path('m.json'), inp, out, hashes)   # no shortened options
        self.assertEqual(r.returncode, 2)
        self.assertIn('unrecognized arguments: --man', r.stderr)
        self.assertFalse(os.path.exists(out))

    def test_out_is_in(self):
        inp = self.path('in.bin', module(1, OLD))
        hashes = self.path('hashes.txt', f'{"50" * 20} x\n')
        link = self.path('link.bin')
        os.link(inp, link)
        for out in (inp, os.path.join(self.dir, '.', 'in.bin'), link):
            self.refused('add', inp, out, hashes)
        with open(inp, 'rb') as f:
            self.assertEqual(f.read(), module(1, OLD))

    def cdhash(self, *args):
        return self.run_tool('cdhash', *args)

    def test_cdhash_macho_sha256(self):
        cd = code_dir(2)
        p = self.path('tool', macho(super_blob((0, cd))))
        r = self.cdhash(p)
        self.assertEqual((r.returncode, r.stdout, r.stderr), (0, f'{cdh(cd)} {p}\n', ''))
        self.assertEqual(cdh(cd), hashlib.sha256(cd).hexdigest()[:40])

    def test_cdhash_best_directory_and_all(self):
        sha1, sha256 = code_dir(1), code_dir(2)
        reqs, cms = struct.pack('>III', 0xfade0c01, 12, 0), struct.pack('>II', 0xfade0b01, 8)
        p = self.path('two', macho(super_blob((0, sha1), (2, reqs), (0x1000, sha256), (0x10000, cms))))
        r = self.cdhash(p)
        self.assertEqual((r.returncode, r.stdout), (0, f'{cdh(sha256)} {p}\n'))
        r = self.cdhash('--all', p)
        self.assertEqual((r.returncode, r.stdout), (0, f'{cdh(sha1, "sha1")} {p} hashType=1\n'
                                                       f'{cdh(sha256)} {p} hashType=2\n'))
        trunc, sha384 = code_dir(3), code_dir(4)
        p = self.path('four', macho(super_blob((0, sha1), (0x1000, trunc), (0x1001, sha256), (0x1002, sha384))))
        self.assertEqual(self.cdhash(p).stdout, f'{cdh(sha384, "sha384")} hashType=4 {p}\n')
        p = self.path('three', macho(super_blob((0, sha1), (0x1000, trunc), (0x1001, sha256))))
        self.assertEqual(self.cdhash(p).stdout, f'{cdh(sha256)} {p}\n')
        p = self.path('bare', macho(sha256))
        self.assertEqual(self.cdhash(p).stdout, f'{cdh(sha256)} {p}\n')

    def test_cdhash_fat(self):
        arm, intel = code_dir(2, b'com.example.arm'), code_dir(2, b'com.example.intel')
        for magic in (0xcafebabe, 0xcafebabf):
            p = self.path(f'fat-{magic:x}', fat(magic, (ARM64, macho(super_blob((0, arm)), ARM64)),
                                                (X86_64, macho(super_blob((0, intel)), X86_64), 3)))
            r = self.cdhash(p)
            self.assertEqual((r.returncode, r.stdout, r.stderr),
                             (0, f'{cdh(arm)} {p} (arm64)\n{cdh(intel)} {p} (x86_64)\n', ''))

    def test_cdhash_fat_slice_names(self):
        arm, arme, odd = (code_dir(2, i) for i in (b'com.example.arm', b'com.example.arme', b'com.example.odd'))
        p = self.path('fat-names', fat(0xcafebabe, (ARM64, macho(super_blob((0, arm)), ARM64)),
                                       (ARM64, macho(super_blob((0, arme)), ARM64), PTRAUTH_ABI | 2),
                                       (0x12, macho(super_blob((0, odd)), 0x12), 0x45000005)))
        r = self.cdhash(p)
        self.assertEqual((r.returncode, r.stderr), (0, ''))
        self.assertEqual(r.stdout.splitlines(), [f'{cdh(arm)} {p} (arm64)', f'{cdh(arme)} {p} (arm64e)',
                                                 f'{cdh(odd)} {p} (0x12/0x5)'])

    def test_cdhash_dyld_cache(self):
        cd = code_dir(2, b'com.apple.dyld.cache.example')
        p = self.path('dyld_shared_cache_arm64e', dyld(super_blob((0, cd))))
        r = self.cdhash(p)
        self.assertEqual((r.returncode, r.stdout, r.stderr), (0, f'{cdh(cd)} {p}\n', ''))

    def test_cdhash_unsigned_beside_signed(self):
        cd = code_dir(2)
        unsigned = self.path('unsigned', macho(b'', signed=False))
        signed = self.path('signed', macho(super_blob((0, cd))))
        r = self.cdhash(unsigned, signed)
        self.assertEqual((r.returncode, r.stdout, r.stderr),
                         (1, f'{cdh(cd)} {signed}\n', f'{unsigned}: no LC_CODE_SIGNATURE\n'))

    def test_cdhash_malformed(self):
        cd = code_dir(2)
        good = macho(super_blob((0, cd)))
        count = bytearray(super_blob((0, cd)))
        struct.pack_into('>I', count, 8, 1 << 31)
        long_cd = bytearray(cd)
        struct.pack_into('>I', long_cd, 4, len(cd) + 1)
        odd_type = bytearray(cd)
        odd_type[37] = 9
        cmdsize0 = bytearray(good)
        struct.pack_into('<I', cmdsize0, 36, 0)
        far = bytearray(good)
        struct.pack_into('<I', far, 32 + 24 + 8, 0x100000)
        cases = {
            'cut-signature': good[:-1], 'dataoff-past-end': bytes(far), 'cmdsize-0': bytes(cmdsize0),
            'superblob-count-2^31': macho(bytes(count)),
            'zero-length-cd': macho(super_blob((0, struct.pack('>II', 0xfade0c02, 0)))),
            'cd-past-superblob': macho(super_blob((0, bytes(long_cd)))),
            'cd-slot-not-cd': macho(super_blob((0, struct.pack('>III', 0xfade0c01, 12, 0)))),
            'no-cd': macho(super_blob((2, struct.pack('>III', 0xfade0c01, 12, 0)))),
            'unknown-hashtype': macho(super_blob((0, bytes(odd_type)))),
            'empty-signature': macho(b''), 'not-a-blob': macho(b'\0' * 16),
            'empty': b'', 'short': b'\xcf\xfa\xed\xfe', 'text': b'hello world\n' * 4,
            'fat-cut': fat(0xcafebabe, (ARM64, good))[:0x4000 + len(good) - 1], 'fat-count-2^31': struct.pack('>II', 0xcafebabe, 1 << 31),
            'dyld-short': b'dyld_v1  arm64e\0', 'dyld-offset-past-end': dyld(super_blob((0, cd)), off=1 << 63),
            'dyld-size-past-end': dyld(super_blob((0, cd)), size=1 << 40),
        }
        for name, data in cases.items():
            with self.subTest(name):
                p = self.path(name, data)
                r = self.cdhash(p)
                self.assertEqual((r.returncode, r.stdout), (1, ''), r.stderr)
                self.assertNotIn('Traceback', r.stderr)
                self.assertRegex(r.stderr, rf'\A{re.escape(p)}( \(arm64\))?: \S[^\n]*\n\Z')
        missing = self.path('missing')
        r = self.cdhash(missing)
        self.assertEqual((r.returncode, r.stdout, r.stderr), (1, '', f'{missing}: No such file or directory\n'))

    def test_cdhash_into_add(self):
        a, b = code_dir(2, b'com.example.a'), code_dir(2, b'com.example.b')
        pa, pb = self.path('a', macho(super_blob((0, a)))), self.path('b', macho(super_blob((0, b))))
        r = self.cdhash(pa, pb)
        self.assertEqual(r.returncode, 0, r.stderr)
        inp, out = self.path('in.bin', module(2, OLD)), self.path('out.bin')
        r = self.run_tool('add', inp, out, '-', stdin=r.stdout)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.splitlines()[:2], [f'added {cdh(a)} {pa}', f'added {cdh(b)} {pb}'])
        with open(out, 'rb') as f:
            _, _, entries = parse(f.read())
        self.assertEqual({e[:20].hex() for e in entries} - {c.hex() for c, *_ in OLD}, {cdh(a), cdh(b)})

    def test_manifest_is_in_or_out(self):
        src = module(2, OLD)
        inp, out = self.path('in.bin', src), self.path('out.bin')
        hashes = self.path('hashes.txt', f'{"50" * 20} x\n')
        link = self.path('link.json')
        os.symlink(inp, link)
        for manifest in (out, inp, link):
            with self.subTest(manifest):
                self.refused('add', '--manifest', manifest, inp, out, hashes)
                with open(inp, 'rb') as f:
                    self.assertEqual(f.read(), src)
                self.assertFalse(os.path.exists(out))

    def test_cdhash_refuses_control_characters_in_path(self):
        cd = code_dir(2)
        good = self.path('good', macho(super_blob((0, cd))))
        evil = self.path('evil\n' + 'ab' * 20 + ' injected', macho(super_blob((0, cd))))
        r = self.cdhash(evil, good)
        self.assertEqual((r.returncode, r.stdout), (1, f'{cdh(cd)} {good}\n'))
        self.assertEqual(r.stderr, f'{evil!r}: the path holds a control or line-break character; not hashed\n')

    def test_add_refuses_control_characters_in_label(self):
        inp, out = self.path('in.bin', module(2, OLD)), self.path('out.bin')
        for name, label in [('cr.txt', 'a\rb'), ('ls.txt', 'a\u2028b'), ('ff.txt', 'a\x0cb'), ('nel.txt', 'a\x85b')]:
            with self.subTest(name):
                self.refused('add', inp, out, self.path(name, f'{"50" * 20} {label}\n'.encode()))
        self.refused('add', inp, out, '-', stdin=f'{"50" * 20} x\u2028{"ab" * 20} injected\n')

    def test_cdhash_hash_type_not_2_into_add(self):
        sha1, sha256, sha384 = code_dir(1, b'com.example.old'), code_dir(2, b'com.example.new'), code_dir(4)
        p1 = self.path('sha1', macho(super_blob((0, sha1))))
        p4 = self.path('sha384', macho(super_blob((0, sha256), (0x1000, sha384))))
        r = self.cdhash(p4, p1)
        self.assertEqual((r.returncode, r.stderr), (0, ''))
        self.assertEqual(r.stdout.splitlines(), [f'{cdh(sha384, "sha384")} hashType=4 {p4}',
                                                 f'{cdh(sha1, "sha1")} hashType=1 {p1}'])
        self.assertEqual(self.cdhash('--all', p1).stdout, f'{cdh(sha1, "sha1")} {p1} hashType=1\n')
        inp, out, manifest = self.path('in.bin', module(2, OLD)), self.path('out.bin'), self.path('m.json')
        r = self.run_tool('add', '--manifest', manifest, inp, out, '-', stdin=r.stdout + f'{"50" * 20} plain\n')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.splitlines()[:3], [f'added {cdh(sha384, "sha384")} hashType=4 {p4}',
                                                     f'added {cdh(sha1, "sha1")} hashType=1 {p1}',
                                                     f'added {"50" * 20} plain'])
        listed = self.run_tool('list', out).stdout
        for c, t in [(cdh(sha384, 'sha384'), 4), (cdh(sha1, 'sha1'), 1), ('50' * 20, 2)]:
            self.assertIn(f'{c} type={t} flags=0 cat=0\n', listed)
        with open(manifest) as f:
            self.assertEqual(json.load(f), [{'cdhash': cdh(sha384, 'sha384'), 'hash_type': 4, 'label': p4},
                                            {'cdhash': cdh(sha1, 'sha1'), 'hash_type': 1, 'label': p1},
                                            {'cdhash': '50' * 20, 'hash_type': 2, 'label': 'plain'}])

    def test_add_refuses_bad_hash_type(self):
        inp, out = self.path('in.bin', module(2, OLD)), self.path('out.bin')
        for name, word in [('nine.txt', 'hashType=9'), ('x.txt', 'hashType=x'), ('empty.txt', 'hashType='),
                           ('glued.txt', 'hashType=2label'), ('zero.txt', 'hashType=0')]:
            with self.subTest(name):
                hashes = self.path(name, f'{"50" * 20} ok\n{"60" * 20} {word} label\n')
                r = self.refused('add', '--manifest', self.path('m.json'), inp, out, hashes)
                self.assertTrue(r.stderr.startswith(f'trustcache-edit: {hashes}:2: '), r.stderr)
        r = self.run_tool('add', inp, out, '-', stdin=f'{"50" * 20} hashType=3\n')
        self.assertEqual((r.returncode, r.stdout.splitlines()[0]), (0, f'added {"50" * 20} hashType=3'), r.stderr)

    def test_closed_stdout_without_traceback(self):
        p = self.path('big.bin', module(2, [(struct.pack('>I', i).rjust(20, b'\0'), 2, 0, 0) for i in range(1000)]))
        read, write = os.pipe()
        os.close(read)                                    # the reader is gone before the tool writes a byte
        try:
            r = subprocess.run([sys.executable, TOOL, 'list', p], stdout=write, stderr=subprocess.PIPE, text=True)
        finally:
            os.close(write)
        self.assertEqual((r.returncode, r.stderr), (1, ''))

    def test_add_refusals_without_traceback(self):
        inp, out = self.path('in.bin', module(2, OLD)), self.path('out.bin')
        hashes = self.path('hashes.txt', f'{"50" * 20} x\n')
        missing = os.path.join(self.dir, 'no-such-folder', 'x')
        self.refused('add', inp, missing, hashes)
        self.refused('add', '--manifest', missing, inp, out, hashes)
        self.refused('add', inp, out, self.path('latin1.txt', f'{"50" * 20} caf\xe9\n'.encode('latin-1')))
        os.mkdir(self.path('folder'))
        r = self.refused('add', self.path('folder'), out, hashes)
        self.assertNotIn('Traceback', r.stderr)

    def test_add_output_mode_0644(self):
        inp, out, manifest = self.path('in.bin', module(2, OLD)), self.path('out.bin'), self.path('m.json')
        r = self.run_tool('add', '--manifest', manifest, inp, out, self.path('hashes.txt', f'{"50" * 20} x\n'))
        self.assertEqual(r.returncode, 0, r.stderr)
        for p in (out, manifest):
            self.assertEqual(os.stat(p).st_mode & 0o777, 0o644, p)

    def test_cdhash_superblob_shorter_than_signature(self):
        cd = code_dir(2)
        sig = super_blob((0, cd))
        p = self.path('padded', macho(sig + b'\xee' * 64))
        self.assertEqual((self.cdhash(p).returncode, self.cdhash(p).stdout), (0, f'{cdh(cd)} {p}\n'))
        long_cd = bytearray(sig)                          # the CodeDirectory runs into the bytes after the SuperBlob
        struct.pack_into('>I', long_cd, 20 + 4, len(cd) + 4)
        p = self.path('cd-past-superblob-length', macho(bytes(long_cd) + b'\xee' * 4))
        r = self.cdhash(p)
        self.assertEqual((r.returncode, r.stdout), (1, ''), r.stderr)

    def test_cdhash_slot_0x1004(self):
        cd = code_dir(2)
        p = self.path('slot1004', macho(super_blob((0x1004, cd))))
        self.assertEqual(self.cdhash(p).stdout, f'{cdh(cd)} {p}\n')

    def test_cdhash_file_named_like_the_type_word_into_add(self):
        names = ['hashType=1 x', 'hashType=2', 'hashType=9', ' hashType=1 y']    # (add strips a label's blanks)
        cds = [code_dir(2, f'com.example.{i}'.encode()) for i in range(len(names))]
        for name, cd in zip(names, cds):
            self.path(name, macho(super_blob((0, cd))))
        r = self.run_tool('cdhash', *names, cwd=self.dir)
        self.assertEqual((r.returncode, r.stderr), (0, ''))
        self.assertEqual(r.stdout.splitlines(), [f'{cdh(cd)} hashType=2 {n}' for n, cd in zip(names, cds)])
        inp, out, manifest = self.path('in.bin', module(2, OLD)), self.path('out.bin'), self.path('m.json')
        r = self.run_tool('add', '--manifest', manifest, inp, out, '-', stdin=r.stdout)
        self.assertEqual((r.returncode, r.stderr), (0, ''))
        listed = self.run_tool('list', out).stdout
        for cd in cds:
            self.assertIn(f'{cdh(cd)} type=2 flags=0 cat=0\n', listed)
        with open(manifest) as f:
            self.assertEqual(json.load(f), [{'cdhash': cdh(cd), 'hash_type': 2, 'label': n.strip()}
                                            for n, cd in zip(names, cds)])

    def test_cdhash_closed_stdout_blames_no_file(self):
        self.path('f', macho(super_blob((0, code_dir(2)))))
        r = self.closed_stdout('cdhash', *['f'] * 4000, cwd=self.dir)      # 4000 * 43 bytes, past any stdout buffer
        self.assertEqual((r.returncode, r.stderr), (1, ''))

    def test_add_closed_stdout_writes_out_whole(self):
        inp, out = self.path('in.bin', module(2, OLD)), self.path('out.bin')
        hashes = self.path('hashes.txt', ''.join(f'{"10" * 16}{i:08x} file{i}\n' for i in range(3000)))
        r = self.closed_stdout('add', inp, out, hashes)                  # about 160 KB of added lines
        self.assertEqual((r.returncode, r.stderr), (1, ''))
        self.assertRegex(self.run_tool('list', '--count', out).stdout,
                         r'\Atrust cache v2 uuid [0-9a-f]{32} 3003 entries\n\Z')
        self.assertEqual(sorted(os.listdir(self.dir)), ['hashes.txt', 'in.bin', 'out.bin'])

    def test_add_v1_hash_type_1(self):
        inp, out = self.path('in.bin', module(1, OLD)), self.path('out.bin')
        r = self.run_tool('add', inp, out, '-', stdin=f'{"50" * 20} hashType=1 old\n')
        self.assertEqual((r.returncode, r.stderr), (0, ''))
        with open(out, 'rb') as f:
            v, _, entries = parse(f.read())
        self.assertEqual((v, entries[2]), (1, h(0x50) + b'\x01\x00'))

if __name__ == '__main__':
    unittest.main()
