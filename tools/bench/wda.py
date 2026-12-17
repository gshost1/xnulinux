# SPDX-License-Identifier: GPL-2.0-only
"""An offline WebDriverAgent task on a fresh child of the simulator snapshot."""
import hashlib
import http.client
import json
import os
from pathlib import Path
import pwd
import re
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET


def require(ok, why):
    if not ok:
        raise RuntimeError(why)


def record(step, **kw):
    print(json.dumps(dict(step=step, **kw)), flush=True)


class MissingElement(RuntimeError):
    pass


def request(path, method="GET", payload=None, timeout=60):
    # No redirect, proxy, or external destination. WDA and app are in the isolated child.
    conn = http.client.HTTPConnection("127.0.0.1", 8100, timeout=timeout)
    try:
        conn.request(method, path, None if payload is None else json.dumps(payload),
                     {"Content-Type": "application/json"})
        rsp = conn.getresponse()
        raw = rsp.read(8_000_001)
        require(len(raw) <= 8_000_000, "WDA oversized response")
        body = json.loads(raw)
        value = body["value"]
        if rsp.status != 200 or (isinstance(value, dict) and "error" in value):
            error = value.get("error") if isinstance(value, dict) else None
            if error not in ("no such element", "invalid session id", "unknown command", "unknown error",
                             "stale element reference", "no such alert", "invalid selector", "timeout"):
                error = "other"
            message = f"WDA HTTP {rsp.status} {error}"
            if rsp.status == 404 and error == "no such element":
                raise MissingElement(message)
            raise RuntimeError(message)
        return body
    finally:
        conn.close()


def checked_id(value):
    require(isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9-]{1,128}", value), "invalid WDA id")
    return value


def map_button(session):
    # Let the app finish its first launch and only interact with the known Maps control.
    src = request(session + "/source", timeout=120)["value"]
    root = ET.fromstring(src)
    buttons = [e for e in root.iter() if e.tag == "XCUIElementTypeButton"]
    labels = [e.get("label", "") for e in buttons]
    alert = any(e.tag == "XCUIElementTypeAlert" for e in root.iter())
    record("tree", sha256=hashlib.sha256(src.encode()).hexdigest(), buttons=len(buttons),
           exact_maps=labels.count("Maps"), map_labels=sum("Map" in s for s in labels), alert=alert)
    require(not alert, "unexpected UI alert")
    locator = {"using": "accessibility id", "value": "Maps"}
    try:
        hit = request(session + "/element", "POST", locator)["value"]
    except MissingElement:
        locator = {"using": "predicate string", "value": "type == 'XCUIElementTypeButton' AND label CONTAINS 'Map'"}
        hit = request(session + "/element", "POST", locator)["value"]
    elem = checked_id(hit.get("ELEMENT") or hit["element-6066-11e4-a52e-4f735466cecf"])
    label = request(session + "/element/" + elem + "/attribute/label")["value"]
    require(isinstance(label, str) and re.fullmatch(r"Maps?(, [0-9]+ of [0-9]+)?", label), "wrong tab")
    record("found", label=label, selector=locator)
    return elem


def exercise(workdir):
    bundle = {"bundleId": "com.iosworld.benchmark.trailblaze"}
    data = request("/session", "POST", {"capabilities": {"alwaysMatch": {}}}, 90)
    session = "/session/" + checked_id(data.get("sessionId") or data["value"]["sessionId"])
    try:
        record("session")
        request(session + "/wda/apps/launch", "POST", bundle, 90)
        time.sleep(10)
        state = request(session + "/wda/apps/state", "POST", bundle)["value"]
        require(state == 4, "app not foreground")
        record("foreground", app=bundle["bundleId"], state=state)
        elem = map_button(session)
        started = time.monotonic()
        request(session + "/element/" + elem + "/click", "POST", {})
        clicked = time.monotonic()
        time.sleep(4)
        state = request(session + "/wda/apps/state", "POST", bundle)["value"]
        require(state == 4, "app left foreground after interaction")
        shot = workdir / "after.png"
        subprocess.run(["xcrun", "simctl", "io", "booted", "screenshot", str(shot)],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=45, check=True)
        image = shot.read_bytes()
        frame_s = time.monotonic() - clicked
        require(image.startswith(b"\x89PNG\r\n\x1a\n") and len(image) > 102400, "missing or small shot")
        record("clicked", tab="Maps", state=state, png_bytes=len(image), sha256=hashlib.sha256(image).hexdigest(),
               click_s=clicked-started, frame_s=frame_s)
        require(frame_s <= 15, "post-click screenshot took over 15s")
        request(session + "/wda/apps/terminate", "POST", bundle)
    finally:
        request(session, "DELETE", timeout=25)


def guest(warm=False):
    require(sys.platform == "darwin" and pwd.getpwuid(os.getuid()).pw_name == "xnu" and
            Path("/dev/xnuchan1").exists(), "expected the disposable macOS guest")
    out = Path(tempfile.mkdtemp(prefix="m5-trial-"))
    devices = json.loads(subprocess.check_output(["xcrun", "simctl", "list", "devices", "booted", "-j"],
                                                 timeout=30))["devices"]
    ids = [row["udid"] for rows in devices.values() for row in rows if row["state"] == "Booted"]
    require(len(ids) == 1 and re.fullmatch("[A-Fa-f0-9-]{36}", ids[0]), "need one booted simulator")
    if warm:
        subprocess.run(["xcrun", "simctl", "get_app_container", ids[0], "com.iosworld.benchmark.trailblaze"],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True, timeout=30)
        record("preinstalled", app="TrailBlaze")
        require(request("/status", timeout=10)["value"].get("ready") is True, "prewarmed WDA unavailable")
        record("WDA-ready", prewarmed=True)
        exercise(out)
        record("done")
        return
    dd = out / "wda-dd"
    log = open(out / "work.log", "xb")
    subprocess.run(["xcrun", "simctl", "install", ids[0],
                    "/Users/Shared/iosworld-apps/apps/trailblaze/TrailBlaze.app"],
                   stdout=log, stderr=log, check=True, timeout=120)
    subprocess.run(["xcrun", "simctl", "privacy", ids[0], "grant", "location-always",
                    "com.iosworld.benchmark.trailblaze"], stdout=log, stderr=log, check=True, timeout=45)
    subprocess.run(["xcrun", "simctl", "location", ids[0], "set", "37.3349,-122.0090"],
                   stdout=log, stderr=log, check=True, timeout=45)
    record("installed", app="TrailBlaze", simulated_location=True)
    subprocess.run(["/bin/cp", "-cR", "/Users/Shared/wda-dd", dd], check=True, timeout=120)
    xct, = list((dd / "Build/Products").glob("*.xctestrun"))
    proc = subprocess.Popen(["xcodebuild", "test-without-building", "-xctestrun", xct,
                             "-destination", "id=" + ids[0]], stdout=log, stderr=log,
                            stdin=subprocess.DEVNULL)
    try:
        end = time.monotonic() + 240
        while proc.poll() is None and time.monotonic() < end:
            try:
                if request("/status", timeout=5).get("value"):
                    break
            except (OSError, http.client.HTTPException):
                pass
            time.sleep(3)
        else:
            raise RuntimeError("xcodebuild exited or WDA failed to answer")
        record("WDA-ready")
        exercise(out)
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(15)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(10)
        log.close()
    record("done")


if __name__ == "__main__":
    if sys.argv[1:] not in (["--guest"], ["--guest-warm"]):
        sys.exit("usage: python3 wda.py --guest | --guest-warm")
    guest(sys.argv[1] == "--guest-warm")
