import threading

import pytest

from sandredu.common import context, exception
from sandredu.conf import CONF
from sandredu.db import api as db
from sandredu.seam import base
from sandredu.seam.default import DefaultSeam


def _tpl(**kw):
    v = {"name": "py", "project_id": "p1", "engine": "firecracker", "local_path": "/x", "vcpus": 2, "memory_mb": 1024,
         "disk_gb": 4, "status": "active"}
    v.update(kw)
    return db.template_create(context.get_admin_context(), v)


def test_seam_size_prefers_request_then_template_then_config():
    s = DefaultSeam()
    t = {"vcpus": 2, "memory_mb": 1024, "disk_gb": 4, "engine": "firecracker"}
    view = base.CloudView(hosts=[], templates=[t], warm={})
    assert s.size(base.SandboxRequest("p", "u", t, vcpus=4, memory_mb=2048), view).vcpus == 4
    d = s.size(base.SandboxRequest("p", "u", t), view)
    assert (d.vcpus, d.memory_mb, d.engine) == (2, 1024, "firecracker")
    d = s.size(base.SandboxRequest("p", "u", {}), view)
    assert (d.vcpus, d.memory_mb) == (CONF.seam.default_vcpus, CONF.seam.default_memory_mb)


def test_seam_place_warm_first_then_free_memory():
    s = DefaultSeam()
    size = base.SizeDecision(1, 512, 4, "firecracker")

    def cand(h, warm, free):
        return base.HostCandidate(h, {}, {"rp": {"resources": {"MEMORY_MB": {"capacity": free, "used": 0}}}}, warm)

    d = s.place(None, size, [cand("a", 0, 9000), cand("b", 1, 100), cand("c", 0, 10000)], None)
    assert d.hosts == ["b", "c", "a"]


def test_seam_warm_targets_respect_engines_and_disabled():
    CONF.set_override("warm_per_template", 3, group="seam")
    s = DefaultSeam()
    view = base.CloudView(
        hosts=[{"name": "h1", "engines": ["firecracker"]}, {"name": "h2", "engines": ["cloud-hypervisor"]},
               {"name": "h3", "engines": ["firecracker"], "disabled": True}],
        templates=[{"id": "t1", "engine": "firecracker", "vcpus": 1, "memory_mb": 512, "status": "active"},
                   {"id": "t2", "engine": "firecracker", "vcpus": 1, "memory_mb": 512, "status": "active",
                    "extra": {"warm": 1}}],
        warm={})
    got = {(t.host, t.template_id): t.count for t in s.warm_targets(view)}
    assert got == {("h1", "t1"): 3, ("h1", "t2"): 1}


def test_warm_claim_is_exclusive():
    ctx = context.get_admin_context()
    t = _tpl()
    db.sandbox_create(ctx, {"id": "w1", "template_id": t["id"], "engine": "firecracker", "host": "h1", "vcpus": 2,
                            "memory_mb": 1024, "disk_gb": 4, "status": "warm"})
    got = []

    def claim(i):
        try:
            r = db.sandbox_claim_warm(context.get_admin_context(), t["id"], 2, 1024, {"project_id": f"p{i}",
                                                                                      "user_id": "u"})
        except Exception as e:  # SQLite serialises writers ("database is locked"): a lost race, not a win
            r = None
            assert "locked" in str(e)
        got.append(r)

    th = [threading.Thread(target=claim, args=(i,)) for i in range(4)]
    [x.start() for x in th]
    [x.join() for x in th]
    winners = [g for g in got if g]
    assert len(winners) == 1 and winners[0]["status"] == "claiming"
    assert db.sandbox_claim_warm(ctx, t["id"], 2, 1024, {"project_id": "p9", "user_id": "u"}) is None
    # shape must match exactly
    db.sandbox_create(ctx, {"id": "w2", "template_id": t["id"], "engine": "firecracker", "host": "h1", "vcpus": 1,
                            "memory_mb": 512, "disk_gb": 4, "status": "warm"})
    assert db.sandbox_claim_warm(ctx, t["id"], 2, 1024, {"project_id": "p9", "user_id": "u"}) is None


