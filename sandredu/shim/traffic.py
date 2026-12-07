"""A suspended sandbox's TAP, held by its owner process so that inbound traffic wakes it (docs/wake-on-traffic.md).

While the VM runs, its VMM holds the TAP (tap0 in the sandbox's network namespace). A suspend ends the VMM, and with
nobody holding the TAP its carrier goes off: what the namespace routes to the guest is dropped, and after about 3 s the
namespace answers the sender with ICMP host unreachable (measured, RUNLOG 2026-11-23 13:53). TrafficWatch holds the TAP
instead: a thread that entered the namespace attaches it, answers ARP for the guest's address (so the namespace's kernel
sends the IPv4 packets), holds the first IPv4 frames, and on the first one calls `on_traffic` (the owner process asks
for a wake). The owner process lets go of the TAP right before the restore, whose VMM attaches it again, and then
`replay` sends the held frames into the TAP, to the guest.

What comes here are frames the namespace's kernel builds: traffic the sandbox's security groups let in, already routed
and translated, whose IPv4 payload comes from outside, the kernel's own ARP requests and IPv6 frames, and what the
owner process's egress proxy sends on the guest's own connections (`own_flows`: not held, and no wake; the namespace's
TCP sends it again once the guest runs). Only fixed offsets are read, after length checks; frames are kept as bytes and
never parsed further.

Linux only: /dev/net/tun, os.setns (Python 3.12), packet sockets.
"""

from __future__ import annotations

import fcntl
import os
import select
import socket
import struct
import threading
from typing import Any, Callable, Optional

TUNSETIFF = 0x400454CA
TUNSETOFFLOAD = 0x400454D0
IFF_TAP = 0x0002
IFF_NO_PI = 0x1000
ETH_P_IP = 0x0800
NETNS_DIR = "/run/netns"

# the guest's address and MAC, the same in every clone (engines/firecracker.py GUEST_NET; a unit test checks)
GUEST_IP = "169.254.0.2"
GUEST_MAC = "06:00:a9:fe:00:02"

# what is held for the guest until it runs: the first packets of the first connections (a SYN, a request)
HOLD_FRAMES = 64
HOLD_BYTES = 256 * 1024
READ_SIZE = 65536 + 4096     # one frame per read; a larger one (offloads) comes cut and is not held
POLL_S = 0.2
BATCH = 64                   # frames read in a row before the stop flag is looked at again
PROTOS = {1: "icmp", 6: "tcp", 17: "udp"}


def netns_path(netns: str) -> str:
    """A namespace's name (`sbx-...`, under /run/netns) or a path to one (tests: /proc/<pid>/ns/net)."""
    return netns if netns.startswith("/") else os.path.join(NETNS_DIR, netns)


def enter_netns(netns: str) -> None:
    """Move the calling thread into the namespace (setns moves only the calling thread)."""
    fd = os.open(netns_path(netns), os.O_RDONLY | os.O_CLOEXEC)
    try:
        os.setns(fd, os.CLONE_NEWNET)
    finally:
        os.close(fd)


def arp_reply(frame: bytes, guest_mac: bytes, guest_ip: bytes) -> Optional[bytes]:
    """The guest's answer to an Ethernet ARP request for its address, or None for any other frame."""
    if len(frame) < 42 or frame[12:14] != b"\x08\x06":
        return None
    if struct.unpack("!HHBBH", frame[14:22]) != (1, ETH_P_IP, 6, 4, 1) or frame[38:42] != guest_ip:
        return None
    sha, spa = frame[22:28], frame[28:32]
    if sha[0] & 1 or frame[6:12] != sha:
        return None                        # a group address asks for nothing; the sender must be the frame's
    return (sha + guest_mac + b"\x08\x06" + struct.pack("!HHBBH", 1, ETH_P_IP, 6, 4, 2) + guest_mac + guest_ip +
            sha + spa)


def tcp_flow(frame: bytes) -> Optional[tuple[bytes, int, int]]:
    """(source address, source port, destination port) of an Ethernet IPv4 TCP frame that holds its TCP ports; None
    for any other frame."""
    if len(frame) < 34 or frame[12:14] != b"\x08\x00" or frame[14] >> 4 != 4 or frame[23] != 6:
        return None
    ihl = (frame[14] & 0x0F) * 4
    if ihl < 20 or struct.unpack("!H", frame[20:22])[0] & 0x1FFF or len(frame) < 14 + ihl + 4:
        return None
    sport, dport = struct.unpack("!HH", frame[14 + ihl:14 + ihl + 4])
    return frame[26:30], sport, dport


