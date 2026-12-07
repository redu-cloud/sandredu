"""Each host's state filesystem in GET /v1/hosts (21 Nov 2026, so that redu can alert before a host's disk fills): the
agent's periodic report reads it with statvfs, as the idle suspend's check does (shim.core.disk_totals), and the API
shows it as `state_disk`: total_bytes, used_bytes, free_bytes. Kept in the report's capacity (no new column)."""

import os
import types

from tests.unit.test_api_flow import call, stack  # noqa: F401  (stack is a fixture)

GIB = 1024 ** 3


def test_each_hosts_state_disk_is_in_the_host_list_and_follows_the_reports(stack, monkeypatch):
    seen = []

    def statvfs(path):
        seen.append(str(path))
        # 100 GiB in all, 40 GiB free in its blocks, 35 GiB of them available (5 GiB reserved for root)
        return types.SimpleNamespace(f_frsize=4096, f_blocks=100 * GIB // 4096, f_bfree=40 * GIB // 4096,
                                     f_bavail=35 * GIB // 4096)

    monkeypatch.setattr(os, "statvfs", statvfs)
    stack["agent"].report()
    st, r = call(stack["app"], "GET", "/v1/hosts", roles="admin")
    assert st == 200, r
    h = r["hosts"][0]
    assert h["state_disk"] == {"total_bytes": 100 * GIB, "used_bytes": 60 * GIB, "free_bytes": 35 * GIB}
    assert "state_disk" not in h["capacity"] and h["capacity"]["slots"]       # shown once, the rest as before
    assert seen and all(p == str(stack["agent"].shims.dir) for p in seen)    # the sandboxes' filesystem

    # refreshed with the next report
    monkeypatch.setattr(os, "statvfs", lambda path: types.SimpleNamespace(
        f_frsize=4096, f_blocks=100 * GIB // 4096, f_bfree=10 * GIB // 4096, f_bavail=5 * GIB // 4096))
    stack["agent"].report()
    h = call(stack["app"], "GET", "/v1/hosts", roles="admin")[1]["hosts"][0]
    assert h["state_disk"]["free_bytes"] == 5 * GIB and h["state_disk"]["used_bytes"] == 90 * GIB

    # a filesystem that cannot be read is null, and the report still goes
    def broken(path):
        raise OSError(5, "Input/output error")
    monkeypatch.setattr(os, "statvfs", broken)
    stack["agent"].report()
    h = call(stack["app"], "GET", "/v1/hosts", roles="admin")[1]["hosts"][0]
    assert h["state_disk"] is None and h["capacity"]["slots"]
