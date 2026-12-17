<!-- SPDX-License-Identifier: GPL-2.0-only -->
# Working on scripts/fork

- **Containment code, fail closed.** These scripts keep a forked child from the host, other children, private and
  metadata addresses. A state they cannot read stops the run and is never taken for "absent": that guess lets one out.
- **The order is the safety property.** Every rule of both tables is loaded before a link of the child comes up, and
  `down` removes the host element first: a child link that is up while one of its rules is missing forwards unfiltered.
- **A changed rule comes with a check** in `tests/scripts/fc-net.test.rules` or `fc-net.test.sh` that fails without
  it: the stand-in test sees only the rules as loaded, so a rule no line pins can go without a red check.
- **Shown only on a real server**, since the stand-ins see commands, not packets: part (b) of the test as root
  (`FCNET_REQUIRE_B=1`), the bandwidth and conntrack limits. **Not shown at all yet:** a restored Firecracker child
  behind the ARP table, `TAP_UID` / `TAP_GID` on a real tap. Run a change to these on a real host before relying on it.
