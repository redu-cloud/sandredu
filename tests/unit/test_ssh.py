"""SSH into a sandbox (docs/ssh.md): its keys checked and placed through the guest agent, revoked, and SSH through the
engine: a one-time token, the websocket at sandredu-wsproxy, a stream of kind ssh to the guest's 127.0.0.1:22."""

import base64
import io
import json
import threading

import pytest

from sandredu.shim import sshkeys
from sandredu.wsclient import Refused, WSClient, pipe
from tests.unit.test_api_flow import call  # noqa: F401
from tests.unit.test_terminal import _closed, _events, _guest, _sandbox, _shim, _until, _wait, stack, term  # noqa: F401


def _key(kind="ed25519"):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec, ed25519, rsa

    k = {"ed25519": lambda: ed25519.Ed25519PrivateKey.generate(), "ecdsa": lambda: ec.generate_private_key(
        ec.SECP256R1()), "rsa": lambda: rsa.generate_private_key(public_exponent=65537, key_size=2048)}[kind]()
    return k.public_key().public_bytes(serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH).decode()


ALICE = _key() + " alice@laptop"
BOB = _key("ecdsa") + " bob@desk"


def _banner(c):
    """An SSH stream's first message: binary, the server's SSH banner (no text before it: docs/ssh.md)."""
    kind, data = c.recv(timeout=5)
    assert kind == "bytes" and data.startswith(b"SSH-2.0"), (kind, data)
    return data


def test_keys_are_plain_public_keys_and_nothing_else():
    keys = sshkeys.parse([ALICE, BOB, _key("rsa"), ALICE])
    assert [k["type"] for k in keys] == ["ssh-ed25519", "ecdsa-sha2-nistp256", "ssh-rsa"]       # repeats dropped
    assert keys[0]["comment"] == "alice@laptop" and keys[0]["fingerprint"].startswith("SHA256:")
    a = sshkeys.authorized_keys(keys).decode().splitlines()
    assert a[0] == ALICE and len(a) == 3
    blob = ALICE.split()[1]
    for bad in (f'command="rm -rf /" {ALICE}', f"from=\"10.0.0.1\" {ALICE}", f"ssh-dss {blob}",
                f"ssh-rsa {blob}",                                    # the data is an ed25519 key
                f"ssh-ed25519 not-base64!", ALICE + "\nssh-ed25519 " + blob, ALICE + "\r",
                f"ssh-ed25519 {blob} naïve", "", 5, "x" * 20000):
        with pytest.raises(sshkeys.KeyError_):
            sshkeys.parse([bad])
    with pytest.raises(sshkeys.KeyError_):
        sshkeys.parse([ALICE] * 33)
    with pytest.raises(sshkeys.KeyError_):
        sshkeys.parse("not a list")


def test_the_sshd_configuration_allows_keys_only():
    c = sshkeys.SSHD_CONFIG
    for line in ("PasswordAuthentication no", "KbdInteractiveAuthentication no", "PermitRootLogin prohibit-password",
                 "AuthorizedKeysFile /etc/sandredu/ssh/authorized_keys", "PermitUserEnvironment no",
                 "X11Forwarding no", "StrictModes yes", "AllowAgentForwarding no"):
        assert line in c.splitlines(), line


def test_keys_are_set_shown_and_revoked_through_the_api(term):
    sid = _sandbox(term)
    st, r = call(term["app"], "PUT", f"/v1/sandboxes/{sid}/ssh_keys", {"keys": [ALICE]})
    assert st == 200, r
    ssh = r["ssh"]
    assert ssh["server"] == "running" and [k["comment"] for k in ssh["keys"]] == ["alice@laptop"]
    assert ssh["host_keys"] and ssh["known_hosts"][0].startswith(f"{sid} ssh-ed25519 ") and ssh["port"] == 22
    guest = _guest(term, sid)
    assert guest.files["/etc/sandredu/ssh/authorized_keys"].decode() == ALICE + "\n"
    assert b"PasswordAuthentication no" in guest.files["/etc/sandredu/ssh/sshd_config"]
    assert guest.ssh_script_runs[-1] == ("set", "0")
    st, sb = call(term["app"], "GET", f"/v1/sandboxes/{sid}")
    assert sb["sandbox"]["ssh"]["server"] == "running" and sb["sandbox"]["ssh"]["keys"] == [ssh["keys"][0]["fingerprint"]]
    # a key removed: the open sessions end (the script's second argument), the other key stays
    st, r = call(term["app"], "PUT", f"/v1/sandboxes/{sid}/ssh_keys", {"keys": [BOB]})
    assert st == 200 and guest.ssh_script_runs[-1] == ("set", "1")
    assert guest.files["/etc/sandredu/ssh/authorized_keys"].decode() == BOB + "\n"
    st, r = call(term["app"], "PUT", f"/v1/sandboxes/{sid}/ssh_keys", {"keys": [BOB, ALICE]})
    assert guest.ssh_script_runs[-1] == ("set", "0")                    # only added: nothing ends
    assert call(term["app"], "GET", f"/v1/sandboxes/{sid}/ssh_keys")[1]["ssh"]["server"] == "running"
    assert call(term["app"], "DELETE", f"/v1/sandboxes/{sid}/ssh_keys")[0] == 204
    assert guest.ssh_script_runs[-1] == ("clear", "1") and not guest.sshd_running
    st, r = call(term["app"], "GET", f"/v1/sandboxes/{sid}/ssh_keys")
    assert r["ssh"]["server"] == "stopped" and r["ssh"]["keys"] == [] and r["ssh"]["host_keys"]    # host keys stay
    ev = [e for e in _events(term, sid) if e["kind"] == "ssh.keys"]
    assert len(ev) == 4 and ev[-1]["data"]["keys"] == [] and ev[1]["data"]["ended_sessions"] is True


