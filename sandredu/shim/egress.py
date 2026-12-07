"""Per-sandbox egress proxy, inside the owner process (proposal P2: the network crossing in the one log).

The sandbox namespace redirects every TCP connection the guest opens (except DNS) to 0.0.0.0:PORT inside that
namespace (nft `redirect`, set up by the agent, sandredu/agent/network.py). This proxy listens there, recovers the
original destination (SO_ORIGINAL_DST), peeks the TLS SNI or the HTTP Host, stamps `net egress.connect` into the
event log, runs the rules, and either refuses or connects upstream from inside the same namespace and splices.
`net egress.close` records bytes and duration. Host-stamped: the guest cannot forge or skip these rows.

Threads, not asyncio: the listening and upstream sockets must be created in the sandbox namespace, and Linux network
namespaces are per thread; threads started by the proxy thread inherit its namespace.
"""

from __future__ import annotations

import ipaddress
import os
import re
import select
import socket
import struct
import threading
import time
from typing import Callable, Optional

SO_ORIGINAL_DST = 80
DEFAULT_PORT = 15001
# Each guest connection costs two threads and two sockets in the owner process, which runs as root, and two event
# log records. Without limits a guest could open connections until the host ran out of threads or memory, and fill
# the log (security review, finding 5). Beyond these, connections are closed at once and counted.
MAX_CONNECTIONS = 256          # open at once, per sandbox
CONNECT_RATE = 50.0            # new connections per second, per sandbox (a burst of ten seconds' worth)
IDLE_TIMEOUT_S = 3600.0        # no bytes in either direction for this long closes the connection
INTERCEPT_IDLE_S = 300.0       # the same for a connection whose TLS the proxy ends (secrets bound to hosts)
NOTE_EVERY_S = 60.0
# `net egress.bytes`: the bytes the proxy carried for the sandbox since its start, every connection's, open ones
# included (an `egress.close` carries a connection's only once it ends, which a data cap cannot wait for: one
# connection can move gigabytes). Written once the totals have grown by BYTES_STEP since the last such record, and
# otherwise at most every BYTES_EVERY_S while they grow (docs/net-rate.md, "Counting a sandbox's traffic")
BYTES_STEP = 256 * 1024 * 1024
BYTES_EVERY_S = 60.0
# The address the guest uses as its DNS server (the agent's TAP_IP, sandredu/agent/network.py). The namespace DNATs
# DNS to it, from the guest and from the owner process alike, to the sandbox subnet's resolver.
RESOLVER = "169.254.0.1"
RESOLVE_CACHE_S = 60.0
# why a connection was refused before the rules: too many open, too fast, a local or link-local address, an address of
# the platform's deny list ([agent] egress_deny_cidrs); counted, one egress.refused note a minute
REFUSALS = ("busy", "rate", "local", "platform")
# The host's own addresses are local addresses too, whatever [agent] egress_deny_cidrs holds (release review of 21 Nov
# 2026: an address of the host outside the list, a public one or any with an empty list, went on to the rules and was
# connected, so a sandbox could reach the services the host binds on it, its agent's data path among them). They are
# the LOCAL routes of the owner process's network namespace, the host's: /proc/self/net is that of the process's main
# thread, which never enters the sandbox's namespace (the proxy's threads do). Read again at most every
# HOST_REFRESH_S, so that an address the host gets later counts too.
HOST_FIB = "/proc/self/net/fib_trie"
HOST_REFRESH_S = 30.0


def host_allow_pairs(entries: Optional[list[str]]) -> set[tuple[str, int]]:
    """[agent] egress_host_allow as (address, port) pairs: "A.B.C.D:PORT", IPv4, port 1 to 65535, written as the
    address normally is. An entry that is not one is left out (it allows nothing: the agent's start reports it,
    agent.hostcheck.config_problems)."""
    out: set[tuple[str, int]] = set()
    for e in entries or []:
        addr, sep, port = str(e).strip().rpartition(":")
        # ASCII digits only (its review: str.isdigit() took "²", whose int() raised, and other scripts' digits)
        if not sep or not re.fullmatch(r"[0-9]{1,5}", port) or not 1 <= int(port) <= 65535:
            continue
        try:
            a = ipaddress.ip_address(addr)
        except ValueError:
            continue
        if a.version == 4 and str(a) == addr:
            out.add((addr, int(port)))
    return out