def ipv4_info(frame: bytes) -> Optional[dict[str, Any]]:
    """The protocol and, for TCP and UDP, the destination port of an Ethernet IPv4 frame; None for any other frame."""
    if len(frame) < 34 or frame[12:14] != b"\x08\x00" or frame[14] >> 4 != 4:
        return None
    ihl = (frame[14] & 0x0F) * 4
    proto = frame[23]
    info: dict[str, Any] = {"proto": PROTOS.get(proto, str(proto))}
    first = struct.unpack("!H", frame[20:22])[0] & 0x1FFF == 0           # no fragment offset: the header is here
    if proto in (6, 17) and ihl >= 20 and first and len(frame) >= 14 + ihl + 4:
        info["port"] = struct.unpack("!H", frame[14 + ihl + 2:14 + ihl + 4])[0]
    return info


class TrafficWatch:
    """tap0 of a suspended sandbox, held in its namespace by a thread of the owner process."""

    def __init__(self, netns: str, tap: str, on_traffic: Callable[[dict[str, Any]], None],
                 guest_mac: str = GUEST_MAC, guest_ip: str = GUEST_IP, hold_frames: int = HOLD_FRAMES,
                 hold_bytes: int = HOLD_BYTES, own_flows: Optional[set[tuple[bytes, int, int]]] = None):
        self.netns, self.tap = netns, tap
        # called once, on the first IPv4 frame for the guest, from a thread started in start()'s caller's namespace:
        # never from the reading thread, which lives in the sandbox's (timers and sockets made in on_traffic would too)
        self.on_traffic = on_traffic
        # the guest's own connections through the egress proxy (source address and port as the guest sees them, the
        # guest's port): what the proxy sends on them is no inbound traffic (security review of 0c97781, finding 2)
        self.own_flows = frozenset(own_flows or ())
        self.guest_mac = bytes.fromhex(guest_mac.replace(":", ""))
        self.guest_ip = socket.inet_aton(guest_ip)
        self.hold_frames, self.hold_bytes = hold_frames, hold_bytes
        self.held: list[bytes] = []
        self.held_bytes = 0
        self.counts = {"arp": 0, "ipv4": 0, "own": 0, "other": 0, "not_held": 0}
        self._asked = False
        self._first: Optional[dict[str, Any]] = None
        self._first_set = threading.Event()
        self._notifier: Optional[threading.Thread] = None
        self._fd: Optional[int] = None
        self._lock = threading.Lock()       # the fd and what is held; never held while calling on_traffic
        self._stop = threading.Event()
        self._ready = threading.Event()
        self._error: Optional[BaseException] = None
        self._thread: Optional[threading.Thread] = None

    def start(self, timeout: float = 5.0) -> None:
        """Hold the TAP; raises what attaching it raised (no namespace, a VMM still holding it: EBUSY)."""
        self._notifier = threading.Thread(target=self._notify, name=f"traffic-notify-{self.tap}", daemon=True)
        self._notifier.start()
        self._thread = threading.Thread(target=self._run, name=f"traffic-{self.tap}", daemon=True)
        self._thread.start()
        if not self._ready.wait(timeout):
            self.release()
            raise TimeoutError(f"holding {self.tap} took longer than {timeout} s")
        if self._error is not None:
            raise self._error

    def full(self) -> bool:
        return len(self.held) >= self.hold_frames or self.held_bytes >= self.hold_bytes

    def release(self, timeout: float = 2.0) -> list[bytes]:
        """Let go of the TAP (its carrier goes off until a VMM attaches it) and return the frames held."""
        self._stop.set()
        for t in (self._thread, self._notifier):
            if t is not None and t is not threading.current_thread():
                t.join(timeout)
        with self._lock:
            fd, self._fd = self._fd, None
            held, self.held, self.held_bytes = self.held, [], 0
        if fd is not None:
            os.close(fd)
        return held

    def _run(self) -> None:
        try:
            enter_netns(self.netns)
            fd = os.open("/dev/net/tun", os.O_RDWR | os.O_NONBLOCK | os.O_CLOEXEC)
            with self._lock:
                # under the lock release() takes: one that came first leaves nothing attached behind it
                if self._stop.is_set():
                    os.close(fd)
                    return
                try:
                    fcntl.ioctl(fd, TUNSETIFF, struct.pack("16sH22x", self.tap.encode(), IFF_TAP | IFF_NO_PI))
                    # no offloads while held: the VMM set them for its guest (checksums left to the guest, segments
                    # it reassembles), and this reader has no vnet header to say so, so the kernel finishes every
                    # frame first; the VMM sets them again when it attaches at the restore (Firecracker 1.17:
                    # devices/virtio/net/device.rs activate, called for a restored device; security review of
                    # 0c97781, finding 3)
                    fcntl.ioctl(fd, TUNSETOFFLOAD, 0)
                except BaseException:
                    os.close(fd)
                    raise
                self._fd = fd
        except BaseException as e:  # noqa: BLE001 - raised in start()'s thread
            self._error = e
            return
        finally:
            self._ready.set()
        try:
            self._loop(fd)
        except Exception:  # noqa: BLE001 - the thread ends; the owner process's timeout lets the TAP go
            pass

    def _notify(self) -> None:
        """Calls on_traffic once, for the first IPv4 frame, in the namespace start() was called in."""
        while not self._stop.is_set():
            if self._first_set.wait(POLL_S):
                if not self._stop.is_set() and self._first is not None:
                    try:
                        self.on_traffic(self._first)
                    except Exception:  # noqa: BLE001 - the owner process's timeout lets the TAP go
                        pass
                return

    def _loop(self, fd: int) -> None:
        poller = select.poll()
        poller.register(fd, select.POLLIN)
        while not self._stop.is_set():
            if self.full():
                # nothing more is held: what comes waits in the TAP's queue (the kernel drops what does not fit), as
                # it would without this thread; a flood costs no reads here
                self._stop.wait(POLL_S)
                continue
            if not poller.poll(POLL_S * 1000):
                continue
            for _ in range(BATCH):
                with self._lock:
                    if self._fd is None or self._stop.is_set() or self.full():
                        break
                    try:
                        frame = os.read(self._fd, READ_SIZE)
                    except BlockingIOError:
                        break
                    reply = arp_reply(frame, self.guest_mac, self.guest_ip)
                    if reply is not None:
                        self.counts["arp"] += 1
                        try:
                            os.write(self._fd, reply)
                        except OSError:
                            pass
                        continue
                    info = ipv4_info(frame)
                    if info is None:
                        self.counts["other"] += 1
                        continue
                    if self.own_flows and tcp_flow(frame) in self.own_flows:
                        self.counts["own"] += 1
                        continue
                    self.counts["ipv4"] += 1
                    if len(frame) < READ_SIZE:           # a frame cut by the read is not held
                        self.held.append(frame)
                        self.held_bytes += len(frame)
                    else:
                        self.counts["not_held"] += 1
                    if not self._asked:
                        self._asked = True
                        self._first = info
                        self._first_set.set()


def replay(netns: str, tap: str, frames: list[bytes], timeout: float = 5.0) -> int:
    """The frames held while the sandbox was suspended, sent into its TAP (to the guest, whose VMM holds the TAP
    again) through a packet socket made in its namespace. Returns how many went; a frame the TAP refuses is skipped."""
    if not frames:
        return 0
    out: dict[str, Any] = {}

    def run() -> None:
        try:
            enter_netns(netns)
            with socket.socket(socket.AF_PACKET, socket.SOCK_RAW, 0) as s:
                s.bind((tap, 0))
                n = 0
                for f in frames:
                    try:
                        s.send(f)
                        n += 1
                    except OSError:
                        pass
                out["sent"] = n
        except BaseException as e:  # noqa: BLE001 - raised in the caller's thread below
            out["error"] = e

    t = threading.Thread(target=run, name=f"replay-{tap}", daemon=True)
    t.start()
    t.join(timeout)
    if "error" in out:
        raise out["error"]
    return int(out.get("sent", 0))
