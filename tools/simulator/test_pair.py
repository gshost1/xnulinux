# SPDX-License-Identifier: GPL-2.0-only
import json
import unittest
from unittest.mock import Mock, call

import pair


class PairTest(unittest.TestCase):
    def setUp(self):
        self.inventory = dict(runtimes=[dict(identifier=pair.RUNTIME, buildversion="24A434", isAvailable=True)],
                              devicetypes=[dict(identifier="model", name="iPhone 17e")],
                              devices={pair.RUNTIME: []})
        self.ids = [str(pair.uuid.UUID(int=i)) for i in (1, 2)]
        self.devices = self.inventory["devices"][pair.RUNTIME]

    def add(self, i):
        self.devices.append(dict(name=pair.NAMES[i], udid=self.ids[i], state="Booted",
                                 deviceTypeIdentifier="model", isAvailable=True))

    def test_preview(self):
        run = Mock(return_value=json.dumps(self.inventory))
        pair.prepare(run)
        run.assert_called_once_with("list", "-j")

    def test_create_two(self):
        run = Mock(side_effect=[json.dumps(self.inventory), self.ids[0], "", self.ids[1], ""])
        pair.prepare(run, True)
        self.assertEqual(run.call_args_list, [call("list", "-j"),
            call("create", "xnulinux-A", "model", pair.RUNTIME), call("bootstatus", self.ids[0], "-b"),
            call("create", "xnulinux-B", "model", pair.RUNTIME), call("bootstatus", self.ids[1], "-b")])

    def test_reuse(self):
        self.add(0)
        self.add(1)
        run = Mock(return_value=json.dumps(self.inventory))
        pair.prepare(run, True)
        self.assertEqual(run.call_args_list[1:], [call("bootstatus", i, "-b") for i in self.ids])

    def test_resume_partial_setup(self):
        self.add(0)
        run = Mock(side_effect=[json.dumps(self.inventory), "", self.ids[1], ""])
        pair.prepare(run, True)
        self.assertEqual(run.call_args_list[2], call("create", pair.NAMES[1], "model", pair.RUNTIME))

    def refused(self):
        run = Mock(return_value=json.dumps(self.inventory))
        with self.assertRaises(ValueError):
            pair.prepare(run, True)
        run.assert_called_once_with("list", "-j")

    def test_build(self):
        self.inventory["runtimes"][0]["buildversion"] = "other"
        self.refused()

    def test_conflict_before_create(self):
        self.add(1)
        self.devices[0]["deviceTypeIdentifier"] = "other"
        self.refused()

    def test_duplicate(self):
        self.add(0)
        self.add(0)
        self.refused()