def host_local_networks(path: Optional[str] = None) -> list:
    """The IPv4 addresses and local prefixes of a network namespace from its fib_trie (`path`, HOST_FIB by default):
    every route of type LOCAL, as `ip route show table local` lists them (127.0.0.0/8, each address of an
    interface, a prefix bound to lo). [] when it cannot be read."""
    found: set = set()
    leaf = None
    try:
        with open(path or HOST_FIB) as f:
            for line in f:
                s = line.strip()
                if s.startswith("|--"):
                    leaf = s[3:].strip()
                elif leaf and s.startswith("/") and s.split()[-1] == "LOCAL":
                    try:
                        found.add(ipaddress.ip_network(f"{leaf}{s.split()[0]}", strict=False))
                    except ValueError:
                        pass
    except OSError:
        return []
    return sorted(found, key=lambda n: (int(n.network_address), n.prefixlen))


def resolve_a(name: str, server: str, timeout: float = 0.5) -> list[str]:
    """The IPv4 addresses of `name` from `server`: one UDP query, recursion desired, answers of type A in order.
    [] for a name it does not know, no answer, or a name that is not plain ASCII."""
    import secrets

    name = name.rstrip(".")
    labels = name.split(".")
    if not name or len(name) > 253 or not name.isascii() or any(not x or len(x) > 63 for x in labels):
        return []
    qid = secrets.randbits(16)
    query = (struct.pack(">HHHHHH", qid, 0x0100, 1, 0, 0, 0)
             + b"".join(bytes([len(x)]) + x.encode() for x in labels) + b"\x00" + struct.pack(">HH", 1, 1))
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.settimeout(timeout)
            sock.sendto(query, (server, 53))
            data = sock.recv(4096)
    except OSError:
        return []
    try:
        rid, flags, qd, an = struct.unpack(">HHHH", data[:8])
        if rid != qid or not flags & 0x8000 or flags & 0x000F:
            return []

        def skip_name(p: int) -> int:
            while True:
                n = data[p]
                if n & 0xC0 == 0xC0:
                    return p + 2
                if n == 0:
                    return p + 1
                p += 1 + n

        p = 12
        for _ in range(qd):
            p = skip_name(p) + 4
        out = []
        for _ in range(an):
            p = skip_name(p)
            rtype, _rclass, _ttl, rdlen = struct.unpack(">HHIH", data[p:p + 10])
            p += 10
            if rtype == 1 and rdlen == 4:
                out.append(str(ipaddress.IPv4Address(data[p:p + 4])))
            p += rdlen
        return out
    except (IndexError, struct.error):
        return []


def parse_sni(data: bytes) -> Optional[str]:
    """Server name from a TLS ClientHello (first record), or None."""
    try:
        if len(data) < 5 or data[0] != 0x16:
            return None
        rec_len = struct.unpack(">H", data[3:5])[0]
        body = data[5:5 + rec_len]
        if not body or body[0] != 0x01:
            return None
        p = 4 + 2 + 32                         # handshake header, version, random
        sid_len = body[p]
        p += 1 + sid_len
        cs_len = struct.unpack(">H", body[p:p + 2])[0]
        p += 2 + cs_len
        cm_len = body[p]
        p += 1 + cm_len
        ext_total = struct.unpack(">H", body[p:p + 2])[0]
        p += 2
        end = p + ext_total
        while p + 4 <= end:
            etype, elen = struct.unpack(">HH", body[p:p + 4])
            p += 4
            if etype == 0:                     # server_name
                q = p + 2
                while q + 3 <= p + elen:
                    ntype = body[q]
                    nlen = struct.unpack(">H", body[q + 1:q + 3])[0]
                    if ntype == 0:
                        return body[q + 3:q + 3 + nlen].decode("ascii", "replace")
                    q += 3 + nlen
            p += elen
    except (IndexError, struct.error):
        return None
    return None


def parse_http_host(data: bytes) -> Optional[str]:
    try:
        head = data.split(b"\r\n\r\n", 1)[0].decode("latin-1")
    except Exception:  # noqa: BLE001
        return None
    for line in head.split("\r\n")[1:]:
        if line.lower().startswith("host:"):
            return line.split(":", 1)[1].strip().split(":")[0]
    return None


