#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""xnu-broker and xnu-agentd (tools/agent) as run.sh built them: the channel's device is a socket this test listens on.

    AgentTest     the test is the broker: it speaks xnu-exec-v1 to xnu-agentd over the "device"
    BrokerTest    the test is the agent on the "device", and the clients of xnu-broker's socket
    BothTest      xnu-broker and xnu-agentd, their two "devices" joined as the real one joins them (Relay): what one
                  writes the other reads, and when one closes, the other reads the end of the stream
    MountTest     xnu-mount-workspace (a Mac only: it asks the system what is mounted where as only that system answers)

Every wait is for something that must happen and fails after TIMEOUT if it does not; nothing is slept for.
"""
import errno
import fcntl
import os
import select
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest

BUILD = os.environ.get('XNU_AGENT_BUILD') or os.path.join(os.path.dirname(os.path.abspath(__file__)), 'build')
TIMEOUT = 30
HELLO, START, DATA, CREDIT, CLOSE, SIGNAL, WINCH, EXIT = range(1, 9)
STDIN, STDOUT, STDERR = range(3)
EXITED, SIGNALED, SPAWN_ERRNO, TIMED_OUT, INSTANCE_LOST = range(1, 6)
PTY, WORKSPACE = 1, 2
WINDOW = 65536
HDR = struct.Struct('<IBBHI')
MAGIC = b'XNUEXEC1'


def hello(epoch, ack):
    return MAGIC + struct.pack('<IQQ', 1, epoch, ack)


def start(argv, env=(), cwd='', flags=0, timeout_ms=0, size=(0, 0)):
    strings = [cwd] + list(argv) + list(env)
    return struct.pack('<IIHHHHII', flags, timeout_ms, size[0], size[1], 0, 0, len(argv), len(env)) + \
        b''.join(s.encode() + b'\0' for s in strings)


class Link:
    """A socket that carries frames."""

    def __init__(self, sock):
        self.sock, self.buf, self.lock = sock, b'', threading.Lock()

    def send(self, kind, sid=0, arg=0, payload=b''):
        with self.lock:	# whole frames, whichever thread sends
            self.sock.sendall(HDR.pack(len(payload), kind, arg, 0, sid) + payload)

    def recv(self, timeout=TIMEOUT):
        """The next frame (kind, arg, sid, payload); None at the end of the stream."""
        end = time.monotonic() + timeout
        while True:
            if len(self.buf) >= HDR.size:
                n, kind, arg, zero, sid = HDR.unpack_from(self.buf)
                if len(self.buf) >= HDR.size + n:
                    payload, self.buf = self.buf[HDR.size:HDR.size + n], self.buf[HDR.size + n:]
                    return kind, arg, sid, payload
            left = end - time.monotonic()
            if left <= 0 or not select.select([self.sock], [], [], left)[0]:
                raise TimeoutError('no frame within %s s' % timeout)
            try:
                more = self.sock.recv(1 << 20)
            except ConnectionResetError:
                more = b''
            if not more:
                return None
            self.buf += more

    def expect(self, kind, sid=None, arg=None):
        f = self.recv()
        if f is None or f[0] != kind or (sid is not None and f[2] != sid) or (arg is not None and f[1] != arg):
            raise AssertionError('expected a frame of type %d, got %r' % (kind, f if f is None else f[:3] + (f[3][:40],)))
        return f[3]

    def rest(self, sid=None):
        """The rest of a session, giving credit for what comes: (stdout, stderr, the streams in the order they ended,
        (kind, value)). The two output streams end in either order: the end of an empty one is a control frame,
        and goes before the other one's bytes."""
        out, ends = {STDOUT: b'', STDERR: b''}, []
        while True:
            kind, arg, fsid, data = self.recv()
            if sid is not None and fsid != sid:
                raise AssertionError('a frame of session %d in session %d' % (fsid, sid))
            if kind == DATA:
                if arg in ends:
                    raise AssertionError('bytes of a stream after its end')
                out[arg] += data
                self.send(CREDIT, fsid, arg, struct.pack('<I', len(data)))
            elif kind == CLOSE:
                ends.append(arg)
            elif kind == EXIT:
                return out[STDOUT], out[STDERR], ends, struct.unpack('<II', data)
            elif kind != CREDIT:
                raise AssertionError('a frame of type %d in the rest of a session' % kind)

    def line(self, sid=None, lines=1):
        """A line of the session's stdout (or so many), in however many DATA frames (credit for stdin may come between)."""
        got = b''
        while got.count(b'\n') < lines or not got.endswith(b'\n'):
            f = self.recv()
            if f is None or f[0] not in (DATA, CREDIT) or (sid is not None and f[2] != sid) or (f[0] == DATA and f[1] != STDOUT):
                raise AssertionError('expected bytes of stdout, got %r' % (f if f is None else f[:3] + (f[3][:40],),))
            got += f[3] if f[0] == DATA else b''
        return got

    def close(self):
        self.sock.close()


class Listener:
    """The test's end of a "device": the program's open is a connection here."""

    def __init__(self, path):
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.bind(path)
        self.sock.listen(8)

    def accept(self):
        if not select.select([self.sock], [], [], TIMEOUT)[0]:
            raise TimeoutError('the program did not open its device')
        return Link(self.sock.accept()[0])

    def close(self):
        self.sock.close()


def run(link, sid, payload, stdin=b'', keep_stdin=False, on_start=None):
    """A session from START to EXIT, as a well-behaved peer runs it: (stdout, stderr, (kind, value))."""
    link.send(START, sid, 0, payload)
    if on_start:
        on_start()
    out, credit, closed = {STDOUT: [], STDERR: []}, WINDOW, keep_stdin
    while True:
        while stdin and credit:
            piece, stdin = stdin[:min(16384, credit)], stdin[min(16384, credit):]
            link.send(DATA, sid, STDIN, piece)
            credit -= len(piece)
        if not stdin and not closed:
            link.send(CLOSE, sid, STDIN)
            closed = True
        f = link.recv()
        if f is None:
            raise AssertionError('the stream ended before the session did')
        kind, arg, fsid, data = f
        if fsid != sid:
            raise AssertionError('a frame of session %d in session %d' % (fsid, sid))
        if kind == DATA:
            out[arg].append(data)
            link.send(CREDIT, sid, arg, struct.pack('<I', len(data)))
        elif kind == CREDIT:
            credit += struct.unpack('<I', data)[0]
        elif kind == CLOSE and arg == STDIN:
            stdin, closed = b'', True
        elif kind == EXIT:
            return b''.join(out[STDOUT]), b''.join(out[STDERR]), struct.unpack('<II', data)


class Case(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix='xa', dir='/tmp')	# short: a socket's path is 104 bytes at most on a Mac
        self.procs, self.logs, self.closers = [], [], []
        self.addCleanup(self.cleanup)

    def path(self, name):
        return os.path.join(self.dir, name)

    def spawn(self, name, *args):
        log = open(self.path('%s.%d.log' % (name, len(self.logs))), 'w+b')
        p = subprocess.Popen([os.path.join(BUILD, name)] + list(args), cwd=self.dir, stdin=subprocess.DEVNULL, stdout=log, stderr=log)
        self.procs.append(p)
        self.logs.append((name, log))
        return p

    def cleanup(self):
        for p in self.procs:
            if p.poll() is None:
                p.send_signal(signal.SIGTERM)
        for p in self.procs:
            p.wait(TIMEOUT)
        for c in self.closers:
            c.close()
        said = []
        for name, log in self.logs:
            log.seek(0)
            text = log.read().decode(errors='replace')
            log.close()
            if 'Sanitizer' in text or 'runtime error' in text:
                said.append('%s:\n%s' % (name, text))
            elif text and os.environ.get('XNU_AGENT_LOGS'):	# what the programs said, for whoever looks into a failure
                sys.stderr.write('\n%s said:\n%s' % (name, text))
        shutil.rmtree(self.dir, ignore_errors=True)
        self.assertEqual(said, [], 'a sanitizer stopped a program')

    def listener(self, name):
        l = Listener(self.path(name))
        self.closers.append(l)
        return l

    def gated_mount_helper(self):
        """A workspace helper that returns when the test lets it: a session that waits for it reads no stdin meanwhile."""
        os.mkfifo(self.path('gate'))
        with open(self.path('mount-helper'), 'w') as f:
            f.write('#!/bin/sh\necho called >> mount.calls\nread go < gate\nexit 0\n')
        os.chmod(self.path('mount-helper'), 0o755)

    def at_gate(self, name='gate'):
        """What reads the FIFO has come to it (it was started: what is left is its way to its open). The end to let it go with."""
        end = time.monotonic() + TIMEOUT
        while True:
            try:
                return os.open(self.path(name), os.O_WRONLY | os.O_NONBLOCK)
            except OSError as e:
                if e.errno != errno.ENXIO or time.monotonic() > end:
                    raise
                time.sleep(0.01)

    def open_gate(self, name='gate'):
        """Let go what waits to read the FIFO."""
        fd = self.at_gate(name)
        os.write(fd, b'go\n')
        os.close(fd)

    def state(self, pid):
        """ps's word for the process's state: Z... for one that has ended and is not waited for, nothing for none."""
        return subprocess.run(['ps', '-o', 'stat=', '-p', str(pid)], stdout=subprocess.PIPE).stdout.strip().decode()

    def wait_gone(self, pid):
        """Until the process has ended (it was sent a signal that ends it: what is left to wait for is the kernel).
        Ended and not yet waited for, by the agent or by whoever inherited it, is ended too."""
        end = time.monotonic() + TIMEOUT
        while time.monotonic() < end:
            state = self.state(pid)
            if not state or state.startswith('Z'):
                return
            time.sleep(0.01)
        self.fail('process %d is still there' % pid)


