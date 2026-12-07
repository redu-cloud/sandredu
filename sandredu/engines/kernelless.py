"""Kernelless engine (Hyperlight style): interface mapping checked (docs/engines.md), not implemented.

No Linux guest: exec maps to a guest function call, snapshot/restore are the library's in-memory snapshots, and the
owner process itself hosts the VM (the library runs in-process), which needs the owner process in Rust.
"""

from __future__ import annotations

from sandredu.engines import base


class KernellessEngine(base.Engine):
    name = "kernelless"

    def __init__(self, **kwargs):
        self.options = kwargs

    def capabilities(self) -> base.Capabilities:
        return base.Capabilities(guest=base.GuestKind.FUNCTION, snapshot_restore=True, fork=True, pause=True,
                                 network=False, guest_channel="function-call", gpu=False, confidential=False)

    def host_fingerprint(self) -> str:
        raise base.Unsupported("kernelless engine needs a Rust owner process (docs/engines.md)")

    def build_snapshot(self, template, directory, warmup=None):
        raise base.Unsupported("kernelless engine needs a Rust owner process (docs/engines.md)")

    def restore(self, snapshot, spec, resume=True):
        raise base.Unsupported("kernelless engine needs a Rust owner process (docs/engines.md)")

    def pause(self, handle):
        return None   # a function sandbox is idle between calls

    def resume(self, handle):
        return None

    def destroy(self, handle):
        raise base.Unsupported("kernelless engine needs a Rust owner process")
