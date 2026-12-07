#!/usr/bin/env python3
"""Runs INSIDE the test VM: neutron-server's request log (uwsgi, with a log-format giving each request's start in
milliseconds, %(tmsecs), and its time, %(msecs)) and its own log, cut to a window and written as two compact files for
tools/neutron_overlap.py (docs/warm-networks.md section 8, the back to back port create). With sudo: the logs' directory
is root's.

  <prefix>neutron-uwsgi.tsv   start_ms, msecs, method, uri, status: every request but the health checks
  <prefix>neutron-events.tsv  time_ms, req, by (api: inside a request; bg: no user, Neutron's own threads), level,
                              logger, event, resource: every line of the server's log

UUIDs are cut to their first 8 characters; nothing else of a line is kept (no user or project ids, no addresses).
Usage: sudo python3 neutron-window.py <from, epoch seconds> <to, epoch seconds> <output prefix>
"""

import datetime
import re
import sys

UWSGI = "/var/log/kolla/neutron/neutron-server-uwsgi.log"
SERVER = "/var/log/kolla/neutron/neutron-server.log"
UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
REQ = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\.\d{3}) \d+ (\w+) (\S+) \[(?:None )?(req-[0-9a-f-]+)?\s*(\S*)")
EVENTS = (("OVN reports status up", "status_up"), ("OVN reports status down", "status_down"),
          ("to provision port", "provision"), ("bumped revision number", "revision"),
          ("No more DHCP agents", "dhcp_schedule"), ("Unable to schedule network", "dhcp_schedule_none"))


def short(s: str) -> str:
    return UUID.sub(lambda m: m.group(0)[:8], s)


def main() -> int:
    lo, hi, out = float(sys.argv[1]) * 1000, float(sys.argv[2]) * 1000, sys.argv[3]
    n_u = n_e = 0
    with open(UWSGI, errors="replace") as fh, open(f"{out}neutron-uwsgi.tsv", "w") as o:
        o.write("start_ms\tmsecs\tmethod\turi\tstatus\n")
        for line in fh:
            m = re.match(r"tmsecs=(\d+) msecs=(\d+) pid=\d+ core=\d+ (\S+) (\S+) (\d+)", line)
            if m and lo <= int(m.group(1)) <= hi and m.group(4) != "/healthcheck":
                o.write("\t".join((m.group(1), m.group(2), m.group(3), short(m.group(4)), m.group(5))) + "\n")
                n_u += 1
    with open(SERVER, errors="replace") as fh, open(f"{out}neutron-events.tsv", "w") as o:
        o.write("time_ms\treq\tby\tlevel\tlogger\tevent\tresource\n")
        for line in fh:
            m = REQ.match(line)
            if not m:
                continue
            t = datetime.datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S.%f").replace(tzinfo=datetime.timezone.utc)
            ms = int(t.timestamp() * 1000)
            if not lo <= ms <= hi:
                continue
            msg = line[m.end():]
            event = next((e for k, e in EVENTS if k in msg), "other")
            res = UUID.search(msg.split("]", 1)[-1])
            by = "api" if m.group(4) and m.group(5).rstrip("]") not in ("-", "") else "bg"
            o.write("\t".join((str(ms), (m.group(4) or "-")[4:12], by,
                               m.group(2), m.group(3).rsplit(".", 1)[-1], event,
                               res.group(0)[:8] if res else "-")) + "\n")
            n_e += 1
    print(f"{out}neutron-uwsgi.tsv {n_u} requests, {out}neutron-events.tsv {n_e} lines")
    return 0


if __name__ == "__main__":
    sys.exit(main())
