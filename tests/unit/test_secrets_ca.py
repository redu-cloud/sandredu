"""The secrets CA of a sandbox with no end (decision D20): renewed before its CA_DAYS with the same key, name and
constraints, so programs in the guest that loaded the certificate before keep trusting every leaf made after; and
given back to a restored owner process (key and certificate) so they keep trusting it across a host's maintenance."""

import datetime
import json

import pytest
from cryptography import x509

from sandredu.shim import secrets as sec
from tests.unit.test_api_flow import call, stack  # noqa: F401  (stack is a fixture)
from tests.unit.test_secrets import VALUE, _client_trusting, _handshake

HOST = "api.example.com"


def _now():
    return datetime.datetime.now(datetime.timezone.utc)


def test_a_new_ca_is_not_due_and_falls_due_with_370_days_left(tmp_path):
    a = sec.Authority([HOST], tmp_path)
    assert not a.renew_due()
    left = a.not_after() - _now()
    assert datetime.timedelta(days=sec.CA_DAYS) - left < datetime.timedelta(minutes=1)
    due_at = a.not_after() - datetime.timedelta(days=sec.CA_RENEW_LEFT_DAYS)
    assert not a.renew_due(due_at - datetime.timedelta(minutes=1))
    assert a.renew_due(due_at) and a.renew_due(a.not_after() + datetime.timedelta(days=1))
    assert sec.CA_DAYS - sec.CA_RENEW_LEFT_DAYS == 30            # every 30 days


def test_a_renewed_certificate_has_the_same_key_name_and_constraints_and_a_later_end(tmp_path):
    a = sec.Authority([HOST, "git.example.org"], tmp_path)
    before = a.pem
    old = x509.load_pem_x509_certificate(before)
    later = _now() + datetime.timedelta(days=31)
    cert, pem = a.renewed(later)
    assert a.pem == before                                    # nothing changes until use()
    a.use(cert)
    new = x509.load_pem_x509_certificate(a.pem)
    assert a.pem == pem and new.subject == old.subject and new.public_key() == old.public_key()
    assert new.serial_number != old.serial_number
    assert new.not_valid_after_utc - old.not_valid_after_utc > datetime.timedelta(days=30)
    nc = new.extensions.get_extension_for_class(x509.NameConstraints)
    assert nc.critical and sorted(n.value for n in nc.value.permitted_subtrees) == ["api.example.com",
                                                                                    "git.example.org"]
    assert new.extensions.get_extension_for_class(x509.SubjectKeyIdentifier).value == \
        old.extensions.get_extension_for_class(x509.SubjectKeyIdentifier).value


def test_a_program_that_loaded_the_old_certificate_still_trusts_leaves_made_after_the_renewal(tmp_path):
    """Running secrets uninterrupted: real TLS handshakes with a leaf made after the renewal, from a client that trusts
    only the certificate from before it (as Node keeps NODE_EXTRA_CA_CERTS from its start), and from one that trusts
    only the new one."""
    a = sec.Authority([HOST], tmp_path)
    before = a.pem
    cert, pem = a.renewed()
    a.use(cert)
    assert pem != before
    for trusted in (before, pem):
        out = _handshake(a.server_context(HOST), _client_trusting(trusted, tmp_path), HOST)
        assert out.get("alpn") == "http/1.1" and "server_error" not in out, out


def test_a_saved_ca_comes_back_as_it_was_and_a_foreign_certificate_is_refused(tmp_path):
    a = sec.Authority([HOST], tmp_path)
    b = sec.Authority([HOST], tmp_path, a.key_pem(), a.pem)
    assert b.pem == a.pem and b.key_pem() == a.key_pem()
    out = _handshake(b.server_context(HOST), _client_trusting(a.pem, tmp_path), HOST)
    assert out.get("alpn") == "http/1.1", out
    other = sec.Authority([HOST], tmp_path)
    with pytest.raises(sec.SecretError, match="not for its key and hosts"):
        sec.Authority([HOST], tmp_path, a.key_pem(), other.pem)
    with pytest.raises(sec.SecretError, match="not for its key and hosts"):
        sec.Authority([HOST, "x.example.org"], tmp_path, a.key_pem(), a.pem)
    i = sec.Interceptor([{"name": "K", "value": VALUE, "hosts": [HOST], "placeholder": "sandredu-ph-" + "c" * 32}],
                        tmp_path, ca=(a.key_pem(), a.pem))
    assert i.authority.pem == a.pem


