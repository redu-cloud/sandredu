#!/usr/bin/env python3
"""A Markdown table of the A-B arms after the release soak (scripts/vm/rename-ab.sh and warm-demand-run.sh), from
the files scripts/post-after-release.sh copies into docs/measurements: per arm its settings, cycles and failures,
creates and the cold share, the cold path's port create and total medians, the per-cycle medians, CPU seconds of
Neutron, MariaDB and OVN's databases (rename arms), the zone check's result and ports whose zone did not go.

Usage: tools/ab_table.py [docs/measurements]
"""

from __future__ import annotations

import json
import pathlib
import re
import statistics
import sys


def _soak_medians(path: pathlib.Path) -> dict:
    """Medians over the soak's windows of the per-window medians (create, exec, total)."""
    rows = []
    for line in path.read_text().splitlines():
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if "cycles" in d:
            rows.append(d)
    out = {}
    for k in ("create_ms_median", "exec_ms_median", "total_ms_median"):
        v = [r[k] for r in rows if r.get(k) is not None]
        out[k] = round(statistics.median(v), 1) if v else None
    return out


def arms(m: pathlib.Path) -> list[dict]:
    out = []
    for summary in sorted(m.glob("vm_2026.2_*_arm*_summary.txt")):
        prefix = summary.name[: -len("summary.txt")]
        run, arm = re.match(r"vm_2026\.2_(\w+?)_(arm\d[\w-]*)_$", prefix).groups()
        text = summary.read_text()
        row = {"run": run, "arm": arm, "settings": "", "cycles": None, "failed": None}
        st = m / (prefix + "settings.txt")
        if st.exists():
            row["settings"] = ", ".join(" ".join(x.split()) for x in st.read_text().splitlines() if x.strip())
        g = re.search(r"cycles (\d+) failed (\d+)", text)
        if g:
            row["cycles"], row["failed"] = int(g.group(1)), int(g.group(2))
        g = re.search(r"neutron-server ([\d.]+), mariadbd ([\d.]+), ovsdb-server and ovn-northd ([\d.]+)", text)
        if g:
            row["cpu"] = "/".join(g.groups())
        g = re.search(r"ports whose zone did not go: (\d+)", text)
        if g:
            row["zone_gone_late"] = int(g.group(1))
        ct = m / (prefix + "create_timings.json")
        if ct.exists():
            d = json.loads(ct.read_text())
            row["creates"], row["cold"] = d["rows"], d["cold"]
            row["cold_pct"] = round(100 * d["cold"] / max(1, d["rows"]), 1)
            row["pool"] = d.get("cold_port_from_pool")
            row["port_ms"] = d["cold_parts"]["port_create_ms"].get("median")
            row["cold_total_ms"] = d["cold_conductor_total_ms"].get("median")
        sl = m / (prefix + "soak.log")
        if sl.exists():
            row.update(_soak_medians(sl))
        zf = m / (prefix + "zone_flush.log")
        if zf.exists():
            s = [json.loads(x)["summary"] for x in zf.read_text().splitlines() if x.startswith('{"summary"')]
            if s:
                z = s[-1]
                row["zone"] = (f"{z['entries_left_after_key_gone']} left of {z['rounds']} "
                               f"(entries before: {z['with_entries_before']}, no key: {z.get('no_zone_key_while_running')})")
        out.append(row)
    return out


def main() -> int:
    m = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else "docs/measurements")
    rows = arms(m)
    if not rows:
        print("no A-B arms found in", m)
        return 1
    print("| Run, arm | Settings | Cycles (failed) | Creates, cold % | Cold with pool port | Cold port create / total ms "
          "| Create / exec / total ms (medians of windows) | CPU s Neutron/MariaDB/OVN | Zone check |")
    print("|---|---|---|---|---|---|---|---|---|")
    for r in rows:
        print(f"| {r['run']} {r['arm']} | {r['settings']} | {r['cycles']} ({r['failed']}) | {r.get('creates')}, "
              f"{r.get('cold_pct')} % | {r.get('pool')} | {r.get('port_ms')} / {r.get('cold_total_ms')} | "
              f"{r.get('create_ms_median')} / {r.get('exec_ms_median')} / {r.get('total_ms_median')} | "
              f"{r.get('cpu', '')} | {r.get('zone', '')}{'; zone gone late: ' + str(r['zone_gone_late']) if r.get('zone_gone_late') else ''} |")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