def original_dst(conn: socket.socket) -> tuple[str, int]:
    raw = conn.getsockopt(socket.SOL_IP, SO_ORIGINAL_DST, 16)
    port = struct.unpack(">H", raw[2:4])[0]
    ip = str(ipaddress.IPv4Address(raw[4:8]))
    return ip, port


class EgressProxy:
    def __init__(self, netns: str, log_event: Callable[..., dict], decide: Callable[[dict], object],
                 port: int = DEFAULT_PORT, peek_timeout: float = 0.3, on_kill: Optional[Callable[[str], None]] = None,
                 max_connections: int = MAX_CONNECTIONS, connect_rate: float = CONNECT_RATE,
                 idle_timeout_s: float = IDLE_TIMEOUT_S, resolver: Optional[str] = None,
                 deny_cidrs: Optional[list[str]] = None, own_cidrs: Optional[list[str]] = None,
                 host_allow: Optional[list[str]] = None):
        self.netns = netns
        self.log_event = log_event       # (source, kind, data) -> record
        self.decide = decide             # data -> Decision (sandredu.shim.rules)
        self.port = port
        self.peek_timeout = peek_timeout
        self.on_kill = on_kill
        self._sock: Optional[socket.socket] = None
        self._stop = threading.Event()
        self._ready = threading.Event()
        self.error: Optional[str] = None
        self.max_connections = max_connections
        self.connect_rate = connect_rate
        self.idle_timeout_s = idle_timeout_s
        self._open = 0
        self._tokens = connect_rate * 10
        self._tokens_at = time.monotonic()
        # the platform's deny list ([agent] egress_deny_cidrs), checked before the sandbox's rules, and the subnets of
        # the sandbox's own ports, which it never covers
        self.deny = [ipaddress.ip_network(c) for c in (deny_cidrs or [])]
        self.own = [ipaddress.ip_network(c, strict=False) for c in (own_cidrs or []) if c]
        # the host's own addresses (HOST_FIB), read here, in the owner process's main thread, and the address and port
        # pairs of them a sandbox may reach all the same ([agent] egress_host_allow: a public entry point the cloud
        # serves on a host's own address, which sandboxes placed on that host reached nowhere else, 27 Nov 2026)
        self._host = host_local_networks()
        self.host_allow = host_allow_pairs(host_allow)
        self._host_allow_addrs = {addr for addr, _ in self.host_allow}
        self._host_at = time.monotonic()
        # the counts a note carries: "platform" only where there is a deny list (the note's shape is unchanged without)
        self._reasons = REFUSALS if self.deny else tuple(r for r in REFUSALS if r != "platform")
        self._refused = dict.fromkeys(self._reasons, 0)          # since the last note
        self._noted_at: Optional[float] = None
        self._lock = threading.Lock()
        self.resolver = resolver
        self._names: dict[str, tuple[float, list[str]]] = {}
        # Held while a connection's egress.connect is logged and decided, and while the owner process swaps the rules
        # (Shim.set_egress_rules): every connection is decided on one list, and one logged after the change's record on
        # the new one. The connections let through, by their egress.connect seq, so that a change decides them again
        # (recheck)
        self.decide_lock = threading.RLock()
        self._conns: dict[int, dict] = {}
        # secrets bound to hosts (docs/secrets.md): set by the owner process, None without secrets
        self.interceptor = None
        # (address, port) pairs the guest may not reach: its own direct command endpoint (docs/direct.md), which it
        # reached through its own address like any client (security review of 2 Dec 2026, finding 1)
        self._refused_pairs: set[tuple[str, int]] = set()
        # the bytes carried since the start (a warm VM: since its claim), up and down; those the last record was taken
        # for (and when), and those the last one written said; a generation that a reset moves on, so a record taken
        # before it is never written after it. Counting holds only _bytes_lock, writing only _bytes_write_lock (taken
        # first where both are): a slow event log never holds up a connection's bytes (review of 55a9bfc..80b9ea5)
        self._bytes = [0, 0]
        self._bytes_noted = (0, 0)
        self._bytes_noted_at = time.monotonic()
        self._bytes_written = (0, 0)
        self._bytes_gen = 0
        self._bytes_lock = threading.Lock()
        self._bytes_write_lock = threading.Lock()

    def _addresses(self, host: str) -> list[str]:
        now = time.monotonic()
        hit = self._names.get(host)
        if hit and hit[0] > now:
            return hit[1]
        ips = resolve_a(host, self.resolver) if self.resolver else []
        if len(self._names) > 4096:
            self._names.clear()
        self._names[host] = (now + RESOLVE_CACHE_S, ips)
        return ips

    def _check_name(self, host: str, dst_ip: str, data: dict) -> str:
        """The host comes from the guest (TLS SNI, HTTP Host) and can name anything: a rule allowing pypi.org let a
        connection with that name through to any address (security review, finding 3). The connection goes to an
        address the name has (the requested one when it is among them); a name the sandbox's resolver does not know,
        or an address literal other than the destination, is kept as host_claimed and not used for rules. Returns
        the address to connect to."""
        try:
            literal = ipaddress.ip_address(host)
        except ValueError:
            literal = None
        if literal is not None:
            if str(literal) != dst_ip:
                data["host"], data["host_claimed"] = "", host
            return dst_ip
        ips = self._addresses(host)
        if not ips:
            data["host"], data["host_claimed"] = "", host
            return dst_ip
        if dst_ip in ips:
            return dst_ip
        data["dst_ip_requested"], data["dst_ip"] = dst_ip, ips[0]
        return ips[0]

    def _admit(self) -> Optional[str]:
        now = time.monotonic()
        with self._lock:
            self._tokens = min(self.connect_rate * 10, self._tokens + (now - self._tokens_at) * self.connect_rate)
            self._tokens_at = now
            if self._open >= self.max_connections:
                return "busy"
            if self._tokens < 1:
                return "rate"
            self._tokens -= 1
            self._open += 1
            return None

    def _refuse(self, conn: socket.socket, reason: str, data: Optional[dict] = None) -> None:
        conn.close()
        now = time.monotonic()
        with self._lock:
            self._refused[reason] += 1
            if self._noted_at is not None and now - self._noted_at < NOTE_EVERY_S:
                return
            self._noted_at = now
            counts, self._refused = self._refused, dict.fromkeys(self._reasons, 0)
        self.log_event("net", "egress.refused", {"reason": reason, "refused": counts, **(data or {}),
                                                  "max_connections": self.max_connections,
                                                  "connect_rate": self.connect_rate})

    def start(self) -> None:
        threading.Thread(target=self._run, name=f"egress-{self.netns}", daemon=True).start()
        self._ready.wait(5)
        if self.error:
            raise RuntimeError(self.error)
        threading.Thread(target=self._bytes_ticker, name=f"egress-bytes-{self.netns}", daemon=True).start()

    # -- the sandbox's totals (net egress.bytes) --------------------------------------------------------------------
    def _count(self, up: int, down: int) -> None:
        """Bytes a connection carried just now (called for every chunk, from its pump threads)."""
        note = None
        with self._bytes_lock:
            self._bytes[0] += up
            self._bytes[1] += down
            if sum(self._bytes) - sum(self._bytes_noted) >= BYTES_STEP:
                note = self._take_note()
        if note is not None:
            self._write_note(note)

    def _take_note(self) -> Optional[tuple[int, int, int]]:
        """Under _bytes_lock: (generation, up, down) for a record, when the totals changed since the last one taken."""
        now = (self._bytes[0], self._bytes[1])
        if now == self._bytes_noted:
            return None
        self._bytes_noted, self._bytes_noted_at = now, time.monotonic()
        return (self._bytes_gen, now[0], now[1])

    def _write_note(self, note: tuple[int, int, int]) -> None:
        """One egress.bytes record, outside _bytes_lock and in order: never one that says less than one written before
        it, nor one taken before a reset."""
        gen, up, down = note
        with self._bytes_write_lock:
            if gen != self._bytes_gen or up + down <= sum(self._bytes_written):
                return
            self._bytes_written = (up, down)
            try:
                self.log_event("net", "egress.bytes", {"bytes_up": up, "bytes_down": down, "open": self._open})
            except Exception:  # noqa: BLE001 - a record that cannot be written (the log closing) never cuts a connection
                pass

    def _flush_bytes(self, quiet_s: float = 0.0) -> None:
        """A record of the totals now, when they changed and the last record was taken at least quiet_s ago."""
        with self._bytes_lock:
            note = self._take_note() if time.monotonic() - self._bytes_noted_at >= quiet_s else None
        if note is not None:
            self._write_note(note)

    def _bytes_ticker(self) -> None:
        while not self._stop.wait(min(5.0, BYTES_EVERY_S)):
            self._flush_bytes(BYTES_EVERY_S)

    def reset_totals(self) -> None:
        """A warm VM's claim: what it carried while it waited (a template's own programs) belongs to the warm pool,
        not its owner. The totals start again from 0; when a record said more before, a record of 0 follows, so the
        latest record is always the owner's."""
        with self._bytes_write_lock:
            with self._bytes_lock:
                said = sum(self._bytes_written)
                self._bytes, self._bytes_noted, self._bytes_written = [0, 0], (0, 0), (0, 0)
                self._bytes_noted_at = time.monotonic()
                self._bytes_gen += 1
            if said:
                try:
                    self.log_event("net", "egress.bytes", {"bytes_up": 0, "bytes_down": 0, "open": self._open})
                except Exception:  # noqa: BLE001 - as in _write_note
                    pass

    def totals(self) -> dict[str, int]:
        with self._bytes_lock:
            return {"bytes_up": self._bytes[0], "bytes_down": self._bytes[1]}

    def carry_totals(self, up: int, down: int) -> None:
        """A restored sandbox's proxy (decision D20) goes on from the totals the saved one had and its last egress.bytes
        record said: no record now, and none later that says less (a data cap reads the latest)."""
        with self._bytes_write_lock:
            with self._bytes_lock:
                self._bytes = [max(0, int(up)), max(0, int(down))]
                self._bytes_noted = self._bytes_written = (self._bytes[0], self._bytes[1])
                self._bytes_noted_at = time.monotonic()

    def _run(self) -> None:
        try:
            fd = os.open(f"/run/netns/{self.netns}", os.O_RDONLY)
            try:
                os.setns(fd, os.CLONE_NEWNET)    # this thread (and threads it starts) now live in the sandbox netns
            finally:
                os.close(fd)
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind(("0.0.0.0", self.port))
            s.listen(128)
            self._sock = s
        except Exception as e:  # noqa: BLE001
            self.error = f"egress proxy setup in {self.netns}: {e}"
            self._ready.set()
            return
        self._ready.set()
        while not self._stop.is_set():
            try:
                conn, peer = s.accept()
            except OSError:
                break
            reason = self._admit()
            if reason is not None:
                self._refuse(conn, reason)
                continue
            threading.Thread(target=self._handle_counted, args=(conn,), daemon=True).start()

    def _handle_counted(self, conn: socket.socket) -> None:
        try:
            self._handle(conn)
        finally:
            with self._lock:
                self._open -= 1

    def refuse_pair(self, ip: str, port: int) -> None:
        self._refused_pairs.add((ip, int(port)))

    def unrefuse_port(self, port: int) -> None:
        self._refused_pairs = {p for p in self._refused_pairs if p[1] != int(port)}

    def _local(self, ip: str, port: int) -> bool:
        # the proxy's own port (it would connect to itself again and again) and addresses that are not a remote host
        if port == self.port or (ip, port) in self._refused_pairs:
            return True
        a = ipaddress.ip_address(ip)
        if a.is_link_local:
            # the sandbox's own addresses and the cloud's metadata service (169.254.169.254), a usual target of
            # server-side request forgery; only DNS over TCP to the sandbox's resolver (the tap address) goes on
            return not (port == 53 and ip == (self.resolver or RESOLVER))
        if a.is_loopback or a.is_unspecified or a.is_multicast or ip == "255.255.255.255":
            return True
        # an address named in [agent] egress_host_allow is the cloud's own entry point: on every host only its listed
        # ports go on (its review: from the other hosts, where it is not local, every port of it was reachable)
        if (ip, port) in self.host_allow:
            return False
        if ip in self._host_allow_addrs:
            return True
        # the host's own address: refused (an exact pair of the list went on above)
        return self._on_host(a)

    def _on_host(self, a) -> bool:
        """An address of the host itself (HOST_FIB): never within the deny list's exception for the sandbox's own
        subnet. A read that fails keeps the list read before."""
        now = time.monotonic()
        if now - self._host_at >= HOST_REFRESH_S:
            self._host_at = now
            self._host = host_local_networks() or self._host
        return any(a in n for n in self._host if n.version == a.version)

    def _platform_denied(self, ip: str) -> bool:
        """An address of the platform's deny list ([agent] egress_deny_cidrs) outside the sandbox's own subnets."""
        if not self.deny:
            return False
        try:
            a = ipaddress.ip_address(ip)
        except ValueError:
            return False
        return any(a in n for n in self.deny if n.version == a.version) and \
            not any(a in n for n in self.own if n.version == a.version)

    def _handle(self, conn: socket.socket) -> None:
        t0 = time.monotonic()
        try:
            dst_ip, dst_port = original_dst(conn)
        except OSError:
            conn.close()
            return
        if self._local(dst_ip, dst_port):
            self._refuse(conn, "local", {"dst_ip": dst_ip, "dst_port": dst_port})
            return
        if self._platform_denied(dst_ip):
            # before the sandbox's own rules: no rule of its owner lets a connection through to these
            self._refuse(conn, "platform", {"dst_ip": dst_ip, "dst_port": dst_port})
            return
        conn.settimeout(self.peek_timeout)
        first = b""
        try:
            first = conn.recv(4096, socket.MSG_PEEK)
        except (socket.timeout, OSError):
            pass                                   # server-speaks-first protocols (SSH, SMTP): no peek data
        conn.settimeout(None)
        host = parse_sni(first) or parse_http_host(first)
        proto = "tls" if first[:1] == b"\x16" else ("http" if host else "tcp")
        data = {"dst_ip": dst_ip, "dst_port": dst_port, "host": host or "", "proto": proto}
        if host:
            dst_ip = self._check_name(host, dst_ip, data)
            if self._local(dst_ip, dst_port):
                # the name the guest sent resolves to a local or link-local address (an A record for
                # 169.254.169.254, the metadata service): the first check only saw the address it connected to
                # (found by review, 2026-11-07)
                self._refuse(conn, "local", {"dst_ip": dst_ip, "dst_port": dst_port, "host": host})
                return
            if self._platform_denied(dst_ip):
                # likewise a name that resolves into the deny list (an A record for an internal address)
                self._refuse(conn, "platform", {"dst_ip": dst_ip, "dst_port": dst_port, "host": host})
                return
        interceptor = self.interceptor
        # a connection to a host a secret is bound to (docs/secrets.md): TLS on 443, to the name the checks above
        # verified for its address (data["host"] is emptied when the name did not match)
        intercept = interceptor is not None and proto == "tls" and dst_port == 443 and bool(data["host"]) and \
            interceptor.bound(data["host"].lower())
        if intercept:
            data["intercepted"] = True
            data["secrets"] = interceptor.names(data["host"].lower())
        with self.decide_lock:
            # the deny list again, under the lock set_own_cidrs takes: its exception for the sandbox's own subnet may
            # have changed since the checks above (a move onto another network), and set_own_cidrs cuts only the
            # connections it finds registered (security review of 5704c9e, Low 3)
            denied = self._platform_denied(dst_ip)
            if not denied:
                rec = self.log_event("net", "egress.connect", data)
                d = self.decide(data)
                allowed = getattr(d, "allowed", True)
                if allowed:
                    entry = {"data": data, "socks": [conn], "cut": False}
                    self._conns[rec["seq"]] = entry
        if denied:
            self._refuse(conn, "platform", {"dst_ip": dst_ip, "dst_port": dst_port, **({"host": host} if host else {})})
            return
        if not allowed:
            self.log_event("rule", "rule.deny", {"rule": getattr(d, "rule_id", None), "seq": rec["seq"], **data})
            conn.close()
            if getattr(d, "action", "") == "kill" and self.on_kill:
                self.on_kill(f"rule {getattr(d, 'rule_id', '')}")
            return
        try:
            if intercept:
                self._intercept(conn, interceptor, data["host"].lower(), dst_ip, dst_port, rec, entry, t0)
            else:
                self._connect_and_splice(conn, dst_ip, dst_port, rec, entry, t0)
        finally:
            with self.decide_lock:
                self._conns.pop(rec["seq"], None)

    def _intercept(self, conn: socket.socket, interceptor, host: str, dst_ip: str, dst_port: int, rec: dict,
                   entry: dict, t0: float) -> None:
        """A connection to a host secrets are bound to (docs/secrets.md): TLS ended here with the sandbox's CA, the
        requests' placeholders swapped for the secrets, TLS again upstream with the host's certificate verified. Errors
        are logged in fixed words; nothing of a request or a secret is."""
        import ssl

        from sandredu.common.streams import relay

        def fail(reason: str) -> None:
            self.log_event("net", "egress.error", {"seq": rec["seq"], "error": reason, "intercepted": True})

        gtls = utls = up = None
        try:
            try:
                ctx = interceptor.authority.server_context(host)
                conn.settimeout(10)
                gtls = ctx.wrap_socket(conn, server_side=True)
            except (ssl.SSLError, OSError, ValueError):
                fail("the sandbox's TLS handshake with the proxy failed (does it trust the sandbox's CA?)")
                return
            try:
                up = socket.create_connection((dst_ip, dst_port), timeout=10)
            except OSError as e:
                fail(f"could not connect upstream: {e.strerror or type(e).__name__}")
                return
            with self.decide_lock:
                cut = entry["cut"]
                if not cut:
                    entry["socks"].append(up)
            if cut:
                return
            try:
                utls = interceptor.client_context.wrap_socket(up, server_hostname=host)
            except ssl.SSLCertVerificationError:
                fail("the upstream certificate did not verify for the bound host")
                return
            except (ssl.SSLError, OSError):
                fail("the upstream TLS handshake failed")
                return
            for x in (gtls, utls):
                try:
                    x.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                except OSError:
                    pass
            rw = interceptor.rewriter(host)
            errors: list = []
            # a shorter idle limit than a spliced connection's: each intercepted one holds a thread and two TLS states
            # in the owner process (security review of 118efbb, hardening)
            why, counts = relay(gtls, utls, idle_s=min(self.idle_timeout_s, INTERCEPT_IDLE_S), transform=rw.feed,
                                errors=errors,
                                # the sandbox's totals as the bytes pass (egress.bytes); up is what went upstream
                                on_bytes=lambda d, n: self._count(n if d == "a2b" else 0, n if d == "b2a" else 0))
            if why == "refused":
                from sandredu.shim.secrets import Refused
                first = errors[0] if errors else None
                fail("a request was refused: " + (str(first) if isinstance(first, Refused) else "bad request"))
            self.log_event("net", "egress.close", {"seq": rec["seq"], "bytes_up": counts["a2b"],
                                                     "bytes_down": counts["b2a"], "intercepted": True,
                                                     "requests": rw.requests, "replaced": rw.replaced,
                                                     "secrets_used": sorted(rw.used),
                                                     "duration_ms": round((time.monotonic() - t0) * 1000, 1)})
        finally:
            for x in (gtls, utls, conn, up):
                if x is not None:
                    try:
                        x.close()
                    except OSError:
                        pass

    def set_interceptor(self, interceptor) -> None:
        """Secrets bound to hosts (docs/secrets.md), or None: new connections use it; open ones keep what they had."""
        self.interceptor = interceptor

    def guest_flows(self) -> set[tuple[bytes, int, int]]:
        """The guest's connections through this proxy as the guest sees them: (the address and port it connected to,
        its own port). What the proxy sends on them reaches the guest from that address and port (the namespace's
        conntrack undoes the redirect). A suspended sandbox's TAP holder takes them for no inbound traffic
        (docs/wake-on-traffic.md; security review of 0c97781, finding 2)."""
        import socket as _socket

        out = set()
        with self.decide_lock:
            entries = list(self._conns.values())
        for entry in entries:
            try:
                guest_port = entry["socks"][0].getpeername()[1]
                out.add((_socket.inet_aton(str(entry["data"]["dst_ip"])), int(entry["data"]["dst_port"]),
                         int(guest_port)))
            except (OSError, KeyError, IndexError, TypeError, ValueError):
                continue                           # closed meanwhile, or not an IPv4 connection
        return out

    def set_own_cidrs(self, cidrs: list[str], seq: Optional[int] = None) -> dict[str, int]:
        """The subnets of the sandbox's own ports replaced (its namespace moved onto a network of its owner's at its
        claim, docs/warm-networks.md): the deny list's exception follows the port, so the subnet of the network it
        left is covered by the list again and the new one is not (security review of 5e125f5..5c7f3c8, finding 1).
        Under decide_lock, which every connection's decision is taken under; an open connection the list now covers
        is closed, with an `egress.refused` of reason platform naming its egress.connect, and one being decided
        meanwhile checks the list again under the same lock (_handle). Returns how many were open and how many were
        closed."""
        own = [ipaddress.ip_network(c, strict=False) for c in (cidrs or []) if c]
        closed = 0
        with self.decide_lock:
            self.own = own
            entries = list(self._conns.items())
            for cseq, entry in entries:
                if entry["cut"] or not self._platform_denied(str(entry["data"].get("dst_ip") or "")):
                    continue
                entry["cut"] = True
                closed += 1
                self.log_event("net", "egress.refused", {"reason": "platform", "seq": cseq, "open": True,
                                                         "own_seq": seq, **entry["data"]})
                for s in entry["socks"]:
                    try:
                        s.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass
        return {"open": len(entries), "closed": closed}

    def recheck(self, seq: int) -> dict[str, int]:
        """Decide every open connection again, on the rules the owner process has now (it swapped them under
        decide_lock, which this takes too, at its record `seq`): those refused now are closed, each with a `rule.deny`
        naming its egress.connect (`seq`) and the change (`rules_seq`). A refusal here never pauses or destroys the
        sandbox (a kill rule closes the connection as a deny does): the connection began before the rule. Returns
        how many were open and how many were closed."""
        closed = 0
        with self.decide_lock:
            entries = list(self._conns.items())
            for cseq, entry in entries:
                if entry["cut"]:
                    continue
                d = self.decide(entry["data"])
                if getattr(d, "allowed", True):
                    continue
                entry["cut"] = True
                closed += 1
                self.log_event("rule", "rule.deny", {"rule": getattr(d, "rule_id", None), "seq": cseq,
                                                     "rules_seq": seq, "open": True, **entry["data"]})
                for s in entry["socks"]:
                    try:
                        s.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass
        return {"open": len(entries), "closed": closed}

    def _connect_and_splice(self, conn: socket.socket, dst_ip: str, dst_port: int, rec: dict, entry: dict,
                            t0: float) -> None:
        try:
            up = socket.create_connection((dst_ip, dst_port), timeout=10)
        except OSError as e:
            self.log_event("net", "egress.error", {"seq": rec["seq"], "error": str(e)})
            conn.close()
            return
        with self.decide_lock:
            cut = entry["cut"]                    # refused by a change of rules while it connected
            if not cut:
                entry["socks"].append(up)
        if cut:
            up.close()
            conn.close()
            return
        up.settimeout(None)
        # Forward each chunk as it comes, as the guest sent it: with Nagle on its sockets the proxy would hold a small
        # write until the peer's (possibly delayed, 40 ms) ACK of the previous one, even for a guest that turned
        # Nagle off itself (the data path had that stall: 41 ms per call, measured 2026-11-07). Proxies such as
        # HAProxy set TCP_NODELAY on both sides for the same reason.
        for s in (conn, up):
            try:
                s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass                                 # not a TCP socket (unit tests use socket pairs)
        counts = {"up": 0, "down": 0}
        last = [time.monotonic()]                    # bytes in either direction keep the connection alive
        tick_ms = int(min(30.0, self.idle_timeout_s) * 1000)

        def pump(src: socket.socket, dst: socket.socket, key: str) -> None:
            poller = select.poll()                   # poll, not select: no limit on descriptor numbers
            poller.register(src, select.POLLIN | select.POLLHUP | select.POLLERR)
            try:
                while True:
                    if not poller.poll(tick_ms):
                        if time.monotonic() - last[0] < self.idle_timeout_s:
                            continue
                        for x in (conn, up):         # idle both ways: end both pumps, sends included
                            try:
                                x.shutdown(socket.SHUT_RDWR)
                            except OSError:
                                pass
                        break
                    b = src.recv(65536)
                    if not b:
                        break
                    last[0] = time.monotonic()
                    dst.sendall(b)
                    counts[key] += len(b)
                    self._count(len(b) if key == "up" else 0, len(b) if key == "down" else 0)
            except OSError:
                pass
            finally:
                try:
                    dst.shutdown(socket.SHUT_WR)
                except OSError:
                    pass

        t = threading.Thread(target=pump, args=(up, conn, "down"), daemon=True)
        t.start()
        pump(conn, up, "up")
        t.join()
        conn.close()
        up.close()
        self.log_event("net", "egress.close", {"seq": rec["seq"], "bytes_up": counts["up"],
                                                 "bytes_down": counts["down"],
                                                 "duration_ms": round((time.monotonic() - t0) * 1000, 1)})

    def stop(self) -> None:
        self._stop.set()
        try:
            self._flush_bytes()                 # the last totals, when they changed since the last record
        except Exception:  # noqa: BLE001 - the sandbox ends either way
            pass
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
