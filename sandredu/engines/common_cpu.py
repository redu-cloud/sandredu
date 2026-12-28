"""One CPU for the sandboxes of every host (docs/snapshots-any-host.md).

A memory snapshot restores only where the CPU its guest was started with exists. This computes the CPU that a set of
hosts all have, as a Firecracker CPU template (PUT /cpu-config), from what KVM says each can give a guest. Every
feature register is written whole, so a guest sees the same CPU wherever its template was built; a host that lacks
something of it is told apart before it takes a snapshot (problems()).

`sandredu-manage cpu show` prints one host's part, `sandredu-manage cpu common` the template.
"""
from __future__ import annotations

import array
import fcntl
import hashlib
import json
import os
import struct
from typing import Any, Optional

KVM_GET_SUPPORTED_CPUID = 0xC008AE05
KVM_GET_MSRS = 0xC008AE88
KVM_CHECK_EXTENSION = 0xAE03
KVM_CAP_TSC_CONTROL = 60
MSR_ARCH_CAPABILITIES = 0x10A

REGS = ("eax", "ebx", "ecx", "edx")
# Sets of features: a guest is given those every host has. (leaf, subleaf): registers
FEATURES = {(0x1, 0): ("ecx", "edx"), (0x6, 0): ("eax",), (0x7, 0): ("ebx", "ecx", "edx"), (0x7, 1): REGS,
            (0x7, 2): ("edx",), (0xD, 0): ("eax", "edx"), (0xD, 1): ("eax", "ecx", "edx"), (0x40000001, 0): ("eax",),
            (0x80000001, 0): ("ecx", "edx"), (0x80000007, 0): ("ebx", "edx"), (0x80000008, 0): ("ebx",),
            (0x8000000A, 0): ("edx",), (0x80000021, 0): ("eax",)}
# Numbers of which the least serves every host: the last leaf or subleaf, the count of nested address spaces
LEAST = {(0x0, 0): ("eax",), (0x7, 0): ("eax",), (0x40000000, 0): ("eax",), (0x80000000, 0): ("eax",),
         (0x8000000A, 0): ("ebx",)}
# What a CPU says about itself that no program needs to be the same after a restore (caches, topology, names,
# frequencies), or that Firecracker writes itself: left as each host has it
DESCRIBES = frozenset({0x2, 0x3, 0x4, 0x5, 0x9, 0xA, 0xB, 0x15, 0x16, 0x1F, 0x80000002, 0x80000003, 0x80000004,
                       0x80000005, 0x80000006, 0x80000019, 0x8000001A, 0x8000001D, 0x8000001E, 0x80000022, 0x80000026})
# Leaves whose subleaf counts (KVM_CPUID_FLAG_SIGNIFCANT_INDEX), as Linux marks them
INDEXED = frozenset({0x4, 0x7, 0xB, 0xD, 0xF, 0x10, 0x12, 0x14, 0x17, 0x18, 0x1D, 0x1E, 0x1F, 0x24, 0x8000001D})
VMX = 1 << 5                      # 0x1 ECX; 0x80000001 ECX bit 2 is AMD's SVM
SVM = 1 << 2
INVARIANT_TSC = 1 << 8            # 0x80000007 EDX
XSAVEC_XSAVES = 1 << 1 | 1 << 3   # 0xd.1 EAX
KVM_WRITES = 1 << 27 | 1 << 24 | 1 << 31      # 0x1 ECX: OSXSAVE is the guest's; Firecracker sets the other two
# IA32_ARCH_CAPABILITIES bits that say a CPU is weaker (RSBA, RRSBA): a guest is told so when any host is. Every other
# bit says that a host is safe, or can do something: only when all are
WEAKER = 1 << 2 | 1 << 19
AMD = 0x68747541                  # 0x0 EBX: KVM offers that MSR there too, Firecracker takes it from the guest
ALL64 = (1 << 64) - 1

