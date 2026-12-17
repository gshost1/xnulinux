# SPDX-License-Identifier: GPL-2.0-only
"""Deterministic tests for the publish and query order of the pipe counters."""

import os
import sys
import unittest
import unittest.mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fake_guestd


class Stepping:
    def __init__(self, real, step):
        self.real = real
        self.step = step

    def unpack_from(self, buf, off):
        result = self.real.unpack_from(buf, off)
        self.step()
        return result


class InflightOrder(unittest.TestCase):
    def test_record_counts_as_sent_before_it_is_written(self):
        counters = bytearray(32)
        fake_guestd.COUNTER.pack_into(counters, 0, 6)
        expected = fake_guestd.RECORD.pack(7, 123)

        seen = []
        written = []

        def write_all(fd, data):
            seen.append(fake_guestd.COUNTER.unpack_from(counters, 0)[0])
            written.append(bytes(data))
            return len(data)

        with unittest.mock.patch.object(fake_guestd.os, "write", side_effect=write_all):
            fake_guestd.send_record(-1, counters, 7, 123)
        self.assertEqual(seen, [7])
        self.assertEqual(b"".join(written), expected)

        counters = bytearray(32)
        fake_guestd.COUNTER.pack_into(counters, 0, 6)
        seen = []
        written = []
        first = True

        def write_partially(fd, data):
            nonlocal first
            seen.append(fake_guestd.COUNTER.unpack_from(counters, 0)[0])
            n = 3 if first else len(data)
            first = False
            written.append(bytes(data[:n]))
            return n

        with unittest.mock.patch.object(fake_guestd.os, "write", side_effect=write_partially):
            fake_guestd.send_record(-1, counters, 7, 123)
        self.assertEqual(seen, [7, 7])
        self.assertEqual(written, [expected[:3], expected[3:]])

    def test_query_reads_seq_last_before_seq_sent(self):
        real_counter = fake_guestd.COUNTER
        real_tail = fake_guestd.TAIL
        counters = bytearray(32)
        real_counter.pack_into(counters, 0, 5)
        real_tail.pack_into(counters, 8, 5, 0, 0)

        def step():
            sent = real_counter.unpack_from(counters, 0)[0]
            real_counter.pack_into(counters, 0, sent + 1)
            last = real_counter.unpack_from(counters, 8)[0]
            real_counter.pack_into(counters, 8, last + 1)

        with unittest.mock.patch.object(fake_guestd, "COUNTER", Stepping(real_counter, step)):
            with unittest.mock.patch.object(fake_guestd, "TAIL", Stepping(real_tail, step)):
                result = fake_guestd.conversation(counters)

        self.assertGreaterEqual(result[0], result[1])
        self.assertEqual(result, (6, 5, 0, 0))


if __name__ == "__main__":
    unittest.main()