class AgentTest(Case):
    """xnu-agentd, with the test in the broker's place."""

    def setUp(self):
        super().setUp()
        self.dev = self.listener('dev')
        self.agent = self.spawn('xnu-agentd', self.path('dev'))
        self.link = self.dev.accept()
        self.epoch = 0x1111
        self.agent_epoch = self.handshake(self.link, self.epoch)

    def handshake(self, link, epoch):
        e, ack = struct.unpack('<8xIQQ', link.expect(HELLO, sid=0))[1:]
        self.assertEqual(ack, 0, 'the HELLO an agent opens with acks nothing')
        self.assertNotEqual(e, 0)
        link.send(HELLO, payload=hello(epoch, e))
        self.assertEqual(struct.unpack('<8xIQQ', link.expect(HELLO, sid=0)), (1, e, epoch), 'it answers a new broker with its epoch and the ack')
        return e

    def sh(self, script, sid=1, **kw):
        stdin = kw.pop('stdin', b'')
        return run(self.link, sid, start(['/bin/sh', '-c', script], **kw), stdin=stdin)

    def test_exit_status(self):
        self.assertEqual(self.sh('exit 0'), (b'', b'', (EXITED, 0)))
        self.assertEqual(self.sh('exit 42', sid=2), (b'', b'', (EXITED, 42)))

    def test_signaled(self):
        self.assertEqual(self.sh('kill -9 $$')[2], (SIGNALED, 9))

    def test_spawn_errno(self):
        self.assertEqual(run(self.link, 1, start(['/nonexistent/command'])), (b'', b'', (SPAWN_ERRNO, errno.ENOENT)))
        self.assertEqual(run(self.link, 2, start(['/bin/sh', '-c', 'exit 0'], cwd='/nonexistent/directory'))[2], (SPAWN_ERRNO, errno.ENOENT))
        self.assertEqual(run(self.link, 3, start(['/etc/hosts']))[2], (SPAWN_ERRNO, errno.EACCES))
        self.assertEqual(run(self.link, 4, start(['/bin/sh', '-c', 'exit 0'], cwd='/etc/hosts'))[2], (SPAWN_ERRNO, errno.ENOTDIR))

    def test_timed_out(self):
        t = time.monotonic()
        self.assertEqual(self.sh('echo before; exec sleep 1000', timeout_ms=300)[2], (TIMED_OUT, 0))
        self.assertGreaterEqual(time.monotonic() - t, 0.3)

    def test_timeout_not_reached(self):
        self.assertEqual(self.sh('exit 3', timeout_ms=600000)[2], (EXITED, 3))
        pid = self.running(sid=2, timeout_ms=0x80000000)	# (more milliseconds than an int holds: a limit all the same)
        self.assertEqual(self.sh('exit 4', sid=3, timeout_ms=0xffffffff)[2], (EXITED, 4))
        self.link.send(SIGNAL, 2, 0, struct.pack('<I', 15))
        self.assertEqual(self.link.rest(2)[3], (SIGNALED, 15))
        self.wait_gone(pid)

    def test_streams(self):
        out, err, how = self.sh('cat; echo to-stderr >&2; pwd; echo "$A $B"; exit 7', stdin=b'from stdin\n', cwd='/', env=['A=1', 'B=two words'])
        self.assertEqual((out, err, how), (b'from stdin\n/\n1 two words\n', b'to-stderr\n', (EXITED, 7)))

    def test_environment_is_exactly_the_starts(self):
        out, err, how = run(self.link, 1, start(['/usr/bin/env'], env=['ONLY=this']))
        self.assertEqual((out, how), (b'ONLY=this\n', (EXITED, 0)))

    def test_stdin_through_cat_whole(self):
        blob = bytes((i * 7 + (i >> 9)) & 0xff for i in range(1 << 20))
        out, err, how = run(self.link, 1, start(['/bin/cat']), stdin=blob)
        self.assertEqual((len(out), out == blob, how), (len(blob), True, (EXITED, 0)))

    def test_command_that_closes_stdin(self):
        self.link.send(START, 1, 0, start(['/bin/sh', '-c', 'exec <&-; echo closed; exec sleep 1000']))
        self.assertEqual(self.link.line(1), b'closed\n')
        self.link.send(DATA, 1, STDIN, b'x' * 100)
        self.link.expect(CLOSE, sid=1, arg=STDIN)	# its write found no reader: the sender need send no more
        self.link.send(DATA, 1, STDIN, b'y' * 100)	# what was on its way is dropped, not a broken protocol
        self.link.send(SIGNAL, 1, 0, struct.pack('<I', 15))
        while True:
            f = self.link.recv()
            if f[0] == EXIT:
                break
        self.assertEqual(struct.unpack('<II', f[3]), (SIGNALED, 15))

    def test_no_output_beyond_the_window(self):
        # more than a pipe can take (fs.pipe-max-size is 1 MiB): a head that grows its pipe and splices into it
        # (uutils) has not ended, and closed its stderr, by the time session 2 runs
        total = 4 << 20
        self.link.send(START, 1, 0, start(['/usr/bin/head', '-c', str(total), '/dev/zero']))
        self.link.send(CLOSE, 1, STDIN)
        got = 0
        while got < WINDOW:
            got += len(self.link.expect(DATA, sid=1, arg=STDOUT))
        self.assertEqual(got, WINDOW, 'exactly a window without credit')
        # another session runs from start to end meanwhile, and no frame of the first comes with it
        self.assertEqual(self.sh('echo two', sid=2), (b'two\n', b'', (EXITED, 0)))
        self.link.send(CREDIT, 1, STDOUT, struct.pack('<I', WINDOW))
        while True:	# with credit the rest comes, whole
            f = self.link.recv()
            if f[0] == DATA:
                self.assertTrue(len(f[3]) <= 16384 and not f[3].strip(b'\0'))
                got += len(f[3])
                self.link.send(CREDIT, 1, STDOUT, struct.pack('<I', len(f[3])))
            elif f[0] == EXIT:
                self.assertEqual((got, struct.unpack('<II', f[3])), (total, (EXITED, 0)))
                break
            else:
                self.assertEqual(f[0], CLOSE)
                if f[1] == STDOUT:
                    self.assertEqual(got, total, 'the end of the stream comes after its last byte')

    def reopened(self):
        """The agent closed its device and opened it again: the new connection, after its HELLO."""
        while self.link.recv() is not None:	# (what it had sent before it found the fault)
            pass
        self.link.close()
        self.link = self.dev.accept()
        e = self.handshake(self.link, self.epoch)
        self.assertNotEqual(e, self.agent_epoch, 'a new open has a new epoch')
        self.assertEqual(self.sh('echo again'), (b'again\n', b'', (EXITED, 0)))

    def test_stdin_beyond_the_window_breaks_the_protocol(self):
        self.gated_mount_helper()
        self.addCleanup(self.open_gate)
        self.link.send(START, 1, 0, start(['/bin/cat'], flags=WORKSPACE))
        for _ in range(4):	# a window of stdin for a command that is not started yet: all of it is taken
            self.link.send(DATA, 1, STDIN, b'x' * 16384)
        self.assertEqual(self.sh('echo fine', sid=2)[0], b'fine\n')
        self.link.send(DATA, 1, STDIN, b'x')	# and no credit came back for any of it
        self.reopened()

    def test_garbage_breaks_the_protocol(self):
        self.link.sock.sendall(b'\xff' * 64)
        self.reopened()

    def test_start_of_a_session_that_runs_breaks_the_protocol(self):
        self.link.send(START, 1, 0, start(['/bin/sleep', '1000']))
        self.link.send(START, 1, 0, start(['/bin/sleep', '1000']))
        self.reopened()

    def test_frames_of_a_session_that_is_over_are_dropped(self):
        self.assertEqual(self.sh('exit 0')[2], (EXITED, 0))
        self.link.send(SIGNAL, 1, 0, struct.pack('<I', 9))
        self.link.send(CREDIT, 1, STDOUT, struct.pack('<I', 5))
        self.link.send(CLOSE, 1, STDERR)
        self.assertEqual(self.sh('echo still', sid=2)[0], b'still\n')

    def pty(self, sid=1, size=(24, 80)):
        self.link.send(START, sid, 0, start([os.path.join(BUILD, 'winch')], flags=PTY, size=size))

    def test_terminal(self):
        self.pty()
        self.assertEqual(self.link.expect(CLOSE, sid=1), b'')	# stderr: the terminal is the command's stderr too
        self.assertEqual(self.link.line(1), b'size 24 80 tty 111 controlling 1 leader 1\r\n')
        self.link.send(WINCH, 1, 0, struct.pack('<HHHH', 50, 132, 0, 0))
        self.assertEqual(self.link.line(1), b'size 50 132\r\n')
        self.link.send(SIGNAL, 1, 0, struct.pack('<I', 2))
        self.link.expect(CLOSE, sid=1, arg=STDOUT)
        self.assertEqual(struct.unpack('<II', self.link.expect(EXIT, sid=1)), (SIGNALED, 2))

    def test_a_command_has_its_three_descriptors_and_no_other(self):
        listing = ['/bin/sh', '-c', 'echo /dev/fd/*']	# (with the one the shell reads the directory through)
        alone = subprocess.run(listing, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL).stdout
        self.assertEqual(run(self.link, 1, start(listing))[0], alone)
        self.pty(sid=2)	# nor does it have another session's terminal, or its own terminal's master
        self.link.expect(CLOSE, sid=2, arg=STDERR)
        self.link.line(2)
        self.assertEqual(run(self.link, 3, start(listing))[0], alone)
        self.assertEqual(run(self.link, 4, start(listing, flags=PTY, size=(24, 80)), keep_stdin=True)[0], alone.replace(b'\n', b'\r\n'))

    def test_a_terminal_hangs_up_when_the_agent_is_killed(self):
        self.pty()
        self.link.expect(CLOSE, sid=1, arg=STDERR)
        self.link.line(1)
        self.link.send(START, 2, 0, start(['/bin/sh', '-c', 'echo $$; exec sleep 1000'], flags=PTY, size=(24, 80)))
        self.link.expect(CLOSE, sid=2, arg=STDERR)
        pid = int(self.link.line(2))
        self.agent.kill()	# no chance to end its commands: the terminals' masters close with it, and the commands get SIGHUP
        self.agent.wait(TIMEOUT)
        self.wait_gone(pid)

    def test_terminal_signal(self):
        self.link.send(START, 1, 0, start(['/bin/sleep', '1000'], flags=PTY, size=(24, 80)))
        self.link.expect(CLOSE, sid=1, arg=STDERR)
        self.link.send(SIGNAL, 1, 0, struct.pack('<I', 15))
        self.assertEqual(self.link.rest(1), (b'', b'', [STDOUT], (SIGNALED, 15)))

    def test_end_of_a_terminals_stderr_changes_nothing(self):
        self.link.send(START, 1, 0, start(['/bin/cat'], flags=PTY, size=(24, 80)))
        self.link.expect(CLOSE, sid=1, arg=STDERR)
        self.link.send(CLOSE, 1, STDERR)	# a terminal has no stderr of its own to close: it stays whole, both ways
        self.link.send(DATA, 1, STDIN, b'one\n')
        self.assertEqual(self.link.line(1, lines=2), b'one\r\none\r\n')	# the terminal's echo, and cat's
        self.link.send(WINCH, 1, 0, struct.pack('<HHHH', 30, 100, 0, 0))
        self.link.send(DATA, 1, STDIN, b'two\n')
        self.assertEqual(self.link.line(1, lines=2), b'two\r\ntwo\r\n')
        self.link.send(SIGNAL, 1, 0, struct.pack('<I', 15))
        self.assertEqual(self.link.rest(1), (b'', b'', [STDOUT], (SIGNALED, 15)))

    def test_data_frame_longer_than_its_limit_breaks_the_protocol(self):
        self.link.send(START, 1, 0, start(['/bin/cat']))
        self.link.sock.sendall(HDR.pack(16385, DATA, STDIN, 0, 1))	# within the window, and more than a frame carries: its header says it all
        self.reopened()

    def echo_as(self, path):
        """echo under another name: a script, not a link (a multicall coreutils, as uutils', refuses an argv[0] that
        is not one of its names)."""
        with open(path, 'w') as f:
            f.write('#!/bin/sh\nexec /bin/echo "$@"\n')
        os.chmod(path, 0o755)

    def held(self, sid, **kw):
        """A command whose exec waits (the test build's stand-in for a file server that does not answer)."""
        if not os.path.exists(self.path('exec-gate')):
            os.mkfifo(self.path('exec-gate'))
            self.echo_as(self.path('held-before-exec'))
        self.link.send(START, sid, 0, start([self.path('held-before-exec'), 'ran'], **kw))

    def test_exec_that_waits_holds_nobody_up(self):
        self.held(1)
        self.assertEqual(self.sh('echo meanwhile', sid=2), (b'meanwhile\n', b'', (EXITED, 0)))	# and no frame of session 1's
        pid = self.running(sid=3)
        self.link.send(SIGNAL, 3, 0, struct.pack('<I', 9))
        self.assertEqual(self.link.rest(3)[3], (SIGNALED, 9))
        self.wait_gone(pid)
        os.close(self.at_gate('exec-gate'))	# (its open is all the child waits for)
        out, err, ends, how = self.link.rest(1)
        self.assertEqual((out, err, sorted(ends), how), (b'ran\n', b'', [STDOUT, STDERR], (EXITED, 0)))

    def test_exec_that_waits_can_be_killed(self):
        self.held(1)
        self.link.send(SIGNAL, 1, 0, struct.pack('<I', 9))
        out, err, ends, how = self.link.rest(1)
        self.assertEqual((out, err, how), (b'', b'', (SIGNALED, 9)))

    def test_exec_that_waits_times_out(self):
        t = time.monotonic()
        self.held(1, timeout_ms=300)
        self.assertEqual(self.link.rest(1)[3], (TIMED_OUT, 0))
        self.assertGreaterEqual(time.monotonic() - t, 0.3)
        self.assertEqual(self.sh('echo after', sid=2), (b'after\n', b'', (EXITED, 0)))

    def test_exec_that_waits_ends_with_the_broker(self):
        self.held(1)
        self.assertEqual(self.sh('echo meanwhile', sid=2)[0], b'meanwhile\n')
        self.link.close()	# the agent opens its device again at once: the child that waits has let go of it
        self.link = self.dev.accept()
        self.handshake(self.link, 0x5555)
        self.assertEqual(self.sh('echo next'), (b'next\n', b'', (EXITED, 0)))

    def test_output_not_wanted_before_the_command_started(self):
        self.gated_mount_helper()
        self.link.send(START, 1, 0, start(['/bin/echo', 'nobody reads this'], flags=WORKSPACE))
        self.link.send(CLOSE, 1, STDOUT)
        self.open_gate()
        self.assertEqual(self.link.rest(1), (b'', b'', [STDERR], (SIGNALED, signal.SIGPIPE)))

    def test_kill_while_the_workspace_is_waited_for_ends_the_session_there(self):
        self.gated_mount_helper()
        self.link.send(START, 1, 0, start(['/bin/sh', '-c', 'echo ran > started.1'], flags=WORKSPACE))
        self.link.send(START, 2, 0, start(['/bin/sh', '-c', 'echo ran'], flags=WORKSPACE))
        self.link.send(SIGNAL, 1, 0, struct.pack('<I', 9))	# as the broker says it for a client that went away:
        for k in (STDIN, STDOUT, STDERR):	# the signal, and the end of its three streams
            self.link.send(CLOSE, 1, k)
        while True:	# the session's end, while the helper has not returned: there is no command to start and kill
            f = self.link.recv()
            self.assertEqual(f[2], 1)
            if f[0] == EXIT:
                break
        self.assertEqual(struct.unpack('<II', f[3]), (SIGNALED, 9))
        self.open_gate()
        out, err, ends, how = self.link.rest(2)	# who waited with it is not touched
        self.assertEqual((out, err, sorted(ends), how), (b'ran\n', b'', [STDOUT, STDERR], (EXITED, 0)))
        self.assertFalse(os.path.exists(self.path('started.1')))
        with open(self.path('mount.calls')) as f:
            self.assertEqual(f.read(), 'called\n')

    def test_another_signal_while_the_workspace_is_waited_for_is_kept_for_the_command(self):
        self.gated_mount_helper()
        self.link.send(START, 1, 0, start(['/bin/sleep', '1000'], flags=WORKSPACE))
        self.link.send(SIGNAL, 1, 0, struct.pack('<I', 15))
        self.assertEqual(self.sh('echo meanwhile', sid=2)[0], b'meanwhile\n')	# (the signal was read: the session is still there)
        self.open_gate()
        self.assertEqual(self.link.rest(1)[3], (SIGNALED, 15))

    def held_with_a_child(self, sid):
        """A command whose exec waits, with a process of its group beside it already: that process's pid."""
        os.mkfifo(self.path('exec-gate'))
        self.echo_as(self.path('held-before-exec-with-a-child'))
        self.link.send(START, sid, 0, start([self.path('held-before-exec-with-a-child'), 'ran']))
        return int(self.link.line(sid))	# (it says so itself, on the session's stdout)

    def test_signal_reaches_the_group_before_the_exec_is_known(self):
        pid = self.held_with_a_child(1)
        self.link.send(SIGNAL, 1, 0, struct.pack('<I', 9))
        self.assertEqual(self.link.rest(1)[3], (SIGNALED, 9))
        self.wait_gone(pid)

    def test_the_group_ends_with_the_broker_before_the_exec_is_known(self):
        pid = self.held_with_a_child(1)
        self.link.close()
        self.wait_gone(pid)

    def left_running(self, **kw):
        """A command that has exited and left a process of its group running, with the session's output open: its pid."""
        self.link.send(START, 1, 0, start(['/bin/sh', '-c', 'sleep 1000 & echo $$ $!'], **kw))
        shell, left = self.link.line(1).split()
        self.wait_gone(int(shell))
        return int(left)

    def test_a_command_that_has_ended_is_waited_for_at_its_sessions_end(self):
        self.link.send(START, 1, 0, start(['/bin/sh', '-c', 'sleep 1000 & echo $$ $!']))
        shell, left = (int(pid) for pid in self.link.line(1).split())
        self.wait_gone(shell)
        # it has ended, and is there: until it is waited for, its number, which is its group's too, is nobody else's
        self.assertEqual(self.state(shell)[:1], 'Z')
        self.link.send(SIGNAL, 1, 0, struct.pack('<I', 15))	# to that group: what it left running
        self.assertEqual(self.link.rest(1)[3], (EXITED, 0))
        self.assertEqual(self.state(shell), '', 'not waited for at the end of its session')
        self.wait_gone(left)

    def test_what_a_command_left_running_gets_the_sessions_signals(self):
        pid = self.left_running()
        self.link.send(SIGNAL, 1, 0, struct.pack('<I', 15))
        out, err, ends, how = self.link.rest(1)	# the command's own end, said once its output has ended
        self.assertEqual((out, err, sorted(ends), how), (b'', b'', [STDOUT, STDERR], (EXITED, 0)))
        self.wait_gone(pid)

    def test_what_a_command_left_running_ends_with_the_broker(self):
        pid = self.left_running()
        self.link.close()
        self.wait_gone(pid)

    def test_what_a_command_left_running_ends_at_the_time_limit(self):
        pid = self.left_running(timeout_ms=1000)
        self.assertEqual(self.link.rest(1)[3], (EXITED, 0))	# it exited in time; the session ended at the limit
        self.wait_gone(pid)

    def test_terminal_last_output(self):
        for sid in range(1, 21):	# what a command writes just before it exits is read, every time
            out, err, how = run(self.link, sid, start(['/bin/sh', '-c', 'echo first; echo last'], flags=PTY, size=(24, 80)), keep_stdin=True)
            self.assertEqual((out, err, how), (b'first\r\nlast\r\n', b'', (EXITED, 0)))

    def test_terminal_input(self):
        out, err, how = run(self.link, 1, start(['/bin/sh', '-c', 'read a; echo "got $a"'], flags=PTY, size=(24, 80)), stdin=b'typed\n', keep_stdin=True)
        self.assertEqual((out, how), (b'typed\r\ngot typed\r\n', (EXITED, 0)))	# the terminal echoes what is typed

    def test_signal_reaches_the_process_group(self):
        self.link.send(START, 1, 0, start(['/bin/sh', '-c', 'sleep 1000 & echo $!; wait']))
        child = int(self.link.line(1))
        self.link.send(SIGNAL, 1, 0, struct.pack('<I', 15))
        while True:	# the session ends when the pipes do: sleep had them too, and is gone
            f = self.link.recv()
            if f[0] == EXIT:
                break
        self.assertEqual(struct.unpack('<II', f[3]), (SIGNALED, 15))
        self.wait_gone(child)

    def test_unwanted_output_closes_the_pipe(self):
        self.link.send(START, 1, 0, start(['/bin/sh', '-c', 'trap "" PIPE; echo ready; read x; echo more || { echo "write failed" >&2; exit 9; }']))
        self.assertEqual(self.link.line(1), b'ready\n')
        self.link.send(CLOSE, 1, STDOUT)
        self.link.send(DATA, 1, STDIN, b'go\n')
        frames = []
        while not frames or frames[-1][0] != EXIT:
            frames.append(self.link.recv())
        self.assertEqual(struct.unpack('<II', frames[-1][3]), (EXITED, 9))
        self.assertIn(b'write failed', b''.join(f[3] for f in frames if f[0] == DATA and f[1] == STDERR))
        self.assertFalse([f for f in frames if f[0] == DATA and f[1] == STDOUT])

    def mount_helper(self, status):
        with open(self.path('mount-helper'), 'w') as f:
            f.write('#!/bin/sh\necho "$# arguments" >> mount.calls\nexit %d\n' % status)
        os.chmod(self.path('mount-helper'), 0o755)

    def test_workspace_first(self):
        self.mount_helper(0)
        self.assertEqual(self.sh('cat mount.calls', flags=WORKSPACE), (b'0 arguments\n', b'', (EXITED, 0)))

    def test_workspace_that_cannot_be_mounted(self):
        self.mount_helper(70)
        self.assertEqual(self.sh('echo never', flags=WORKSPACE), (b'', b'', (SPAWN_ERRNO, 70)))
        self.assertEqual(self.sh('echo plain', sid=2), (b'plain\n', b'', (EXITED, 0)))

    def test_workspace_without_a_helper(self):
        self.assertEqual(self.sh('echo never', flags=WORKSPACE)[2], (SPAWN_ERRNO, errno.ENOENT))

    def test_workspace_once_for_sessions_that_wait_together(self):
        self.gated_mount_helper()
        for sid in (1, 2, 3):
            self.link.send(START, sid, 0, start(['/bin/sh', '-c', 'echo ran'], flags=WORKSPACE))
        self.assertEqual(self.sh('echo no workspace asked for', sid=4)[0], b'no workspace asked for\n')	# and none waited for
        self.open_gate()
        ended = set()
        while len(ended) < 3:
            f = self.link.recv()
            if f[0] == EXIT:
                self.assertEqual(struct.unpack('<II', f[3]), (EXITED, 0))
                ended.add(f[2])
        with open(self.path('mount.calls')) as f:
            self.assertEqual(f.read(), 'called\n')

    def running(self, sid=1, **kw):
        """A command that runs until it is killed: its process id."""
        self.link.send(START, sid, 0, start(['/bin/sh', '-c', 'echo $$; exec sleep 1000'], **kw))
        return int(self.link.line(sid))

    def test_broker_closes_its_device(self):
        pid = self.running()
        self.link.close()
        self.wait_gone(pid)
        self.link = self.dev.accept()
        self.assertNotEqual(self.handshake(self.link, 0x2222), self.agent_epoch)
        self.assertEqual(self.sh('echo next')[0], b'next\n')	# session 1 is free again

    def test_agent_that_is_told_to_end_takes_its_commands(self):
        pid = self.running()
        self.pty(sid=2)
        self.link.expect(CLOSE, sid=2, arg=STDERR)
        self.assertTrue(self.link.line(2).startswith(b'size 24 80 '))
        self.agent.send_signal(signal.SIGTERM)	# as launchd ends its job
        self.assertEqual(self.agent.wait(TIMEOUT), 0)
        self.wait_gone(pid)
        self.assertIsNone(self.link.recv())

    def test_new_broker_on_the_same_device(self):
        pid = self.running()
        self.link.send(HELLO, payload=hello(0x3333, 0))	# a broker that opened the device without the agent seeing the old one close
        self.assertEqual(struct.unpack('<8xIQQ', self.link.expect(HELLO)), (1, self.agent_epoch, 0x3333))
        self.wait_gone(pid)
        self.link.send(START, 1, 0, start(['/bin/echo', 'ignored']))	# not acked yet: from before this broker knew the agent
        self.link.send(HELLO, payload=hello(0x3333, self.agent_epoch))
        self.assertEqual(self.sh('echo next', sid=2), (b'next\n', b'', (EXITED, 0)))

    def test_frames_before_the_hello_are_dropped(self):
        self.link.close()
        self.link = self.dev.accept()
        self.link.send(START, 9, 0, start(['/bin/echo', 'early']))
        self.handshake(self.link, 0x4444)
        self.assertEqual(self.sh('echo first'), (b'first\n', b'', (EXITED, 0)))