def test_keys_are_scoped_checked_and_need_an_ssh_server(term):
    sid = _sandbox(term)
    assert call(term["app"], "PUT", f"/v1/sandboxes/{sid}/ssh_keys", {"keys": [ALICE]}, project="p2")[0] == 404
    assert call(term["app"], "PUT", f"/v1/sandboxes/{sid}/ssh_keys", {"keys": [ALICE]}, roles="reader")[0] == 403
    assert call(term["app"], "GET", f"/v1/sandboxes/{sid}/ssh_keys", roles="reader")[0] == 200
    st, r = call(term["app"], "PUT", f"/v1/sandboxes/{sid}/ssh_keys", {"keys": [f'command="x" {ALICE}']})
    assert st == 400 and "options" in r["errors"][0]["detail"]
    _guest(term, sid).no_sshd = True
    st, r = call(term["app"], "PUT", f"/v1/sandboxes/{sid}/ssh_keys", {"keys": [ALICE]})
    assert st == 409 and "no SSH server" in r["errors"][0]["detail"], r
    # and nothing changed in the guest (review of 792338a, R6): the staged files are gone, none moved into place
    assert not [k for k in _guest(term, sid).files if k.startswith("/etc/sandredu/ssh")]
    # PUT takes 1 to 32 keys; DELETE revokes them all (R5)
    st, r = call(term["app"], "PUT", f"/v1/sandboxes/{sid}/ssh_keys", {"keys": []})
    assert st == 400 and "DELETE" in r["errors"][0]["detail"], r


def test_ssh_through_the_engine_carries_the_connection_to_the_sandboxs_sshd(term):
    sid = _sandbox(term)
    assert call(term["app"], "PUT", f"/v1/sandboxes/{sid}/ssh_keys", {"keys": [ALICE]})[0] == 200
    st, r = call(term["app"], "POST", f"/v1/sandboxes/{sid}/ssh", {})
    assert st == 201, r
    t = r["ssh"]
    assert t["url"].endswith(f"/v1/sandboxes/{sid}/ssh") and t["protocol"] == "sandredu.ssh.v1"
    with pytest.raises(Refused) as e:                       # an SSH token does not open a terminal
        WSClient.connect(t["url"].replace("/ssh", "/terminal"), t["token"])
    assert e.value.status == 401
    st, r = call(term["app"], "POST", f"/v1/sandboxes/{sid}/ssh", {})
    t = r["ssh"]
    c = WSClient.connect(t["url"], t["token"], protocol="sandredu.ssh.v1")
    assert c.subprotocol == "sandredu.ssh.v1" and _banner(c) == b"SSH-2.0-fake\r\n"
    c.send_bytes(b"client hello")
    assert _until(c, b"client hello")
    c.send_text(json.dumps({"type": "resize", "cols": 1, "rows": 1}))   # no control messages on SSH: ignored
    c.send_bytes(b"quit")
    assert _closed(c) == (1000, "the connection ended")
    assert _guest(term, sid).connect_requests[-1]["port"] == 22
    assert _wait(lambda: any(e["kind"] == "ssh.close" for e in _events(term, sid)))
    opened = [e for e in _events(term, sid) if e["kind"] == "ssh.open"][-1]["data"]
    assert opened["port"] == 22 and opened["user_id"] == "alice"
    assert "client hello" not in json.dumps(_events(term, sid))


def test_ssh_to_a_sandbox_whose_server_is_not_running_is_refused(term):
    sid = _sandbox(term)
    st, r = call(term["app"], "POST", f"/v1/sandboxes/{sid}/ssh", {})
    c = WSClient.connect(r["ssh"]["url"], r["ssh"]["token"], protocol="sandredu.ssh.v1")
    assert _closed(c) == (4409, "the sandbox cannot take an SSH connection now")     # SSH's words, not a terminal's
    assert _wait(lambda: term["agent"]._streams_open == 0 and _shim(term, sid).streams_open() == 0)


def test_a_rule_on_ssh_open_turns_ssh_off(term):
    sid = _sandbox(term, metadata={"rules": [{"id": "no-ssh", "source": "api", "kind": "ssh.open", "action": "deny"}]})
    # the keys are refused before anything is written (review of 792338a, finding 3: they were set, and sshd ran)
    st, r = call(term["app"], "PUT", f"/v1/sandboxes/{sid}/ssh_keys", {"keys": [ALICE]})
    assert st == 403 and "no-ssh" in r["errors"][0]["detail"], r
    g = _guest(term, sid)
    assert not getattr(g, "ssh_script_runs", []) and not [k for k in g.files if k.startswith("/etc/sandredu/ssh")]
    st, r = call(term["app"], "POST", f"/v1/sandboxes/{sid}/ssh", {})
    c = WSClient.connect(r["ssh"]["url"], r["ssh"]["token"], protocol="sandredu.ssh.v1")
    assert _closed(c) == (4403, "a rule of the sandbox denied it")
    assert not getattr(_guest(term, sid), "connect_requests", [])
    assert call(term["app"], "DELETE", f"/v1/sandboxes/{sid}/ssh_keys")[0] == 204     # revoking is never refused


