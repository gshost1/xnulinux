#!/bin/bash
# SPDX-License-Identifier: GPL-2.0-only
# A smoke job for an ephemeral guest: runner version, toolchains through the runner's own Node, an optional Swift
# package test, and a marker written to the CoW disk that must not survive into the next boot.
set -euo pipefail
echo "=== Ephemeral CI Job Hostname & Uptime ==="
hostname
uptime
cd ~/actions-runner
echo "RUNNER_VER=$(./bin/Runner.Listener --version)"
# the runner ships the Node it needs (node20 today, node24 next): take the newest one there is
NODE=$(find ./externals -maxdepth 3 -path './externals/node*/bin/node' -type f 2>/dev/null | sort -V | tail -n 1)
[ -n "$NODE" ] || { echo "no Node under ~/actions-runner/externals" >&2; exit 1; }
SWIFT_PKG=${SWIFT_PKG:-$HOME/t/hello}
SWIFT_PKG="$SWIFT_PKG" "$NODE" -e "
  const { execSync } = require('child_process');
  const fs = require('fs');
  console.log('Node:', process.version, process.arch);
  console.log(execSync('clang --version | head -n 1', {encoding:'utf8'}).trim());
  console.log(execSync('swift --version 2>&1 | head -n 1', {encoding:'utf8'}).trim());
  const pkg = process.env.SWIFT_PKG;
  if (fs.existsSync(pkg + '/Package.swift')) {
    execSync('swift test', {cwd: pkg, stdio: 'inherit'});
  } else {
    console.log('no Swift package at ' + pkg + ': swift test skipped');
  }
"
CE_MARKER="/var/tmp/ephemeral_cow_marker_$(date +%s).txt"
echo "dirty-cow-write" > "$CE_MARKER"
echo "Wrote ephemeral marker $CE_MARKER (must not persist to next CoW boot)"
ls -la "$CE_MARKER"