class Agent:
    """The test in the agent's place, on the broker's "device"."""

    def __init__(self, case, link, epoch=0xaaaa):
        self.case, self.link, self.epoch = case, link, epoch
        e, ack = struct.unpack('<8xIQQ', link.expect(HELLO, sid=0))[1:]
        case.assertEqual(ack, 0)
        link.send(HELLO, payload=hello(epoch, e))
        case.assertEqual(struct.unpack('<8xIQQ', link.expect(HELLO, sid=0)), (1, e, epoch))
        self.broker_epoch = e

    def started(self):
        """The next frame is a START: (sid, payload)."""
        f = self.link.recv()
        self.case.assertEqual(f[0], START, f[:3])
        return f[2], f[3]

    def exit(self, sid, kind=EXITED, value=0):
        self.link.send(CLOSE, sid, STDOUT)
        self.link.send(CLOSE, sid, STDERR)
        self.link.send(EXIT, sid, 0, struct.pack('<II', kind, value))


class BrokerTest(Case):
    """xnu-broker, with the test in the agent's place and as its clients."""

    def setUp(self):
        super().setUp()
        self.dev = self.listener('dev')
        self.broker = self.spawn('xnu-broker', '--chan', self.path('dev'), '--socket', self.path('sock'))
        self.chan = self.dev.accept()

    def client(self):
        s = socket.socket(socket.AF_UNIX)
        s.connect(self.path('sock'))
        self.closers.append(s)
        return Link(s)

    def ended(self, c, kind, value=0):
        """The session's end as a client reads it: its two streams' ends, EXIT, and the connection's."""
        out, err, ends, how = c.rest(0)
        self.assertEqual((out, err, sorted(ends), how), (b'', b'', [STDOUT, STDERR], (kind, value)))
        self.assertIsNone(c.recv())

    def test_socket_is_its_users_alone(self):
        self.chan.expect(HELLO)	# said in its main loop: the socket is there by now
        self.assertEqual(os.stat(self.path('sock')).st_mode & 0o777, 0o600)

    def test_hello_when_the_agent_is_there(self):
        self.chan.expect(HELLO)
        waiting = subprocess.Popen([os.path.join(BUILD, 'xnu-broker'), '--wait-ready', '--socket', self.path('sock')])
        self.addCleanup(waiting.kill)
        early = self.client()
        early.send(START, payload=start(['/bin/true']))	# before any HELLO: there is no agent to run it
        self.ended(early, INSTANCE_LOST)
        c = self.client()
        self.assertIsNone(waiting.poll(), '--wait-ready returned without an agent')
        self.chan.send(HELLO, payload=hello(0xaaaa, 0))	# the agent's first: it does not know the broker yet
        broker = struct.unpack('<8xIQQ', self.chan.expect(HELLO))
        self.assertEqual(broker[2], 0xaaaa)
        self.chan.send(HELLO, payload=hello(0xaaaa, broker[1]))
        self.assertEqual(struct.unpack('<8xIQQ', c.expect(HELLO)), (1, 0xaaaa, 0))
        self.assertEqual(waiting.wait(TIMEOUT), 0)
        late = self.client()
        self.assertEqual(struct.unpack('<8xIQQ', late.expect(HELLO)), (1, 0xaaaa, 0))

    def test_wait_ready_without_a_broker(self):
        r = subprocess.run([os.path.join(BUILD, 'xnu-broker'), '--wait-ready', '--socket', self.path('none')], stderr=subprocess.PIPE)
        self.assertEqual(r.returncode, 1)
        self.assertIn(b'none: ', r.stderr)

    def test_a_session_through(self):
        agent = Agent(self, self.chan)
        c = self.client()
        c.expect(HELLO)
        payload = start(['/bin/echo', 'hi'], env=['A=b'], cwd='/tmp', flags=PTY, timeout_ms=5, size=(3, 4))
        c.send(START, payload=payload)
        sid, got = agent.started()
        self.assertEqual(got, payload)
        self.assertNotEqual(sid, 0)
        c.send(DATA, 0, STDIN, b'input')
        self.assertEqual(self.chan.expect(DATA, sid=sid, arg=STDIN), b'input')
        self.assertEqual(c.expect(CREDIT, sid=0, arg=STDIN), struct.pack('<I', 5))	# passed on: the client may send as much again
        c.send(CLOSE, 0, STDIN)
        self.chan.expect(CLOSE, sid=sid, arg=STDIN)
        c.send(WINCH, payload=struct.pack('<HHHH', 5, 6, 7, 8))
        self.assertEqual(self.chan.expect(WINCH, sid=sid), struct.pack('<HHHH', 5, 6, 7, 8))
        c.send(SIGNAL, payload=struct.pack('<I', 2))
        self.assertEqual(self.chan.expect(SIGNAL, sid=sid), struct.pack('<I', 2))
        self.chan.send(DATA, sid, STDOUT, b'out')
        self.chan.send(DATA, sid, STDERR, b'err')
        self.assertEqual(sorted(c.recv()[:2] + c.recv()[:2]), sorted((DATA, STDOUT, DATA, STDERR)))
        self.assertEqual(sorted([self.chan.recv(), self.chan.recv()]),	# passed on: the agent may send as much again
                         [(CREDIT, STDOUT, sid, struct.pack('<I', 3)), (CREDIT, STDERR, sid, struct.pack('<I', 3))])
        agent.exit(sid, EXITED, 42)
        self.ended(c, EXITED, 42)

    def test_exit_comes_after_the_output(self):
        agent = Agent(self, self.chan)
        c = self.client()
        c.expect(HELLO)
        c.send(START, payload=start(['/bin/true']))
        sid, _ = agent.started()
        blob = bytes(range(256)) * 256	# a window of stdout, and the session's end right behind it
        for i in range(0, WINDOW, 16384):
            self.chan.send(DATA, sid, STDOUT, blob[i:i + 16384])
        agent.exit(sid, SIGNALED, 9)
        out, err, ends, how = c.rest(0)	# every byte of it, the end of stdout after its last one, and then the EXIT
        self.assertEqual((out, err, sorted(ends), how), (blob, b'', [STDOUT, STDERR], (SIGNALED, 9)))
        self.assertIsNone(c.recv())

    def test_sessions_have_numbers_of_their_own(self):
        agent = Agent(self, self.chan)
        a, b = self.client(), self.client()
        a.expect(HELLO), b.expect(HELLO)
        a.send(START, payload=start(['/bin/echo', 'a']))
        sa, pa = agent.started()
        b.send(START, payload=start(['/bin/echo', 'b']))
        sb, pb = agent.started()
        self.assertNotEqual(sa, sb)
        self.chan.send(DATA, sb, STDOUT, b'for b')
        self.chan.send(DATA, sa, STDOUT, b'for a')
        self.assertEqual((a.expect(DATA), b.expect(DATA)), (b'for a', b'for b'))
        agent.exit(sa)
        agent.exit(sb, EXITED, 1)
        self.ended(a, EXITED, 0)
        self.ended(b, EXITED, 1)

    def test_a_client_that_does_not_read_holds_nothing_up(self):
        agent = Agent(self, self.chan)
        stuck, c = self.client(), self.client()
        stuck.expect(HELLO), c.expect(HELLO)
        stuck.send(START, payload=start(['/bin/true']))
        s1, _ = agent.started()
        c.send(START, payload=start(['/bin/true']))
        s2, _ = agent.started()
        for _ in range(4):	# a whole window for the client that takes none of it
            self.chan.send(DATA, s1, STDOUT, b'z' * 16384)
        self.chan.send(DATA, s2, STDOUT, b'through')
        self.assertEqual(c.expect(DATA), b'through')
        agent.exit(s2)
        self.ended(c, EXITED, 0)
        c2 = self.client()
        c2.expect(HELLO)
        c2.send(START, payload=start(['/bin/true']))
        credit = 0
        while True:	# up to the next START the broker sends credit only: for the other session's bytes, and for no more
            f = self.chan.recv()	# of the first one's than went on to its client
            if f[0] == START:
                break
            self.assertEqual(f[0], CREDIT)
            credit += struct.unpack('<I', f[3])[0] if f[2] == s1 else 0
        self.assertLessEqual(credit, WINDOW)
        agent.exit(f[2], EXITED, 3)
        self.ended(c2, EXITED, 3)

    def test_agent_beyond_the_window_loses_the_instance(self):
        agent = Agent(self, self.chan)
        c = self.client()
        c.expect(HELLO)
        c.send(START, payload=start(['/bin/true']))
        sid, _ = agent.started()
        for _ in range(4):
            self.chan.send(DATA, sid, STDOUT, b'z' * 16384)
        got = 0
        while got < WINDOW:	# the client takes the window it gave credit for, and gives no more
            got += len(c.expect(DATA, arg=STDOUT))
        credit = 0
        while credit < WINDOW:	# passed on: the agent may send as much again
            credit += struct.unpack('<I', self.chan.expect(CREDIT, sid=sid, arg=STDOUT))[0]
        for _ in range(4):
            self.chan.send(DATA, sid, STDOUT, b'z' * 16384)	# held by the broker: its client has no credit left
        self.chan.send(DATA, sid, STDOUT, b'z')	# and no credit covers this one
        self.assertIsNone(self.chan.recv(), 'the broker closed its device')
        c.send(CREDIT, 0, STDOUT, struct.pack('<I', WINDOW))	# what the broker still held for the client comes, then the end
        out, err, ends, how = c.rest(0)
        self.assertEqual((len(out), sorted(ends), how), (WINDOW, [STDOUT, STDERR], (INSTANCE_LOST, 0)))
        self.assertIsNone(c.recv())

    def test_instance_lost_and_the_next_one(self):
        agent = Agent(self, self.chan)
        running, idle = self.client(), self.client()
        running.expect(HELLO), idle.expect(HELLO)
        running.send(START, payload=start(['/bin/sleep', '1000']))
        sid, _ = agent.started()
        self.chan.send(DATA, sid, STDOUT, b'before')
        self.chan.close()	# the hosted system is gone
        out, err, ends, how = running.rest(0)	# what it had written comes first
        self.assertEqual((out, sorted(ends), how), (b'before', [STDOUT, STDERR], (INSTANCE_LOST, 0)))
        self.assertIsNone(running.recv())
        self.chan = self.dev.accept()	# the broker opened its device again
        idle.send(START, payload=start(['/bin/true']))	# no agent yet
        self.ended(idle, INSTANCE_LOST)
        waiting = self.client()
        agent = Agent(self, self.chan, epoch=0xbbbb)
        self.assertEqual(struct.unpack('<8xIQQ', waiting.expect(HELLO)), (1, 0xbbbb, 0))
        waiting.send(START, payload=start(['/bin/true']))
        sid, _ = agent.started()
        agent.exit(sid)
        self.ended(waiting, EXITED, 0)

    def test_new_agent_on_the_same_device(self):
        agent = Agent(self, self.chan)
        c, idle = self.client(), self.client()
        c.expect(HELLO), idle.expect(HELLO)
        c.send(START, payload=start(['/bin/sleep', '1000']))
        agent.started()
        self.chan.send(HELLO, payload=hello(0xcccc, 0))	# an agent that opened the device without the broker seeing the old one close
        self.assertEqual(struct.unpack('<8xIQQ', self.chan.expect(HELLO))[2], 0xcccc)
        self.ended(c, INSTANCE_LOST)
        self.chan.send(HELLO, payload=hello(0xcccc, agent.broker_epoch))
        self.assertEqual(struct.unpack('<8xIQQ', idle.expect(HELLO)), (1, 0xcccc, 0))	# the new agent is there: said again

    def test_a_client_that_goes_away_takes_its_command(self):
        agent = Agent(self, self.chan)
        c = self.client()
        c.expect(HELLO)
        c.send(START, payload=start(['/bin/sleep', '1000']))
        sid, _ = agent.started()
        c.close()
        self.assertEqual(self.chan.expect(SIGNAL, sid=sid), struct.pack('<I', 9))
        for stream in (STDIN, STDOUT, STDERR):
            self.chan.expect(CLOSE, sid=sid, arg=stream)
        self.chan.send(DATA, sid, STDOUT, b'on its way when the client left')	# dropped
        other = self.client()
        other.expect(HELLO)
        other.send(START, payload=start(['/bin/true']))
        sid2, _ = agent.started()
        self.assertNotEqual(sid2, sid, "the old session's number is the agent's until it says EXIT")
        agent.exit(sid, SIGNALED, 9)
        agent.exit(sid2)
        self.ended(other, EXITED, 0)

    def test_a_client_that_breaks_the_protocol_loses_its_connection_only(self):
        agent = Agent(self, self.chan)
        good = self.client()
        good.expect(HELLO)
        good.send(START, payload=start(['/bin/true']))
        sid, _ = agent.started()
        for wrong in ((DATA, 0, STDIN, b'x'),	# before any START
                      (START, 5, 0, start(['/bin/true'])),	# a session number is the broker's to give
                      (START, 0, 0, start(['/bin/true'])[:-1] + b'x'),	# a START the agent could not run
                      (EXIT, 0, 0, struct.pack('<II', EXITED, 0)),
                      (SIGNAL, 0, 0, struct.pack('<I', 9))):	# before any START
            c = self.client()
            c.expect(HELLO)
            c.send(*wrong)
            self.assertIsNone(c.recv())
        agent.exit(sid)
        self.ended(good, EXITED, 0)	# and nothing of theirs reached the channel


