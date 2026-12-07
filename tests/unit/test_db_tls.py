"""db/tls.py: PyMySQL's preferred-mode TLS context is built once per process, and nothing else changes (2 Dec 2026)."""

import ssl
import time

import pymysql.connections as pc

from sandredu.db import tls


def test_the_default_context_is_built_once_and_verifies_nothing():
    assert tls.reuse_default_context() is True
    a = pc.Connection._create_ssl_ctx(None, {})
    b = pc.Connection._create_ssl_ctx(None, {})
    assert a is b
    # what pymysql 2.2.8 builds for an empty dict: no CA given, so no verification and no hostname check
    assert a.verify_mode == ssl.CERT_NONE and a.check_hostname is False


def test_a_kept_context_costs_nothing_to_hand_out():
    tls.reuse_default_context()
    pc.Connection._create_ssl_ctx(None, {})
    t0 = time.perf_counter()
    for _ in range(100):
        pc.Connection._create_ssl_ctx(None, {})
    assert (time.perf_counter() - t0) * 1000 < 50     # 100 hand-outs; one build loads the CA bundle (about 40 ms)


def test_explicit_options_still_build_their_own_context():
    tls.reuse_default_context()
    a = pc.Connection._create_ssl_ctx(None, {"verify_mode": False})
    b = pc.Connection._create_ssl_ctx(None, {"verify_mode": False})
    assert a is not b


def test_a_context_passed_in_is_used_as_is():
    tls.reuse_default_context()
    ctx = ssl.create_default_context()
    assert pc.Connection._create_ssl_ctx(None, ctx) is ctx


def test_installing_twice_keeps_one_wrapper():
    tls.reuse_default_context()
    f = pc.Connection._create_ssl_ctx
    tls.reuse_default_context()
    assert pc.Connection._create_ssl_ctx is f


def test_the_db_module_installs_it():
    from sandredu.db import api  # noqa: F401  (importing it installs the cache)
    assert getattr(pc.Connection._create_ssl_ctx, "_sandredu_reused", False) is True
