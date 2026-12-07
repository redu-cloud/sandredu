"""sandredu-api: standalone threaded WSGI server (development). Kolla runs sandredu.wsgi.api under uWSGI."""

from __future__ import annotations

import socketserver
import sys
from wsgiref import simple_server

from oslo_log import log as logging

from sandredu.common import rpc
from sandredu.conf import CONF
from sandredu.db import api as db


class _ThreadingWSGIServer(socketserver.ThreadingMixIn, simple_server.WSGIServer):
    daemon_threads = True


class _QuietHandler(simple_server.WSGIRequestHandler):
    def log_message(self, fmt, *args):  # oslo.log handles request logging
        pass


def main(argv=None) -> int:
    logging.register_options(CONF)
    CONF(argv if argv is not None else sys.argv[1:], project="sandredu")
    logging.setup(CONF, "sandredu")
    db.configure()
    rpc.init(CONF)
    from sandredu.api import app

    srv = simple_server.make_server(CONF.api.bind_host, CONF.api.bind_port, app.build_app(),
                                    server_class=_ThreadingWSGIServer, handler_class=_QuietHandler)
    logging.getLogger(__name__).info("sandredu-api listening on %s:%s", CONF.api.bind_host, CONF.api.bind_port)
    srv.serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
