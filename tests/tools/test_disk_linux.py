#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""tools/cloud/vm/disk_linux.py without a disk: which files verify looks for on the Data volume for each kind of disk the
factory makes, the rsync options of the OS cryptex's merge, which System files it keeps and when that stops the build,
and the Mach-O architecture check of the System volume's libraries. The rest of the file needs root, loop devices and
the APFS driver.

    python3 tests/tools/test_disk_linux.py
"""
import contextlib
import importlib.util
import io
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', '..', 'tools', 'cloud', 'vm', 'disk_linux.py')
spec = importlib.util.spec_from_file_location('disk_linux', PATH)
dl = importlib.util.module_from_spec(spec)
spec.loader.exec_module(dl)
PLUGIN = 'Library/GPUBundles/XnuCpuMetal.bundle/Contents/MacOS/XnuCpuMetal'
STATE = 'private/var/db/xnu-mode.state'


def put(root, rel, data=b'x'):
    path = Path(root) / rel.lstrip('/')
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


class TestVerifyPaths(unittest.TestCase):
    def test_desktop_disk_has_the_plugin_and_no_mode_state(self):
        d = dl.verify_paths('xnu', 'off', '/b/XnuCpuMetal.bundle', None)['D']
        self.assertIn(PLUGIN, d)
        self.assertNotIn(STATE, d)
        self.assertIn('private/var/db/dslocal/nodes/Default/users/xnu.plist', d)

    def test_headless_disk_without_a_bundle_is_not_asked_for_one(self):
        d = dl.verify_paths('xnu', 'on', None, None)['D']
        self.assertNotIn(PLUGIN, d)
        self.assertIn(STATE, d)

    def test_headless_disk_with_a_bundle_must_have_it(self):
        # the iOS Simulator's disk: headless, and the CPU Metal plugin it renders through
        d = dl.verify_paths('xnu', 'on', '/b/XnuCpuMetal.bundle', None)['D']
        self.assertIn(PLUGIN, d)
        self.assertIn(STATE, d)

    def test_guest_tools(self):
        self.assertIn('usr/local/bin/xnu-mode', dl.verify_paths('xnu', 'on', None, '/gt')['D'])
        self.assertNotIn('usr/local/bin/xnu-mode', dl.verify_paths('xnu', 'on', None, None)['D'])

    def test_has_gpu_bundle(self):
        self.assertEqual([dl.has_gpu_bundle(h, b) for h, b in (('off', None), ('off', '/b'), ('on', None), ('on', '/b'))],
                         [True, True, False, True])


class TestCryptexMerge(unittest.TestCase):
    EXCLUDES = ['/System/Library/dyld/dyld_shared_cache_x86_64*', '/System/Library/dyld/aot_shared_cache*']

    def setUp(self):
        self.environ = os.environ.copy()
        self.cwd = os.getcwd()
        self.sys_path = sys.path[:]
        self.addCleanup(self.restore_process)

    def restore_process(self):
        os.environ.clear()
        os.environ.update(self.environ)
        os.chdir(self.cwd)
        sys.path[:] = self.sys_path

    def sudo_shim(self, root):
        bindir = Path(root) / 'bin'
        bindir.mkdir()
        shim = bindir / 'sudo'
        shim.write_text('#!/bin/sh\n[ "$1" = -n ] && shift\n'
                        f'printf \'%s\\n\' "$1 $2 $3" >> {shlex.quote(str(root / "sudo.log"))}\n'
                        'exec "$@"\n')
        shim.chmod(0o755)
        os.environ['PATH'] = f"{bindir}:{os.environ['PATH']}"

    def test_the_system_merge_keeps_the_system_volumes_files(self):
        merge = ['rsync', '-aH', '--numeric-ids', f'--exclude={self.EXCLUDES[0]}', f'--exclude={self.EXCLUDES[1]}', 'c/', 's/']
        out = dl.rsync_args(merge, self.EXCLUDES)
        # not --ignore-existing: System's symlinks into the cryptex (Safari's frameworks) must still become its directories
        self.assertNotIn('--ignore-existing', out)
        self.assertIn(dl.KEEP_FROM, out)
        self.assertEqual((out[0], out[1], out[-2:]), ('rsync', '-X', ['c/', 's/']))

    def test_kept_files_are_matched_exactly(self):
        self.assertEqual(dl.exclude_lines(['/usr/lib/system/libsystem_kernel.dylib', 'a/b[1]*?.x']),
                         '/usr/lib/system/libsystem_kernel.dylib\n/a/b\\[1]\\*\\?.x\n')
        self.assertEqual(dl.exclude_lines(['back\\slash', 'back\\sl*sh']), '/back\\slash\n/back\\\\sl\\*sh\n')
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            dl.exclude_lines(['new\nline'])
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            dl.exclude_lines(['cr\rx'])
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            dl.exclude_lines(['/' + '*' * 2100])
        self.assertEqual(dl.exclude_lines(['/' + 'a' * 4094]), '/' + 'a' * 4094 + '\n')

    @unittest.skipUnless(shutil.which('rsync'), 'rsync is not installed')
    def test_rsync_keeps_system_files_whose_names_have_backslashes(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            c, s = root / 'c', root / 's'
            for name in ('back\\slash', 'back\\sl*sh'):
                put(c, name, b'cryptex')
                put(s, name, b'system')
            keep = root / 'keep.txt'
            keep.write_text(dl.exclude_lines(['/back\\slash', '/back\\sl*sh']))
            subprocess.run(['rsync', '-aH', '--numeric-ids', f'--exclude-from={keep}', str(c) + '/', str(s) + '/'], check=True)
            self.assertEqual((s / 'back\\slash').read_bytes(), b'system')
            self.assertEqual((s / 'back\\sl*sh').read_bytes(), b'system')

    def test_regular_in_both_skips_symlinks_and_lists_differing_copies(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            c, s = root / 'c', root / 's'
            c.mkdir(); s.mkdir()
            put(c, 'plain', b'same'); put(s, 'plain', b'same')
            put(c, 'diffbytes', b'aaaa'); put(s, 'diffbytes', b'bbbb')
            put(c, 'diffsize', b'x'); put(s, 'diffsize', b'xx')
            put(c, 'conly')
            put(c, 'linkfile'); put(s, 'realfile'); os.symlink('realfile', s / 'linkfile')
            put(s, 'csymlink'); put(c, 'real'); os.symlink('real', c / 'csymlink')
            put(c, 'realdir/f'); put(s, 'realtarget/f'); os.symlink('realtarget', s / 'realdir')
            holder = root / 'holder'
            put(c, 'absdir/f'); put(holder, 'f'); os.symlink(str(holder), s / 'absdir')

            kept, differing = dl.regular_in_both(str(c), str(s))
            self.assertEqual(kept, ['/diffbytes', '/diffsize', '/plain'])
            self.assertEqual(differing, [['/diffbytes', 4, 4], ['/diffsize', 2, 1]])

    def test_load_droidvm_wires_the_keep_list_into_the_system_merge(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self.sudo_shim(root)
            dvm, artifacts, shim = root / 'dvm', root / 'artifacts', root / 'shim'
            (dvm / 'scripts').mkdir(parents=True)
            artifacts.mkdir()
            (dvm / 'scripts/make-macos-disk.py').write_text(
                "CRYPTEX_EXCLUDES = ['/x*']\nOTHER_VOLUMES = []\nCALLS = []\n"
                "def sudo(*command, **options):\n    CALLS.append(list(command))\n")
            c, s = root / 'c', root / 's'
            put(c, 'plain', b'same'); put(s, 'plain', b'same')

            mk = dl.load_droidvm(dvm, artifacts, shim)
            mk.sudo('rsync', '-aH', '--numeric-ids', '--exclude=/x*', str(c) + '/', str(s) + '/')

            self.assertEqual(len(mk.CALLS), 1)
            command = mk.CALLS[0]
            self.assertNotIn(dl.KEEP_FROM, command)
            self.assertIn(f'--exclude-from={shim}/cryptex-keep.txt', command)
            self.assertEqual(command[-2:], [str(c) + '/', str(s) + '/'])
            self.assertEqual((shim / 'cryptex-keep.txt').read_text(),
                             dl.exclude_lines(dl.regular_in_both(str(c), str(s))[0]))

    def test_unexpected_differing_allows_the_listed_paths(self):
        paths = [
            '/System/Library/Extensions/AGXMetalG18G.bundle/Contents/Resources/Archive_release.metallib',
            '/System/Library/Extensions/AGXMetalG18G.bundle/Contents/Resources/Archive_release_gen3.metallib',
            '/System/Library/Frameworks/QuartzCore.framework/Versions/A/Resources/default.metallib',
            '/System/Library/PrivateFrameworks/DesignLibrary.framework/SiriWaveArchive.metallib',
            '/usr/lib/system/libsystem_kernel.dylib',
        ]
        self.assertEqual(dl.unexpected_differing(paths), [])

    def test_unexpected_differing_returns_unlisted_paths_in_order(self):
        paths = [
            '/System/Library/Extensions/AGXMetalG18G.bundle/Contents/Resources/Archive_debug.metallib',
            '/System/Library/Frameworks/QuartzCore.framework/Versions/A/Resources/default.metallib.bak',
            '/usr/libexec/x',
        ]
        self.assertEqual(dl.unexpected_differing(paths), paths)

    def test_keep_system_files_allows_the_four_differing_metal_archives(self):
        paths = [
            'System/Library/Extensions/AGXMetalG18G.bundle/Contents/Resources/Archive_release.metallib',
            'System/Library/Extensions/AGXMetalG18G.bundle/Contents/Resources/Archive_release_gen3.metallib',
            'System/Library/Frameworks/QuartzCore.framework/Versions/A/Resources/default.metallib',
            'System/Library/PrivateFrameworks/DesignLibrary.framework/SiriWaveArchive.metallib',
        ]
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self.sudo_shim(root)
            c, s = root / 'c', root / 's'
            for rel in paths:
                put(c, rel, b'cryptex')
                put(s, rel, b'system')
            with contextlib.redirect_stdout(io.StringIO()):
                dl.keep_system_files(str(c), str(s), root / 'keep.txt')

            put(c, 'System/Library/Extensions/AGXMetalG18G.bundle/Contents/Resources/Archive_debug.metallib', b'cryptex')
            put(s, 'System/Library/Extensions/AGXMetalG18G.bundle/Contents/Resources/Archive_debug.metallib', b'system')
            err = io.StringIO()
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err), self.assertRaises(SystemExit):
                dl.keep_system_files(str(c), str(s), root / 'keep.txt')
            self.assertIn('/System/Library/Extensions/AGXMetalG18G.bundle/Contents/Resources/Archive_debug.metallib', err.getvalue())
            for rel in paths:
                self.assertNotIn('/' + rel, err.getvalue())

    def test_keep_system_files_allows_differing_usr_lib_files_and_logs_them(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self.sudo_shim(root)
            c, s = root / 'c', root / 's'
            put(c, 'usr/lib/x.dylib', b'cryptex'); put(s, 'usr/lib/x.dylib', b'system')
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                dl.keep_system_files(str(c), str(s), root / 'keep.txt')
            self.assertIn('1 of them differ:', out.getvalue())
            self.assertIn('  /usr/lib/x.dylib: System 6 B, cryptex 7 B, allowed', out.getvalue())
            self.assertIn('python3 -I -c', (root / 'sudo.log').read_text().splitlines())

    def test_keep_system_files_refuses_a_differing_file_outside_usr_lib(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self.sudo_shim(root)
            c, s = root / 'c', root / 's'
            put(c, 'System/Library/x.plist', b'cryptex'); put(s, 'System/Library/x.plist', b'system')
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), self.assertRaises(SystemExit):
                dl.keep_system_files(str(c), str(s), root / 'keep.txt')
            self.assertIn('/System/Library/x.plist (System 6 B, cryptex 7 B)', err.getvalue())
            self.assertIn('compare the two copies', err.getvalue())
            self.assertIn('add the path to ALLOWED_DIFFERING', err.getvalue())
            self.assertIn('keep rule (regular_in_both) needs a change', err.getvalue())
            self.assertNotIn('8 libraries', err.getvalue())
            self.assertIn('unexpected', out.getvalue())

    def test_keep_system_files_isolated_python_ignores_a_cwd_json_py(self):
        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as cwd:
            root = Path(td)
            self.sudo_shim(root)
            c, s = root / 'c', root / 's'
            put(c, 'usr/lib/x.dylib', b'cryptex')
            put(s, 'usr/lib/x.dylib', b'system')
            Path(cwd, 'json.py').write_text("raise SystemExit('cwd json.py imported')\n")
            os.chdir(cwd)
            with contextlib.redirect_stdout(io.StringIO()):
                dl.keep_system_files(str(c), str(s), root / 'keep.txt')

    def test_root_python_runs_isolated(self):
        with tempfile.TemporaryDirectory() as td:
            self.sudo_shim(Path(td))
            out = dl.root_python('import sys; print(sys.flags.isolated)', capture_output=True, text=True, check=True)
            self.assertEqual(out.stdout, '1\n')

    def test_keep_system_files_allows_identical_files_outside_usr_lib(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self.sudo_shim(root)
            c, s = root / 'c', root / 's'
            put(c, 'System/Library/x.plist', b'same'); put(s, 'System/Library/x.plist', b'same')
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                dl.keep_system_files(str(c), str(s), root / 'keep.txt')
            self.assertIn('0 of them differ:', out.getvalue())

    def test_other_copies_replace_files(self):
        # the App cryptex into Preboot and the Data template: nothing of their target is kept
        out = dl.rsync_args(['rsync', '-aH', '--numeric-ids', 'c/', 'p/Cryptexes/App/'], self.EXCLUDES)
        self.assertNotIn(dl.KEEP_FROM, out)
        self.assertIn('-X', out)
        self.assertEqual(dl.rsync_args(['mkdir', '-p', 'x'], self.EXCLUDES), ['mkdir', '-p', 'x'])


def fat(*slices):
    import struct
    head = struct.pack('>II', 0xcafebabe, len(slices))
    return head + b''.join(struct.pack('>IIIII', t, s, 0, 0, 0) for t, s in slices)


class TestMachoArchs(unittest.TestCase):
    def test_universal_with_arm64(self):
        # the System volume's libsystem_kernel.dylib: x86_64 arm64 arm64e
        self.assertEqual(dl.macho_archs(fat((0x01000007, 3), (0x0100000c, 0), (0x0100000c, 0x80000002))),
                         {'0x1000007/3', 'arm64', 'arm64e'})

    def test_thin_arm64e_has_no_arm64(self):
        # the OS cryptex's copy: what launchd_sim cannot load
        import struct
        self.assertEqual(dl.macho_archs(struct.pack('<IIi', 0xfeedfacf, 0x0100000c, -0x7ffffffe)), {'arm64e'})

    def test_not_macho(self):
        self.assertEqual(dl.macho_archs(b'#!/bin/sh\n'), set())
        self.assertEqual(dl.macho_archs(b''), set())

    def test_truncated_or_corrupt_headers_are_not_macho(self):
        import struct
        self.assertEqual(dl.macho_archs(struct.pack('<II', 0xfeedfacf, 0x0100000c)), set())
        one_slice = struct.pack('>II', 0xcafebabe, 3) + struct.pack('>IIIII', 0x0100000c, 0, 0, 0, 0)
        self.assertEqual(dl.macho_archs(one_slice), set())
        self.assertEqual(dl.macho_archs(struct.pack('>II', 0xcafebabe, 0xffffffff)), set())


if __name__ == '__main__':
    unittest.main()
