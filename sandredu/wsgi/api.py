"""WSGI entry point for uWSGI (Kolla 2026.x: `module = sandredu.wsgi.api:application`) or any WSGI server."""

from __future__ import annotations

import os
import sys

from oslo_log import log as logging

from sandredu.common import rpc
from sandredu.conf import CONF
from sandredu.db import api as db


def init_application():
    config_files = [f for f in os.environ.get("SANDREDU_CONFIG", "/etc/sandredu/sandredu.conf").split(",") if f]
    logging.register_options(CONF)
    CONF(args=[], project="sandredu", default_config_files=[f for f in config_files if os.path.exists(f)])
    logging.setup(CONF, "sandredu")
    from sandredu.common.debug import limit_malloc_arenas
    limit_malloc_arenas(CONF.malloc_arena_max)      # before the service starts its threads
    db.configure()
    rpc.init(CONF)
    from sandredu.api import app

    built = app.build_app()
    freeze_startup_objects()
    return built


def freeze_startup_objects() -> int:
    """What the worker made at its start (imports, configuration, the app), collected once and then frozen: moved to the
    permanent generation, so no later collection walks it (6 Dec 2026;
    reqtimer.py `gc`). uWSGI runs with lazy-apps, so each worker builds its app after its fork and freezes its own. How
    many objects were frozen."""
    import gc

    gc.collect()
    gc.freeze()
    frozen = gc.get_freeze_count()
    logging.getLogger(__name__).info("startup objects frozen for the garbage collector: %d", frozen)
    return frozen


application = init_application() if "pytest" not in sys.modules else None
