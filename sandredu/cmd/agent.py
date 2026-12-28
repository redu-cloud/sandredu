"""sandredu-agent: RPC server on topic sandredu-agent (server = [DEFAULT] host) on every sandbox host."""

from __future__ import annotations

import signal
import sys
import threading

from oslo_log import log as logging

from sandredu.common import rpc
from sandredu.conf import CONF


def main(argv=None) -> int:
    logging.register_options(CONF)
    CONF(argv if argv is not None else sys.argv[1:], project="sandredu")
    logging.setup(CONF, "sandredu")
    from sandredu.common.debug import limit_malloc_arenas
    limit_malloc_arenas(CONF.malloc_arena_max)      # before the service starts its threads
    from sandredu.common.debug import enable_memory_reports, enable_thread_dumps
    enable_thread_dumps()
    enable_memory_reports()
    rpc.init(CONF)
    from sandredu.agent.manager import AgentManager
    from sandredu.agent.network import NetworkManager
    from sandredu.conductor.rpcapi import ConductorAPI
    from sandredu.placement.client import PlacementClient

    network = NetworkManager(CONF.host) if CONF.agent.network_enabled else None
    mgr = AgentManager(placement=PlacementClient(), network=network, conductor=ConductorAPI())
    from sandredu.agent import hostcheck
    if hostcheck.refuse(mgr.engines, network, logging.getLogger(__name__)):
        # before anything is reported to Placement or started: a host that cannot run what it is configured for
        # says why and serves nothing (docs/install/manual.md, Requirements)
        return 2
    mgr.startup()
    server = rpc.get_server(rpc.AGENT_TOPIC, CONF.host, [mgr])
    server.start()
    data_path = None
    if CONF.agent.data_path_port:
        from sandredu.agent.datapath import DataPathServer, agent_keys

        own, accepted = agent_keys(CONF.host)
        if not own:
            logging.getLogger(__name__).error("[agent] data_path_port is set but [data_path] host_key (or secret) is "
                                              "empty; the data path stays off (the API uses RPC)")
        else:
            data_path = DataPathServer(mgr, CONF.agent.data_path_bind, CONF.agent.data_path_port,
                                       own, CONF.data_path.max_skew_s,
                                       cert_file=CONF.data_path.cert_file or None,
                                       key_file=CONF.data_path.key_file or None, accepted=accepted[1:])
            if CONF.snapshots.copies:
                mgr.copy_certificate = data_path.certificate(CONF.data_path.cert_file, CONF.host)
            data_path.start()
    mgr.run_periodic()
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *a: stop.set())
    signal.signal(signal.SIGINT, lambda *a: stop.set())
    stop.wait()
    mgr.stop()
    if data_path is not None:
        data_path.shutdown()
    server.stop()
    server.wait()
    mgr.drain(timeout=5.0)          # port renames and deletes queued by the last deletes, warm fills in flight
    return 0


if __name__ == "__main__":
    sys.exit(main())