Leaf = tuple[int, int]


def host_cpu(dev: str = "/dev/kvm") -> dict[str, Any]:
    """What KVM can give a guest on this host: {"cpuid": {"<leaf>.<subleaf>": [eax, ebx, ecx, edx]},
    "arch_capabilities", "tsc_scaling"}, numbers in hex. OSError without KVM."""
    fd = os.open(dev, os.O_RDWR | os.O_CLOEXEC)
    try:
        room = 256
        buf = array.array("B", struct.pack("II", room, 0) + bytes(40 * room))
        fcntl.ioctl(fd, KVM_GET_SUPPORTED_CPUID, buf, True)
        cpuid = {}
        for i in range(struct.unpack_from("I", buf)[0]):
            leaf, sub, _flags, *regs = struct.unpack_from("7I", buf, 8 + 40 * i)
            cpuid[f"{leaf:x}.{sub:x}"] = [f"{r:08x}" for r in regs]
        msr = array.array("B", struct.pack("IIIIQ", 1, 0, MSR_ARCH_CAPABILITIES, 0, 0))
        try:
            got = fcntl.ioctl(fd, KVM_GET_MSRS, msr, True)
        except OSError:
            got = 0
        return {"cpuid": cpuid, "arch_capabilities": f"{struct.unpack_from('Q', msr, 16)[0] if got == 1 else 0:x}",
                "tsc_scaling": fcntl.ioctl(fd, KVM_CHECK_EXTENSION, KVM_CAP_TSC_CONTROL) > 0}
    finally:
        os.close(fd)


def _leaves(host: dict[str, Any]) -> dict[Leaf, dict[str, int]]:
    out = {}
    for key, regs in host["cpuid"].items():
        leaf, sub = (int(x, 16) for x in key.split("."))
        out[leaf, sub] = dict(zip(REGS, (int(r, 16) for r in regs)))
    return out


def _xsave_size(leaves: dict[Leaf, dict[str, int]], mask: int) -> int:
    """Bytes of an XSAVE area with the state components of `mask`: 576 for the first two and the header, then each at
    its own offset."""
    return max([576] + [leaves[0xD, n]["eax"] + leaves[0xD, n]["ebx"] for n in range(2, 63)
                        if mask >> n & 1 and (0xD, n) in leaves])


def _narrow(widths: list[int]) -> int:
    """0x80000008 EAX: the least of each address width (physical, virtual, guest physical)."""
    return sum(min(w >> s & 0xFF for w in widths) << s for s in (0, 8, 16))