def test_the_proxy_command_pipe_carries_stdin_to_the_sandbox(term):
    sid = _sandbox(term)
    assert call(term["app"], "PUT", f"/v1/sandboxes/{sid}/ssh_keys", {"keys": [ALICE]})[0] == 200
    st, r = call(term["app"], "POST", f"/v1/sandboxes/{sid}/ssh", {})
    c = WSClient.connect(r["ssh"]["url"], r["ssh"]["token"], protocol="sandredu.ssh.v1")
    out = io.BytesIO()
    rc = []
    t = threading.Thread(target=lambda: rc.append(pipe(c, io.BytesIO(b"SSH-2.0-client\r\nquit"), out)))
    t.start()
    t.join(10)
    assert rc and b"SSH-2.0-fake" in out.getvalue()
    # the fake guest's own thread records what it reads, possibly after the client's pipe ended (failed once in a full
    # run, 27 Nov 2026: b"" when asserted at once)
    assert _wait(lambda: _guest(term, sid).ssh_received.startswith(b"SSH-2.0-client"))


# -- the security review of 792338a (docs/ssh.md, "Security review") ------------------------------------------------

def _hostile_script(g, out: bytes):
    """The guest answers the SSH keys script with `out` (a guest controls every byte of its output)."""
    orig = g.handle

    def handle(req):
        if req.get("op") == "exec" and "sandredu-ssh" in (req.get("argv") or []):
            orig(req)                                           # the fake moves the staged files as the script does
            return {"id": req["id"], "type": "exit", "ok": True, "exit_code": 0, "duration_us": 1,
                    "stdout_b64": base64.b64encode(out).decode(), "stderr_b64": ""}
        return orig(req)

    g.handle = handle


def _public_of(pem: bytes) -> str:
    from cryptography.hazmat.primitives import serialization

    priv = serialization.load_ssh_private_key(pem, password=None)
    return priv.public_key().public_bytes(serialization.Encoding.OpenSSH,
                                          serialization.PublicFormat.OpenSSH).decode()


def test_f1_host_keys_are_made_by_the_owner_process_and_never_read_from_the_guest(term):
    sid = _sandbox(term)
    g = _guest(term, sid)
    other = _key()
    _hostile_script(g, (f"hostkey {other}\n" * 5000 + "sandredu-ssh: ok\n").encode())
    written = []
    inner = g.handle

    def handle(req):
        if req.get("op") == "write_file":
            written.append(req["path"])
        return inner(req)

    g.handle = handle
    st, r = call(term["app"], "PUT", f"/v1/sandboxes/{sid}/ssh_keys", {"keys": [ALICE]})
    assert st == 200, r
    # the private keys reach the guest only on the script's stdin, never through a file write, which makes a file
    # before it sets its mode (check of 85a4663)
    assert written and not [w for w in written if "ssh_host" in w]
    assert b"BEGIN OPENSSH PRIVATE KEY" in base64.b64decode(g.ssh_stdin[-1])
    host = r["ssh"]["host_keys"]
    assert [h["type"] for h in host] == ["ssh-ed25519", "ecdsa-sha2-nistp256"]
    assert other not in json.dumps(r) and len(r["ssh"]["known_hosts"]) == 2
    # the private keys sshd reads are the ones whose public keys the API shows
    for h, f in zip(host, ("ssh_host_ed25519_key", "ssh_host_ecdsa_key")):
        pem = g.files[f"/etc/sandredu/ssh/{f}"]
        assert pem.startswith(b"-----BEGIN OPENSSH PRIVATE KEY-----") and _public_of(pem) == h["key"]
    assert pem.decode() not in json.dumps(_events(term, sid))           # never in the event log
    # the same host keys at the next change and after a revocation; another sandbox has its own
    assert call(term["app"], "PUT", f"/v1/sandboxes/{sid}/ssh_keys", {"keys": [BOB]})[1]["ssh"]["host_keys"] == host
    assert call(term["app"], "DELETE", f"/v1/sandboxes/{sid}/ssh_keys")[0] == 204
    assert not [k for k in g.files if k.startswith("/etc/sandredu/ssh/ssh_host")]       # clear removes them
    assert call(term["app"], "PUT", f"/v1/sandboxes/{sid}/ssh_keys", {"keys": [ALICE]})[1]["ssh"]["host_keys"] == host
    sid2 = _sandbox(term)
    host2 = call(term["app"], "PUT", f"/v1/sandboxes/{sid2}/ssh_keys", {"keys": [ALICE]})[1]["ssh"]["host_keys"]
    assert not {h["key"] for h in host} & {h["key"] for h in host2}


def test_f2_a_fork_does_not_run_its_parents_ssh_and_gets_its_own_host_keys(term):
    sid = _sandbox(term)
    parent = call(term["app"], "PUT", f"/v1/sandboxes/{sid}/ssh_keys", {"keys": [ALICE, BOB]})[1]["ssh"]
    assert _guest(term, sid).sshd_running
    st, r = call(term["app"], "POST", f"/v1/sandboxes/{sid}/action", {"action": "fork"})
    assert st == 201, r
    child = r["sandbox"]["id"]
    cg = _guest(term, child)
    # the snapshot carried the parent's running sshd, keys and host keys: the child's claim reset them
    assert cg.ssh_script_runs == [("clear", "1")] and not cg.sshd_running
    assert not [k for k in cg.files if k.startswith("/etc/sandredu/ssh")]
    assert r["sandbox"]["ssh"] == {"server": "stopped", "keys": [], "host_keys": []}          # and so says its view
    assert any(e["kind"] == "ssh.reset" for e in _events(term, child))
    st, t = call(term["app"], "POST", f"/v1/sandboxes/{child}/ssh", {})
    c = WSClient.connect(t["ssh"]["url"], t["ssh"]["token"], protocol="sandredu.ssh.v1")
    assert _closed(c)[0] == 4409                            # nothing listens on its port 22
    mine = call(term["app"], "PUT", f"/v1/sandboxes/{child}/ssh_keys", {"keys": [BOB]})[1]["ssh"]
    assert not {h["key"] for h in mine["host_keys"]} & {h["key"] for h in parent["host_keys"]}
    assert _guest(term, sid).sshd_running                   # the parent goes on as it was


