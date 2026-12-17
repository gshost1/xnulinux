#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""fc-net-tapbridge.py <tap> <peer-netns-path> <peer-tap>: test stand-in for the microVM's virtio-net device.

Started inside a child's namespace (ip netns exec xnu-c<N> ...): attaches to the existing tap <tap> (fc0) the way
Firecracker does (TUNSETIFF, IFF_TAP | IFF_NO_PI | IFF_VNET_HDR, then TUNSETOFFLOAD csum + TSO4/6 as a Linux guest
negotiates them; without the offloads the kernel must cut the host's GRO packets for the tap and, on a virtual NIC
with hardware GRO, dropped some: tx_dropped on fc0, seen on a real server), then moves itself into the namespace at <peer-netns-path> and creates
a tap <peer-tap> there (gone when this process ends). Every frame is copied between the two taps unchanged, so the peer
namespace acts as the guest: give <peer-tap> 172.16.0.2/30 and run ordinary tools there.
No socket, no listener, no command execution: it only copies frames. Ends on SIGTERM / SIGINT or when a tap closes.
"""
import fcntl, os, select, signal, struct, sys

TUNSETIFF, TUNSETOFFLOAD = 0x400454CA, 0x400454D0
IFF_TAP, IFF_NO_PI, IFF_VNET_HDR = 0x0002, 0x1000, 0x4000
TUN_F_CSUM, TUN_F_TSO4, TUN_F_TSO6 = 0x01, 0x02, 0x04


def tap(name):
    fd = os.open("/dev/net/tun", os.O_RDWR)
    fcntl.ioctl(fd, TUNSETIFF, struct.pack("16sH", name.encode(), IFF_TAP | IFF_NO_PI | IFF_VNET_HDR))
    fcntl.ioctl(fd, TUNSETOFFLOAD, TUN_F_CSUM | TUN_F_TSO4 | TUN_F_TSO6)
    return fd   # both taps carry the same virtio-net header (default size), so frames are copied with it unchanged


def main():
    if len(sys.argv) != 4:
        sys.exit(__doc__)
    a = tap(sys.argv[1])
    nsfd = os.open(sys.argv[2], os.O_RDONLY)
    os.setns(nsfd, os.CLONE_NEWNET)
    os.close(nsfd)
    b = tap(sys.argv[3])
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    print("bridge up", flush=True)
    other = {a: b, b: a}
    while True:
        r, _, _ = select.select([a, b], [], [])
        for fd in r:
            try:
                frame = os.read(fd, 70000)   # header + up to 64 KiB GSO frame
            except OSError:
                return
            if not frame:
                return
            try:
                os.write(other[fd], frame)
            except OSError:
                pass  # the other side is down (link not up yet): drop the frame, as a wire would


if __name__ == "__main__":
    main()
