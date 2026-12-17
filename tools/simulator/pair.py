# SPDX-License-Identifier: GPL-2.0-only
"""Prepare two independent devices in one local CoreSimulator device set."""

import argparse
import json
import subprocess
import sys
import uuid

RUNTIME = "com.apple.CoreSimulator.SimRuntime.iOS-27-0"
BUILD = "24A434"
MODEL = "iPhone 17e"
NAMES = ("xnulinux-A", "xnulinux-B")


def simctl(*args):
    return subprocess.check_output(["xcrun", "simctl", *args], text=True, timeout=300).strip()


def prepare(call, apply=False):
    inventory = json.loads(call("list", "-j"))
    compatible = [r for r in inventory["runtimes"] if r["identifier"] == RUNTIME
                  and r.get("buildversion") == BUILD and r.get("isAvailable") is True]
    if len(compatible) != 1:
        raise ValueError(f"Select Xcode with the available iOS 27.0 runtime build {BUILD}")
    models = [d["identifier"] for d in inventory["devicetypes"] if d["name"] == MODEL]
    if len(models) != 1:
        raise ValueError(f"Expected one {MODEL} device type")
    model = models[0]
    existing = {}
    for runtime, devices in inventory["devices"].items():
        for device in devices:
            name = device["name"]
            if name not in NAMES:
                continue
            if (name in existing or runtime != RUNTIME or device.get("deviceTypeIdentifier") != model
                    or device.get("isAvailable") is not True or device["state"] not in ("Booted", "Shutdown")):
                raise ValueError(f"Conflicting, unavailable or busy simulator: {name}")
            existing[name] = (str(uuid.UUID(device["udid"])), device["state"])
    if len({udid for udid, _ in existing.values()}) != len(existing):
        raise ValueError("Expected distinct device IDs")
    for name in NAMES:
        if name not in existing:
            if not apply:
                print(name, "would create and boot")
                continue
            udid = str(uuid.UUID(call("create", name, model, RUNTIME)))
            print(name, udid, "created", flush=True)
            existing[name] = (udid, "Shutdown")
        udid, state = existing[name]
        if apply:
            call("bootstatus", udid, "-b")
            print(name, udid, "ready", flush=True)
        else:
            print(name, udid, state)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="create missing devices and wait for both to boot")
    try:
        prepare(simctl, parser.parse_args().apply)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        sys.exit(f"Simulator pair failed: {exc}")