class Relay(threading.Thread):
    """The two programs' "devices", joined: bytes go across while both are open; one's close ends the other's stream."""

    def __init__(self, host_path, hosted_path):
        super().__init__(daemon=True)
        self.listen = [socket.socket(socket.AF_UNIX), socket.socket(socket.AF_UNIX)]
        self.listen[0].bind(host_path)
        self.listen[1].bind(hosted_path)
        for l in self.listen:
            l.listen(8)
        self.conn = [None, None]
        self.host_spoke = threading.Event()	# the broker wrote to its device: it runs, and its socket is there
        self.joined = 0	# how many times both ends have been open together
        self.wake = socket.socketpair()
        self.stop = self.cut_hosted = False

    def run(self):
        while not self.stop:
            both = all(self.conn)
            r = [self.wake[0]] + [l for l, c in zip(self.listen, self.conn) if not c] + ([c for c in self.conn] if both else [])
            for s in select.select(r, [], [])[0]:
                if s is self.wake[0]:
                    s.recv(64)
                    if self.cut_hosted and self.conn[1]:
                        self.cut_hosted = False
                        self.end(1)
                elif s in self.listen:
                    i = self.listen.index(s)
                    self.conn[i] = s.accept()[0]
                    if all(self.conn):
                        self.joined += 1
                elif s in self.conn:
                    i = self.conn.index(s)
                    try:
                        data = s.recv(1 << 16)
                    except ConnectionResetError:
                        data = b''
                    if not data:
                        self.end(i)
                        break
                    if i == 0:
                        self.host_spoke.set()
                    try:
                        self.conn[1 - i].sendall(data)
                    except (BrokenPipeError, ConnectionResetError):
                        self.end(1 - i)
                        break

    def end(self, i):
        """End i closed its device: the other end, which had been open with it, reads the end of the stream."""
        for c in self.conn:
            if c:
                c.close()
        self.conn = [None, None]

    def cut(self):
        """The hosted system goes away."""
        self.cut_hosted = True
        self.wake[1].send(b'x')

    def close(self):
        self.stop = True
        self.wake[1].send(b'x')
        self.join(TIMEOUT)
        for s in self.listen + [c for c in self.conn if c] + list(self.wake):
            s.close()


