"""Kept connections between HAProxy and the API's uWSGI HTTP router (sandredu_api_keepalive, off by default, 2 Dec 2026):
the role's template renders Kolla's lines unchanged when it is off, and the timeouts stay in the order that keeps a
request off a connection the other side has just closed (client < HAProxy < router). tools/check_api_keepalive.py runs
the rendered settings with real uWSGI and HAProxy."""

import pathlib
import re

import jinja2
import yaml

ROLE = pathlib.Path(__file__).resolve().parents[2] / "kolla" / "ansible" / "roles" / "sandredu"
DEFAULTS = yaml.safe_load((ROLE / "defaults" / "main.yml").read_text())
REDU_CLIENT_IDLE_S = 4       # redu-webservice's KEPT_IDLE_MS (sandredu.ts), the client's idle limit


def _render(**more) -> list[str]:
    env = jinja2.Environment(undefined=jinja2.StrictUndefined)
    env.filters["bool"] = lambda v: str(v).lower() in ("true", "yes", "1")
    env.filters["put_address_in_context"] = lambda a, ctx: a
    values = {"api_interface_address": "192.0.2.10", "sandredu_api_listen_port": 8790,
              "sandredu_api_request_timeout": DEFAULTS["sandredu_api_request_timeout"],
              "sandredu_services": {"sandredu-api": {"wsgi": "sandredu.wsgi.api:application"}},
              "kolla_base_distro": "ubuntu", "sandredu_api_workers": 2, "sandredu_api_threads": 8,
              "sandredu_api_keepalive": DEFAULTS["sandredu_api_keepalive"]}
    values.update(more)
    values.setdefault("sandredu_api_keepalive_idle_s",
                      env.from_string(DEFAULTS["sandredu_api_keepalive_idle_s"]).render(**values))
    text = env.from_string((ROLE / "templates" / "sandredu-api-uwsgi.ini.j2").read_text()).render(**values)
    return [x for x in text.splitlines() if x and not x.startswith("#")]


def _seconds(value: str) -> float:
    n, unit = re.fullmatch(r"(\d+)(us|ms|s|m|h|d)?", str(value)).groups()
    return int(n) * {"us": 1e-6, "ms": 1e-3, "s": 1, None: 1e-3, "m": 60, "h": 3600, "d": 86400}[unit]


def test_off_by_default_and_then_kollas_lines_unchanged():
    assert DEFAULTS["sandredu_api_keepalive"] is False
    lines = _render()
    assert "add-header = Connection: close" in lines and "http-raw-body = true" in lines
    assert not [x for x in lines if x.startswith("http-keepalive")]


def test_on_the_router_keeps_connections_and_no_body_is_forced_raw():
    lines = _render(sandredu_api_keepalive=True)
    assert "http-keepalive = 3660" in lines, lines
    # uWSGI's router keeps no connection after a raw body (plugins/http/http.c, 2.0.24 and 2.0.31), and a router
    # answer carrying Connection: close ends HAProxy's connection to it
    assert "http-raw-body = true" not in lines and not [x for x in lines if x.startswith("add-header")]
    assert "http-chunked-input = true" in lines and "http-auto-chunked = true" in lines
    assert "http-timeout = 3660" in lines


def test_the_timeouts_keep_their_order_client_haproxy_router():
    keep = _seconds(DEFAULTS["haproxy_sandredu_api_keepalive_timeout"])
    router = next(int(x.split("=")[1]) for x in _render(sandredu_api_keepalive=True) if x.startswith("http-keepalive"))
    assert REDU_CLIENT_IDLE_S < keep < router, (REDU_CLIENT_IDLE_S, keep, router)
    assert re.fullmatch(r"\d+(us|ms|s|m|h|d)", DEFAULTS["haproxy_sandredu_api_keepalive_timeout"])


def test_both_api_frontends_say_their_keep_alive_timeout_and_reuse():
    svc = DEFAULTS["sandredu_services"]["sandredu-api"]["haproxy"]
    for name in ("sandredu_api", "sandredu_api_external"):
        assert "timeout http-keep-alive {{ haproxy_sandredu_api_keepalive_timeout }}" in svc[name]["frontend_http_extra"]
        assert "http-reuse safe" in svc[name]["backend_http_extra"]
