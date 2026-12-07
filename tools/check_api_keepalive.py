#!/usr/bin/env python3
"""Kept connections from a client through HAProxy to the API's uWSGI HTTP router, checked on this machine with the
role's own uWSGI settings (templates/sandredu-api-uwsgi.ini.j2, rendered as Kolla renders it) and Kolla's HAProxy
settings for sandredu's API (Kolla's defaults section, the role's frontend_http_extra and backend_http_extra).

What it runs, all on 127.0.0.1:
  reuse    one kept client connection, a request after each idle gap below the client's idle limit: every answer 200,
           and whether the client's connection and HAProxy's connection to the router were reused
  churn    N kept client connections for --seconds, each sending a request, then idling a gap drawn from
           [0, client idle limit): any 502, or a connection lost under a request, fails the check
  latency  a request on a kept client connection against one on a new connection each (and over TLS with --tls)

Binaries, nothing installed: uWSGI as Kolla's images run it (pip's monolithic build in the venv: the HTTP router is
built in) and HAProxy (Ubuntu's, as in Kolla's Ubuntu images).

Usage: check_api_keepalive.py --uwsgi PATH --haproxy PATH [--keepalive on|off] [--router-idle-s N] [--seconds 60]
       [--clients 8] [--client-idle-s 4] [--tls] [--json out.json]
Exit 0 when no request failed, 1 otherwise.
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import pathlib
import random
import shutil
import signal
import socket
import ssl
import statistics
import subprocess
import sys
import tempfile
import threading
import time

ROLE = pathlib.Path(__file__).resolve().parents[1] / "kolla" / "ansible" / "roles" / "sandredu"

# Kolla-Ansible's HAProxy defaults section and their values (kolla-ansible@stable/2026.2:
# ansible/roles/loadbalancer/templates/haproxy/haproxy_main.cfg.j2:23-35, ansible/roles/loadbalancer/defaults/main.yml:
# 161-170); its per-service frontend and backend (ansible/roles/haproxy-config/templates/
# haproxy_single_service_split.cfg.j2) with Kolla's health check, "check inter 2000 rise 2 fall 5".
KOLLA_DEFAULTS = """defaults
    option redispatch
    retries 3
    timeout http-request 10s
    timeout http-keep-alive 10s
    timeout queue 1m
    timeout connect 10s
    timeout client 1m
    timeout server 1m
    timeout check 10s
    balance roundrobin
    maxconn 10000