# -- the owner process -----------------------------------------------------------------------------------------------

class _Proxy:
    """An egress proxy's stand-in: the interceptor it holds, and what a save asks of it."""
    interceptor = None

    def set_interceptor(self, i):
        self.interceptor = i

    def totals(self):
        return {"bytes_up": 0, "bytes_down": 0}

    def carry_totals(self, up, down):
        pass

    def stop(self):
        pass


def _sandbox_with_secrets(stack):  # noqa: F811
    call(stack["app"], "POST", "/v1/templates", {"name": "t", "engine": "fake", "local_path": str(stack["tdir"]),
                                                 "vcpus": 1, "memory_mb": 512, "visibility": "public"},
         roles="admin,member,reader")
    st, r = call(stack["app"], "POST", "/v1/sandboxes", {"template": "t"})
    assert st == 201, r
    stack["app"].drain()
    sid = r["sandbox"]["id"]
    shim = stack["agent"].shims.clients[sid].shim
    guest = stack["agent"].engines["fake"].guests[sid]
    guest.files["/etc/ssl/certs/ca-certificates.crt"] = b"-----BEGIN CERTIFICATE-----\nsystem\n-----END CERTIFICATE-----"
    shim.egress = _Proxy()
    shim.set_secrets([{"name": "KEY", "value": VALUE, "hosts": [HOST]}])
    return sid, shim, guest


def test_the_owner_process_renews_its_ca_into_the_guest_only_when_due_and_running(stack):  # noqa: F811
    sid, shim, guest = _sandbox_with_secrets(stack)
    auth = shim.egress.interceptor.authority
    first = auth.pem
    assert shim._renew_secrets_ca() is None                    # not due: nothing written
    assert guest.files["/etc/sandredu/secrets-ca.pem"] == first
    later = _now() + datetime.timedelta(days=31)
    shim.pause()
    assert shim._renew_secrets_ca(later) is None               # due, but the guest cannot take files while paused
    assert auth.pem == first and guest.files["/etc/sandredu/secrets-ca.pem"] == first
    shim.resume()
    rec = shim._renew_secrets_ca(later)
    assert rec is not None and rec["ca_bundles"] == ["/etc/ssl/certs/ca-certificates.crt"], rec
    assert auth.pem != first and guest.files["/etc/sandredu/secrets-ca.pem"] == auth.pem
    bundle = guest.files["/etc/ssl/certs/ca-certificates.crt"]
    assert bundle.count(b"sandredu sandbox secrets CA: begin") == 1 and auth.pem in bundle and first not in bundle
    assert x509.load_pem_x509_certificate(auth.pem).public_key() == x509.load_pem_x509_certificate(first).public_key()
    renewed = [e for e in shim.events() if e["kind"] == "secrets.ca_renewed"]
    ends = datetime.datetime.fromisoformat(renewed[0]["data"]["not_after"])
    assert len(renewed) == 1 and abs(ends - (later + datetime.timedelta(days=sec.CA_DAYS))) < datetime.timedelta(
        seconds=5)
    assert VALUE not in json.dumps(shim.events())
    assert shim._renew_secrets_ca(later) is None               # done: not due again until 30 days later


def test_a_new_ca_from_set_secrets_is_never_overwritten_by_a_renewal_that_raced_it(stack):  # noqa: F811
    sid, shim, guest = _sandbox_with_secrets(stack)
    old = shim.egress.interceptor
    shim.set_secrets([{"name": "KEY", "value": "sk-other", "hosts": [HOST]}])
    new_pem = shim.egress.interceptor.authority.pem
    assert old is not shim.egress.interceptor
    # a renewal that looked at the old interceptor before set_secrets swapped it: it finds the swap and does nothing
    real = shim._interceptor
    calls = iter([old])
    shim._interceptor = lambda: next(calls, None) or real()
    assert shim._renew_secrets_ca(_now() + datetime.timedelta(days=31)) is None
    assert guest.files["/etc/sandredu/secrets-ca.pem"] == new_pem