class Client(Link):
    def __init__(self, path):
        s = socket.socket(socket.AF_UNIX)
        s.connect(path)
        super().__init__(s)
        self.agent = struct.unpack('<8xIQQ', self.expect(HELLO))[1]

    def run(self, argv, **kw):
        stdin = kw.pop('stdin', b'')
        keep = kw.pop('keep_stdin', False)
        return run(self, 0, start(argv, **kw), stdin=stdin, keep_stdin=keep)


class BothTest(Case):
    """xnu-broker and xnu-agentd together."""

    def setUp(self):
        super().setUp()
        self.relay = Relay(self.path('host'), self.path('hosted'))
        self.closers.append(self.relay)
        self.relay.start()
        self.broker = self.spawn('xnu-broker', '--chan', self.path('host'), '--socket', self.path('sock'))
        self.agent = self.spawn('xnu-agentd', self.path('hosted'))
        self.assertTrue(self.relay.host_spoke.wait(TIMEOUT), 'the broker did not open its device')

    def client(self):
        c = Client(self.path('sock'))
        self.closers.append(c)
        return c

    def test_exits(self):
        self.assertEqual(self.client().run(['/bin/sh', '-c', 'exit 0']), (b'', b'', (EXITED, 0)))
        self.assertEqual(self.client().run(['/bin/sh', '-c', 'echo out; echo err >&2; exit 42']), (b'out\n', b'err\n', (EXITED, 42)))
        self.assertEqual(self.client().run(['/bin/sh', '-c', 'kill -9 $$'])[2], (SIGNALED, 9))
        self.assertEqual(self.client().run(['/nonexistent/command'])[2], (SPAWN_ERRNO, errno.ENOENT))
        self.assertEqual(self.client().run(['/bin/sleep', '1000'], timeout_ms=300)[2], (TIMED_OUT, 0))

    def test_instance_lost_and_found_again(self):
        c = self.client()
        c.send(START, payload=start(['/bin/sh', '-c', 'echo $$; exec sleep 1000']))
        pid = int(c.line())
        self.relay.cut()
        self.lost(c)
        self.wait_gone(pid)	# the agent ended the command of a broker that is gone
        again = self.client()	# its HELLO: both opened their devices again and found each other
        self.assertNotEqual(again.agent, c.agent, 'the agent has a new epoch')
        self.assertEqual(again.run(['/bin/echo', 'back']), (b'back\n', b'', (EXITED, 0)))
        self.assertEqual(self.relay.joined, 2)

    def lost(self, c):
        """The client's session ends with InstanceLost, and its connection with it."""
        while True:
            f = c.recv()
            if f[0] == EXIT:
                break
        self.assertEqual(struct.unpack('<II', f[3]), (INSTANCE_LOST, 0))
        self.assertIsNone(c.recv())

    def test_agent_that_dies_and_is_started_again(self):
        c = self.client()
        c.send(START, payload=start(['/bin/cat']))	# (it ends with its stdin, which the agent holds)
        self.agent.kill()
        self.agent.wait(TIMEOUT)
        self.lost(c)
        waiting = self.client_before_hello()
        self.agent = self.spawn('xnu-agentd', self.path('hosted'))	# as launchd starts it again
        self.assertNotEqual(struct.unpack('<8xIQQ', waiting.expect(HELLO))[1], c.agent)
        self.assertEqual(run(waiting, 0, start(['/bin/echo', 'back'])), (b'back\n', b'', (EXITED, 0)))

    def client_before_hello(self):
        s = socket.socket(socket.AF_UNIX)
        s.connect(self.path('sock'))
        self.closers.append(s)
        return Link(s)

    def test_broker_that_dies_and_is_started_again(self):
        c = self.client()
        c.send(START, payload=start(['/bin/sh', '-c', 'echo $$; exec sleep 1000']))
        pid = int(c.line())
        self.broker.kill()
        self.broker.wait(TIMEOUT)
        self.assertIsNone(c.recv())
        self.wait_gone(pid)	# the agent ended the command of a broker that is gone
        self.relay.host_spoke.clear()
        self.broker = self.spawn('xnu-broker', '--chan', self.path('host'), '--socket', self.path('sock'))	# over the dead one's socket
        self.assertTrue(self.relay.host_spoke.wait(TIMEOUT))
        again = self.client()
        self.assertNotEqual(again.agent, c.agent, 'the agent opened its device again: a new epoch')
        self.assertEqual(again.run(['/bin/echo', 'back']), (b'back\n', b'', (EXITED, 0)))

    def test_a_client_that_goes_away_ends_its_command(self):
        c = self.client()
        c.send(START, payload=start(['/bin/sh', '-c', 'echo $$; exec sleep 1000']))	# no time limit: nothing else would end it
        pid = int(c.line())
        c.close()
        self.wait_gone(pid)
        for _ in range(3):	# and its place is free again, on both sides
            self.assertEqual(self.client().run(['/bin/echo', 'next']), (b'next\n', b'', (EXITED, 0)))

    def test_a_client_that_goes_away_while_the_workspace_is_waited_for(self):
        self.gated_mount_helper()
        a, b = self.client(), self.client()
        a.send(START, payload=start(['/bin/sh', '-c', 'echo ran > started.a'], flags=WORKSPACE))
        b.send(START, payload=start(['/bin/sh', '-c', 'echo ran'], flags=WORKSPACE))
        self.assertEqual(self.client().run(['/bin/echo', 'both wait'])[0], b'both wait\n')	# (both STARTs are with the agent)
        a.close()
        self.assertEqual(self.client().run(['/bin/echo', 'one waits'])[0], b'one waits\n')	# (and so is the end of a's session)
        self.open_gate()
        out, err, ends, how = b.rest()
        self.assertEqual((out, err, sorted(ends), how), (b'ran\n', b'', [STDOUT, STDERR], (EXITED, 0)))
        self.assertFalse(os.path.exists(self.path('started.a')))
        with open(self.path('mount.calls')) as f:
            self.assertEqual(f.read(), 'called\n')

    def test_many_at_once(self):
        results, threads = {}, []

        def one(i):
            blob = bytes((j * (i + 3) + (j >> 8)) & 0xff for j in range(300000))
            out, err, how = self.client().run(['/bin/sh', '-c', 'cat; echo "end %d" >&2; exit %d' % (i, i)], stdin=blob)
            results[i] = (out == blob, err, how)

        for i in range(12):
            threads.append(threading.Thread(target=one, args=(i,)))
            threads[-1].start()
        for t in threads:
            t.join(TIMEOUT)
        self.assertEqual(results, {i: (True, b'end %d\n' % i, (EXITED, i)) for i in range(12)})

    def flood(self, held):
        """A command that writes 32 MiB to stdout; held: its client takes one window of it and then nothing."""
        c = self.client()
        c.send(START, payload=start(['/usr/bin/head', '-c', str(32 << 20), '/dev/zero']))
        c.send(CLOSE, 0, STDIN)
        got = 0
        while held and got < WINDOW:
            got += len(c.expect(DATA, arg=STDOUT))
        return c, got

    def drain(self, c, got, result):
        while True:
            f = c.recv()
            if f[0] == DATA:
                got += len(f[3])
                c.send(CREDIT, 0, f[1], struct.pack('<I', len(f[3])))
            elif f[0] == EXIT:
                result.append((got, struct.unpack('<II', f[3])))
                return

    def control_is_prompt(self):
        """A short command, a SIGKILL and a WINCH, each timed from its frame to its effect: (seconds, ...)."""
        victim = self.client()
        victim.send(START, payload=start(['/bin/sh', '-c', 'echo up; exec sleep 1000']))
        self.assertEqual(victim.line(), b'up\n')
        term = self.client()
        term.send(START, payload=start([os.path.join(BUILD, 'winch')], flags=PTY, size=(24, 80)))
        term.expect(CLOSE, arg=STDERR)
        self.assertTrue(term.line().startswith(b'size 24 80 '))
        quick = self.client()
        t0 = time.monotonic()
        self.assertEqual(quick.run(['/bin/echo', 'quick']), (b'quick\n', b'', (EXITED, 0)))
        t1 = time.monotonic()
        victim.send(SIGNAL, payload=struct.pack('<I', 9))
        victim.expect(CLOSE)
        victim.expect(CLOSE)
        self.assertEqual(struct.unpack('<II', victim.expect(EXIT)), (SIGNALED, 9))
        t2 = time.monotonic()
        term.send(WINCH, payload=struct.pack('<HHHH', 50, 132, 0, 0))
        self.assertEqual(term.line(), b'size 50 132\r\n')
        t3 = time.monotonic()
        return t1 - t0, t2 - t1, t3 - t2

    def test_a_held_flood_starves_nobody(self):
        held, got = self.flood(held=True)
        quick, kill, winch = self.control_is_prompt()
        self.assertLess(quick, 1.0, 'a short command next to a flood nobody reads')
        self.assertLess(kill, 0.1, 'SIGKILL next to a flood nobody reads')
        self.assertLess(winch, 0.1, 'WINCH next to a flood nobody reads')
        result = []	# and the flood itself, once its client reads: every byte of it
        held.send(CREDIT, 0, STDOUT, struct.pack('<I', got))
        self.drain(held, got, result)
        self.assertEqual(result, [(32 << 20, (EXITED, 0))])

    def test_a_flowing_flood_starves_nobody(self):
        c = self.client()	# a command that writes for as long as it lives, to a client that takes it as fast as it comes
        c.send(START, payload=start(['/bin/cat', '/dev/zero']))
        result = []
        t = threading.Thread(target=self.drain, args=(c, 0, result))
        t.start()
        quick, kill, winch = self.control_is_prompt()
        self.assertLess(quick, 1.0, 'a short command next to a flood at full speed')
        self.assertLess(kill, 0.1, 'SIGKILL next to a flood at full speed')
        self.assertLess(winch, 0.1, 'WINCH next to a flood at full speed')
        self.assertTrue(t.is_alive())
        c.send(SIGNAL, payload=struct.pack('<I', 9))
        t.join(TIMEOUT)
        self.assertEqual(result[0][1], (SIGNALED, 9))
        self.assertGreater(result[0][0], 4 * WINDOW, 'the flood flowed meanwhile: credit went round')

    def test_signal_overtakes_stdin(self):
        c = self.client()
        c.send(START, payload=start(['/bin/sh', '-c', 'echo up; exec sleep 1000']))	# it never reads its stdin
        self.assertEqual(c.line(), b'up\n')
        for _ in range(4):	# a window of stdin on its way to it
            c.send(DATA, 0, STDIN, b'i' * 16384)
        t = time.monotonic()
        c.send(SIGNAL, payload=struct.pack('<I', 15))
        while True:
            f = c.recv()
            if f[0] == EXIT:
                break
        self.assertEqual(struct.unpack('<II', f[3]), (SIGNALED, 15))
        self.assertLess(time.monotonic() - t, 0.1, 'SIGTERM behind a window of stdin')