"""

APP = '''
import json, os

def application(environ, start_response):
    """Answers as the API does: JSON with a Content-Length. Reads the request body whole (Content-Length or chunked)."""
    if environ.get("PATH_INFO") == "/healthcheck":
        start_response("200 OK", [("Content-Type", "text/plain"), ("Content-Length", "2")])
        return [b"OK"]
    n = 0
    stream = environ["wsgi.input"]
    while True:
        chunk = stream.read(65536)
        if not chunk:
            break
        n += len(chunk)
    body = json.dumps({"router_peer_port": environ.get("REMOTE_PORT"), "pid": os.getpid(), "read": n}).encode()
    start_response("200 OK", [("Content-Type", "application/json"), ("Content-Length", str(len(body)))])
    return [body]
'''


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def render_uwsgi(work: pathlib.Path, port: int, keepalive: bool, router_idle_s, workers: int) -> str:
    import jinja2
    import yaml

    defaults = yaml.safe_load((ROLE / "defaults" / "main.yml").read_text())
    env = jinja2.Environment(undefined=jinja2.StrictUndefined, keep_trailing_newline=True)
    env.filters["bool"] = lambda v: str(v).lower() in ("true", "yes", "1")
    env.filters["put_address_in_context"] = lambda a, ctx: a
    values = {"api_interface_address": "127.0.0.1", "sandredu_api_listen_port": port,
              "sandredu_api_request_timeout": defaults["sandredu_api_request_timeout"],
              "sandredu_services": {"sandredu-api": {"wsgi": "keepalive_app:application"}},
              "kolla_base_distro": "ubuntu", "sandredu_api_workers": workers,
              "sandredu_api_threads": defaults["sandredu_api_threads"], "sandredu_api_keepalive": keepalive}
    idle = defaults["sandredu_api_keepalive_idle_s"] if router_idle_s is None else router_idle_s
    values["sandredu_api_keepalive_idle_s"] = env.from_string(str(idle)).render(**values)
    text = env.from_string((ROLE / "templates" / "sandredu-api-uwsgi.ini.j2").read_text()).render(**values)
    out = []
    for line in text.splitlines():
        key = line.split("=", 1)[0].strip()
        if key in ("uid", "plugins-dir", "plugins", "env"):
            continue            # no user switch; the router and Python are built into pip's uWSGI; no sandredu.conf
        if key == "logto2":
            line = f"logto2 = {work / 'uwsgi.log'}"
        out.append(line)
    out.append(f"pythonpath = {work}")
    return "\n".join(out) + "\n"


def haproxy_cfg(work: pathlib.Path, front: int, front_tls, back: int, cert) -> str:
    import jinja2
    import yaml

    defaults = yaml.safe_load((ROLE / "defaults" / "main.yml").read_text())
    svc = defaults["sandredu_services"]["sandredu-api"]["haproxy"]["sandredu_api"]
    env = jinja2.Environment(undefined=jinja2.StrictUndefined)
    # the values the API's frontend and backend lines name, and what those name
    values = {k: v for k, v in defaults.items() if k.startswith("haproxy_sandredu_api_") or
              k == "sandredu_api_request_timeout"}
    for _ in range(3):
        values = {k: (env.from_string(v).render(**values) if isinstance(v, str) and "{{" in v else v)
                  for k, v in values.items()}
    fe = [env.from_string(x).render(**values) for x in svc["frontend_http_extra"]]
    be = [env.from_string(x).render(**values) for x in svc["backend_http_extra"]]
    lines = ["global", "    maxconn 4000", "    nbthread 1", f"    stats socket {work / 'haproxy.sock'} mode 600",
             "", KOLLA_DEFAULTS]
    for name, port, tls in (("plain", front, None), ("tls", front_tls, cert)):
        if port is None:
            continue
        lines += [f"frontend sandredu_api_front_{name}", "    mode http", "    http-request del-header X-Forwarded-Proto"]
        lines += [f"    {x}" for x in fe]
        lines += ["    http-request set-header X-Forwarded-Proto https if { ssl_fc }",
                  f"    bind 127.0.0.1:{port}" + (f" ssl crt {tls}" if tls else ""),
                  "    default_backend sandredu_api_back", ""]
    lines += ["backend sandredu_api_back", "    mode http"] + [f"    {x}" for x in be]
    lines += [f"    server local 127.0.0.1:{back} check inter 2000 rise 2 fall 5", ""]
    return "\n".join(lines)


class Client:
    """One kept HTTP/1.1 connection, as a keep-alive agent holds it: reopened when it is found closed while idle, never
    under a request (a request whose connection is lost counts as failed)."""

    def __init__(self, port: int, tls: bool):
        self.port, self.tls = port, tls
        self.conn = None
        self.opened = 0

    def _open(self):
        if self.tls:
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            self.conn = http.client.HTTPSConnection("127.0.0.1", self.port, timeout=30, context=ctx)
        else:
            self.conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        self.conn.connect()
        self.opened += 1

    def request(self, method="POST", body=b'{"template": "x"}', chunked=False):
        if self.conn is None or self.conn.sock is None:
            self._open()
        local = self.conn.sock.getsockname()[1]
        headers = {"Content-Type": "application/json"}
        if chunked:
            self.conn.putrequest(method, "/v1/sandboxes")
            self.conn.putheader("Transfer-Encoding", "chunked")
            self.conn.putheader("Content-Type", "application/json")
            self.conn.endheaders()
            self.conn.send(b"%x\r\n%s\r\n0\r\n\r\n" % (len(body), body))
        else:
            self.conn.request(method, "/v1/sandboxes", body=body, headers=headers)
        r = self.conn.getresponse()
        data = r.read()
        if r.will_close:
            self.conn.close()
            self.conn = None
        return r.status, local, data

    def close(self):
        if self.conn is not None:
            self.conn.close()
            self.conn = None


def wait_up(port: int, deadline: float) -> None:
    while time.time() < deadline:
        try:
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
            c.request("GET", "/healthcheck")
            if c.getresponse().status == 200:
                return
        except OSError:
            pass
        time.sleep(0.2)
    raise SystemExit("the stack did not answer")


def server_conns(port: int) -> int:
    """Established TCP connections to the router (HAProxy's side), from ss."""
    out = subprocess.run(["ss", "-Htn", "state", "established", f"( dport = :{port} )"], capture_output=True,
                         text=True).stdout
    return len([x for x in out.splitlines() if x.strip()])


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--uwsgi", required=True)
    ap.add_argument("--haproxy", required=True)
    ap.add_argument("--keepalive", choices=("on", "off"), default="on")
    ap.add_argument("--router-idle-s", type=int, default=None, help="override sandredu_api_keepalive_idle_s")
    ap.add_argument("--seconds", type=float, default=60.0)
    ap.add_argument("--clients", type=int, default=8)
    ap.add_argument("--client-idle-s", type=float, default=4.0, help="the client's idle limit (redu: 4 s)")
    ap.add_argument("--tls", action="store_true")
    ap.add_argument("--json", default=None)
    ap.add_argument("--workdir", default=None)
    a = ap.parse_args()

    work = pathlib.Path(a.workdir or tempfile.mkdtemp(prefix="sr-keepalive-"))
    work.mkdir(parents=True, exist_ok=True)
    (work / "keepalive_app.py").write_text(APP)
    back, front = free_port(), free_port()
    front_tls = cert = None
    if a.tls:
        front_tls = free_port()
        cert = work / "cert.pem"
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj", "/CN=localhost",
                        "-keyout", str(work / "key.pem"), "-out", str(work / "crt.pem")], check=True,
                       capture_output=True)
        cert.write_text((work / "crt.pem").read_text() + (work / "key.pem").read_text())
    ini = render_uwsgi(work, back, a.keepalive == "on", a.router_idle_s, 2)
    (work / "uwsgi.ini").write_text(ini)
    (work / "haproxy.cfg").write_text(haproxy_cfg(work, front, front_tls, back, cert))
    check = subprocess.run([a.haproxy, "-c", "-f", str(work / "haproxy.cfg")], capture_output=True, text=True)
    if check.returncode:
        print(check.stdout, check.stderr)
        return 1
    procs = [subprocess.Popen([a.uwsgi, "--ini", str(work / "uwsgi.ini")], stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, start_new_session=True),
             subprocess.Popen([a.haproxy, "-db", "-f", str(work / "haproxy.cfg")], stdout=subprocess.DEVNULL,
                              stderr=open(work / "haproxy.err", "w"), start_new_session=True)]
    out: dict = {"keepalive": a.keepalive, "router_idle_s": a.router_idle_s,
                 "uwsgi_ini_keepalive_lines": [x for x in ini.splitlines()
                                               if x.startswith(("http-keepalive", "add-header", "http-raw-body"))]}
    try:
        wait_up(front, time.time() + 20)
        time.sleep(4.5)                     # HAProxy's check passed twice (rise 2, inter 2 s)
        print(f"keepalive {a.keepalive}; uWSGI lines: {out['uwsgi_ini_keepalive_lines']}")

        # reuse: idle gaps below the client's idle limit
        c = Client(front, False)
        seen = []
        for gap in (0.0, 0.2, 1.0, 2.0, min(3.0, a.client_idle_s * 0.75), a.client_idle_s * 0.95):
            time.sleep(gap)
            st, local, data = c.request()
            seen.append({"idle_s": round(gap, 2), "status": st, "client_port": local,
                         "router_peer_port": json.loads(data).get("router_peer_port") if st == 200 else None})
        st, local, data = c.request(method="PUT", chunked=True)
        seen.append({"chunked_body": True, "status": st, "client_port": local})
        st, local, data = c.request()
        seen.append({"after_chunked": True, "status": st, "client_port": local})
        c.close()
        out["reuse"] = seen
        print("reuse:", json.dumps(seen))

        # churn: N kept connections, random idle gaps, for --seconds
        stats = {"ok": 0, "status": {}, "lost": 0, "opened": 0}
        lock = threading.Lock()
        stop = time.time() + a.seconds

        def worker(k):
            rnd = random.Random(k)
            cl = Client(front, False)
            while time.time() < stop:
                try:
                    st, _, _ = cl.request(chunked=rnd.random() < 0.1)
                    with lock:
                        stats["status"][st] = stats["status"].get(st, 0) + 1
                except (OSError, http.client.HTTPException) as e:
                    with lock:
                        stats["lost"] += 1
                        stats.setdefault("lost_errors", []).append(type(e).__name__)
                    cl.close()
                time.sleep(rnd.uniform(0, a.client_idle_s * 0.95))
            with lock:
                stats["opened"] += cl.opened
            cl.close()

        ts = [threading.Thread(target=worker, args=(k,)) for k in range(a.clients)]
        peak = 0
        for t in ts:
            t.start()
        while any(t.is_alive() for t in ts):
            peak = max(peak, server_conns(back))
            time.sleep(0.5)
        stats["router_connections_peak"] = peak
        after = []
        for _ in range(8):                   # HAProxy's idle connections to the router after the traffic
            after.append(server_conns(back))
            time.sleep(2.5)
        stats["router_connections_after_s"] = {f"{i * 2.5:.1f}": n for i, n in enumerate(after)}
        out["churn"] = stats
        print("churn:", json.dumps(stats))

        # latency: kept against new connections
        lat = {}
        for tls, port in ((False, front), (True, front_tls)):
            if port is None:
                continue
            for mode in ("kept", "new"):
                times = []
                cl = Client(port, tls)
                for i in range(300):
                    if mode == "new":
                        cl.close()
                    t0 = time.perf_counter()
                    st, _, _ = cl.request()
                    if mode == "new" and cl.conn is not None:
                        cl.close()
                    times.append((time.perf_counter() - t0) * 1000)
                    if st != 200:
                        stats["status"][st] = stats["status"].get(st, 0) + 1
                cl.close()
                lat[f"{'tls' if tls else 'plain'}_{mode}"] = {"p50_ms": round(statistics.median(times), 3),
                                                              "p90_ms": round(sorted(times)[269], 3)}
        out["latency"] = lat
        print("latency:", json.dumps(lat))
    finally:
        for p in procs:
            try:
                os.killpg(p.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
        for p in procs:
            try:
                p.wait(10)
            except subprocess.TimeoutExpired:
                os.killpg(p.pid, signal.SIGKILL)
    failed = sum(n for st, n in out.get("churn", {}).get("status", {}).items() if st != 200) + \
        out.get("churn", {}).get("lost", 0) + sum(1 for r in out.get("reuse", []) if r["status"] != 200)
    out["failed"] = failed
    if a.json:
        pathlib.Path(a.json).write_text(json.dumps(out, indent=1))
    if not a.workdir:
        shutil.rmtree(work, ignore_errors=True)
    print("FAILED requests:", failed)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