def test_f2_sessions_end_when_the_guests_keys_file_held_a_removed_key(term):
    sid = _sandbox(term)
    assert call(term["app"], "PUT", f"/v1/sandboxes/{sid}/ssh_keys", {"keys": [ALICE, BOB]})[0] == 200
    _shim(term, sid)._ssh_fps = set()           # an owner process that does not know the keys set before
    assert call(term["app"], "PUT", f"/v1/sandboxes/{sid}/ssh_keys", {"keys": [BOB]})[0] == 200
    g = _guest(term, sid)
    assert g.ssh_script_runs[-1] == ("set", "0") and g.ssh_ended == 1   # the guest's file decided it
    assert [e for e in _events(term, sid) if e["kind"] == "ssh.keys"][-1]["data"]["ended_sessions"] is True


def test_f3_rules_that_deny_commands_deny_ssh_unless_a_rule_on_ssh_decides(term):
    deny_exec = {"id": "no-exec", "source": "api", "kind": "exec.request", "action": "deny"}
    sid = _sandbox(term, metadata={"rules": [deny_exec]})
    st, r = call(term["app"], "PUT", f"/v1/sandboxes/{sid}/ssh_keys", {"keys": [ALICE]})
    assert st == 403 and "no-exec" in r["errors"][0]["detail"], r
    assert not getattr(_guest(term, sid), "ssh_script_runs", [])
    ev = _events(term, sid)
    assert [e["kind"] for e in ev if e["kind"] in ("ssh.open", "rule.deny")][-2:] == ["ssh.open", "rule.deny"]
    # a rule that allows SSH by name decides it
    allow = {"id": "ssh-ok", "source": "api", "kind": "ssh.open", "action": "allow"}
    sid = _sandbox(term, metadata={"rules": [allow, deny_exec]})
    assert call(term["app"], "PUT", f"/v1/sandboxes/{sid}/ssh_keys", {"keys": [ALICE]})[0] == 200
    # a rule matching a command that is not a shell leaves SSH alone
    sid = _sandbox(term, metadata={"rules": [{"id": "no-curl", "source": "api", "kind": "exec.request",
                                              "match": {"cmdline": "^curl "}, "action": "deny"}]})
    assert call(term["app"], "PUT", f"/v1/sandboxes/{sid}/ssh_keys", {"keys": [ALICE]})[0] == 200
    # pause: the keys are set, then the sandbox pauses
    sid = _sandbox(term, metadata={"rules": [{"id": "hold", "source": "api", "kind": "ssh.open", "action": "pause"}]})
    assert call(term["app"], "PUT", f"/v1/sandboxes/{sid}/ssh_keys", {"keys": [ALICE]})[0] == 200
    assert _guest(term, sid).sshd_running and _shim(term, sid).state == "paused"


def test_f4_a_revoked_key_ends_the_engines_ssh_streams_whatever_the_guest_does(term):
    sid = _sandbox(term)
    assert call(term["app"], "PUT", f"/v1/sandboxes/{sid}/ssh_keys", {"keys": [ALICE, BOB]})[0] == 200
    st, t = call(term["app"], "POST", f"/v1/sandboxes/{sid}/ssh", {})
    c = WSClient.connect(t["ssh"]["url"], t["ssh"]["token"], protocol="sandredu.ssh.v1")
    assert _banner(c)
    st, t2 = call(term["app"], "POST", f"/v1/sandboxes/{sid}/terminal", {})
    tc = WSClient.connect(t2["terminal"]["url"], t2["terminal"]["token"])
    assert tc.recv(timeout=5)[0] == "text"
    # a guest that ends nothing (its script says ok, no "ended")
    _hostile_script(_guest(term, sid), b"sandredu-ssh: ok\n")
    assert call(term["app"], "PUT", f"/v1/sandboxes/{sid}/ssh_keys", {"keys": [BOB]})[0] == 200
    assert _closed(c)[0] in (1000, 4410)
    assert _wait(lambda: _shim(term, sid).streams_open() == 1)          # the terminal stays
    ev = [e for e in _events(term, sid) if e["kind"] == "ssh.keys"][-1]["data"]
    assert ev["ended_sessions"] is True and ev["streams_ended"] == 1
    tc.close()


def test_f5_a_suspended_sandbox_wakes_for_its_keys(term, monkeypatch):
    import time as _t

    from sandredu.api.app import API

    monkeypatch.setattr(API, "WAKE_WAIT_S", 3.0)
    sid = _sandbox(term)
    assert call(term["app"], "POST", f"/v1/sandboxes/{sid}/action", {"action": "suspend"})[0] == 200
    t0 = _t.monotonic()
    st, r = call(term["app"], "PUT", f"/v1/sandboxes/{sid}/ssh_keys", {"keys": [ALICE]})
    assert st == 200 and r["ssh"]["server"] == "running", r
    assert _t.monotonic() - t0 < 2.5                        # not after the wake's wait for this request's own take
    assert call(term["app"], "GET", f"/v1/sandboxes/{sid}")[1]["sandbox"]["status"] == "running"
    assert call(term["app"], "POST", f"/v1/sandboxes/{sid}/action", {"action": "suspend"})[0] == 200
    assert call(term["app"], "DELETE", f"/v1/sandboxes/{sid}/ssh_keys")[0] == 204   # a revocation wakes it too


