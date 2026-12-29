"""`openstack sandbox ...` commands: argument parsing and the calls they make (fake client, no cloud)."""

from unittest import mock

import pytest

pytest.importorskip("osc_lib")

from sandredu.osc.v1 import sandboxes, templates  # noqa: E402


def run(cls, argv, client):
    app = mock.Mock()
    app.client_manager.sandbox = client
    cmd = cls(app, None)
    args = cmd.get_parser("openstack sandbox").parse_args(argv)
    return cmd.take_action(args)


def test_create_maps_options():
    c = mock.Mock()
    c.sandbox_create.return_value = {"id": "s1", "status": "running", "metadata": {"idle_pause_s": 30}}
    cols, row = run(sandboxes.CreateSandbox, ["--template", "node", "--vcpus", "2", "--memory", "1024",
                                              "--env", "A=1", "--metadata", "team=x", "--idle-pause", "30",
                                              "--rules", '[{"id": "r", "kind": "exec.request", "action": "deny"}]'],
                    c)
    _, kw = c.sandbox_create.call_args
    assert c.sandbox_create.call_args[0] == ("node",)
    assert kw["vcpus"] == 2 and kw["memory_mb"] == 1024 and kw["env"] == {"A": "1"}
    assert kw["metadata"] == {"team": "x", "idle_pause_s": 30,
                              "rules": [{"id": "r", "kind": "exec.request", "action": "deny"}]}
    assert dict(zip(cols, row))["id"] == "s1" and kw["host"] is None
    run(sandboxes.CreateSandbox, ["--template", "node", "--host", "compute1"], c)
    assert c.sandbox_create.call_args[1]["host"] == "compute1"


MEMBER_COLUMNS = tuple(c for c in sandboxes.SANDBOX_COLUMNS if c != "host")


def test_show_has_a_fault_details_row_only_when_the_api_gives_one():
    # the API gives fault_details to admins only (P28); a member's show keeps the rows it had
    c = mock.Mock()
    c.sandbox_get.return_value = {"id": "s1", "status": "error", "fault": "EngineError: qemu did not start"}
    cols, row = run(sandboxes.ShowSandbox, ["s1"], c)
    assert cols == MEMBER_COLUMNS
    c.sandbox_get.return_value = {"id": "s1", "status": "error", "fault": "EngineError: qemu did not start",
                                  "host": "compute1", "fault_details": "EngineError: qemu did not start\nTraceback ..."}
    cols, row = run(sandboxes.ShowSandbox, ["s1"], c)
    assert dict(zip(cols, row))["fault_details"].endswith("Traceback ..."), (cols, row)
    c.sandbox_get.return_value = {"id": "s1", "status": "running", "fault": None, "fault_details": None}
    assert run(sandboxes.ShowSandbox, ["s1"], c)[0] == MEMBER_COLUMNS


def test_show_and_list_have_a_host_only_when_the_api_gives_it():
    # the API gives host to admins only (P29): a member's show has no host row and a member's list no host column,
    # rather than an empty one that reads as a sandbox on no host
    c = mock.Mock()
    c.sandbox_get.return_value = c.sandbox_create.return_value = {"id": "s1", "status": "running"}
    for cmd, argv in ((sandboxes.ShowSandbox, ["s1"]), (sandboxes.CreateSandbox, ["--template", "node"])):
        cols, row = run(cmd, argv, c)
        assert cols == MEMBER_COLUMNS and len(row) == len(cols), (cmd, cols, row)
    c.sandbox_get.return_value = {"id": "s1", "status": "running", "host": "compute1"}
    cols, row = run(sandboxes.ShowSandbox, ["s1"], c)
    assert cols == sandboxes.SANDBOX_COLUMNS and dict(zip(cols, row))["host"] == "compute1", (cols, row)
    c.sandbox_list.return_value = [{"id": "s1", "status": "running"}, {"id": "s2", "status": "error"}]
    cols, rows = run(sandboxes.ListSandbox, [], c)
    assert "host" not in cols and [len(r) for r in rows] == [len(cols)] * 2, cols
    c.sandbox_list.return_value = [{"id": "s1", "status": "running", "host": "compute1"},
                                   {"id": "s2", "status": "error", "host": None}]
    cols, rows = run(sandboxes.ListSandbox, ["--all-projects"], c)
    assert cols == sandboxes.LIST_COLUMNS and [dict(zip(cols, r))["host"] for r in rows] == ["compute1", None]


def test_exec_returns_exit_code_and_prints(capsys):
    c = mock.Mock()
    c.sandbox_exec.return_value = {"exit_code": 3, "stdout": "out\n", "stderr": "err\n"}
    assert run(sandboxes.ExecSandbox, ["s1", "--", "sh", "-c", "exit 3"], c) == 3
    assert c.sandbox_exec.call_args[0] == ("s1", ["sh", "-c", "exit 3"])
    out = capsys.readouterr()
    assert out.out == "out\n" and out.err == "err\n"


def test_exec_single_quoted_command_is_split():
    c = mock.Mock()
    c.sandbox_exec.return_value = {"exit_code": 0, "stdout": "", "stderr": ""}
    run(sandboxes.ExecSandbox, ["s1", "node -v"], c)
    assert c.sandbox_exec.call_args[0] == ("s1", ["node", "-v"])


def test_template_create_and_host_set():
    c = mock.Mock()
    c.template_create.return_value = {"id": "t1", "name": "node"}
    run(templates.CreateTemplate, ["node", "--rootfs", "img-r", "--kernel", "img-k", "--warmup", "node -v",
                                   "--public", "--warm", "4"], c)
    kw = c.template_create.call_args[1]
    assert kw["warmup"] == [["node", "-v"]] and kw["visibility"] == "public" and kw["extra"] == {"warm": 4}
    c.host_set.return_value = {"name": "h1", "disabled": True}
    run(templates.SetHost, ["h1", "--disable"], c)
    assert c.host_set.call_args == mock.call("h1", disabled=True)