@unittest.skipUnless(sys.platform == 'darwin', 'xnu-mount-workspace is the hosted system\'s (a Mac runs its tests)')
class MountTest(Case):
    """xnu-mount-workspace with the test's files, the test's user as root, and a stand-in mount_nfs."""

    def setUp(self):
        super().setUp()
        os.mkdir(self.path('mnt'))
        with open(self.path('mount_nfs'), 'w') as f:
            f.write('#!/bin/sh\nfor a in "$@"; do echo "$a"; done > mount_nfs.args\nenv > mount_nfs.env\nexit $(cat status 2>/dev/null || echo 0)\n')
        os.chmod(self.path('mount_nfs'), 0o755)
        self.server = self.neighbour()

    def neighbour(self):
        """An address on a network this machine is directly on, and not its own."""
        out = subprocess.run(['/sbin/ifconfig'], stdout=subprocess.PIPE, check=True).stdout.decode().split('\n')
        for line in out:
            w = line.split()
            if len(w) >= 4 and w[0] == 'inet' and w[2] == 'netmask' and not w[1].startswith('127.'):
                addr = struct.unpack('>I', socket.inet_aton(w[1]))[0]
                mask = int(w[3], 16)
                if mask not in (0, 0xffffffff):
                    other = (addr & mask) | ((addr + 1) & ~mask & 0xffffffff)
                    return socket.inet_ntoa(struct.pack('>I', other))
        self.skipTest('this machine is on no IPv4 network')

    def conf(self, text, mode=0o644):
        with open(self.path('workspace.conf'), 'w') as f:
            f.write(text)
        os.chmod(self.path('workspace.conf'), mode)

    def good(self, generation=7):
        self.conf('# the host\nserver=%s\nexport=/workspace\n\ngeneration=%d\n' % (self.server, generation))

    def helper(self, *args, mountpoint=None):
        env = {'XMW_TEST_MOUNTPOINT': mountpoint or self.path('mnt'), 'SECRET': 'from the caller'}
        return subprocess.run([os.path.join(BUILD, 'xnu-mount-workspace')] + list(args), cwd=self.dir, env=env, stderr=subprocess.PIPE)

    def mounted_with(self):
        with open(self.path('mount_nfs.args')) as f:
            return f.read().split('\n')[:-1]

    def test_mounts_with_fixed_options(self):
        self.good()
        r = self.helper()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn(b'xnu-mount-workspace: ', r.stderr)
        self.assertEqual(self.mounted_with(), ['-o', 'vers=4.0,tcp,port=2049,noacl,nosuid,nodev', self.server + ':/workspace', self.path('mnt')])
        with open(self.path('mount_nfs.env')) as f:
            self.assertNotIn('SECRET', f.read(), "nothing of the caller's environment reaches mount_nfs")
        with open(self.path('state/workspace.generation')) as f:
            self.assertEqual(f.read(), '7\n')
        self.assertEqual(self.on_record(), self.server + ':/workspace\n')

    def on_record(self):
        """What the helper has written down as mounted by it; None: nothing."""
        try:
            with open(self.path('state/workspace.mounted')) as f:
                return f.read()
        except FileNotFoundError:
            return None

    def test_an_argument_is_refused(self):
        self.good()
        for args in (['/elsewhere'], ['-o', 'suid'], ['']):
            r = self.helper(*args)
            self.assertEqual(r.returncode, errno.EINVAL, args)
            self.assertFalse(os.path.exists(self.path('mount_nfs.args')))

    def test_mount_nfs_status_is_the_helpers(self):
        self.good()
        with open(self.path('status'), 'w') as f:
            f.write('60\n')
        self.assertEqual(self.helper().returncode, 60)
        self.assertIsNone(self.on_record(), 'a mount that failed is on record as mounted')

    def refused(self, code):
        r = self.helper()
        self.assertEqual(r.returncode, code, r.stderr)
        self.assertIn(b'xnu-mount-workspace: ', r.stderr)	# (the test's build may say things of its own there too)
        self.assertFalse(os.path.exists(self.path('mount_nfs.args')), 'mount_nfs was run')

    def test_no_configuration(self):
        self.refused(errno.ENOENT)

    def test_configuration_others_can_write(self):
        self.conf('server=%s\nexport=/workspace\ngeneration=7\n' % self.server, mode=0o664)
        self.refused(errno.EPERM)
        os.chmod(self.path('workspace.conf'), 0o646)
        self.refused(errno.EPERM)

    def test_configuration_through_a_link(self):
        self.good()
        os.rename(self.path('workspace.conf'), self.path('real.conf'))
        os.symlink('real.conf', self.path('workspace.conf'))
        self.refused(errno.ELOOP)

    def test_bad_configurations(self):
        s = self.server
        for text in ('server=%s\nexport=/workspace\n' % s,	# no generation
                     'server=%s\nexport=/workspace\ngeneration=0\n' % s,
                     'server=%s\nexport=/workspace\ngeneration=-1\n' % s,
                     'server=%s\nexport=/workspace\ngeneration=7x\n' % s,
                     'server=%s\nexport=/workspace\ngeneration=99999999999999999999999\n' % s,
                     'server=%s\nexport=/workspace\ngeneration=7\ngeneration=8\n' % s,	# said twice
                     'server=%s\nexport=/workspace\ngeneration=7\noptions=suid\n' % s,	# not a setting
                     'server=%s\nexport=workspace\ngeneration=7\n' % s,
                     'server=%s\nexport=/a/../b\ngeneration=7\n' % s,
                     'server=%s\nexport=/a b\ngeneration=7\n' % s,
                     'server=%s\nexport=/w,suid\ngeneration=7\n' % s,
                     'server=host.example.com\nexport=/workspace\ngeneration=7\n',
                     'server=%s\nexport=/workspace\ngeneration=7\njust words\n' % s):
            self.conf(text)
            self.refused(errno.EINVAL)

    def test_server_elsewhere(self):
        for server in ('127.0.0.1', '203.0.113.9'):	# this system itself; somewhere a router leads
            self.conf('server=%s\nexport=/workspace\ngeneration=7\n' % server)
            self.refused(errno.EADDRNOTAVAIL)

    def test_older_generation_is_refused(self):
        self.good(7)
        self.assertEqual(self.helper().returncode, 0)
        os.unlink(self.path('mount_nfs.args'))
        self.good(6)
        self.refused(errno.ESTALE)
        self.good(8)	# a newer one mounts, and is the one to beat from then on
        self.assertEqual(self.helper().returncode, 0)
        os.unlink(self.path('mount_nfs.args'))
        self.good(7)
        self.refused(errno.ESTALE)

    def mounted(self, kind, source):
        with open(self.path('mounted'), 'w') as f:
            f.write('%s %s\n' % (kind, source))

    def unmounted(self):
        try:
            with open(self.path('unmounted')) as f:
                return f.read()
        except FileNotFoundError:
            return ''

    def test_mounted_already_by_this_generation(self):
        self.good(7)
        self.assertEqual(self.helper().returncode, 0)
        os.unlink(self.path('mount_nfs.args'))
        self.mounted('nfs', self.server + ':/workspace')
        self.assertEqual(self.helper().returncode, 0)
        self.assertFalse(os.path.exists(self.path('mount_nfs.args')), 'mounted twice')
        self.assertEqual(self.unmounted(), '')

    def test_newer_generation_takes_the_older_ones_place(self):
        self.good(7)
        self.assertEqual(self.helper().returncode, 0)
        os.unlink(self.path('mount_nfs.args'))
        self.mounted('nfs', self.server + ':/workspace')
        self.conf('server=%s\nexport=/workspace-of-8\ngeneration=8\n' % self.server)
        r = self.helper()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.unmounted(), self.path('mnt') + ' by force\n')
        self.assertEqual(self.mounted_with()[2:], [self.server + ':/workspace-of-8', self.path('mnt')])
        with open(self.path('state/workspace.generation')) as f:
            self.assertEqual(f.read(), '8\n')
        self.assertEqual(self.on_record(), self.server + ':/workspace-of-8\n')

    def test_older_generation_that_cannot_be_unmounted(self):
        self.good(7)
        self.assertEqual(self.helper().returncode, 0)
        os.unlink(self.path('mount_nfs.args'))
        self.mounted('nfs', self.server + ':/workspace')
        open(self.path('unmount-fails'), 'w').close()
        self.good(8)
        self.refused(errno.EBUSY)
        with open(self.path('state/workspace.generation')) as f:
            self.assertEqual(f.read(), '7\n', 'the generation moves on only with its mount')

    def test_what_this_helper_did_not_mount_is_left_alone(self):
        self.good(7)
        self.assertEqual(self.helper().returncode, 0)
        os.unlink(self.path('mount_nfs.args'))
        for kind, source, generation in (('nfs', self.server + ':/elsewhere', 7),	# this generation's, from another place
                                         ('apfs', '/dev/disk9s1', 8),	# not a workspace at all, whatever the generation
                                         ('apfs', '/dev/disk9s1', 7)):
            self.mounted(kind, source)
            self.good(generation)
            self.refused(errno.EBUSY)
            self.assertEqual(self.unmounted(), '')

    def test_another_nfs_mount_is_left_alone_by_a_newer_generation(self):
        self.good(7)
        self.assertEqual(self.helper().returncode, 0)
        os.unlink(self.path('mount_nfs.args'))
        self.mounted('nfs', self.server + ':/somebodys-own')	# an older generation is on record, and this is not what it mounted
        self.good(8)
        self.refused(errno.EBUSY)
        self.assertEqual(self.unmounted(), '')
        with open(self.path('state/workspace.generation')) as f:
            self.assertEqual(f.read(), '7\n')

    def test_after_a_mount_that_failed_nothing_there_is_this_helpers(self):
        self.good(7)
        with open(self.path('status'), 'w') as f:
            f.write('60\n')
        self.assertEqual(self.helper().returncode, 60)	# the generation is written down, and no mount
        os.unlink(self.path('status'))
        os.unlink(self.path('mount_nfs.args'))
        self.mounted('nfs', self.server + ':/workspace')	# mounted by hand since, from the very place
        self.refused(errno.EBUSY)	# not this generation's workspace either: it is not on the helper's record
        self.good(8)
        self.refused(errno.EBUSY)
        self.assertEqual(self.unmounted(), '')

    def test_nothing_on_record_nothing_unmounted(self):
        self.mounted('nfs', self.server + ':/workspace')	# an NFS mount there, and this helper never ran
        self.good(8)
        self.refused(errno.EBUSY)
        self.assertEqual(self.unmounted(), '')

    def call(self):
        """A call of the helper whose mount takes as long as the test lets it, each mount at a gate of its own."""
        if not os.path.exists(self.path('gate1')):
            for gate in 'gate1', 'gate2':
                os.mkfifo(self.path(gate))
            with open(self.path('mount_nfs'), 'w') as f:
                f.write('#!/bin/sh\necho start >> mounts\nread go < "gate$(grep -c start mounts)"\necho end >> mounts\n')
            self.good()
        return subprocess.Popen([os.path.join(BUILD, 'xnu-mount-workspace')], cwd=self.dir, env={'XMW_TEST_MOUNTPOINT': self.path('mnt')})

    def locked(self):
        with open(self.path('state/workspace.lock')) as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
        return False

    def test_one_call_at_a_time(self):
        calls = [self.call(), self.call()]
        gate = self.at_gate('gate1')	# one call has come to its mount: the lock is its own, in the mount too
        self.assertTrue(self.locked())
        os.write(gate, b'go\n')
        os.close(gate)
        self.open_gate('gate2')	# the other call's mount, which did not start before the first one's ended
        self.assertEqual([c.wait(TIMEOUT) for c in calls], [0, 0])
        with open(self.path('mounts')) as f:
            self.assertEqual(f.read().split(), ['start', 'end', 'start', 'end'])

    def test_a_mount_has_the_lock_when_its_helper_is_gone(self):
        first = self.call()
        gate = self.at_gate('gate1')
        first.kill()	# the helper, while it waits for its mount_nfs, which goes on
        self.assertEqual(first.wait(TIMEOUT), -signal.SIGKILL)
        self.assertTrue(self.locked())
        second = self.call()
        os.write(gate, b'go\n')
        os.close(gate)
        self.open_gate('gate2')	# the second call's mount: it did not start before the first one's had ended
        self.assertEqual(second.wait(TIMEOUT), 0)
        with open(self.path('mounts')) as f:
            self.assertEqual(f.read().split(), ['start', 'end', 'start', 'end'])

    def test_something_else_mounted_there(self):
        self.good()
        r = self.helper(mountpoint='/dev')
        self.assertEqual(r.returncode, errno.EBUSY, r.stderr)
        self.assertFalse(os.path.exists(self.path('mount_nfs.args')))


if __name__ == '__main__':
    unittest.main(verbosity=2)