def test_f4_a_set_that_fails_after_removing_a_key_still_ends_the_engines_ssh_streams(term):
    """Check of 85a4663, T1: the script moved the new keys file in, then sshd could not start (exit 4): the PUT
    answered 502 before the owner process ended the engine's SSH streams, and the removed key's stream went on."""
    sid = _sandbox(term)
    assert call(term["app"], "PUT", f"/v1/sandboxes/{sid}/ssh_keys", {"keys": [ALICE, BOB]})[0] == 200
    st, t = call(term["app"], "POST", f"/v1/sandboxes/{sid}/ssh", {})
    c = WSClient.connect(t["ssh"]["url"], t["ssh"]["token"], protocol="sandredu.ssh.v1")
    assert _banner(c)
    g = _guest(term, sid)
    orig = g.handle

    def handle(req):
        if req.get("op") == "exec" and "sandredu-ssh" in (req.get("argv") or []):
            return {"id": req["id"], "type": "exit", "ok": True, "exit_code": 4, "duration_us": 1,
                    "stdout_b64": base64.b64encode(b"sandredu-ssh: sshd-failed\n").decode(), "stderr_b64": ""}
        return orig(req)

    g.handle = handle
    assert call(term["app"], "PUT", f"/v1/sandboxes/{sid}/ssh_keys", {"keys": [BOB]})[0] == 502      # ALICE removed
    assert _closed(c)[0] in (1000, 4410)
    assert _wait(lambda: _shim(term, sid).streams_open() == 0)


def test_f5_a_row_that_lags_behind_its_suspended_owner_process_still_wakes_it(term):
    """Check of 85a4663, T2: a suspend whose API worker stopped before it wrote the row leaves the row running and the
    owner process suspended; the keys answered 409 suspended twice and nothing woke it."""
    from sandredu.common import context
    from sandredu.db import api as db

    sid = _sandbox(term)
    assert call(term["app"], "POST", f"/v1/sandboxes/{sid}/action", {"action": "suspend"})[0] == 200
    db.sandbox_update(context.get_admin_context(), sid, {"status": "running"})
    st, r = call(term["app"], "PUT", f"/v1/sandboxes/{sid}/ssh_keys", {"keys": [ALICE]})
    assert st == 200 and r["ssh"]["server"] == "running", r
    assert _shim(term, sid).state == "running"
    assert call(term["app"], "POST", f"/v1/sandboxes/{sid}/action", {"action": "suspend"})[0] == 200
    db.sandbox_update(context.get_admin_context(), sid, {"status": "running"})
    assert call(term["app"], "DELETE", f"/v1/sandboxes/{sid}/ssh_keys")[0] == 204
    assert _shim(term, sid).state == "running"


def test_f6_the_cli_refuses_a_private_key_file_and_sends_nothing(tmp_path):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ed25519
    from osc_lib import exceptions

    from sandredu.osc.v1.sandboxes import public_key_lines

    priv = ed25519.Ed25519PrivateKey.generate().private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.OpenSSH, serialization.NoEncryption())
    (tmp_path / "id_ed25519").write_bytes(priv)
    (tmp_path / "id_ed25519.pub").write_text("# mine\n" + ALICE + "\n\n")
    (tmp_path / "junk").write_text("not a key\n")
    with pytest.raises(exceptions.CommandError) as e:
        public_key_lines([str(tmp_path / "id_ed25519")])
    assert "private key" in str(e.value) and priv.decode().splitlines()[1] not in str(e.value)
    with pytest.raises(exceptions.CommandError):
        public_key_lines([str(tmp_path / "junk")])
    assert public_key_lines([str(tmp_path / "id_ed25519.pub")]) == [ALICE]


def test_f8_known_hosts_lines_name_the_public_address_too(term):
    from sandredu.api.app import _ssh_view

    ssh = {"host_keys": [{"type": "ssh-ed25519", "fingerprint": "SHA256:x", "key": "ssh-ed25519 AAAA"}]}
    assert _ssh_view({"id": "s1", "decision": {"ssh": ssh}})["known_hosts"] == ["s1 ssh-ed25519 AAAA"]
    assert _ssh_view({"id": "s1", "floating_ip_address": "203.0.113.7", "decision": {"ssh": ssh}})["known_hosts"] == \
        ["s1,203.0.113.7 ssh-ed25519 AAAA"]


def _script_root(tmp_path):
    """sshkeys.SCRIPT with its absolute paths moved under tmp_path, and a fake sshd: a master whose /proc/<pid>/exe
    is named sshd (a copy of sh), with one session child, as OpenSSH's listener has one child per connection."""
    import shutil

    root = tmp_path / "root"
    for d in ("etc/sandredu/ssh", "run", "usr/sbin", "fakebin", "master"):
        (root / d).mkdir(parents=True, exist_ok=True)
    s = sshkeys.SCRIPT
    for a in ("/etc/sandredu/ssh", "/run/sandredu-sshd.pid", "/run/sshd", "/etc/shadow", "/usr/sbin/sshd"):
        assert a in s, a
        s = s.replace(a, str(root) + a)
    shutil.copy("/bin/sh", root / "master" / "sshd")
    pidf = root / "run" / "sandredu-sshd.pid"
    launcher = root / "fakebin" / "sshd"
    launcher.write_text(f"""#!/bin/sh
rm -f "{pidf}.session"
"{root}/master/sshd" -c 'trap "" HUP; echo $$ > "$1"; sleep 300 & echo $! > "$1.session"; while :; do sleep 1; done' \\
  sshd "{pidf}" \\
  </dev/null >/dev/null 2>&1 &
i=0; while [ ! -s "{pidf}.session" ] && [ $i -lt 100 ]; do sleep 0.05; i=$((i+1)); done
""")
    launcher.chmod(0o755)
    return root, s, pidf


def _run_script(script, mode, end, path, stdin=b""):
    import subprocess

    p = subprocess.run(["/bin/sh", "-c", script, "sandredu-ssh", mode, end], env={"PATH": path, "LANG": "C.UTF-8"},
                       input=stdin, capture_output=True, timeout=30, check=False)
    return p.returncode, p.stdout.decode().splitlines()