def test_compare_and_set_update_and_usage():
    ctx = context.get_admin_context()
    t = _tpl()
    db.sandbox_create(ctx, {"id": "s1", "project_id": "p1", "template_id": t["id"], "engine": "firecracker",
                            "host": "h1", "vcpus": 2, "memory_mb": 1024, "disk_gb": 4, "status": "running"})
    with pytest.raises(exception.Conflict):
        db.sandbox_update(ctx, "s1", {"status": "running"}, expected_status=["claiming"])
    assert db.project_usage(ctx, "p1") == {"sandboxes": 1, "sandbox_vcpus": 2, "sandbox_memory_mb": 1024,
                                           "sandbox_disk_gb": 4}
    db.sandbox_update(ctx, "s1", {"status": "deleted"}, expected_status=["running"])
    assert db.project_usage(ctx, "p1")["sandboxes"] == 0
    with pytest.raises(exception.SandboxNotFound):
        db.sandbox_get(ctx, "s1")


def test_template_visibility():
    ctx = context.get_admin_context()
    _tpl(name="mine", project_id="p1")
    _tpl(name="pub", project_id="p2", visibility="public")
    _tpl(name="other", project_id="p3")
    names = {t["name"] for t in db.template_list(ctx, project_id="p1")}
    assert names == {"mine", "pub"}
    with pytest.raises(exception.TemplateNotFound):
        db.template_get(ctx, "other", project_id="p1")


def test_template_store_prune(tmp_path):
    import json
    import os
    import time

    from sandredu.agent.templates import TemplateStore

    ts = TemplateStore(str(tmp_path / "state"))
    old = time.time() - 3600

    def mk(path, files):
        path.mkdir(parents=True)
        for name, text in files.items():
            (path / name).write_text(text)
        os.utime(path, (old, old))
        return path

    keep_t = mk(ts.tdir / "aaaaaaaa-1111", {"rootfs.ext4": "x"})
    gone_t = mk(ts.tdir / "bbbbbbbb-2222", {"rootfs.ext4": "x"})
    snap = lambda tid, fp: {"snapshot.json": json.dumps({"host_fingerprint": fp}), "template_id": tid}
    keep_s = mk(ts.sdir / "aaaaaaaa-1c512m-n-1", snap("aaaaaaaa-1111", "fc1"))
    gone_s = mk(ts.sdir / "bbbbbbbb-1c512m-n-1", snap("bbbbbbbb-2222", "fc1"))
    oldfp_s = mk(ts.sdir / "aaaaaaaa-1c512m-n-2", snap("aaaaaaaa-1111", "fc0"))         # engine upgraded since
    legacy_s = mk(ts.sdir / "cccccccc-1c512m-n-1", {"snapshot.json": json.dumps({"host_fingerprint": "fc1"})})
    used_s = mk(ts.sdir / "dddddddd-1c512m-n-1", snap("dddddddd-4444", "fc1"))         # deleted but in use
    young_s = ts.sdir / "eeeeeeee-1c512m-n-1"
    young_s.mkdir()
    (young_s / "template_id").write_text("eeeeeeee-5555")                               # created just now
    dead_build = mk(ts.sdir / "ffffffff-1c512m-n-1.building", {})

    keep_i = mk(ts.idir / "img-keep", {"rootfs.ext4": "x"})
    gone_i = mk(ts.idir / "img-gone", {"rootfs.ext4": "x"})
    removed = ts.prune({"aaaaaaaa-1111"}, in_use={str(used_s)}, fingerprints={"fc1"}, min_age_s=600,
                       active_images={"img-keep"})
    assert removed == {"templates": 2, "snapshots": 4, "images": 1}, removed     # old per-template layout goes
    assert keep_i.exists() and not gone_i.exists()
    assert not keep_t.exists() and not gone_t.exists()
    assert keep_s.exists() and used_s.exists() and young_s.exists()
    assert not gone_s.exists() and not oldfp_s.exists() and not legacy_s.exists() and not dead_build.exists()


def test_template_files_are_shared_per_image(tmp_path):
    from sandredu.agent.templates import TemplateStore

    downloads = []

    def fake_download(image_id, dest):
        downloads.append(image_id)
        dest.write_text(image_id)

    ts = TemplateStore(str(tmp_path / "state"), glance_download=fake_download)
    ts._scratch = lambda size_mb=4096: tmp_path / "scratch.ext4"     # no mkfs in unit tests
    a = ts.files({"id": "t1", "rootfs_image_id": "img-r", "kernel_image_id": "img-k"})
    b = ts.files({"id": "t2", "rootfs_image_id": "img-r", "kernel_image_id": "img-k"})
    assert a.rootfs == b.rootfs and a.kernel == b.kernel
    assert sorted(downloads) == ["img-k", "img-r"]          # each image fetched once for two templates


