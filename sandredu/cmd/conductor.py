"""sandredu-conductor: RPC server on topic sandredu-conductor, plus warm planning and reconciliation loops."""

from __future__ import annotations

import signal
import sys
import threading

from oslo_log import log as logging

from sandredu.common import rpc
from sandredu.conf import CONF
from sandredu.db import api as db


def main(argv=None) -> int:
    logging.register_options(CONF)
    CONF(argv if argv is not None else sys.argv[1:], project="sandredu")
    logging.setup(CONF, "sandredu")
    from sandredu.common.debug import limit_malloc_arenas
    limit_malloc_arenas(CONF.malloc_arena_max)      # before the service starts its threads
    from sandredu.common.debug import enable_memory_reports, enable_thread_dumps
    enable_thread_dumps()
    enable_memory_reports()
    db.configure()
    rpc.init(CONF)
    from sandredu.conductor.manager import ConductorManager

    mgr = ConductorManager()
    mgr.builds().interrupted()          # builds this conductor ran before it stopped did not finish
    server = rpc.get_server(rpc.CONDUCTOR_TOPIC, CONF.host, [mgr])
    server.start()
    mgr.run_periodic()
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *a: stop.set())
    signal.signal(signal.SIGINT, lambda *a: stop.set())
    stop.wait()
    mgr.stop()
    server.stop()
    server.wait()
    return 0


if __name__ == "__main__":
    sys.exit(main())
