#!/usr/bin/env python3
"""Time oslo.messaging round trips to an RPC server in this same process, with the service's own configuration and
then with one [oslo_messaging_rabbit] option changed at a time. Shows which setting makes calls slow.

Each variant uses its own new topic (and, with the queue manager, new reply queue names), so nothing collides with
the running services' queues. The probe's topic queues stay in RabbitMQ afterwards; their names start with
`sandredu-probe-`. Run it where sandredu.conf is, for example inside the API container:

    podman exec -i --user sandredu sandredu_api /var/lib/kolla/venv/bin/python3 - --iterations 10 < tools/probe_rpc_options.py

Prints one JSON line per variant: the option changed, the call times in milliseconds and their median.
"""

from __future__ import annotations

import argparse
import json
import statistics
import time
import uuid

# stream fanout needs transient quorum queues and a prefetch count above 0, so those are changed with it off
VARIANTS = [
    {},
    {"rabbit_stream_fanout": False},
    {"rabbit_stream_fanout": False, "rabbit_transient_quorum_queue": False},
    {"rabbit_stream_fanout": False, "rabbit_qos_prefetch_count": 0},
    {"use_queue_manager": False},
    {"heartbeat_in_pthread": True},
    {"rabbit_stream_fanout": False, "rabbit_transient_quorum_queue": False, "rabbit_quorum_queue": False},
]


class Endpoint:
    def __init__(self):
        import oslo_messaging as messaging

        self.target = messaging.Target(version="1.0")

    def ping(self, ctx):
        return "pong"


def run(conf, overrides: dict, iterations: int) -> dict:
    import oslo_messaging as messaging

    for k, v in overrides.items():
        conf.set_override(k, v, group="oslo_messaging_rabbit")
    try:
        transport = messaging.get_rpc_transport(conf)
        topic = "sandredu-probe-" + uuid.uuid4().hex[:8]
        server = messaging.get_rpc_server(transport, messaging.Target(topic=topic, server="probe", version="1.0"),
                                          [Endpoint()], executor="threading")
        server.start()
        client = messaging.get_rpc_client(transport, messaging.Target(topic=topic, version="1.0"), timeout=30)
        took = []
        try:
            for _ in range(iterations):
                t = time.perf_counter()
                client.call({}, "ping")
                took.append(round((time.perf_counter() - t) * 1000, 2))
        finally:
            server.stop()
            server.wait()
            transport.cleanup()
    finally:
        for k in overrides:                          # also when the driver refused the combination
            conf.clear_override(k, group="oslo_messaging_rabbit")
    return {"changed": overrides, "topic": topic, "median_ms": statistics.median(took), "ms": took}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config-file", default="/etc/sandredu/sandredu.conf")
    ap.add_argument("--iterations", type=int, default=10)
    a = ap.parse_args()

    import oslo_messaging as messaging

    from sandredu.conf import CONF

    CONF(["--config-file", a.config_file], project="sandredu")
    messaging.get_rpc_transport(CONF).cleanup()       # registers the driver's options, so overrides can be set
    for overrides in VARIANTS:
        try:
            print(json.dumps(run(CONF, overrides, a.iterations)), flush=True)
        except Exception as e:  # noqa: BLE001 - one failed variant should not hide the others
            print(json.dumps({"changed": overrides, "error": f"{type(e).__name__}: {e}"[:300]}), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