def test_unused_snapshot_shapes_are_pruned(tmp_path):
    import json
    import os
    import time

    from sandredu.agent.templates import TemplateStore

    ts = TemplateStore(str(tmp_path / "state"))
    old = time.time() - 10 * 86400

    def snap(name, last_used):
        d = ts.sdir / name
        d.mkdir(parents=True)
        (d / "snapshot.json").write_text(json.dumps({"host_fingerprint": "fc1"}))
        (d / "template_id").write_text("aaaaaaaa-1111")
        (d / "last_used").write_text(str(int(last_used)))
        os.utime(d, (old, old))
        return d

    fresh = snap("aaaaaaaa-1c512m-n-1", time.time() - 60)
    oneoff = snap("aaaaaaaa-1c768m-n-1", time.time() - 5 * 86400)
    used = snap("aaaaaaaa-1c640m-n-1", time.time() - 5 * 86400)
    removed = ts.prune({"aaaaaaaa-1111"}, in_use={str(used)}, fingerprints={"fc1"}, unused_s=72 * 3600)
    assert removed["snapshots"] == 1
    assert fresh.exists() and used.exists() and not oneoff.exists()


def test_lease_one_holder_until_it_expires():
    # one conductor runs each periodic task when several run (issue #2)
    import datetime as dt

    from sandredu.common import context
    from sandredu.db import api as db
    from sandredu.db import models

    ctx = context.get_admin_context()
    assert db.lease_acquire(ctx, "plan_warm", "ctl1:1", ttl_s=30)
    assert not db.lease_acquire(ctx, "plan_warm", "ctl2:1", ttl_s=30)      # held by ctl1
    assert db.lease_acquire(ctx, "plan_warm", "ctl1:1", ttl_s=30)          # renewed by its holder
    assert db.lease_acquire(ctx, "reconcile", "ctl2:1", ttl_s=30)          # another task, another lease
    with db._main.writer.using(ctx) as session:                            # ctl1 stopped renewing
        session.query(models.Lease).filter_by(name="plan_warm").update(
            {"expires_at": db._now() - dt.timedelta(seconds=1)})
    assert db.lease_acquire(ctx, "plan_warm", "ctl2:1", ttl_s=30)          # taken over
    assert not db.lease_acquire(ctx, "plan_warm", "ctl1:1", ttl_s=30)