def test_event_export_writes_the_chain_and_checks_it(tmp_path, capsys):
    # issue #7: event logs stayed on the host; the export saves the whole log with its hash chain
    from sandredu.client import Client
    from sandredu.shim.eventlog import EventLog, verify

    log = EventLog(str(tmp_path / "events.jsonl"), "s1")
    for i in range(25):
        log.append("api", "exec.request", {"i": i})
    log.close()
    records = [r for r in log.read(0, 1000)]
    pages = []

    def fake_events(sandbox_id, since=0, limit=1000):
        pages.append((since, limit))
        return [r for r in records if r["seq"] > since][:limit]

    c = mock.Mock()
    c.sandbox_events_all = lambda sid: Client.sandbox_events_all(mock.Mock(sandbox_events=fake_events), sid,
                                                                 page=10)
    out = tmp_path / "export.jsonl"
    run(sandboxes.ExportSandboxEvent, ["s1", "--output", str(out)], c)
    assert pages == [(0, 10), (10, 10), (20, 10)]                   # paged through the whole log
    assert verify(str(out)) == (True, None, 25)
    assert "25 records, hash chain ok" in capsys.readouterr().err
    records[7]["data"]["i"] = 999                                     # an edited record
    with pytest.raises(SystemExit):
        run(sandboxes.ExportSandboxEvent, ["s1", "--output", str(out)], c)
    assert "BROKEN at seq 8" in capsys.readouterr().err


def test_event_export_checks_a_summary_by_its_own_chain(tmp_path, capsys):
    # the long retention (docs/admin/operator-guide.md): after its full period a log is a summary with a chain of its
    # own, whose seqs are the full log's and skip one the full log had lost; its last record says whether the full
    # log's chain held then, and a broken one fails the export as a broken chain does (review of 98eb107)
    from sandredu.client import Client
    from sandredu.shim import eventlog

    def export(records):
        def fake_events(sandbox_id, since=0, limit=1000):
            return [r for r in records if r["seq"] > since][:limit]

        c = mock.Mock()
        c.sandbox_events_all = lambda sid: Client.sandbox_events_all(mock.Mock(sandbox_events=fake_events), sid,
                                                                     page=5)
        out = tmp_path / "export.jsonl"
        run(sandboxes.ExportSandboxEvent, ["s1", "--output", str(out)], c)
        return out

    def summary(lose=None):
        p = tmp_path / "s1.events.jsonl"
        log = eventlog.EventLog(str(p), "s1")
        for i in range(12):
            log.append("api", "exec.request", {"argv": ["echo", str(i)]})
        log.close()
        lines = p.read_text().splitlines()
        if lose is not None:
            del lines[lose]
        p.write_text("\n".join(lines) + "\n")
        return list(eventlog.iter_records(str(eventlog.summarise(p))))

    out = export(summary())
    assert "13 records, hash chain ok (a summary of the full log, event mode)\n" in capsys.readouterr().err
    assert eventlog.verify(str(out)) == (True, None, 13)
    records = summary(lose=4)                                         # seq 5 lost before the summary
    assert [r["seq"] for r in records][3:6] == [4, 6, 7]
    with pytest.raises(SystemExit):
        export(records)
    assert ("12 records, hash chain ok (a summary of the full log, event mode; the full log's chain was BROKEN at "
            "seq 6 when summarised)") in capsys.readouterr().err
    out = tmp_path / "export.jsonl"
    assert eventlog.verify(str(out)) == (True, None, 12) and eventlog.summary_info(out)["first_bad_seq"] == 6


@pytest.mark.parametrize("first", [[("text", '{"type": "ready", "id": "s", "pid": null}')], []],
                         ids=["proxy before 27 Nov (ready first)", "proxy now (bytes first)"])
def test_ssh_proxy_writes_only_the_ssh_bytes_whatever_the_proxy_sends_first(monkeypatch, first):
    # `openstack sandbox ssh proxy` waited for the proxy's text "ready" and refused anything else, so it broke when
    # SSH streams stopped sending one (27 Nov 2026); now it writes binary messages only, and works with both
    import io
    import types

    from sandredu import wsclient

    class FakeWS:
        def __init__(self):
            self.messages = list(first) + [("bytes", b"SSH-2.0-sandbox\r\n"), ("bytes", b"more"),
                                           ("close", (1000, "the connection ended"))]
            self.sock = mock.Mock()
            self.closed = None
            self.sent = []

        def recv(self, timeout=None):
            kind, data = self.messages.pop(0)
            if kind == "close":
                self.closed = data
            return kind, data

        def send_bytes(self, data):
            self.sent.append(data)

        def send_close(self, *a):
            pass

    ws = FakeWS()
    monkeypatch.setattr(wsclient.WSClient, "connect", classmethod(lambda cls, *a, **kw: ws))
    out = io.BytesIO()
    monkeypatch.setattr(sandboxes, "sys", types.SimpleNamespace(stdin=types.SimpleNamespace(buffer=io.BytesIO(b"")),
                                                                stdout=types.SimpleNamespace(buffer=out)))
    client = mock.Mock()
    client.ssh_token.return_value = {"url": "wss://x/v1/sandboxes/s/ssh", "token": "t", "protocol": "sandredu.ssh.v1"}
    run(sandboxes.ProxySandboxSsh, ["s"], client)
    assert out.getvalue() == b"SSH-2.0-sandbox\r\nmore"