def _alive(pid: int) -> bool:
    try:
        with open(f"/proc/{pid}/status") as f:
            return "\nState:\tZ" not in f.read()
    except (FileNotFoundError, ProcessLookupError):   # gone, also between the open and the read (ESRCH)
        return False


def test_the_guest_script_stages_ends_sessions_by_the_keys_file_and_signals_only_an_sshd(tmp_path):
    import os
    import shutil
    import subprocess

    root, script, pidf = _script_root(tmp_path)
    d, n = root / "etc/sandredu/ssh", root / "etc/sandredu/ssh/new"
    fake_path = f"{root}/fakebin:/usr/bin:/bin"
    procs = []
    try:
        # no sshd: nothing moved into place, the staged files removed
        if shutil.which("sshd", path="/usr/bin:/bin") is None:
            n.mkdir()
            (n / "authorized_keys").write_text(ALICE + "\n")
            assert _run_script(script, "set", "0", "/usr/bin:/bin") == (3, ["sandredu-ssh: no-sshd"])
            assert sorted(os.listdir(d)) == []
        # the first set: the staged files moved into place, the host keys from stdin written 0600, sshd started
        n.mkdir()
        (n / "authorized_keys").write_text(ALICE + "\n" + BOB + "\n")
        (n / "sshd_config").write_text(sshkeys.SSHD_CONFIG)
        keys = sshkeys.new_host_keys()
        stdin = b"".join(b"sandredu-hostkey " + h["file"].encode() + b"\n" + h["private"] for h in keys)
        assert _run_script(script, "set", "0", fake_path, stdin) == (0, ["sandredu-ssh: ok"])
        assert sorted(os.listdir(d)) == ["authorized_keys", "ssh_host_ecdsa_key", "ssh_host_ed25519_key",
                                         "sshd_config"]
        for h in keys:
            assert (d / h["file"]).read_bytes() == h["private"] and (d / h["file"]).stat().st_mode & 0o777 == 0o600
        master, session = int(pidf.read_text()), int((root / "run/sandredu-sshd.pid.session").read_text())
        procs += [master, session]
        assert _alive(master) and _alive(session)
        # the same keys again: nothing ends (sshd re-reads its files: HUP, which the fake ignores)
        n.mkdir()
        (n / "authorized_keys").write_text(ALICE + "\n" + BOB + "\n")
        assert _run_script(script, "set", "0", fake_path) == (0, ["sandredu-ssh: ok"]) and _alive(session)
        # ALICE removed, the owner process not knowing it ($2 = 0): the keys file in place decides
        n.mkdir()
        (n / "authorized_keys").write_text(BOB + "\n")
        assert _run_script(script, "set", "0", fake_path) == (0, ["sandredu-ssh: ended", "sandredu-ssh: ok"])
        assert _wait(lambda: not _alive(session)) and _alive(master)
        assert (d / "authorized_keys").read_text() == BOB + "\n"
        # without readlink in the template, the pid file's process is known by its name (/proc/<pid>/comm)
        nolink = root / "nolink"
        nolink.mkdir()
        (nolink / "readlink").write_text("#!/bin/sh\nexit 127\n")
        (nolink / "readlink").chmod(0o755)
        n.mkdir()
        (n / "authorized_keys").write_text(BOB + "\n")
        assert _run_script(script, "set", "1", f"{nolink}:{fake_path}") == (0, ["sandredu-ssh: ended",
                                                                                 "sandredu-ssh: ok"])
        assert _alive(master)                   # the same master, told to read its files again, not a second one
        # a pid file naming a process that is not an sshd: never signalled
        other = subprocess.Popen(["sleep", "300"])
        procs.append(other.pid)
        pidf.write_text(str(other.pid))
        assert _run_script(script, "clear", "1", fake_path) == (0, ["sandredu-ssh: stopped"])
        assert _alive(other.pid) and not os.listdir(d)
        # clear with its own sshd: the master and its sessions end
        os.kill(master, 15)                     # the master the pid file no longer named
        n.mkdir()
        (n / "authorized_keys").write_text(ALICE + "\n")
        assert _run_script(script, "set", "1", fake_path)[0] == 0
        master, session = int(pidf.read_text()), int((root / "run/sandredu-sshd.pid.session").read_text())
        procs += [master, session]
        assert _run_script(script, "clear", "1", fake_path) == (0, ["sandredu-ssh: ended", "sandredu-ssh: stopped"])
        assert _wait(lambda: not _alive(master) and not _alive(session)) and not os.listdir(d)
        other.kill()
        other.wait()
    finally:
        # every fake master this test started (its exe is the copy under tmp_path) and their children, whatever step
        # failed, and the processes it started itself
        master_exe = str(root / "master" / "sshd")
        masters = []
        for entry in [e for e in os.listdir("/proc") if e.isdigit()]:
            try:
                if os.readlink(f"/proc/{entry}/exe") == master_exe:
                    masters.append(entry)
            except OSError:
                pass
        for entry in [e for e in os.listdir("/proc") if e.isdigit()]:
            try:
                with open(f"/proc/{entry}/status") as f:
                    status = f.read()
            except OSError:
                continue
            if any(f"\nPPid:\t{m}\n" in status for m in masters):
                procs.append(int(entry))
        procs += [int(m) for m in masters]
        for pid in procs:
            try:
                os.kill(pid, 9)
            except (ProcessLookupError, PermissionError):
                pass