def common(hosts: list[dict[str, Any]]) -> dict[str, Any]:
    """The CPU template (Firecracker's JSON) of what every one of `hosts` (host_cpu()) can give a guest. ValueError
    when they cannot share one, or differ in a leaf this does not know."""
    if not hosts:
        raise ValueError("no hosts given")
    all_leaves = [_leaves(h) for h in hosts]
    if len({tuple(ls[0, 0][r] for r in REGS[1:]) for ls in all_leaves}) > 1:
        raise ValueError("the hosts' CPUs are of different vendors: a snapshot cannot move between them")
    shared = set.intersection(*(set(ls) for ls in all_leaves))
    want: dict[Leaf, dict[str, int]] = {}
    for leaf, regs in FEATURES.items():
        for r in regs if leaf in shared else ():
            v = all_leaves[0][leaf][r]
            for ls in all_leaves[1:]:
                v &= ls[leaf][r]
            want.setdefault(leaf, {})[r] = v
    for leaf, regs in LEAST.items():
        for r in regs if leaf in shared else ():
            want.setdefault(leaf, {})[r] = min(ls[leaf][r] for ls in all_leaves)
    want[0x0, 0].update({r: all_leaves[0][0x0, 0][r] for r in REGS[1:]})          # the vendor
    # no nested virtualization: what it can do differs by host, and Firecracker does not save its state
    want[0x1, 0]["ecx"] &= ~VMX
    if (0x80000001, 0) in want:
        want[0x80000001, 0]["ecx"] &= ~SVM
    # The guest's clock. Told that its TSC keeps one rate for good, Linux reads time from it, which is right on another
    # host only where the hardware scales it; else from kvm-clock, which KVM adapts to each host
    if (0x80000007, 0) in want and not all(h.get("tsc_scaling") for h in hosts):
        want[0x80000007, 0]["edx"] &= ~INVARIANT_TSC
    # the name of the least of them: the one with the fewest features
    least = min(all_leaves, key=lambda ls: (sum(bin(ls[leaf][r]).count("1") for leaf in shared & set(FEATURES)
                                               for r in FEATURES[leaf]), ls[0x1, 0]["eax"]))
    want[0x1, 0]["eax"] = least[0x1, 0]["eax"]
    if (0x80000001, 0) in want:
        want[0x80000001, 0]["eax"] = least[0x80000001, 0]["eax"]                  # AMD's name again; 0 on Intel
    if (0x80000008, 0) in shared:
        want[0x80000008, 0]["eax"] = _narrow([ls[0x80000008, 0]["eax"] for ls in all_leaves])
    if (0xD, 0) in want:
        mask = want[0xD, 0]["eax"] | want[0xD, 0]["edx"] << 32
        sizes = {_xsave_size(ls, mask) for ls in all_leaves}
        if len(sizes) > 1:
            raise ValueError("the hosts save the CPU's state in different layouts")
        want[0xD, 0].update(ebx=max(sizes), ecx=max(sizes))
        if (0xD, 1) in want and not want[0xD, 1]["eax"] & XSAVEC_XSAVES:
            want[0xD, 1]["ebx"] = 0          # with either, KVM writes it
    _check_the_rest(all_leaves, want)

    template: dict[str, Any] = {"cpuid_modifiers": [], "msr_modifiers": []}
    for leaf in sorted(want):
        mods = [{"register": r, "bitmap": _bitmap(want[leaf][r], 32, KVM_WRITES if (leaf, r) == ((0x1, 0), "ecx") else 0)}
                for r in REGS if r in want[leaf]]
        template["cpuid_modifiers"].append({"leaf": hex(leaf[0]), "subleaf": hex(leaf[1]),
                                            "flags": int(leaf[0] in INDEXED), "modifiers": mods})
    if want.get((0x7, 0), {}).get("edx", 0) >> 29 & 1 and want[0x0, 0]["ebx"] != AMD:      # the guest has the MSR
        caps = [int(h["arch_capabilities"], 16) for h in hosts]
        strong, weak = ALL64, 0
        for c in caps:
            strong, weak = strong & c, weak | c
        template["msr_modifiers"].append({"addr": hex(MSR_ARCH_CAPABILITIES),
                                          "bitmap": _bitmap(strong & ~WEAKER | weak & WEAKER, 64)})
    return template


def _check_the_rest(all_leaves: list[dict[Leaf, dict[str, int]]], want: dict[Leaf, dict[str, int]]) -> None:
    """A leaf that a guest can see, that is none of those above and that not every host has alike: ValueError, as
    nobody has looked yet at whether a snapshot may take it to another host."""
    last = {0: want[0, 0]["eax"], 0x40000000: want.get((0x40000000, 0), {}).get("eax", 0x40000001),
            0x80000000: want.get((0x80000000, 0), {}).get("eax", 0)}
    last_sub7 = want.get((0x7, 0), {}).get("eax", 0)
    for leaf, sub in sorted(set().union(*all_leaves)):
        if leaf in DESCRIBES or leaf > last.get(leaf & 0xF0000000, 0) or (leaf == 0x7 and sub > last_sub7):
            continue
        if leaf == 0xD and sub >= 2:
            continue                        # one state component: _xsave_size
        known = set(want.get((leaf, sub), {})) | \
            ({"ebx"} if (leaf, sub) in ((0x1, 0), (0xD, 1), (0x80000001, 0)) else set())      # 0x80000001: the package
        seen = {tuple(ls.get((leaf, sub), dict.fromkeys(REGS, 0))[r] for r in REGS if r not in known)
                for ls in all_leaves}
        if len(seen) > 1:
            raise ValueError(f"the hosts differ in CPUID leaf {leaf:#x}, subleaf {sub}, which sandredu does not know: "
                             "it cannot say whether a snapshot may move between them")