def test_migrations_reach_head_on_a_fresh_database(tmp_path):
    # sandredu-manage db sync on an empty database: every revision applies, ending at 0018_snapshot_copies
    import subprocess
    import sys

    url = f"sqlite:///{tmp_path}/m.db"
    conf = tmp_path / "sandredu.conf"
    conf.write_text(f"[database]\nconnection = {url}\n")
    r = subprocess.run([sys.executable, "-m", "sandredu.cmd.manage", "--config-file", str(conf), "db", "sync"],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr[-2000:]
    r = subprocess.run([sys.executable, "-m", "sandredu.cmd.manage", "--config-file", str(conf), "db", "version"],
                       capture_output=True, text=True)
    assert "0018_snapshot_copies" in r.stdout, (r.stdout, r.stderr[-1000:])


def test_a_database_marked_as_an_older_revision_keeps_its_tables_and_goes_forward_again(tmp_path):
    # what going back to a release that does not know the last revision needs: its db sync refuses a database at it
    import sqlalchemy as sa

    conf = tmp_path / "sandredu.conf"
    conf.write_text(f"[database]\nconnection = sqlite:///{tmp_path}/m.db\n")

    def run(*a):
        import subprocess
        import sys
        r = subprocess.run([sys.executable, "-m", "sandredu.cmd.manage", "--config-file", str(conf), "db", *a],
                           capture_output=True, text=True)
        assert r.returncode == 0, r.stderr[-2000:]
        return r.stdout
    run("sync")
    engine = sa.create_engine(f"sqlite:///{tmp_path}/m.db")
    with engine.begin() as c:
        c.execute(sa.text("INSERT INTO snapshot_copies (snapshot_id, host, status, attempts, updated_at) "
                          "VALUES ('s', 'h', 'ready', 1, '2026-12-28')"))
    assert "its tables as they were" in run("stamp", "0017_sandbox_warm_networks")
    assert "0017_sandbox_warm_networks" in run("version")
    run("sync")
    assert "0018_snapshot_copies" in run("version")
    with engine.begin() as c:
        assert c.execute(sa.text("SELECT host FROM snapshot_copies")).scalar() == "h"


def test_the_usage_table_is_added_to_a_database_from_before_it(tmp_path):
    # a database at 0013 has no sandbox_usage (migration 0014, decision D14 item 3); db sync adds it as the model has
    # it, and a second sync changes nothing
    import subprocess
    import sys

    import sqlalchemy as sa

    from sandredu.db import models

    url = f"sqlite:///{tmp_path}/m.db"
    conf = tmp_path / "sandredu.conf"
    conf.write_text(f"[database]\nconnection = {url}\n")
    run = [sys.executable, "-m", "sandredu.cmd.manage", "--config-file", str(conf), "db"]
    assert subprocess.run(run + ["sync"], capture_output=True, text=True).returncode == 0
    engine = sa.create_engine(url)
    with engine.begin() as c:                                  # as a 0013 database looks
        c.execute(sa.text("DROP TABLE sandbox_usage"))
        c.execute(sa.text("UPDATE alembic_version SET version_num = '0013_sandbox_floating_ip_keep'"))
    for _ in range(2):
        r = subprocess.run(run + ["sync"], capture_output=True, text=True)
        assert r.returncode == 0, r.stderr[-2000:]
    insp = sa.inspect(engine)
    assert {c["name"] for c in insp.get_columns("sandbox_usage")} == set(models.SandboxUsage.__table__.columns.keys())
    assert {i["name"] for i in insp.get_indexes("sandbox_usage")} == {"ix_sandbox_usage_project_id",
                                                                      "sandbox_usage_final_idx",
                                                                      "sandbox_usage_project_at_idx",
                                                                      "sandbox_usage_project_recorded_idx"}
    with engine.begin() as c:
        assert c.execute(sa.text("SELECT version_num FROM alembic_version")).scalar() == "0018_snapshot_copies"


def test_the_usage_list_indexes_are_added_to_a_database_from_before_them(tmp_path):
    # a database at 0014 has sandbox_usage with only its project_id and purge indexes; db sync adds the two GET
    # /v1/usage reads through (migration 0015), and a second sync changes nothing
    import subprocess
    import sys

    import sqlalchemy as sa

    url = f"sqlite:///{tmp_path}/m.db"
    conf = tmp_path / "sandredu.conf"
    conf.write_text(f"[database]\nconnection = {url}\n")
    run = [sys.executable, "-m", "sandredu.cmd.manage", "--config-file", str(conf), "db"]
    assert subprocess.run(run + ["sync"], capture_output=True, text=True).returncode == 0
    engine = sa.create_engine(url)
    with engine.begin() as c:                                  # as a 0014 database looks
        c.execute(sa.text("DROP INDEX sandbox_usage_project_at_idx"))
        c.execute(sa.text("DROP INDEX sandbox_usage_project_recorded_idx"))
        c.execute(sa.text("UPDATE alembic_version SET version_num = '0014_sandbox_usage'"))
    for _ in range(2):
        r = subprocess.run(run + ["sync"], capture_output=True, text=True)
        assert r.returncode == 0, r.stderr[-2000:]
    idx = {i["name"]: i["column_names"] for i in sa.inspect(engine).get_indexes("sandbox_usage")}
    assert idx["sandbox_usage_project_at_idx"] == ["project_id", "final", "at"]
    assert idx["sandbox_usage_project_recorded_idx"] == ["project_id", "final", "recorded_at"]
    with engine.begin() as c:
        assert c.execute(sa.text("SELECT version_num FROM alembic_version")).scalar() == "0018_snapshot_copies"


def test_the_deleted_index_is_added_to_a_database_from_before_it(tmp_path):
    # a database made by 0004 has no sandboxes_deleted_idx (0001 builds tables from the models of its day); db sync
    # adds it
    import subprocess
    import sys

    import sqlalchemy as sa

    url = f"sqlite:///{tmp_path}/m.db"
    conf = tmp_path / "sandredu.conf"
    conf.write_text(f"[database]\nconnection = {url}\n")
    run = [sys.executable, "-m", "sandredu.cmd.manage", "--config-file", str(conf), "db"]
    assert subprocess.run(run + ["sync"], capture_output=True, text=True).returncode == 0
    engine = sa.create_engine(url)
    with engine.begin() as c:                                  # as a 0004 database looks
        c.execute(sa.text("DROP INDEX sandboxes_deleted_idx"))
        c.execute(sa.text("UPDATE alembic_version SET version_num = '0004_host_warm_backoff'"))
    assert "sandboxes_deleted_idx" not in {i["name"] for i in sa.inspect(engine).get_indexes("sandboxes")}
    r = subprocess.run(run + ["sync"], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr[-2000:]
    idx = {i["name"]: i["column_names"] for i in sa.inspect(engine).get_indexes("sandboxes")}
    assert idx["sandboxes_deleted_idx"] == ["status", "deleted_at"]


def test_post_claim_at_comes_from_the_decision_mark_of_a_database_from_before_it(tmp_path):
    # a database at 0005 has no post_claim_at; rows whose decision JSON says post_claim ran get the column, so a
    # conductor from after 0006 does not run it again (a second create.end)
    import json
    import subprocess
    import sys

    import sqlalchemy as sa

    url = f"sqlite:///{tmp_path}/m.db"
    conf = tmp_path / "sandredu.conf"
    conf.write_text(f"[database]\nconnection = {url}\n")
    run = [sys.executable, "-m", "sandredu.cmd.manage", "--config-file", str(conf), "db"]
    assert subprocess.run(run + ["sync"], capture_output=True, text=True).returncode == 0
    engine = sa.create_engine(url)
    with engine.begin() as c:                                  # as a 0005 database looks, with three rows
        c.execute(sa.text("ALTER TABLE sandboxes DROP COLUMN post_claim_at"))
        c.execute(sa.text("UPDATE alembic_version SET version_num = '0005_sandbox_deleted_idx'"))
        for sid, status, decision in (("done", "running", {"path": "warm", "post_claim_at": "2026-11-07T10:00:01"}),
                                      ("pending", "running", {"path": "warm"}),
                                      ("gone", "deleted", {"path": "warm", "post_claim_at": "2026-11-07T10:00:02"})):
            c.execute(sa.text("INSERT INTO sandboxes (id, template_id, engine, vcpus, memory_mb, disk_gb, status, "
                              "decision, created_at) VALUES (:i, 't', 'fake', 1, 512, 4, :s, :d, "
                              "'2026-11-07 10:00:00')"), {"i": sid, "s": status, "d": json.dumps(decision)})
    r = subprocess.run(run + ["sync"], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr[-2000:]
    with engine.begin() as c:
        got = dict(c.execute(sa.text("SELECT id, post_claim_at FROM sandboxes")).fetchall())
    assert got["done"].startswith("2026-11-07 10:00:01") and got["pending"] is None and got["gone"] is None, got


def test_a_post_claim_is_taken_once():
    from sandredu.common import context
    from sandredu.db import api as db

    ctx = context.get_admin_context()
    db.template_create(ctx, {"id": "t", "name": "t", "project_id": "p1", "engine": "fake", "status": "active"})
    db.sandbox_create(ctx, {"id": "s1", "template_id": "t", "engine": "fake", "host": "h", "vcpus": 1,
                            "memory_mb": 512, "disk_gb": 1, "status": "running", "project_id": "p1"})
    first = db.sandbox_take_post_claim(ctx, "s1")
    assert first is not None and first.microsecond == 0
    assert db.sandbox_take_post_claim(ctx, "s1") is None       # the second caller does nothing
    assert db.sandbox_release_post_claim(ctx, "s1", first)      # its work failed: the reconciler may run it
    again = db.sandbox_take_post_claim(ctx, "s1")
    assert again is not None
    assert not db.sandbox_release_post_claim(ctx, "s1", again.replace(year=2000))   # not that take: left alone
    assert not db.sandbox_take_post_claim(ctx, "missing")
    import datetime as dt

    soon = db._now() + dt.timedelta(seconds=5)
    assert db.sandbox_take_post_claim(ctx, "s1", stale_before=soon)          # a take older than that is free again
    assert not db.sandbox_take_post_claim(ctx, "s1", stale_before=db._now() - dt.timedelta(seconds=60))


def test_db_purge_goes_in_batches():
    import datetime as dt

    from sandredu.common import context
    from sandredu.db import api as db

    ctx = context.get_admin_context()
    now = db._now()
    db.template_create(ctx, {"id": "t", "name": "t", "project_id": "p1", "engine": "fake", "status": "active"})
    for i in range(25):
        db.sandbox_create(ctx, {"id": f"s{i:02d}", "template_id": "t", "engine": "fake", "host": "h", "vcpus": 1,
                                "memory_mb": 512, "disk_gb": 1, "status": "deleted", "project_id": "p1"})
        db.sandbox_update(ctx, f"s{i:02d}", {"deleted_at": now - dt.timedelta(days=40)})
    old = now - dt.timedelta(days=30)
    assert db.purge(ctx, old, batch_size=10, max_batches=2) == {"sandboxes": 20, "templates": 0, "more": 1}
    assert db.purge(ctx, old, batch_size=10, max_batches=2) == {"sandboxes": 5, "templates": 0}
    assert db.purge(ctx, old, batch_size=10) == {"sandboxes": 0, "templates": 0}


def test_db_purge_removes_only_old_deleted_rows():
    import datetime as dt

    from sandredu.common import context
    from sandredu.db import api as db

    ctx = context.get_admin_context()
    now = db._now()
    for tid, status, age in (("t-old", "deleted", 40), ("t-used", "deleted", 40), ("t-live", "active", 40)):
        db.template_create(ctx, {"id": tid, "name": tid, "project_id": "p1", "engine": "fake", "status": status})
        db.template_update(ctx, tid, {"updated_at": now - dt.timedelta(days=age)})
    for sid, status, age, tid in (("s-old", "deleted", 40, "t-old"), ("s-new", "deleted", 1, "t-used"),
                                  ("s-run", "running", 40, "t-live")):
        db.sandbox_create(ctx, {"id": sid, "template_id": tid, "engine": "fake", "host": "h", "vcpus": 1,
                                "memory_mb": 512, "disk_gb": 1, "status": status, "project_id": "p1"})
        if status == "deleted":
            db.sandbox_update(ctx, sid, {"deleted_at": now - dt.timedelta(days=age)})
    assert db.purge(ctx, now - dt.timedelta(days=30)) == {"sandboxes": 1, "templates": 1}
    from sandredu.common import exception
    assert db.sandbox_get(ctx, "s-new", include_deleted=True)["status"] == "deleted"   # a recent delete stays
    assert db.sandbox_get(ctx, "s-run")["status"] == "running"                          # live rows stay
    try:
        db.sandbox_get(ctx, "s-old", include_deleted=True)
        raise AssertionError("s-old should be purged")
    except exception.NotFound:
        pass
    assert {t["id"] for t in db.template_list(ctx)} == {"t-used", "t-live"}   # t-used: a sandbox row refers to it


def test_the_conductor_purges_old_deleted_rows_on_its_own():
    import datetime as dt

    from sandredu.common import context
    from sandredu.conductor.manager import ConductorManager
    from sandredu.conf import CONF
    from sandredu.db import api as db

    ctx = context.get_admin_context()
    now = db._now()
    db.template_create(ctx, {"id": "t", "name": "t", "project_id": "p1", "engine": "fake", "status": "active"})
    for sid, age in (("s-old", 40), ("s-new", 2)):
        db.sandbox_create(ctx, {"id": sid, "template_id": "t", "engine": "fake", "host": "h", "vcpus": 1,
                                "memory_mb": 512, "disk_gb": 1, "status": "deleted", "project_id": "p1"})
        db.sandbox_update(ctx, sid, {"deleted_at": now - dt.timedelta(days=age)})
    c = ConductorManager(host="ctl", placement=None, agent=None, service_project_id="svc", service_user_id="u")
    assert CONF.conductor.purge_deleted_after_days == 30
    CONF.set_override("purge_deleted_after_days", 0, group="conductor")
    try:
        assert c.purge_deleted() == {}                                    # 0: never
    finally:
        CONF.clear_override("purge_deleted_after_days", group="conductor")
    assert c.run_if_leader(c.purge_deleted, c.PURGE_INTERVAL_S) is True   # one conductor at a time, by lease
    assert db.sandbox_get(ctx, "s-new", include_deleted=True)["status"] == "deleted"   # younger than 30 days
    from sandredu.common import exception
    try:
        db.sandbox_get(ctx, "s-old", include_deleted=True)
        raise AssertionError("s-old should be purged")
    except exception.NotFound:
        pass