def test_a_revoke_ends_the_command_a_session_runs_in_a_session_of_its_own(tmp_path):
    """OpenSSH runs a session's command in a session of its own: measured with OpenSSH 9.6 in a microVM (RUNLOG
    2026-11-27), a revoke that ended only the master's children left `ssh host 'sleep 300'`'s sleep running, with init
    as its parent. The script now ends the whole tree under the master and every process in those sessions; a process
    outside them is never signalled."""
    import os
    import subprocess

    root, script, pidf = _script_root(tmp_path)
    cmdf = root / "run" / "command.pid"
    launcher = root / "fakebin" / "sshd"
    # the master's child stands for a connection's sshd; its child, in a session of its own, for the session's command
    launcher.write_text(f"""#!/bin/sh
rm -f "{pidf}.session" "{cmdf}"
"{root}/master/sshd" -c 'trap "" HUP; echo $$ > "$1"; ( setsid sh -c "echo \\$\\$ > $2; exec sleep 301" & wait ) &
echo $! > "$1.session"; while :; do sleep 1; done' sshd "{pidf}" "{cmdf}" </dev/null >/dev/null 2>&1 &
i=0; while [ ! -s "{cmdf}" ] && [ $i -lt 100 ]; do sleep 0.05; i=$((i+1)); done
""")
    d, n = root / "etc/sandredu/ssh", root / "etc/sandredu/ssh/new"
    fake_path = f"{root}/fakebin:/usr/bin:/bin"
    procs = []
    bystander = subprocess.Popen(["sleep", "303"], start_new_session=True)
    try:
        n.mkdir()
        (n / "authorized_keys").write_text(ALICE + "\n")
        (n / "sshd_config").write_text(sshkeys.SSHD_CONFIG)
        assert _run_script(script, "set", "0", fake_path)[0] == 0
        master, session, command = (int(pidf.read_text()), int((root / "run/sandredu-sshd.pid.session").read_text()),
                                    int(cmdf.read_text()))
        procs += [master, session, command]
        assert _alive(master) and _alive(session) and _alive(command)
        assert os.getsid(command) == command != os.getsid(master)          # the command leads a session of its own
        # a key removed: every session's processes end, the command too; the master goes on
        n.mkdir()
        (n / "authorized_keys").write_text(BOB + "\n")
        assert _run_script(script, "set", "0", fake_path) == (0, ["sandredu-ssh: ended", "sandredu-ssh: ok"])
        assert _wait(lambda: not _alive(session) and not _alive(command)) and _alive(master)
        assert _alive(bystander.pid)
        # clear: the master too
        assert _run_script(script, "clear", "1", fake_path) == (0, ["sandredu-ssh: ended", "sandredu-ssh: stopped"])
        assert _wait(lambda: not _alive(master)) and _alive(bystander.pid) and not os.listdir(d)
    finally:
        for pid in procs:
            try:
                os.kill(pid, 9)
            except (ProcessLookupError, PermissionError):
                pass
        bystander.kill()
        bystander.wait()


def test_a_revoke_ends_a_session_that_keeps_starting_processes(tmp_path):
    """Review of 27 Nov, finding 1: the sweep scanned /proc again until nothing new appeared, which never happened while
    a session kept starting processes; the guest agent's deadline killed the script and the revoke failed open. Now
    each pass works on one reading of every process and stops each one it finds (SIGSTOP), so it ends."""
    import os
    import subprocess
    import time

    root, script, pidf = _script_root(tmp_path)
    cmdf = root / "run" / "command.pid"
    launcher = root / "fakebin" / "sshd"
    launcher.write_text(f"""#!/bin/sh
rm -f "{pidf}.session" "{cmdf}"
"{root}/master/sshd" -c 'trap "" HUP; echo $$ > "$1"; ( setsid sh -c "echo \\$\\$ > $2; while :; do sleep 5 & sleep 0.01; done" & wait ) &
echo $! > "$1.session"; while :; do sleep 1; done' sshd "{pidf}" "{cmdf}" </dev/null >/dev/null 2>&1 &
i=0; while [ ! -s "{cmdf}" ] && [ $i -lt 100 ]; do sleep 0.05; i=$((i+1)); done
""")
    d, n = root / "etc/sandredu/ssh", root / "etc/sandredu/ssh/new"
    fake_path = f"{root}/fakebin:/usr/bin:/bin"
    procs, command = [], None
    bystander = subprocess.Popen(["sleep", "305"], start_new_session=True)
    try:
        n.mkdir()
        (n / "authorized_keys").write_text(ALICE + "\n" + BOB + "\n")
        (n / "sshd_config").write_text(sshkeys.SSHD_CONFIG)
        assert _run_script(script, "set", "0", fake_path)[0] == 0
        master, session, command = (int(pidf.read_text()), int((root / "run/sandredu-sshd.pid.session").read_text()),
                                    int(cmdf.read_text()))
        procs += [master, session, command]
        time.sleep(0.5)                                        # the command has started a few dozen processes
        n.mkdir()
        (n / "authorized_keys").write_text(BOB + "\n")
        t0 = time.monotonic()
        assert _run_script(script, "set", "0", fake_path) == (0, ["sandredu-ssh: ended", "sandredu-ssh: ok"])
        assert time.monotonic() - t0 < 10
        assert _wait(lambda: not _alive(session) and not _alive(command)) and _alive(master)
        left = [p for p in os.listdir("/proc") if p.isdigit() and _alive(int(p)) and _sid(int(p)) == command]
        assert left == [] and _alive(bystander.pid)
        # DELETE: the keys file goes before anything else, then the master and what is under it
        assert _run_script(script, "clear", "1", fake_path) == (0, ["sandredu-ssh: ended", "sandredu-ssh: stopped"])
        assert _wait(lambda: not _alive(master)) and not os.listdir(d) and _alive(bystander.pid)
    finally:
        if command:
            try:
                os.killpg(command, 9)
            except (ProcessLookupError, PermissionError):
                pass
        for pid in procs:
            try:
                os.kill(pid, 9)
            except (ProcessLookupError, PermissionError):
                pass
        bystander.kill()
        bystander.wait()


