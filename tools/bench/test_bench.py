# SPDX-License-Identifier: GPL-2.0-only
"""Check the UI workload and paired Swift thresholds."""
import contextlib
import io
import json
import unittest
import tempfile
import subprocess
from pathlib import Path
from unittest.mock import patch

import swift as stop
import wda


class BenchTests(unittest.TestCase):
    def test_wda_protocol(self):
        for status, category, exc in ((404, "no such element", wda.MissingElement),
                                      (404, "invalid session id", RuntimeError),
                                      (200, "unknown error", RuntimeError), (302, "other", RuntimeError)):
            with patch.object(wda.http.client, "HTTPConnection") as client:
                rsp = client.return_value.getresponse.return_value
                rsp.status = status
                rsp.read.return_value = json.dumps({"value": {"error": category}}).encode()
                with self.assertRaises(exc) as seen:
                    wda.request("/element", "POST", {})
                self.assertEqual(type(seen.exception), exc)
                self.assertIn(category, str(seen.exception))
                client.return_value.close.assert_called_once()

    def test_wda_selector(self):
        tree = {"value": '<root><XCUIElementTypeButton label="Maps" /></root>'}
        element = {"value": {"ELEMENT": "abc-1"}}
        with patch.object(wda, "request") as req, contextlib.redirect_stdout(io.StringIO()):
            req.side_effect = [tree, wda.MissingElement(), element, {"value": "Maps"}]
            self.assertEqual(wda.map_button("/session/1"), "abc-1")
            self.assertEqual(req.call_args_list[2].args[2]["using"], "predicate string")
            for outcome in ([tree, RuntimeError("invalid session id")],
                            [tree, element, {"value": "Open third-party Map"}],
                            [tree, {"value": {"ELEMENT": "../x"}}]):
                req.side_effect = outcome
                with self.assertRaises(RuntimeError):
                    wda.map_button("/session/1")

    def run_case(self, t=(100,100), h=(100,100), c=(100,100), bad=None):
        def read(path):
            group = path.stem[-2]
            rows = [dict(setup=path.stem, kind="sap", run=i, of=2, rc=0,
                         real_s=v, host_wall_s=v+1) for i,v in
                    enumerate(dict(T=t,H=h,C=c)[group],1)]
            if bad and path.stem == "m5aC2":
                bad(rows)
            return "\n".join(map(json.dumps,rows))
        with patch.object(Path, "read_text", read), contextlib.redirect_stdout(io.StringIO()):
            return stop.judge(Path("."), "m5a")

    def test_lines(self):
        self.assertTrue(self.run_case(c=(125,115)))
        self.assertTrue(self.run_case(t=(115,115),c=(135,120)))
        for c in ((125.01,115),(125,115.01)):
            self.assertFalse(self.run_case(c=c))
        for c in ((135.01,120),(135,120.01)):
            self.assertFalse(self.run_case(t=(115,115),c=c))
        self.assertFalse(self.run_case(t=(115.01,115)))
        self.assertFalse(self.run_case(t=(115,115.01)))

    # --- K arms (S1, fix11): K0 / KZ judged by script against the same lines, with a 5-point UNDECIDED band
    def k_case(self, t=(100, 100), h=(100, 100), c=(100, 100), cc=(100, 100), k0=(100, 100), kz=(100, 100),
               skip=(), k=True):
        """Write real jsonl files (H/T/C x3, and with k the K0/KZ/CC x3) and run swift.py; (exit, stdout)."""
        with tempfile.TemporaryDirectory() as tmp:
            arms = dict(H=h, T=t, C=c)
            if k:
                arms.update(K0=k0, KZ=kz, CC=cc)
            for kind, vals in arms.items():
                for i in (1, 2, 3):
                    name = f"m5a{kind}{i}"
                    if name in skip:
                        continue
                    rows = [dict(setup=name, kind="sap", run=j, of=2, rc=0, real_s=v, host_wall_s=v + 1)
                            for j, v in enumerate(vals, 1)]
                    (Path(tmp) / f"{name}.jsonl").write_text("\n".join(map(json.dumps, rows)))
            r = subprocess.run(["python3", Path(__file__).with_name("swift.py"), tmp, "m5a"],
                               capture_output=True, text=True)
            return r.returncode, r.stdout + r.stderr

    def k_verdict(self, out):
        return json.loads([l for l in out.splitlines() if l.startswith('{"k_verdict"')][-1])["k_verdict"]

    def test_k_absent_is_the_old_behaviour(self):
        rc, out = self.k_case(k=False)
        self.assertEqual(rc, 0)
        self.assertNotIn("K0", out)
        self.assertNotIn("k_verdict", out)
        self.assertEqual(self.k_case(k=False, c=(125.01, 100))[0], 1)

    def test_k_band_on_the_t_lines(self):
        # first build line 25 %: PASS up to 20, UNDECIDED 20-30, OVER past 30; second build line 15 %: 10 / 20
        self.assertEqual(self.k_case(k0=(120, 110))[0], 0)
        rc, out = self.k_case(k0=(120.01, 100))
        self.assertEqual((rc, self.k_verdict(out)["K0"]), (3, "UNDECIDED"))
        self.assertEqual(self.k_case(k0=(130, 100))[0], 3)
        rc, out = self.k_case(k0=(130.01, 100))
        self.assertEqual((rc, self.k_verdict(out)), (4, dict(K0="OVER", KZ="PASS")))
        self.assertEqual(self.k_case(kz=(100, 110.01))[0], 3)
        self.assertEqual(self.k_case(kz=(100, 120.01))[0], 4)
        self.assertIn("UNDECIDED band +-5 points", self.k_case()[1])

    def test_k_band_on_the_h_lines(self):
        # T/H +11.1 % passes the T/H line; K0/T +18 % passes, but K0/H = 118/90 = +31.1 % sits in 30-40 (line 35)
        rc, out = self.k_case(h=(90, 90), k0=(118, 100))
        self.assertEqual((rc, self.k_verdict(out)["K0"]), (3, "UNDECIDED"))
        self.assertEqual(self.k_case(h=(90, 90), k0=(126.01, 100))[0], 4)   # +40.01 % vs H, +26 % vs T

    def test_k_uses_the_same_batch_chain_not_the_cross_batch_ratio(self):
        # K0/CC = 1.2, C/T = 1.1 -> K0/T = 1.32: OVER (line 25 + 5), although direct K0/T would be 2.4
        rc, out = self.k_case(c=(110, 100), cc=(200, 200), k0=(240, 200), kz=(200, 200))
        self.assertEqual((rc, self.k_verdict(out)["K0"]), (4, "OVER"))
        self.assertIn("(cross-batch, diagnostic)", out)
        # the same chain with K0/CC = 1.0: PASS, while direct K0/T is +100 % (a second batch that ran slower)
        rc, out = self.k_case(cc=(200, 200), k0=(200, 200), kz=(200, 200))
        self.assertEqual((rc, self.k_verdict(out)), (0, dict(K0="PASS", KZ="PASS")))
        self.assertIn("CC/C +100.000% (batch drift, diagnostic)", out)

    def test_k_invalid_or_missing_rep_never_passes(self):
        rc, out = self.k_case(skip=("m5aKZ2",))
        self.assertEqual(rc, 5)
        self.assertIn("K INVALID", out)
        self.assertIn("m5aKZ2", out)
        # an H/T/C line over still exits 1, with the K block present or not
        self.assertEqual(self.k_case(c=(125.01, 100))[0], 1)
        self.assertEqual(self.k_case(c=(125.01, 100), skip=("m5aCC1",))[0], 1)

    def test_bad(self):
        for bad in (lambda r:r.pop(),lambda r:r[0].update(rc=1),lambda r:r[1].update(run=1),
                    lambda r:r[1].update(real_s=float("nan")),lambda r:r[1].update(real_s=0)):
            with self.assertRaises(ValueError):
                self.run_case(bad=bad)
