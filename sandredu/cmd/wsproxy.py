"""sandredu-wsproxy: the websocket proxy for terminals (docs/terminal.md)."""

from __future__ import annotations

import asyncio
import ssl
import sys

from oslo_log import log as logging

from sandredu.conf import CONF


def token_keys() -> list[str]:
    """[wsproxy] token_key and its previous keys; without one, derived from [data_path] secret (development only:
    a deployed proxy holds the token key and nothing else of the cloud's secrets)."""
    from sandredu.common import wstoken

    keys = [k for k in [CONF.wsproxy.token_key, *CONF.wsproxy.previous_token_keys] if k]
    if not keys and CONF.data_path.secret:
        keys = [wstoken.token_key(s) for s in [CONF.data_path.secret, *CONF.data_path.previous_secrets] if s]
    return keys


def drop_root(user: str = "sandredu") -> None:
    """The proxy faces the internet and binds an unprivileged port: as root (the API's image runs as root, uWSGI drops
    to sandredu itself), it becomes `user` before reading anything a client sends. Without that user it refuses to
    run as root."""
    import os
    import pwd

    if os.geteuid() != 0:
        return
    try:
        pw = pwd.getpwnam(user)
    except KeyError:
        raise SystemExit(f"sandredu-wsproxy will not run as root and there is no user {user!r} to become")
    os.setgroups([])
    os.setgid(pw.pw_gid)
    os.setuid(pw.pw_uid)


def main(argv=None) -> int:
    drop_root()
    logging.register_options(CONF)
    CONF(argv if argv is not None else sys.argv[1:], project="sandredu")
    logging.setup(CONF, "sandredu")
    log = logging.getLogger(__name__)
    keys = token_keys()
    if not keys:
        log.error("sandredu-wsproxy needs [wsproxy] token_key (sandredu-manage data-path token-key)")
        return 2
    from sandredu.wsproxy.server import Proxy, serve

    listener = None
    if CONF.wsproxy.cert_file and CONF.wsproxy.key_file:
        listener = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        listener.minimum_version = ssl.TLSVersion.TLSv1_2
        listener.load_cert_chain(CONF.wsproxy.cert_file, CONF.wsproxy.key_file)
    proxy = Proxy(keys, ca_file=CONF.data_path.ca_file or None, allow_plain_agents=CONF.wsproxy.allow_plain_agents,
                  max_sessions=CONF.wsproxy.max_sessions, max_per_project=CONF.wsproxy.max_sessions_per_project,
                  ping_interval_s=CONF.wsproxy.ping_interval_s, connect_timeout_s=CONF.data_path.connect_timeout + 3)
    try:
        asyncio.run(serve(proxy, CONF.wsproxy.bind_host, CONF.wsproxy.bind_port, ssl_context=listener))
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