def _bitmap(value: int, bits: int, leave: int = 0) -> str:
    return "0b" + "".join("x" if leave >> i & 1 else str(value >> i & 1) for i in reversed(range(bits)))


def _value(bitmap: str) -> int:
    return int(bitmap.replace("x", "0"), 2)


def problems(template: dict[str, Any], host: dict[str, Any]) -> list[str]:
    """What of the template's CPU this host cannot give a guest: empty when it has all of it."""
    have = _leaves(host)
    out = []
    want = {(int(m["leaf"], 16), int(m["subleaf"], 16)): {x["register"]: _value(x["bitmap"]) for x in m["modifiers"]}
            for m in template["cpuid_modifiers"]}
    for leaf, regs in want.items():
        if leaf not in have:
            out.append(f"no CPUID leaf {leaf[0]:#x}, subleaf {leaf[1]}")
            continue
        for r, v in regs.items():
            has = have[leaf][r]
            if r in FEATURES.get(leaf, ()):
                missing = v & ~has
                if missing:
                    bits = ", ".join(str(i) for i in range(32) if missing >> i & 1)
                    out.append(f"CPUID {leaf[0]:#x}.{leaf[1]} {r}: no bit {bits}")
            elif leaf == (0x0, 0) and r != "eax" and has != v:
                out.append("a CPU of another vendor")
                break
            elif r in LEAST.get(leaf, ()) and has < v:
                out.append(f"CPUID {leaf[0]:#x}.{leaf[1]} {r}: {has:#x}, less than {v:#x}")
            elif (leaf, r) == ((0x80000008, 0), "eax") and _narrow([v, has]) != v:
                out.append(f"address widths {has:#x}, narrower than {v:#x}")
            elif (leaf, r) == ((0xD, 0), "ecx") and _xsave_size(have, regs["eax"] | regs["edx"] << 32) != v:
                out.append("another layout of the CPU's saved state")
    for m in template.get("msr_modifiers") or []:
        if int(m["addr"], 16) != MSR_ARCH_CAPABILITIES:
            continue
        v, has = _value(m["bitmap"]), int(host["arch_capabilities"], 16)
        if v & ~WEAKER & ~has or has & WEAKER & ~v:
            out.append(f"IA32_ARCH_CAPABILITIES {has:#x}: weaker than {v:#x}")
    if (0x80000007, 0) in want and want[0x80000007, 0]["edx"] & INVARIANT_TSC and not host.get("tsc_scaling"):
        out.append("no TSC scaling, and the template's guests read time from the TSC")
    return out


def host_clock(template: Optional[dict[str, Any]]) -> bool:
    """Whether the template's guests read time from kvm-clock, their TSC running at each host's own rate: then their
    timers may not be set in TSC cycles either (the kernel's lapic=notscdeadline)."""
    for m in (template or {}).get("cpuid_modifiers") or []:
        if int(m["leaf"], 16) == 0x80000007:
            for x in m["modifiers"]:
                if x["register"] == "edx":
                    return x["bitmap"][2:][31 - 8] == "0"
    return False


def tag(template: dict[str, Any]) -> str:
    """Twelve hex digits for this CPU: hosts that give it, and only they, have it in their fingerprint."""
    return hashlib.sha256(json.dumps(template, sort_keys=True).encode()).hexdigest()[:12]