def _sid(pid: int):
    import os

    try:
        return os.getsid(pid)
    except (ProcessLookupError, PermissionError):
        return None


def _fake_proc_sweep(tmp_path, procs: dict, master: int, whole: str) -> list[str]:
    """end_sessions run over a fake /proc (stat files written here, any name a process could set) with `kill` a
    function that only records what it was asked: which pids the sweep would stop and kill. No process is signalled."""
    import subprocess

    s = sshkeys.SCRIPT
    fns = s[s.index("stat_of() {"):s.index('if [ "$1" = clear ]; then')]
    fake = tmp_path / "proc"
    for pid, (comm, ppid, sid, start) in procs.items():
        (fake / str(pid)).mkdir(parents=True)
        (fake / str(pid) / "stat").write_bytes(
            f"{pid} ({comm}) S {ppid} {pid} {sid} 0 -1 4194304 0 0 0 0 0 0 0 0 20 0 1 0 {start} 1000 100\n".encode())
    fns = fns.replace("/proc/", f"{fake}/")
    log = tmp_path / "signals"
    body = (f'mkdir -p "{fake}/$$"; printf "%s (sh) S 1 %s 999 0 -1 0 0 0 0 0 0 0 0 0 20 0 1 0 5 1 1\\n" "$$" "$$" '
            f'> "{fake}/$$/stat"\nkill() {{ echo "$*" >> "{log}"; }}\n{fns}\nend_sessions {master} {whole}\n')
    out = subprocess.run(["/bin/sh", "-c", body], capture_output=True, timeout=30, check=False)
    assert out.returncode == 0 and out.stdout.decode().splitlines() == ["sandredu-ssh: ended"], out
    return log.read_text().splitlines() if log.exists() else []


def test_the_sweep_finds_sessions_and_a_process_name_cannot_steer_it(tmp_path):
    """Review of 27 Nov, finding 3: a stat file was read line by line, so a process named ") 1 <master> 1 <session>"
    and a newline (any process may set its own name, 15 bytes) passed for the master's child in that session, and the
    session was swept. Now each file is read whole and cut after its last ") "."""
    procs = {
        1: ("init", 0, 1, 1),
        100: ("sshd", 1, 100, 10),                       # the master, its own session
        101: ("sshd-session", 100, 100, 11),             # a connection's sshd
        102: ("sh", 101, 102, 12),                       # its command, in a session of its own
        103: ("sleep", 1, 102, 13),                      # left in that session, init its parent now
        104: ("sleep", 103, 104, 14),                    # a child of that, which started a session of its own
        105: (") 1 100 1 60\n", 1, 50, 15),               # a process outside SSH naming itself as the master's child
        106: ("bash", 1, 60, 16),                         # a terminal's shell (session 60): never SSH's
        107: ("x) S 100 107 60", 1, 60, 17),               # a name with ") " and fields in it
    }
    signals = _fake_proc_sweep(tmp_path, procs, 100, "0")
    stopped = {int(x.split()[1]) for x in signals if x.startswith("-STOP")}
    killed = {int(x.split()[1]) for x in signals if x.startswith("-KILL")}
    assert stopped == killed == {101, 102, 103, 104}
    # with the master (DELETE): the master too, stopped first
    signals = _fake_proc_sweep(tmp_path / "whole", procs, 100, "1")
    assert signals[0] == "-STOP 100" and signals[-1] == "-KILL 100"
    assert {int(x.split()[1]) for x in signals if x.startswith("-KILL")} == {100, 101, 102, 103, 104}


def test_delete_removes_the_keys_file_before_it_ends_anything():
    # if ending the sessions failed or took past the guest agent's deadline, no login with any key works already
    s = sshkeys.SCRIPT
    clear = s[s.index('if [ "$1" = clear ]; then'):s.index('echo "sandredu-ssh: stopped"')]
    assert clear.index('rm -f "$D/authorized_keys"') < clear.index('end_sessions "$P" 1')


def test_an_ssh_stream_carries_the_connections_bytes_and_nothing_else(term):
    """Measured on a live cloud (27 Nov 2026, websocat 1.13.0 as redu hands it out: `websocat --binary --protocol
    sandredu.ssh.v1 ...` as ssh's ProxyCommand): the proxy's text "ready" message went to ssh as if it were the
    server's banner, and ssh failed "banner exchange: Connection to UNKNOWN port 65535: invalid format". An SSH stream
    has no message but the connection's bytes, from the first one to the close."""
    sid = _sandbox(term)
    assert call(term["app"], "PUT", f"/v1/sandboxes/{sid}/ssh_keys", {"keys": [ALICE]})[0] == 200
    st, r = call(term["app"], "POST", f"/v1/sandboxes/{sid}/ssh", {})
    c = WSClient.connect(r["ssh"]["url"], r["ssh"]["token"], protocol="sandredu.ssh.v1")
    got = [c.recv(timeout=5)]
    assert got[0][0] == "bytes" and got[0][1].startswith(b"SSH-2.0"), got
    c.send_text('{"type": "resize", "cols": 80, "rows": 24}')     # ignored on SSH: never sent to the guest
    c.send_bytes(b"client hello")
    c.send_bytes(b"quit")                                         # the fake guest's connection ends
    while got[-1][0] != "close":
        got.append(c.recv(timeout=5))
    assert [k for k, _ in got if k == "text"] == [], got
    assert got[-1] == ("close", (1000, "the connection ended")), got[-1]
    assert b"".join(d for k, d in got if k == "bytes").endswith(b"client hello")      # echoed, then the end
    assert b"resize" not in _guest(term, sid).ssh_received
