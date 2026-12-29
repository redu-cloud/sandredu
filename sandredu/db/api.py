"""Database API. All writes that decide ownership are compare-and-set, so two API workers never claim one VM."""

from __future__ import annotations

import datetime
import hashlib
import json
import random
import time
import uuid
from typing import Any, Callable, Optional

from oslo_db import api as oslo_db_api
from oslo_db import options as db_options
from oslo_db.sqlalchemy import enginefacade
from oslo_db import exception as db_exc
from sqlalchemy import JSON, DateTime, String, and_, bindparam, case, cast, delete, func, null, or_, select, union, update
from sqlalchemy import false as sa_false
from sqlalchemy import true as sa_true

from sandredu.common import exception, hostcpu
from sandredu.conf import CONF
from sandredu.db import models, ping, rollbacks, tls

db_options.set_defaults(CONF)
# PyMySQL's preferred-mode TLS context made once per process, not once per connection (tls.py, 2 Dec 2026)
tls.reuse_default_context()
# no ROLLBACK sent for a transaction that already ended (the pool's reset on return; rollbacks.py, 2 Dec 2026)
rollbacks.skip_needless()
_main = enginefacade.transaction_context()
# a warm create's two transactions take a connection used a moment ago without its ping (ping.py, 3 Dec 2026)
_main.append_on_engine_create(ping.install)
_configured = False

# A sandbox that exists, on its host, owned: running, paused, or suspended (decision D14, item 4: its memory and disks
# on its host's disk, its VM gone, waking on a resume or its next command)
LIVE_STATUSES = ("running", "paused", "suspended")

# A deadlock rolls back the victim's whole transaction, so running it again is safe. InnoDB picks a victim when
# concurrent transactions wait on each other's row or gap locks: MariaDB 10.11 (the 2025.1 test cloud) did so for 1
# of 50 creates in a 10-wide burst, which answered 500 (measured 2026-11-07, RUNLOG). Each function below opens its
# own transaction (none is called inside another), so each can be retried on its own, as OpenStack services do
# (oslo.db's wrap_db_retry with retry_on_deadlock). Short, jittered waits: these transactions take milliseconds.


def _deadlock_not_lock_wait(exc: Exception) -> bool:
    """oslo.db reports MySQL's lock wait timeout (error 1205) as DBDeadlock too. A deadlock (1213) is rolled back at
    once and worth running again; a lock wait timeout has already waited innodb_lock_wait_timeout (50 s by default),
    and five more tries would hold the caller's thread for minutes (found by review, 2026-11-07)."""
    if not isinstance(exc, db_exc.DBDeadlock):
        return False
    text = str(exc)
    return "(1205," not in text and "Lock wait timeout exceeded" not in text


_retry_on_deadlock = oslo_db_api.wrap_db_retry(max_retries=5, exception_checker=_deadlock_not_lock_wait,
                                               retry_interval=0.01, inc_retry_interval=True, max_retry_interval=0.2,
                                               jitter=True)


def configure(connection: Optional[str] = None) -> None:
    """Configure the engine from [database] connection (or an explicit URL, for tests)."""
    global _configured
    if not _configured:
        url = connection or CONF.database.connection
        _main.configure(connection=url, sqlite_fk=False)
        _configured = True


def get_engine():
    configure()
    return _main.writer.get_engine()


def create_schema() -> None:
    """Tests and `sandredu-manage db sync` on a fresh database (alembic stamps the version afterwards)."""
    models.Base.metadata.create_all(get_engine())


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)


def to_dict(obj) -> dict[str, Any]:
    d = {c.key: getattr(obj, c.key) for c in obj.__mapper__.column_attrs}
    if "metadata_" in d:
        d["metadata"] = d.pop("metadata_")
    return d


# -- the create and command paths: statements built once (2 Dec 2026) ---------------------------------------------
# SQLAlchemy builds an ORM statement, and the key it caches the compiled SQL under, on every call. Measured in the API
# container on a live cloud that day (300 runs each): the quota read cost 1.43 ms of CPU through an ORM session, 1.26 ms
# as a Core statement built on each call and 0.58 ms as the same statement built once and run on a Core connection
# (2.10, 1.89 and 0.93 ms of wall time); a read of one sandbox by id 1.30 ms through session.get and 0.88 ms built
# once. A warm create made seven such calls and its request spent 22 to 28 ms of CPU (the API's request timing lines,
# reqtimer), most of it in SQLAlchemy (a py-spy profile of 40 creates). The statements below are built once and keep
# the SQL they replace; they run on Core connections (enginefacade's .connection), whose rows, as _row() gives them,
# have the keys and values to_dict() gives for the ORM object.
_SB = models.Sandbox.__table__
_HOST = models.Host.__table__
_SB_ROW = select(_SB).where(_SB.c.id == bindparam("sandbox_id"))
_HOST_ROW = select(_HOST).where(_HOST.c.name == bindparam("name"))
_HOSTS = select(_HOST).order_by(_HOST.c.name)
_SB_JSON = frozenset(c.name for c in _SB.c if isinstance(c.type, JSON))
_SB_DATETIME = frozenset(c.name for c in _SB.c if isinstance(c.type, DateTime))


def _row(r) -> dict[str, Any]:
    """A Core row of sandboxes or hosts as to_dict() gives the ORM object: column names (metadata, not metadata_)."""
    return dict(r._mapping)


def _sb_columns(values: dict[str, Any]) -> dict[str, Any]:
    """Values by the model's attribute keys (metadata_; metadata as callers name it) as values by column name."""
    return {("metadata" if k == "metadata_" else k): v for k, v in values.items()}


_SB_UPDATES: dict[tuple, Any] = {}


def _sb_update_stmt(columns: tuple[str, ...], statuses: bool = False, expires_before: bool = False,
                    warm: bool = False):
    """UPDATE sandboxes SET <columns> WHERE id = :sandbox_id [AND status IN :statuses] [AND expires_at <
    :expires_before] [AND status = 'warm'], built once per shape. A value is bound as v_<column> (a bind may not share
    its column's name in a SET clause) and typed by its column, so JSON is serialised as through the ORM."""
    key = (columns, statuses, expires_before, warm)
    st = _SB_UPDATES.get(key)
    if st is None:
        st = update(_SB).where(_SB.c.id == bindparam("sandbox_id"))
        if statuses:
            st = st.where(_SB.c.status.in_(bindparam("statuses", expanding=True)))
        if expires_before:
            st = st.where(_SB.c.expires_at < bindparam("expires_before"))
        if warm:
            st = st.where(_SB.c.status == "warm")
        st = st.values({c: bindparam(f"v_{c}", type_=_SB.c[c].type) for c in columns})
        _SB_UPDATES[key] = st
    return st


def _sb_update_params(sandbox_id: str, columns: dict[str, Any]) -> dict[str, Any]:
    return {"sandbox_id": sandbox_id, **{f"v_{c}": v for c, v in columns.items()}}


_SB_PICKS: dict[tuple[bool, ...], Any] = {}


def groups_key(groups: Optional[list[str]]) -> str:
    """The security groups a warm VM's port on a project's network carries, as sandboxes.warm_groups holds them
    ([seam] warm_on_networks): "default" when the create named none (the project's default group), else the sha256 of
    the sorted ids (no groups named as an empty list: a port that lets nothing in or out is another key). A create
    claims such a VM only with the same key."""
    if groups is None:
        return "default"
    return hashlib.sha256(",".join(sorted(str(g) for g in groups)).encode()).hexdigest()


# The warm claim's index (models.Sandbox, migration 0017), named in the claim's SELECTs on MySQL and MariaDB. On 2 Dec
# 2026, in MariaDB 11.4.13 on this PC with under a thousand rows, the optimizer twice read the claim's SELECT through an
# index_merge of the status and template_id indexes (EXPLAIN), as that table's statistics led it; in the first of those
# states 10 concurrent claims on 10 warm VMs took 1, the other 9 waiting on row locks until innodb_lock_wait_timeout,
# with the shipped id-only SELECT and with the whole row alike. Through this index every form took 10 of 10, one row
# locked each, in every state tried (RUNLOG). A plan the statistics choose is not one a claim can rely on.
WARM_INDEX = "sandboxes_warm_net_idx"
WARM_HOST_INDEX = "sandboxes_warm_host_idx"      # and of one that asks one host (migration 0018): no other host's row locked


def _warm_shape(preplugged: bool):
    """The warm VMs of one shape: with `preplugged` those on that network of that project, else those of no project."""
    own = ((_SB.c.warm_project_id == bindparam("warm_project_id"), _SB.c.network_id == bindparam("network_id"),
            _SB.c.warm_groups == bindparam("warm_groups")) if preplugged else (_SB.c.warm_project_id.is_(None),))
    return and_(_SB.c.status == "warm", _SB.c.template_id == bindparam("template_id"), _SB.c.vcpus == bindparam("vcpus"),
                _SB.c.memory_mb == bindparam("memory_mb"), *own)


def _sb_pick_stmt(locking: bool, hosts: bool, seen: bool = False, preplugged: bool = False, usage: bool = False,
                  one: bool = False, alone: bool = False):
    """The warm VMs of one shape that a claim may take (sandbox_claim_warm), built once per form, read through the warm
    claim's index (WARM_INDEX). Whole rows: the claim needs the one it takes, and reading it in the locking SELECT saves
    the read by primary key after it (one round trip less, 2 Dec 2026; one row locked per claim, measured as above).
    `seen`: the plain read a claim that took none makes (no lock, no order, the id only). `preplugged`: warm VMs already
    on a project's network ([seam] warm_on_networks), of that project, network and groups only; without it, only warm
    VMs built for no project (the sandbox network's), so a VM on a project's network is never given to a create on the
    sandbox network, nor to another project. `usage`: each row also carries the owner project's usage as _USAGE counts
    it (bind "project_id"), in USAGE_LABELS (decision P40 (a), 3 Dec 2026: one round trip less than counting apart).
    `one`: those on one host (bind "host"). `alone`: with that host's row locked too, and none when another claim, or a
    create that records itself there (sandbox_place), holds it."""
    key = (locking, hosts, seen, preplugged, usage, one, alone)
    st = _SB_PICKS.get(key)
    if st is None:
        hint = f"FORCE INDEX ({WARM_HOST_INDEX if one else WARM_INDEX})"
        st = ((select(_SB.c.id) if seen else select(_SB, *_usage_columns()) if usage else select(_SB))
              .with_hint(_SB, hint, "mysql").with_hint(_SB, hint, "mariadb")
              .where(_warm_shape(preplugged))
              .limit(1 if (locking or seen) else 8))
        if not locking and not seen:
            st = st.order_by(_SB.c.created_at)
        if alone:
            st = st.join_from(_HOST, _SB, _HOST.c.name == _SB.c.host)
        if one:
            st = st.where(_SB.c.host == bindparam("host"))
        elif hosts:
            st = st.where(_SB.c.host.in_(bindparam("hosts", expanding=True)))
        if locking and not seen:
            st = st.with_for_update(skip_locked=True)
        _SB_PICKS[key] = st
    return st


def _as_written(conn, columns: dict[str, Any]) -> dict[str, Any]:
    """Values for an UPDATE whose row is not read back: a datetime as a whole second on MySQL and MariaDB, whose DATETIME
    columns here keep no fraction (MariaDB drops it, MySQL rounds it), so the value written and the value returned are
    the same one."""
    if conn.dialect.name not in ("mysql", "mariadb"):
        return columns
    return {c: (v.replace(microsecond=0) if c in _SB_DATETIME and isinstance(v, datetime.datetime) else v)
            for c, v in columns.items()}


def _as_read(columns: dict[str, Any]) -> dict[str, Any]:
    """Written values as a read of the row gives them: JSON columns through JSON (tuples as lists, keys as strings)."""
    return {c: (json.loads(json.dumps(v)) if c in _SB_JSON and v is not None else v) for c, v in columns.items()}


# -- template builds (docs/oci-templates.md) ----------------------------------------------------------------------
BUILD_ACTIVE = ("queued", "pulling", "unpacking", "building", "uploading", "registering")
BUILD_LOG_MAX = 60 * 1024


@_retry_on_deadlock
def template_build_create(ctx, values: dict[str, Any]) -> dict[str, Any]:
    """A build, unless the project has one queued or running (Conflict): one at a time per project."""
    configure()
    values = dict(values)
    values.setdefault("id", str(uuid.uuid4()))
    with _main.writer.using(ctx) as session:
        busy = session.scalars(select(models.TemplateBuild.id).where(
            models.TemplateBuild.project_id == values["project_id"],
            models.TemplateBuild.status.in_(BUILD_ACTIVE))).first()
        if busy is not None:
            raise exception.Conflict(reason=f"the project's build {busy} is not finished yet: one build at a time")
        b = models.TemplateBuild(**values)
        session.add(b)
        session.flush()
        return to_dict(b)


def template_build_get(ctx, build_id: str, project_id: Optional[str] = None) -> dict[str, Any]:
    configure()
    with _main.reader.using(ctx) as session:
        b = session.get(models.TemplateBuild, build_id)
        if b is None or (project_id is not None and b.project_id != project_id):
            raise exception.NotFound(f"template build {build_id} not found")
        return to_dict(b)


def template_build_list(ctx, project_id: Optional[str] = None) -> list[dict[str, Any]]:
    configure()
    with _main.reader.using(ctx) as session:
        q = select(models.TemplateBuild)
        if project_id is not None:
            q = q.where(models.TemplateBuild.project_id == project_id)
        return [to_dict(b) for b in session.scalars(q.order_by(models.TemplateBuild.created_at)).all()]


@_retry_on_deadlock
def template_build_update(ctx, build_id: str, values: dict[str, Any], log: Optional[str] = None,
                          only_if: Optional[tuple[str, ...]] = None) -> Optional[dict[str, Any]]:
    """Set `values` and append `log` lines (the log keeps its last BUILD_LOG_MAX bytes). With `only_if`, only while
    the build's status is one of those (None otherwise)."""
    configure()
    with _main.writer.using(ctx) as session:
        b = session.get(models.TemplateBuild, build_id)
        if b is None or (only_if is not None and b.status not in only_if):
            return None
        for k, v in values.items():
            setattr(b, k, v)
        if log:
            # in bytes of UTF-8: a MySQL TEXT holds 65535 bytes, not characters (review of 0998aab, finding 12)
            data = ((b.log or "") + log).encode("utf-8", "replace")
            if len(data) > BUILD_LOG_MAX:
                data = b"[earlier lines dropped]\n" + data[-(BUILD_LOG_MAX - 64):].split(b"\n", 1)[-1]
            b.log = data.decode("utf-8", "ignore")
        session.flush()
        return to_dict(b)


@_retry_on_deadlock
def template_build_delete(ctx, build_id: str) -> None:
    configure()
    with _main.writer.using(ctx) as session:
        session.execute(delete(models.TemplateBuild).where(models.TemplateBuild.id == build_id))


@_retry_on_deadlock
def template_builds_interrupted(ctx, conductor: str) -> list[dict[str, Any]]:
    """A conductor that starts again: its builds that were under way failed (their thread is gone). Returns them, so
    that the images they uploaded are deleted."""
    configure()
    with _main.writer.using(ctx) as session:
        rows = session.scalars(select(models.TemplateBuild).where(
            models.TemplateBuild.conductor == conductor,
            models.TemplateBuild.status.in_(BUILD_ACTIVE[1:]))).all()
        now = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
        for b in rows:
            b.status, b.error, b.finished_at = "failed", "the build was interrupted (its conductor restarted)", now
        session.flush()
        return [to_dict(b) for b in rows]


# -- templates ------------------------------------------------------------------------------------------------
@_retry_on_deadlock
def template_create(ctx, values: dict[str, Any]) -> dict[str, Any]:
    configure()
    values = dict(values)
    values.setdefault("id", str(uuid.uuid4()))
    with _main.writer.using(ctx) as session:
        t = models.Template(**values)
        session.add(t)
        session.flush()
        return to_dict(t)


def template_get(ctx, id_or_name: str, project_id: Optional[str] = None) -> dict[str, Any]:
    configure()
    with _main.reader.using(ctx) as session:
        q = select(models.Template).where(
            (models.Template.id == id_or_name) | (models.Template.name == id_or_name))
        rows = session.scalars(q).all()
        # an id match wins, then the caller's own template, then a public one (deleted ones last)
        rows.sort(key=lambda t: (t.id != id_or_name, t.status == "deleted",
                                 project_id is not None and t.project_id != project_id))
        for t in rows:
            if project_id is None or t.project_id == project_id or t.visibility == "public":
                return to_dict(t)
        raise exception.TemplateNotFound(id=id_or_name)


def template_list(ctx, project_id: Optional[str] = None) -> list[dict[str, Any]]:
    configure()
    with _main.reader.using(ctx) as session:
        q = select(models.Template)
        if project_id is not None:
            q = q.where((models.Template.project_id == project_id) | (models.Template.visibility == "public"))
        return [to_dict(t) for t in session.scalars(q.order_by(models.Template.created_at)).all()]


@_retry_on_deadlock
def template_update(ctx, template_id: str, values: dict[str, Any]) -> dict[str, Any]:
    configure()
    with _main.writer.using(ctx) as session:
        t = session.get(models.Template, template_id)
        if t is None:
            raise exception.TemplateNotFound(id=template_id)
        for k, v in values.items():
            setattr(t, k, v)
        session.flush()
        return to_dict(t)


@_retry_on_deadlock
def template_delete(ctx, template_id: str) -> None:
    configure()
    with _main.writer.using(ctx) as session:
        t = session.get(models.Template, template_id)
        if t is None:
            raise exception.TemplateNotFound(id=template_id)
        session.delete(t)


# -- hosts ----------------------------------------------------------------------------------------------------
PURGE_BATCH = 1000


def purge(ctx, before: datetime.datetime, batch_size: int = PURGE_BATCH,
          max_batches: Optional[int] = None, keep_projects=(),
          keep_before: Optional[datetime.datetime] = None) -> dict[str, int]:
    """Remove rows of sandboxes deleted before `before`, then deleted templates no remaining sandbox row refers to
    (sandredu-manage db purge, like nova-manage db purge). Event logs on the hosts are kept by their own retention.

    Sandbox rows go in transactions of `batch_size` rows, found through sandboxes_deleted_idx: one transaction for
    a day of a busy cloud's deletes (the 2025.1 soak deleted about 5700 an hour) held its locks and undo log for the
    whole run. `max_batches` bounds one call (the conductor's periodic purge); templates are purged once the sandbox rows
    are done.

    Rows of `keep_projects` ([agent] long_retention_projects, long_retention_keep()) stay until deleted before
    `keep_before` (None: kept): the API finds the host of a deleted sandbox's event log through its row, and their
    hosts keep those logs as long. Instead, once deleted before `before`, they are cleared (scrub_columns: name,
    metadata, decision, volumes, fault, timings, addresses, network and port), once each; "scrubbed" counts them."""
    configure()
    keep = sorted({str(p) for p in keep_projects or () if p})
    n_sb, more = _in_batches(lambda: _purge_batch(ctx, before, batch_size, keep, keep_before), batch_size,
                             max_batches)
    out = ({"sandboxes": n_sb, "templates": 0, "more": 1} if more
           else {"sandboxes": n_sb, "templates": _purge_templates(ctx, before)})
    if keep:
        out["scrubbed"], more = _in_batches(lambda: _scrub_batch(ctx, before, batch_size, keep), batch_size,
                                            max_batches)
        if more:
            out["more"] = 1
    return out


def _in_batches(batch: Callable[[], int], batch_size: int, max_batches: Optional[int]) -> tuple[int, bool]:
    """Run `batch` until one does fewer than `batch_size` rows, at most `max_batches` times: (rows, more left)."""
    total = batches = 0
    while max_batches is None or batches < max_batches:
        n = batch()
        total += n
        batches += 1
        if n < batch_size:
            return total, False
    return total, True


def long_retention_keep(now: Optional[datetime.datetime] = None) -> dict[str, Any]:
    """purge()'s keep_projects and keep_before from [agent] long_retention_projects and long_retention_days: the rows
    outlive their hosts' archives, which go a whole day at a time (eventlog.retain_long). Empty: none kept."""
    projects = [p for p in CONF.agent.long_retention_projects or () if p]
    if not projects:
        return {}
    now = _now() if now is None else now
    return {"keep_projects": projects,
            "keep_before": now - datetime.timedelta(days=CONF.agent.long_retention_days + 1)}


@_retry_on_deadlock
def _purge_batch(ctx, before: datetime.datetime, batch_size: int, keep=(),
                 keep_before: Optional[datetime.datetime] = None) -> int:
    from sqlalchemy import delete
    S = models.Sandbox
    with _main.writer.using(ctx) as session:
        # a deleted row that still holds a floating IP id is the reconciler's only record of it (review of b574558)
        q = select(S.id).where(S.status == "deleted", S.deleted_at < before, S.floating_ip_id.is_(None))
        if keep:
            # a NULL project_id is in no list (NOT IN would leave it out of the purge for good)
            q = q.where(or_(S.project_id.is_(None), S.project_id.not_in(keep),
                            *([S.deleted_at < keep_before] if keep_before is not None else [])))
        ids = session.scalars(q.limit(batch_size)).all()
        if not ids:
            return 0
        return session.execute(delete(S).where(S.id.in_(ids), S.status == "deleted")
                               .execution_options(synchronize_session=False)).rowcount


# What the scrub of a kept row clears (purge(), keep_projects): all but what finds and authorises its event log (id,
# project, user, host), its template, engine and size, and its times
SCRUB_COLUMNS = ("name", "metadata_", "decision", "volumes", "fault", "timings", "ip_address",
                 "floating_ip_address", "network_id", "port_id")


@_retry_on_deadlock
def _scrub_batch(ctx, before: datetime.datetime, batch_size: int, keep) -> int:
    from sqlalchemy import null
    S = models.Sandbox
    cols = [getattr(S, c) for c in SCRUB_COLUMNS]
    with _main.writer.using(ctx) as session:
        ids = session.scalars(select(S.id)
                              .where(S.status == "deleted", S.deleted_at < before, S.floating_ip_id.is_(None),
                                     S.project_id.in_(keep), or_(*[c.is_not(None) for c in cols]))
                              .limit(batch_size)).all()
        if not ids:
            return 0
        # SQL NULL (null()), not JSON's null: the row then stops matching the query above
        return session.execute(update(S).where(S.id.in_(ids), S.status == "deleted")
                               .values({c: null() for c in cols})
                               .execution_options(synchronize_session=False)).rowcount


@_retry_on_deadlock
def _purge_templates(ctx, before: datetime.datetime) -> int:
    from sqlalchemy import delete
    with _main.writer.using(ctx) as session:
        used = select(models.Sandbox.template_id).distinct()
        return session.execute(delete(models.Template).where(models.Template.status == "deleted",
                                                             models.Template.updated_at < before,
                                                             models.Template.id.not_in(used))).rowcount


@_retry_on_deadlock
def lease_acquire(ctx, name: str, holder: str, ttl_s: float) -> bool:
    """Take or renew the lease `name` for `holder` when it is free, expired or already the holder's. One winner:
    the update is conditional, and of two first inserts one fails on the primary key."""
    configure()
    now = _now()
    expires = now + datetime.timedelta(seconds=ttl_s)
    with _main.writer.using(ctx) as session:
        n = session.execute(update(models.Lease)
                            .where(models.Lease.name == name,
                                   or_(models.Lease.holder == holder, models.Lease.expires_at < now))
                            .values(holder=holder, expires_at=expires)).rowcount
        if n:
            return True
        if session.get(models.Lease, name) is not None:
            return False                  # someone else holds it and it has not expired
    try:
        with _main.writer.using(ctx) as session:
            session.add(models.Lease(name=name, holder=holder, expires_at=expires))
            session.flush()
        return True
    except db_exc.DBDuplicateEntry:
        return False


def lease_holder(ctx, name: str) -> Optional[str]:
    """Who holds the lease `name` now, or None when nobody does or it expired."""
    configure()
    with _main.reader.using(ctx) as session:
        row = session.get(models.Lease, name)
        return row.holder if row is not None and row.expires_at >= _now() else None


def lease_release(ctx, holder: str) -> int:
    """Give up every lease `holder` holds, so another conductor takes each at its next pass instead of after the
    lease expired (up to 3 x interval + 5 s: 35 s without warm planning when a conductor restarts). Returns how
    many were released."""
    configure()
    with _main.writer.using(ctx) as session:
        return session.execute(delete(models.Lease).where(models.Lease.holder == holder)).rowcount


@_retry_on_deadlock
def host_upsert(ctx, name: str, values: dict[str, Any]) -> dict[str, Any]:
    configure()
    with _main.writer.using(ctx) as session:
        h = session.get(models.Host, name)
        if h is None:
            h = models.Host(name=name)
            session.add(h)
        for k, v in values.items():
            setattr(h, k, v)
        h.last_seen = _now()
        session.flush()
        return to_dict(h)


@_retry_on_deadlock
def host_update(ctx, name: str, values: dict[str, Any]) -> dict[str, Any]:
    """Operator changes (disable/enable); unlike host_upsert it never creates a host and leaves last_seen alone."""
    configure()
    with _main.writer.using(ctx) as session:
        h = session.get(models.Host, name)
        if h is None:
            raise exception.NotFound(f"host {name} not found")
        for k, v in values.items():
            setattr(h, k, v)
        session.flush()
        return to_dict(h)


def status_counts(ctx) -> dict[tuple[str, str], int]:
    """(status, engine) -> number of sandboxes, deleted ones left out (metrics)."""
    configure()
    with _main.reader.using(ctx) as session:
        q = (select(models.Sandbox.status, models.Sandbox.engine, func.count())
             .where(models.Sandbox.status != "deleted")
             .group_by(models.Sandbox.status, models.Sandbox.engine))
        return {(st, eng): n for st, eng, n in session.execute(q).all()}


@_retry_on_deadlock
def host_delete(ctx, name: str) -> None:
    """Remove a host's row (sandredu-manage host delete); the caller checks that nothing lives there."""
    configure()
    with _main.writer.using(ctx) as session:
        h = session.get(models.Host, name)
        if h is None:
            raise exception.NotFound(f"host {name} not found")
        session.delete(h)


def host_list(ctx) -> list[dict[str, Any]]:
    configure()
    with _main.reader.connection.using(ctx) as conn:
        return [_row(h) for h in conn.execute(_HOSTS).all()]


def host_get(ctx, name: str) -> dict[str, Any]:
    configure()
    with _main.reader.connection.using(ctx) as conn:
        h = conn.execute(_HOST_ROW, {"name": name}).first()
    if h is None:
        raise exception.NotFound(f"host {name} not found")
    return _row(h)


# -- sandboxes ------------------------------------------------------------------------------------------------
@_retry_on_deadlock
def sandbox_create(ctx, values: dict[str, Any]) -> dict[str, Any]:
    configure()
    values = dict(values)
    values.setdefault("id", str(uuid.uuid4()))
    if "metadata" in values:
        values["metadata_"] = values.pop("metadata")
    with _main.writer.using(ctx) as session:
        s = models.Sandbox(**values)
        session.add(s)
        session.flush()
        return to_dict(s)


def sandbox_get(ctx, sandbox_id: str, project_id: Optional[str] = None,
                include_deleted: bool = False) -> dict[str, Any]:
    configure()
    with _main.reader.connection.using(ctx) as conn:
        s = conn.execute(_SB_ROW, {"sandbox_id": sandbox_id}).first()
    if s is None or (s.status == "deleted" and not include_deleted) or \
            (project_id is not None and s.project_id != project_id):
        raise exception.SandboxNotFound(id=sandbox_id)
    return _row(s)


def sandbox_list(ctx, project_id: Optional[str] = None, statuses: Optional[list[str]] = None,
                 host: Optional[str] = None, include_warm: bool = False) -> list[dict[str, Any]]:
    configure()
    with _main.reader.using(ctx) as session:
        q = select(models.Sandbox).where(models.Sandbox.status != "deleted")
        if not include_warm:
            q = q.where(models.Sandbox.status != "warm")
        if project_id is not None:
            q = q.where(models.Sandbox.project_id == project_id)
        if statuses:
            q = q.where(models.Sandbox.status.in_(statuses))
        if host:
            q = q.where(models.Sandbox.host == host)
        return [to_dict(s) for s in session.scalars(q.order_by(models.Sandbox.created_at)).all()]



@_retry_on_deadlock
def sandbox_record_floating_ip(ctx, sandbox_id: str, fip_id: str, address: Optional[str], keep: bool) -> bool:
    """Record a floating IP on a running, paused or suspended sandbox, only when it records none or this same one, and never lower
    floating_ip_keep (a request asked without keep_on_delete cannot undo one that asked with it; review of a88dd73).
    True when the row now records it."""
    configure()
    with _main.writer.using(ctx) as session:
        res = session.execute(
            update(models.Sandbox)
            .where(models.Sandbox.id == sandbox_id, models.Sandbox.status.in_(list(LIVE_STATUSES)),
                   or_(models.Sandbox.floating_ip_id.is_(None), models.Sandbox.floating_ip_id == fip_id))
            .values(floating_ip_id=fip_id, floating_ip_address=address,
                    floating_ip_keep=or_(models.Sandbox.floating_ip_keep.is_(True), bool(keep))))
        return res.rowcount == 1


@_retry_on_deadlock
def sandbox_floating_leftover(ctx, sandbox_id: str, fip_id: str) -> bool:
    """A floating IP made for a sandbox that went meanwhile, whose delete failed: its id on the row for the reconciler,
    to be deleted (the caller never got it), only when the row records none."""
    configure()
    with _main.writer.using(ctx) as session:
        res = session.execute(update(models.Sandbox)
                              .where(models.Sandbox.id == sandbox_id, models.Sandbox.floating_ip_id.is_(None))
                              .values(floating_ip_id=fip_id, floating_ip_keep=False))
        return res.rowcount == 1


@_retry_on_deadlock
def sandbox_clear_floating_ip(ctx, sandbox_id: str, fip_id: str) -> bool:
    """Forget the floating IP the conductor handled (deleted or detached), only while the row still records that one:
    an id written meanwhile is another one's, and stays for the reconciler (review of a88dd73)."""
    configure()
    with _main.writer.using(ctx) as session:
        res = session.execute(update(models.Sandbox)
                              .where(models.Sandbox.id == sandbox_id, models.Sandbox.floating_ip_id == fip_id)
                              .values(floating_ip_id=None))
        return res.rowcount == 1


def sandbox_floating_leftovers(ctx, limit: int = 100) -> list[dict[str, Any]]:
    """Deleted sandboxes whose floating IP's delete failed (decision D14): the reconciler tries again."""
    configure()
    with _main.reader.using(ctx) as session:
        q = select(models.Sandbox).where(models.Sandbox.status == "deleted",
                                         models.Sandbox.floating_ip_id.is_not(None)).limit(limit)
        return [to_dict(s) for s in session.scalars(q).all()]

@_retry_on_deadlock
def sandbox_update(ctx, sandbox_id: str, values: dict[str, Any],
                   expected_status: Optional[list[str]] = None, return_row: bool = True,
                   expires_before: Optional[datetime.datetime] = None) -> Optional[dict[str, Any]]:
    """Compare-and-set update: with `expected_status`, only rows in one of those states change; with
    `expires_before`, only a row whose expires_at is before it (the reconciler's delete of an expired sandbox, which
    an extend made meanwhile must win over: sandbox_extend).

    return_row=False skips reading the row back (one round trip less) for callers that already hold it."""
    configure()
    cols = _sb_columns(values)
    params = _sb_update_params(sandbox_id, cols)
    if expected_status:
        params["statuses"] = list(expected_status)
    if expires_before is not None:
        params["expires_before"] = expires_before
    stmt = _sb_update_stmt(tuple(sorted(cols)), statuses=bool(expected_status),
                           expires_before=expires_before is not None)
    with _main.writer.connection.using(ctx) as conn:
        res = conn.execute(stmt, params)
        if res.rowcount != 1:
            s = conn.execute(_SB_ROW, {"sandbox_id": sandbox_id}).first()
            if s is None:
                raise exception.SandboxNotFound(id=sandbox_id)
            raise exception.Conflict(reason=f"sandbox {sandbox_id} is {s.status}, expected {expected_status}")
        if not return_row:
            return None
        return _row(conn.execute(_SB_ROW, {"sandbox_id": sandbox_id}).one())


@ping.retry_unsent
def sandbox_set_running(ctx, sandbox_id: str, values: dict[str, Any]) -> None:
    """A warm create's running write (a claiming row to running, with the create's values): sandbox_update, its
    connection taken without a ping when used a moment ago, run once more when its statement found the connection lost
    (ping.retry_unsent, 3 Dec 2026). A COMMIT that failed so is raised as before: it may have been applied, and a
    second run would find the row running and raise Conflict for a create that succeeded."""
    sandbox_update(ctx, sandbox_id, values, expected_status=["claiming"], return_row=False)


@ping.retry_unsent
def sandbox_get_hot(ctx, sandbox_id: str) -> dict[str, Any]:
    """sandbox_get for a pause's or a resume's path: its connection taken without a ping when used a moment ago, run
    once more when its statement found the connection lost (ping.retry_unsent; redu's speed plan of 4 Dec 2026, R3)."""
    return sandbox_get(ctx, sandbox_id)


@ping.retry_unsent
def sandbox_set_status(ctx, sandbox_id: str, status: str) -> None:
    """A pause's or a resume's status write: no read of the row back (R2: nobody used it), and its connection taken
    without a ping when used a moment ago (R3), as sandbox_set_running's. Writing the same status twice is harmless, so
    the run once more after a lost statement is too."""
    sandbox_update(ctx, sandbox_id, {"status": status}, return_row=False)


# timeout_s is a 32-bit INT column: a lifetime past it (an extend on a cloud without a cap, decision D20) is kept as this
TIMEOUT_S_MAX = 2 ** 31 - 1


@_retry_on_deadlock
def sandbox_extend(ctx, sandbox_id: str, until: Optional[datetime.datetime],
                   began: datetime.datetime) -> tuple[dict[str, Any], Optional[datetime.datetime]]:
    """Keep a running, paused or suspended sandbox until `until`, never sooner than it already ends: expires_at becomes the later
    of the two in one statement, so two extends at once can never shorten it, whatever order they land in. `until`
    None: no end (decision D20). A sandbox with no end (expires_at null) keeps it, whatever `until` says. timeout_s
    follows (seconds from `began`, its claim or its create; 0 for no end). Returns the row and the expires_at it had
    before. Conflict for any other status, SandboxNotFound for no row."""
    configure()
    S = models.Sandbox
    with _main.writer.using(ctx) as session:
        before = session.execute(select(S.expires_at).where(S.id == sandbox_id)).scalar_one_or_none()
        # before D20 a null expires_at took `until` here; no row had one then (every create wrote an end)
        later = None if until is None else case((S.expires_at.is_(None), null()), (S.expires_at < until, until),
                                                else_=S.expires_at)
        res = session.execute(update(S).where(S.id == sandbox_id, S.status.in_(list(LIVE_STATUSES)))
                              .values(expires_at=later).execution_options(synchronize_session=False))
        if res.rowcount != 1:
            s = session.get(S, sandbox_id)
            if s is None:
                raise exception.SandboxNotFound(id=sandbox_id)
            raise exception.Conflict(reason=f"sandbox {sandbox_id} is {s.status}: only a running, paused or suspended "
                                            "sandbox can be extended")
        # a locking read: on InnoDB a plain one comes from the read view the first SELECT fixed, and when another
        # extend's later end made this update change nothing, it read the end from before both, and timeout_s
        # followed that (review of 327a269). SQLite ignores FOR UPDATE; its write lock gives the same answer
        ends = session.execute(select(S.expires_at).where(S.id == sandbox_id).with_for_update()).scalar_one()
        timeout_s = 0 if ends is None else min(TIMEOUT_S_MAX, max(1, int(round((ends - began).total_seconds()))))
        session.execute(update(S).where(S.id == sandbox_id)
                        .values(timeout_s=timeout_s)
                        .execution_options(synchronize_session=False))
        session.expire_all()
        return to_dict(session.get(S, sandbox_id)), before


# -- user snapshots (decision D14) -------------------------------------------------------------------------------
def snapshot_create(ctx, values: dict[str, Any]) -> dict[str, Any]:
    configure()
    with _main.writer.using(ctx) as session:
        s = models.Snapshot(**values)
        session.add(s)
        session.flush()
        return to_dict(s)


def snapshot_get(ctx, snapshot_id: str, include_deleted: bool = False) -> dict[str, Any]:
    configure()
    with _main.reader.using(ctx) as session:
        s = session.get(models.Snapshot, snapshot_id)
        if s is None or (s.status == "deleted" and not include_deleted):
            raise exception.SnapshotNotFound(id=snapshot_id)
        return to_dict(s)


def snapshot_list(ctx, project_id: Optional[str] = None, statuses: Optional[list[str]] = None,
                  host: Optional[str] = None) -> list[dict[str, Any]]:
    configure()
    with _main.reader.using(ctx) as session:
        q = select(models.Snapshot)
        if project_id is not None:
            q = q.where(models.Snapshot.project_id == project_id)
        if statuses:
            q = q.where(models.Snapshot.status.in_(statuses))
        else:
            q = q.where(models.Snapshot.status != "deleted")
        if host is not None:
            q = q.where(models.Snapshot.host == host)
        return [to_dict(s) for s in session.execute(q.order_by(models.Snapshot.created_at)).scalars()]


@_retry_on_deadlock
def snapshot_update(ctx, snapshot_id: str, values: dict[str, Any],
                    expected_status: Optional[list[str]] = None) -> dict[str, Any]:
    """Compare-and-set like sandbox_update: with `expected_status`, only a row in one of those states changes."""
    configure()
    with _main.writer.using(ctx) as session:
        q = update(models.Snapshot).where(models.Snapshot.id == snapshot_id)
        if expected_status:
            q = q.where(models.Snapshot.status.in_(expected_status))
        res = session.execute(q.values(**values))
        if res.rowcount != 1:
            s = session.get(models.Snapshot, snapshot_id)
            if s is None:
                raise exception.SnapshotNotFound(id=snapshot_id)
            raise exception.Conflict(reason=f"snapshot {snapshot_id} is {s.status}")
        session.flush()
        return to_dict(session.get(models.Snapshot, snapshot_id))


def snapshot_count(ctx, project_id: str) -> int:
    """Snapshots a project holds now: what the per-project limit counts. Those being taken or available, and not a
    fork's (taken and used at once, then deleted). A snapshot in error is not counted: its owner can delete it, and one
    whose host is gone could not be deleted, which held the project's limit for good (review of d3b45e6, finding 3)."""
    configure()
    with _main.reader.using(ctx) as session:
        return session.execute(select(func.count()).select_from(models.Snapshot).where(
            models.Snapshot.project_id == project_id, models.Snapshot.status.in_(["creating", "available"]),
            models.Snapshot.fork.is_(False))).scalar_one()


def snapshot_stale(ctx, statuses: list[str], before: datetime.datetime) -> list[dict[str, Any]]:
    """Snapshots in one of `statuses` that have not changed since `before` (a row from before updated_at was kept
    counts from its creation): left there by an API worker that stopped during its call."""
    configure()
    with _main.reader.using(ctx) as session:
        changed = func.coalesce(models.Snapshot.updated_at, models.Snapshot.created_at)
        q = select(models.Snapshot).where(models.Snapshot.status.in_(statuses), changed < before)
        return [to_dict(s) for s in session.execute(q).scalars()]


# -- copies of user snapshots on other hosts (docs/snapshots-any-host.md) ----------------------------------------
def snapshot_copies(ctx, snapshot_id: Optional[str] = None, host: Optional[str] = None,
                    status: Optional[str] = None) -> list[dict[str, Any]]:
    configure()
    C = models.SnapshotCopy
    with _main.reader.using(ctx) as session:
        q = select(C)
        for column, value in ((C.snapshot_id, snapshot_id), (C.host, host), (C.status, status)):
            if value is not None:
                q = q.where(column == value)
        return [to_dict(c) for c in session.execute(q).scalars()]


@_retry_on_deadlock
def snapshot_copy_begin(ctx, snapshot_id: str, host: str) -> bool:
    """A copy of an available snapshot begins on `host`: its row made, or a failed one's taken up again. False when the
    snapshot is not available any more, or a copy is there or under way."""
    configure()
    C = models.SnapshotCopy
    with _main.writer.using(ctx) as session:
        s = session.scalars(select(models.Snapshot).where(models.Snapshot.id == snapshot_id).with_for_update()).first()
        if s is None or s.status != "available" or s.host == host:
            return False
        c = session.get(C, (snapshot_id, host))
        if c is None:
            session.add(C(snapshot_id=snapshot_id, host=host, status="copying"))
            return True
        if c.status != "failed":
            return False
        c.status, c.fault, c.attempts, c.updated_at = "copying", None, c.attempts + 1, models._now()
        return True


@_retry_on_deadlock
def snapshot_copy_end(ctx, snapshot_id: str, host: str, fault: Optional[str], was: str = "copying") -> bool:
    """A copy under way ended: ready, or failed with `fault`; or a ready one (`was`) turned out to be no good, or a failed
    one to be good. False when there is none such (the snapshot was deleted)."""
    configure()
    C = models.SnapshotCopy
    with _main.writer.using(ctx) as session:
        r = session.execute(update(C).where(C.snapshot_id == snapshot_id, C.host == host, C.status == was)
                            .values(status="failed" if fault else "ready", fault=fault, updated_at=models._now()))
        return r.rowcount == 1


@_retry_on_deadlock
def snapshot_copies_delete(ctx, snapshot_id: str, host: Optional[str] = None) -> list[str]:
    """The rows of a snapshot's copies (or of the one on `host`) removed; the hosts they were on, whose files the caller
    has removed."""
    configure()
    C = models.SnapshotCopy
    with _main.writer.using(ctx) as session:
        rows = [c for c in session.scalars(select(C).where(C.snapshot_id == snapshot_id)) if host in (None, c.host)]
        for c in rows:
            session.delete(c)
        return [c.host for c in rows]


@_retry_on_deadlock
def snapshot_host_gone(ctx, host: str) -> int:
    """A host that is decommissioned: its copies' rows go, and a snapshot taken there that has a ready copy elsewhere
    lives on there. Returns how many of those there were."""
    configure()
    C, S = models.SnapshotCopy, models.Snapshot
    with _main.writer.using(ctx) as session:
        for c in session.scalars(select(C).where(C.host == host)):
            session.delete(c)
        moved = 0
        for s in session.scalars(select(S).where(S.host == host, S.status == "available")):
            c = session.scalars(select(C).where(C.snapshot_id == s.id, C.status == "ready").order_by(C.host)).first()
            if c is not None:
                s.host = c.host
                session.delete(c)
                moved += 1
        return moved


@_retry_on_deadlock
def sandbox_volumes_change(ctx, sandbox_id: str,
                           change: Callable[[dict[str, Any]], list[dict[str, Any]]]) -> list[dict[str, Any]]:
    """Change a sandbox's `volumes` under its row's lock: `change(row)` gets the row as it is now and returns the
    new list, or raises (Conflict, NotFound) to change nothing. Attaches and detaches of one sandbox through
    several API workers each see the others' entries (a read, then a write of the whole list, lost one: the
    reason the list is not in `decision`). MariaDB: SELECT ... FOR UPDATE. SQLite: a write first, which takes its
    one writer lock before the read. `change` may run again on a deadlock retry, so it only computes."""
    configure()
    with _main.writer.using(ctx) as session:
        q = select(models.Sandbox).where(models.Sandbox.id == sandbox_id)
        if session.bind.dialect.name == "sqlite":
            session.execute(update(models.Sandbox).where(models.Sandbox.id == sandbox_id)
                            .values(id=models.Sandbox.id).execution_options(synchronize_session=False))
        else:
            q = q.with_for_update()
        s = session.scalars(q).first()
        if s is None:
            raise exception.SandboxNotFound(id=sandbox_id)
        row = to_dict(s)
        if row.get("volumes") is None:
            # a row a conductor from before migration 0008 wrote: its create's volumes, as the API's view shows them
            # (review of 959dca9: a change started from nothing, and the create's volumes went from the list)
            row["volumes"] = [{**{k: v.get(k) for k in ("volume_id", "mount_path", "guest_device", "formatted")},
                               "status": "attached"}
                              for v in ((row.get("decision") or {}).get("volumes_attached") or [])]
        new = [dict(v) for v in change(row)]
        s.volumes = new
        session.flush()
        return new


@_retry_on_deadlock
def sandbox_take_resize(ctx, sandbox_id: str, stale_before: datetime.datetime,
                        statuses: tuple[str, ...] = ("running",)) -> Optional[datetime.datetime]:
    """Take a resize of a running sandbox (docs/elastic.md), or a suspend (statuses running and paused) or a wake
    (suspended) of one (decision D14, item 4): one change of a sandbox's size or memory at a time, whichever, since
    each rewrites its Placement booking. The time written for the one caller whose UPDATE ... WHERE resizing_at IS
    NULL (or older than `stale_before`: a take its API worker left behind) changed the row, else None. Whole seconds,
    as MariaDB's DATETIME keeps them, so the finish can name its own take."""
    configure()
    at = _now().replace(microsecond=0)
    free = or_(models.Sandbox.resizing_at.is_(None), models.Sandbox.resizing_at < stale_before)
    with _main.writer.using(ctx) as session:
        res = session.execute(update(models.Sandbox).where(models.Sandbox.id == sandbox_id,
                                                           models.Sandbox.status.in_(list(statuses)), free)
                              .values(resizing_at=at))
        return at if res.rowcount == 1 else None


@_retry_on_deadlock
def sandbox_finish_resize(ctx, sandbox_id: str, taken_at: datetime.datetime,
                          values: Optional[dict[str, Any]] = None) -> bool:
    """End the resize taken at `taken_at`, writing `values` (the size reached) with it; False when another worker
    took it over since (this one was stale), which then writes nothing."""
    configure()
    with _main.writer.using(ctx) as session:
        res = session.execute(update(models.Sandbox).where(models.Sandbox.id == sandbox_id,
                                                           models.Sandbox.resizing_at == taken_at)
                              .values(resizing_at=None, **(values or {})))
        return res.rowcount == 1


@_retry_on_deadlock
def sandbox_finish_transition(ctx, sandbox_id: str, taken_at: datetime.datetime, status: Optional[str],
                              expected: tuple[str, ...]) -> bool:
    """End a suspend or a wake taken at `taken_at` (sandbox_take_resize), writing `status` with it only while the row
    is still in one of `expected` (a delete that began meanwhile keeps its deleting): True when the status was
    written. The take is given back either way, unless another worker took it over since (this one was stale)."""
    configure()
    S = models.Sandbox
    with _main.writer.using(ctx) as session:
        if status is not None:
            res = session.execute(update(S).where(S.id == sandbox_id, S.resizing_at == taken_at,
                                                  S.status.in_(list(expected)))
                                  .values(resizing_at=None, status=status))
            if res.rowcount == 1:
                return True
        session.execute(update(S).where(S.id == sandbox_id, S.resizing_at == taken_at).values(resizing_at=None))
        return False


@_retry_on_deadlock
def sandbox_take_post_claim(ctx, sandbox_id: str,
                            stale_before: Optional[datetime.datetime] = None) -> Optional[datetime.datetime]:
    """Take a warm claim's post-claim work (move the allocation to the owner, send create.end, tell the seam): True
    for the one caller whose UPDATE ... WHERE post_claim_at IS NULL changed the row. The API's cast and the
    reconciler's late run for a claim whose cast had not come could both pass a read-then-write check and send two
    create.end (known since the second review of 2026-11-07; migration 0006). With `stale_before`, a take older than
    that counts as free too: its conductor stopped before it finished (the reconciler takes it over). Returns the
    time written (whole seconds, as MariaDB's DATETIME keeps it, so a release can name its own take), or None."""
    configure()
    free = models.Sandbox.post_claim_at.is_(None)
    if stale_before is not None:
        free = or_(free, models.Sandbox.post_claim_at < stale_before)
    at = _now().replace(microsecond=0)
    with _main.writer.using(ctx) as session:
        res = session.execute(update(models.Sandbox).where(models.Sandbox.id == sandbox_id, free)
                              .values(post_claim_at=at))
        return at if res.rowcount == 1 else None


@_retry_on_deadlock
def sandbox_release_post_claim(ctx, sandbox_id: str, taken_at: datetime.datetime) -> bool:
    """Give back a take whose work failed, so the reconciler runs it again: only the take made at `taken_at`, not
    one another conductor made since (a take-over of a stale one; seventh review)."""
    configure()
    with _main.writer.using(ctx) as session:
        res = session.execute(update(models.Sandbox).where(models.Sandbox.id == sandbox_id,
                                                           models.Sandbox.post_claim_at == taken_at)
                              .values(post_claim_at=None))
        return res.rowcount == 1


# (host_vcpus, the hosts with a warm VM for this claim) -> those of them it may take one on, the one it should try first in
# front; with a third argument, True: those where a sandbox gets all its CPU in any order (hoststate.ByCpu)
HostOrder = Callable[..., list[str]]


def sandbox_claim_warm(ctx, template_id: str, vcpus: int, memory_mb: int, owner: dict[str, Any],
                       hosts: Optional[list[str]] = None,
                       preplugged: Optional[dict[str, Any]] = None,
                       usage_check: Optional[Callable[[dict[str, int]], Any]] = None,
                       order: Optional[HostOrder] = None) -> Optional[dict[str, Any]]:
    """Atomically take one warm VM of this shape for `owner`. None when no warm VM is free.

    Compare-and-set: UPDATE ... WHERE id = ? AND status = 'warm', and only a rowcount of 1 wins, so two API
    workers can never take the same VM on any database. On MariaDB the candidate SELECT also uses
    FOR UPDATE SKIP LOCKED, so concurrent creates pick different rows instead of colliding.

    `preplugged`: {"network_id", "groups" (the create's security group ids, or None for none named)}: a warm VM already
    on that network of the owner's project with those groups ([seam] warm_on_networks), never another; without it,
    only a warm VM built for no project.

    `usage_check`: the owner project's quota check (quota.claim_check), given the project's live usage as project_usage
    counts it, read in the same statement as the warm VM it would take (decision P40 (a), 3 Dec 2026; before, its own
    statement first), so it runs in the first attempt that finds a warm VM, before that VM's row is written. It raises
    (QuotaExceeded) to stop the claim: that transaction rolls back and nothing is taken. When no attempt finds a warm VM
    it does not run, and the caller counts apart (the API's create: quota.ClaimCheck.ran false, run_apart()). One
    transaction (a checkout, its ping and two rollbacks) less than counting it apart, 2 Dec 2026, and one statement less
    again, 3 Dec 2026.

    `order` ([seam] place_by_cpu, hoststate.by_cpu): in what order to try the hosts with such a VM, given host_vcpus as this
    claim's own transaction reads it, with all in it that was committed before; one it leaves out is not taken from. The best
    CLAIM_ALONE hosts it tries with the host's row locked, and passes over one on which another claim is being made at that
    moment, so claims of the same moment go to different hosts; after them all hosts that give the VM its CPU, in any order
    and shared with other claims. One read more for a claim that takes a VM, one less for one that finds none.
    """
    configure()
    values: dict[str, Any] = {"status": "claiming", "project_id": owner.get("project_id"),
                              "user_id": owner.get("user_id"), "name": owner.get("name"), "claimed_at": _now()}
    for k in ("timeout_s", "expires_at", "decision"):
        if k in owner:
            values[k] = owner[k]
    if "metadata" in owner:
        values["metadata_"] = owner["metadata"]
    # SKIP LOCKED skips warm VMs that other claims hold at that instant. A claim that found none free while warm
    # VMs of the shape still exist tries again once those transactions ended (they last milliseconds): a skipped
    # row may have been locked by a scan that did not take it, or by a claim that rolled back. Defensive: not seen
    # to happen yet (the burst failures of 2026-11-07 on 2025.1 came from a full host, RUNLOG 11:45).
    net: Optional[dict[str, Any]] = None
    if preplugged is not None:
        if not owner.get("project_id") or not preplugged.get("network_id"):
            return None
        net = {"warm_project_id": owner["project_id"], "network_id": preplugged["network_id"],
               "warm_groups": groups_key(preplugged.get("groups"))}
    ran: list[bool] = []

    def check(usage: dict[str, int]) -> Any:
        ran.append(True)
        return usage_check(usage)

    for attempt in range(CLAIM_ATTEMPTS):
        # the check goes with every attempt until one ran it: an attempt that found every warm VM held took none and
        # checked nothing, and the next one may take a VM (never a claim without its check)
        row, busy = _claim_warm_once(ctx, template_id, vcpus, memory_mb, values, hosts, net,
                                     check if usage_check is not None and not ran else None, order)
        if row is not None or not busy:
            return row
        # (with an order it saw all of them held, so they are gone in a commit's time)
        time.sleep(random.uniform(*((0.0005, 0.003) if order is not None else (0.002, 0.01))) * (attempt + 1))
    return None


CLAIM_ATTEMPTS = 4
CLAIM_ALONE = 4      # hosts a claim with an order tries for itself, before it shares one with another claim of the same moment
# what a warm VM's decision says about how it was built, which the warm plans compare with its template's
# and its host's
BUILT_KEYS = ("elastic", "image_generation", "fingerprint", "preplugged")


@ping.retry_unsent
@_retry_on_deadlock
def _claim_warm_once(ctx, template_id: str, vcpus: int, memory_mb: int, values: dict[str, Any],
                     hosts: Optional[list[str]],
                     net: Optional[dict[str, Any]] = None,
                     usage_check: Optional[Callable[[dict[str, int]], Any]] = None,
                     order: Optional[HostOrder] = None) -> tuple[Optional[dict[str, Any]], bool]:
    """One claim transaction: (the claimed row or None, whether warm VMs of the shape exist that were locked). `net`:
    the warm_project_id, network_id and warm_groups of a warm VM on a project's network (sandbox_claim_warm).
    `usage_check`, `order`: see sandbox_claim_warm. Its connection is taken without a ping when used a moment ago, and the
    transaction runs once more when a statement found the connection lost (ping.retry_unsent)."""
    with _main.writer.connection.using(ctx) as conn:
        locking = conn.dialect.name != "sqlite"
        # One row, locked, read through the warm claim's index (_sb_pick_stmt: WARM_INDEX on MySQL and MariaDB). Lock
        # exactly ONE row: FOR UPDATE locks every row it examines (LIMIT 8 locked 8, an ORDER BY outside the index read
        # and locked all matching rows to sort them; burst tests finished 2026-11-07 01:20 and 01:23 UTC). Index order
        # with LIMIT 1 stops at the first row that is not locked. On 2026-11-07 (08:35 UTC, RUNLOG) the whole row read
        # here took 1 of 10 concurrent claims and the id alone 10 of 10, so the row was read by primary key after it;
        # on 2 Dec 2026 the plan, not the columns, turned out to decide it: with the index named, the whole row and the
        # id alone each took 10 of 10, one row locked per claim; under an index_merge MariaDB once chose from a small
        # table's statistics, both took 1 of 10 (MariaDB 11.4.13, RUNLOG). So the row is read here, one round trip
        # less.
        # Without row locks (SQLite) several candidates feed the compare-and-set loop instead.
        params: dict[str, Any] = {"template_id": template_id, "vcpus": vcpus, "memory_mb": memory_mb, **(net or {})}
        if hosts:
            params["hosts"] = list(hosts)
        # all of `hosts` at once, or one after the other, and whether only where no other is being placed at this moment
        ones: list[tuple[Optional[str], bool]] = [(None, False)]
        if order is not None:
            new = _now() - datetime.timedelta(seconds=hostcpu.NEW_S)
            there = conn.execute(_claim_hosts_stmt(net is not None), {**params, "new_since": new}).all()
            have = {h for h, _, _, warm in there if warm and (not hosts or h in hosts)}
            load = {h: (int(n), int(young)) for h, n, young, _ in there}
            ones = [(h, locking) for h in order(load, have)]
            if locking:
                ones = ones[:CLAIM_ALONE] + [(h, False) for h in order(load, have, True)]
        with_usage = usage_check is not None
        if with_usage:
            params["project_id"] = values["project_id"]
        checked = False
        for one, alone in ones:
            for row in conn.execute(_sb_pick_stmt(locking, bool(hosts), preplugged=net is not None, usage=with_usage,
                                                  one=one is not None, alone=alone),
                                    {**params, "host": one} if one else params).all():
                if with_usage and not checked:
                    # The owner's quota, before this VM's row is written: an exception rolls this transaction back, the
                    # row's lock with it. The count is the read project_usage makes, in this transaction's snapshot (a
                    # plain read inside the pick, P40 (a)). Two creates counting at once can both pass, as two separate
                    # counts could: the API's recheck after the claim (quota.recheck) is what holds the limit then, as
                    # before.
                    usage_check(_usage_of(row))
                    checked = True
                # The update below writes only its values, under this row's lock, so the claimed row is this row with
                # them: no read-back after the update.
                sid = row.id
                vals = values
                if "decision" in values:
                    # the warm VM's own record (the range and images it was built for: ConductorManager.plan_warm),
                    # kept beside the claim's under "built", so a claim given back (sandbox_unclaim) is not taken for a
                    # VM of other images or another range and built again (review of 27 Nov, finding 5)
                    own = row.decision
                    built = {k: v for k, v in own.items() if k in BUILT_KEYS} if isinstance(own, dict) else {}
                    if built:
                        vals = {**values, "decision": {**(values["decision"] or {}), "built": built}}
                cols = _as_written(conn, _sb_columns(vals))
                res = conn.execute(_sb_update_stmt(tuple(sorted(cols)), warm=True), _sb_update_params(sid, cols))
                if res.rowcount == 1:
                    claimed = {k: v for k, v in _row(row).items() if k not in USAGE_LABELS}
                    return {**claimed, **_as_read(cols)}, False
        if not locking:
            return None, False
        if order is not None:
            return None, bool(ones)                       # those it counted are held by claims still in flight
        # a plain read takes no locks and waits for none: warm rows it sees are held by claims still in flight
        seen = conn.execute(_sb_pick_stmt(locking, bool(hosts), seen=True, preplugged=net is not None),
                            params).first()
        return None, seen is not None


@_retry_on_deadlock
def sandbox_unclaim(ctx, sandbox_id: str) -> bool:
    """Give a claimed warm VM back before its agent heard of the claim (the claim could not be completed, for example
    the larger disk it asked for does not fit): status warm again, owner fields cleared. False if it is no longer
    claiming."""
    configure()
    with _main.writer.using(ctx) as session:
        # its own record back (what the claim kept under "built"), so the warm plans see how it was built
        cur = session.scalar(select(models.Sandbox.decision).where(models.Sandbox.id == sandbox_id))
        built = cur.get("built") if isinstance(cur, dict) else None
        decision = {"warm": True, "reason": "a claim given back", **built} if isinstance(built, dict) and built \
            else None
        return session.execute(
            update(models.Sandbox)
            .where(models.Sandbox.id == sandbox_id, models.Sandbox.status == "claiming")
            .values(status="warm", project_id=None, user_id=None, name=None, claimed_at=None, timeout_s=None,
                    expires_at=None, decision=decision, metadata_=None)
            .execution_options(synchronize_session=False)).rowcount == 1


def creates_since(ctx, since: datetime.datetime) -> list[dict[str, Any]]:
    """Sandboxes created for a project since `since`, warm claims and cold creates alike, deleted ones too: their
    template, shape, network and path ("warm" or "cold", from the decision), whether a warm VM already on the
    project's network served it ("preplugged", [seam] warm_on_networks), and whether none ever could ("cold_only": from a
    snapshot, or with volumes). Through sandboxes_claimed_idx (0007)."""
    configure()
    with _main.reader.using(ctx) as session:
        q = (select(models.Sandbox.template_id, models.Sandbox.vcpus, models.Sandbox.memory_mb,
                    models.Sandbox.network_id, models.Sandbox.decision)
             .where(models.Sandbox.claimed_at >= since, models.Sandbox.project_id.is_not(None)))
        return [{"template_id": t, "vcpus": c, "memory_mb": m, "network_id": n, "path": (d or {}).get("path"),
                 "preplugged": bool((d or {}).get("preplugged")),
                 "cold_only": bool((d or {}).get("snapshot_id") or (d or {}).get("volumes"))}
                for t, c, m, n, d in session.execute(q).all()]


def warm_counts(ctx, statuses: tuple[str, ...] = ("warm", "building")) -> dict[tuple[str, str, int, int], int]:
    """(host, template_id, vcpus, memory_mb) -> number of warm VMs (ready and, by default, being built), of those built
    for no project (the sandbox network's sets; warm_network_counts counts those on projects' networks).

    The planner counts building ones too (so it does not over-fill); the hosts API reports them separately.
    """
    configure()
    with _main.reader.using(ctx) as session:
        q = (select(models.Sandbox.host, models.Sandbox.template_id, models.Sandbox.vcpus, models.Sandbox.memory_mb,
                    func.count())
             .where(models.Sandbox.status.in_(list(statuses)), models.Sandbox.project_id.is_(None),
                    models.Sandbox.warm_project_id.is_(None))
             .group_by(models.Sandbox.host, models.Sandbox.template_id, models.Sandbox.vcpus,
                       models.Sandbox.memory_mb))
        return {(h, t, c, m): n for h, t, c, m, n in session.execute(q).all()}


_AT_WORK = ("building", "claiming", "running")


# host_vcpus; the sandbox it leaves out is the bind "but", which no id is when none is
_HOST_VCPUS = (select(_SB.c.host, func.sum(_SB.c.vcpus),
                      func.sum(case((_SB.c.claimed_at > bindparam("new_since"), _SB.c.vcpus), else_=0)))
               .where(_SB.c.status.in_(_AT_WORK), _SB.c.project_id.is_not(None), _SB.c.host.is_not(None), _SB.c.id != bindparam("but"))
               .group_by(_SB.c.host))


def _vcpus_now(conn, new_since: datetime.datetime, but: Optional[str]) -> dict[str, tuple[int, int]]:
    return {h: (int(n), int(new)) for h, n, new in conn.execute(_HOST_VCPUS, {"new_since": new_since, "but": but or ""}).all()}


_CLAIM_HOSTS: dict[bool, Any] = {}


def _claim_hosts_stmt(preplugged: bool):
    """What a warm claim that chooses its host goes by, in one read: host, its two numbers as _host_vcpus counts them, and
    how many warm VMs of the claim's shape (_warm_shape) are there."""
    st = _CLAIM_HOSTS.get(preplugged)
    if st is None:
        c, shape = _SB.c, _warm_shape(preplugged)
        work = and_(c.status.in_(_AT_WORK), c.project_id.is_not(None))
        st = _CLAIM_HOSTS[preplugged] = (
            select(c.host, func.sum(case((work, c.vcpus), else_=0)),
                   func.sum(case((and_(work, c.claimed_at > bindparam("new_since")), c.vcpus), else_=0)),
                   func.sum(case((shape, 1), else_=0)))
            .where(c.status.in_([*_AT_WORK, "warm"]), or_(work, shape), c.host.is_not(None)).group_by(c.host))
    return st


def host_vcpus(ctx, new_since: datetime.datetime, but: Optional[str] = None) -> dict[str, tuple[int, int]]:
    """host -> (vCPUs of the projects' sandboxes that run or are being started there, of those among them claimed after
    `new_since`): what placing by CPU counts ([seam] place_by_cpu). `but`: a sandbox that is left out."""
    configure()
    with _main.reader.connection.using(ctx) as conn:
        return _vcpus_now(conn, new_since, but)


_LOCK_HOST = select(_HOST.c.name).where(_HOST.c.name == bindparam("name")).with_for_update()
_LOCK_FREE_HOST = select(_HOST.c.name).where(_HOST.c.name == bindparam("name")).with_for_update(skip_locked=True)


@_retry_on_deadlock
def sandbox_place(ctx, values: dict[str, Any], hosts: list[str], new_since: Optional[datetime.datetime] = None,
                  fits: Optional[Callable[[str, dict[str, tuple[int, int]]], bool]] = None, move: bool = False,
                  wait: bool = False) -> Optional[dict[str, Any]]:
    """The row of a sandbox that starts on the first of `hosts`. `move`: it has a row already, on another host, and that one
    changes (SandboxDestroyed when it is not being built any more).

    With `fits`: on the first of them on which no other is being recorded at this moment, or with `wait` on the first once
    that one is through. None, and nothing written, when there is no such host, or when `fits` says no to that host and to
    what host_vcpus counts by then, this sandbox left out. Creates that record themselves so on one host do it one after the
    other, under a lock of the host's row that lasts for these statements only: each sees all those before it (SQLite: a
    write first, which takes its one writer lock). `fits` may run again on a deadlock retry, so it only computes."""
    configure()
    H, S = models.Host, models.Sandbox
    with _main.writer.using(ctx) as session:
        host: Optional[str] = hosts[0]
        if fits is not None:
            if session.bind.dialect.name == "sqlite":
                session.execute(update(H).where(H.name == host).values(name=H.name).execution_options(synchronize_session=False))
            # before the plain read below, with which MariaDB's snapshot of the transaction begins
            elif wait:
                session.execute(_LOCK_HOST, {"name": host}).first()
            else:
                host = next((h for h in hosts if session.execute(_LOCK_FREE_HOST, {"name": h}).first() is not None), None)
            if host is None or not fits(host, _vcpus_now(session, new_since, values["id"])):
                return None
        there = {"host": host, "decision": {**(values.get("decision") or {}), "host": host}}
        if move:
            s = session.scalars(select(S).where(S.id == values["id"], S.status == "building").with_for_update()).first()
            if s is None:
                raise exception.SandboxDestroyed(id=values["id"], when="before")
            s.host, s.decision = there["host"], there["decision"]
        else:
            s = S(**{("metadata_" if k == "metadata" else k): v for k, v in {**values, **there}.items()})
            session.add(s)
        session.flush()
        return to_dict(s)


@_retry_on_deadlock
def sandbox_unplace(ctx, sandbox_id: str) -> bool:
    """The row of a create that found no host after all goes, as if it had never been (sandbox_place): no agent heard of
    it. False when it is not being built any more (deleted meanwhile)."""
    configure()
    with _main.writer.using(ctx) as session:
        return session.execute(delete(models.Sandbox).where(models.Sandbox.id == sandbox_id, models.Sandbox.status == "building")
                               .execution_options(synchronize_session=False)).rowcount == 1


# what a warm VM on a project's network is planned by ([seam] warm_on_networks): (host, template_id, vcpus, memory_mb,
# warm_project_id, network_id, warm_groups)
NetWarmKey = tuple[str, str, int, int, str, str, str]


def warm_network_rows(ctx, statuses: tuple[str, ...] = ("warm", "building")) -> list[dict[str, Any]]:
    """The warm VMs on projects' networks ([seam] warm_on_networks), ready and being built: rows with warm_project_id,
    still unclaimed."""
    configure()
    with _main.reader.using(ctx) as session:
        q = (select(models.Sandbox)
             .where(models.Sandbox.status.in_(list(statuses)), models.Sandbox.project_id.is_(None),
                    models.Sandbox.warm_project_id.is_not(None))
             .order_by(models.Sandbox.created_at))
        return [to_dict(s) for s in session.scalars(q).all()]


def net_warm_key(row: dict[str, Any]) -> NetWarmKey:
    """The planning key of a warm VM on a project's network (warm_network_rows)."""
    return (row["host"], row["template_id"], row["vcpus"], row["memory_mb"], row["warm_project_id"],
            row["network_id"], row["warm_groups"])


def network_demand(ctx, since: datetime.datetime, sandbox_network: Optional[str],
                   sizes: Optional[dict[str, tuple[int, int]]] = None) -> list[dict[str, Any]]:
    """For each (project, network) that is not the sandbox network and has a live sandbox (running, paused or
    suspended) of that project on it, the shape of its creates there since `since` that a warm VM already on that
    network could serve ([seam] warm_on_networks: no owner's own port, no volumes, not from a snapshot): the template,
    size and groups made most often, the most recent first among equals (a single create of another shape does not
    replace a set the others use). Only creates of their template's own size (`sizes`: template id -> (vcpus,
    memory_mb), as the seam sees the templates; a create of another size never makes the cloud keep VMs of that size
    outside the project's quota: security review of 2 Dec 2026, finding 1), and only groups a live sandbox of the
    project on that network was made with (a set's port never carries a group the project's sandboxes there no longer
    use, which could have been unshared from it since: finding 4). Each: {"project_id", "network_id", "template_id",
    "vcpus", "memory_mb", "groups" (the security group ids named, or None: the project's default group), "creates"
    (such creates there since `since`, all shapes), "claimed_at" (the shape's latest, as text)}. Two reads: the creates
    through sandboxes_claimed_idx (0007), then the live sandboxes of the pairs they name."""
    configure()
    with _main.reader.using(ctx) as session:
        q = (select(models.Sandbox.project_id, models.Sandbox.network_id, models.Sandbox.template_id,
                    models.Sandbox.vcpus, models.Sandbox.memory_mb, models.Sandbox.decision,
                    models.Sandbox.claimed_at)
             .where(models.Sandbox.claimed_at >= since, models.Sandbox.project_id.is_not(None),
                    models.Sandbox.network_id.is_not(None)))
        shapes: dict[tuple[str, str], dict[tuple, list]] = {}
        for pid, nid, tid, vcpus, mem, d, at in session.execute(q).all():
            if nid == sandbox_network:
                continue
            d = d if isinstance(d, dict) else {}
            net = d.get("network") if isinstance(d.get("network"), dict) else {}
            if net.get("port") or d.get("volumes") or d.get("snapshot_id"):
                continue
            groups = net.get("security_groups")
            if groups is not None and not isinstance(groups, list):
                continue
            if sizes is not None and sizes.get(tid) != (vcpus, mem):
                continue
            shape = (tid, vcpus, mem, None if groups is None else tuple(sorted(str(g) for g in groups)))
            seen = shapes.setdefault((pid, nid), {}).setdefault(shape, [0, at])
            seen[0] += 1
            if at is not None and (seen[1] is None or at > seen[1]):
                seen[1] = at
        if not shapes:
            return []
        live = select(models.Sandbox.project_id, models.Sandbox.network_id, models.Sandbox.decision).where(
            models.Sandbox.status.in_(list(LIVE_STATUSES)),
            models.Sandbox.project_id.in_(sorted({p for p, _ in shapes})),
            models.Sandbox.network_id.in_(sorted({n for _, n in shapes})))
        # (project, network) -> the groups its live sandboxes there were made with (None: the default group)
        alive: dict[tuple[str, str], set] = {}
        for p, n, d in session.execute(live).all():
            d = d if isinstance(d, dict) else {}
            net = d.get("network") if isinstance(d.get("network"), dict) else {}
            if net.get("port"):
                alive.setdefault((p, n), set())         # live there, its groups the owner's port's own
                continue
            groups = net.get("security_groups")
            alive.setdefault((p, n), set()).add(
                None if not isinstance(groups, list) else tuple(sorted(str(g) for g in groups)))
    out = []
    for (pid, nid), by_shape in sorted(shapes.items()):
        if (pid, nid) not in alive:
            continue
        in_use = {k: v for k, v in by_shape.items() if k[3] in alive[(pid, nid)]}
        if not in_use:
            continue
        floor = datetime.datetime.min
        (tid, vcpus, mem, groups), (n, at) = max(in_use.items(), key=lambda kv: (kv[1][0], kv[1][1] or floor))
        # claimed_at as text: the view goes to a remote seam as JSON
        out.append({"project_id": pid, "network_id": nid, "template_id": tid, "vcpus": vcpus, "memory_mb": mem,
                    "groups": None if groups is None else list(groups),
                    "creates": sum(v[0] for v in by_shape.values()),
                    "claimed_at": at.isoformat() if isinstance(at, datetime.datetime) else at})
    return out


def recent_projects(ctx, days: int, limit: int) -> list[str]:
    """Projects that made or claimed a sandbox in the last `days` days, the most recent first, at most `limit`: the
    projects whose limits and templates a new API process caches at start (API.warm_up)."""
    configure()
    since = _now() - datetime.timedelta(days=days)
    last = func.max(func.coalesce(_SB.c.claimed_at, _SB.c.created_at))
    q = (select(_SB.c.project_id)
         .where(_SB.c.project_id.is_not(None), or_(_SB.c.claimed_at >= since, _SB.c.created_at >= since))
         .group_by(_SB.c.project_id).order_by(last.desc()).limit(limit))
    with _main.reader.connection.using(ctx) as conn:
        return [pid for (pid,) in conn.execute(q).all()]


def live_network_checks(ctx, sandbox_network: Optional[str], limit: int) -> list[dict[str, Any]]:
    """What a new API process checks ahead at its start (api/app.py _caller_checks_warm): each (project, network) of a
    live sandbox (running, paused or suspended) on a network that is not the sandbox network, with the security groups
    the project's live sandboxes there were made with (their create's `decision.network`, ids), at most `limit` pairs,
    the most recently claimed first. Each: {"project_id", "network_id", "groups" (ids, possibly none)}. One read."""
    configure()
    q = (select(_SB.c.project_id, _SB.c.network_id, _SB.c.decision)
         .where(_SB.c.status.in_(list(LIVE_STATUSES)), _SB.c.project_id.is_not(None), _SB.c.network_id.is_not(None))
         .order_by(func.coalesce(_SB.c.claimed_at, _SB.c.created_at).desc()))
    pairs: dict[tuple[str, str], list[str]] = {}
    with _main.reader.connection.using(ctx) as conn:
        for pid, nid, d in conn.execute(q).all():
            if nid == sandbox_network:
                continue
            groups = pairs.get((pid, nid))
            if groups is None:
                if len(pairs) >= limit:
                    continue
                groups = pairs[(pid, nid)] = []
            net = d.get("network") if isinstance(d, dict) and isinstance(d.get("network"), dict) else {}
            for g in net.get("security_groups") or []:
                if isinstance(g, str) and g not in groups:
                    groups.append(g)
    return [{"project_id": pid, "network_id": nid, "groups": groups} for (pid, nid), groups in pairs.items()]


def project_usage(ctx, project_id: str) -> dict[str, int]:
    """Live usage of a project, for quota checks (oslo.limit usage callback). Built once (_USAGE): it runs on every
    create."""
    configure()
    with _main.reader.connection.using(ctx) as conn:
        return _usage_values(*conn.execute(_USAGE, {"project_id": project_id}).one())


def _usage_values(n, cpu, mem, disk) -> dict[str, int]:
    """_USAGE's row by quota resource name (project_usage, and a warm claim's quota check)."""
    return {"sandboxes": int(n), "sandbox_vcpus": int(cpu), "sandbox_memory_mb": int(mem),
            "sandbox_disk_gb": int(disk)}


_USAGE_STATUSES = ("claiming", "building", "running", "paused", "suspended")
_USAGE = (select(func.count(), func.coalesce(func.sum(_SB.c.vcpus), 0), func.coalesce(func.sum(_SB.c.memory_mb), 0),
                 func.coalesce(func.sum(_SB.c.disk_gb), 0))
          .where(_SB.c.project_id == bindparam("project_id"), _SB.c.status.in_(list(_USAGE_STATUSES))))

# _USAGE's four values as scalar subqueries of a warm claim's locking pick (_sb_pick_stmt usage=True; decision P40 (a),
# 3 Dec 2026). Measured that day in a throwaway MariaDB 11.4.13 (RUNLOG): a scalar subquery of a SELECT ... FOR UPDATE
# SKIP LOCKED reads as the separate count did, a plain read: it locks none of the rows it counts (another transaction
# locked one at once) and skips none that another transaction holds (5 of 5 counted with one of them locked).
# One subquery, its four values in one string ("n,vcpus,memory_mb,disk_gb", parsed by _usage_of): four subqueries
# each read the project's rows, and with 300 live ones the claim was 0.5 ms slower than counting apart (measured 3 Dec
# 2026, tools/measure_create_db.py, RUNLOG).
USAGE_LABEL = "usage_packed"
USAGE_LABELS = (USAGE_LABEL,)
_SBU = _SB.alias("usage_sb")


def _usage_columns() -> list:
    live = and_(_SBU.c.project_id == bindparam("project_id"), _SBU.c.status.in_(list(_USAGE_STATUSES)))
    parts = (func.count(), func.coalesce(func.sum(_SBU.c.vcpus), 0), func.coalesce(func.sum(_SBU.c.memory_mb), 0),
             func.coalesce(func.sum(_SBU.c.disk_gb), 0))
    packed = cast(parts[0], String)
    for part in parts[1:]:
        packed = packed + "," + cast(part, String)
    return [select(packed).select_from(_SBU).where(live).scalar_subquery().label(USAGE_LABEL)]


def _usage_of(row) -> dict[str, int]:
    """_usage_values from a pick's packed usage column."""
    return _usage_values(*(int(float(v)) for v in str(getattr(row, USAGE_LABEL)).split(",")))


# -- sandbox usage (decision D14, item 3; migration 0014) ------------------------------------------------------
USAGE_COUNTERS = ("cpu_seconds", "paused_seconds", "suspended_seconds", "wall_seconds")


def usage_time(value: Any) -> Optional[datetime.datetime]:
    """An ISO 8601 time (`...Z`, an offset, or none, read as UTC) as naive UTC, as the database keeps times; None when
    it is not one."""
    if isinstance(value, datetime.datetime):
        t = value
    elif isinstance(value, str) and value:
        try:
            t = datetime.datetime.fromisoformat(value.strip().replace("Z", "+00:00").replace("z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    if t.tzinfo is not None:
        t = t.astimezone(datetime.timezone.utc).replace(tzinfo=None)
    return t


def _counter(value: Any) -> tuple[bool, Optional[float]]:
    """(valid, value): None is valid and means "not known in this reading" (the stored total stays)."""
    if value is None:
        return True, None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False, None
    v = float(value)
    if v != v or v < 0 or v == float("inf"):
        return False, None
    return True, v


def usage_edge(status: Optional[str], deleted_at: Optional[datetime.datetime]) -> Optional[datetime.datetime]:
    """The last moment a deleted sandbox's usage counts: its delete (deleted_at: the delete's start while it is
    deleting, its end once deleted; both within seconds of the request) plus the clock difference a signed message
    from an agent may have (2 x [data_path] max_skew_s, as the conductor checks). None while it is not deleted."""
    if status not in ("deleting", "deleted") or deleted_at is None:
        return None
    return deleted_at + datetime.timedelta(seconds=2 * CONF.data_path.max_skew_s)


def _clamp_at_delete(stored, sb, edge: datetime.datetime, at: datetime.datetime,
                     since: Optional[datetime.datetime],
                     counters: dict[str, Optional[float]]) -> tuple[datetime.datetime, dict[str, Optional[float]]]:
    """A reading of a deleted sandbox taken after its edge (usage_edge): its VM outlived the delete (its host was down
    or cut off, or the agent's destroy failed, and the host destroyed it when it came back). Nothing after the edge
    counts, so the reading is cut back to what it can have held at the edge, and taken as such: CPU time the last
    reading had not seen yet is still taken (dropping the whole reading would lose it).

    - wall: at most the time from the claim to the edge (without a known claim, the reading's own wall less the time
      it was read after the edge);
    - paused and suspended: at most that wall;
    - CPU: at most every vCPU busy for that wall, and at most the stored CPU time plus every vCPU busy from the stored
      reading to the edge;
    - at: the edge.
    Totals only grow, so the stored ones stay when they are larger (written before this rule existed)."""
    out = dict(counters)
    begin = (stored.since if stored is not None else None) or since or sb.claimed_at
    wall = out.get("wall_seconds")
    if begin is not None:
        limit: Optional[float] = max(0.0, (edge - begin).total_seconds())
    elif wall is not None:
        limit = max(0.0, wall - (at - edge).total_seconds())
    else:
        limit = None
    if limit is not None:
        for k in ("wall_seconds", "paused_seconds", "suspended_seconds"):
            if out.get(k) is not None:
                out[k] = min(out[k], limit)
    cpu = out.get("cpu_seconds")
    if cpu is not None:
        vcpus = sb.vcpus or 1
        if limit is not None:
            cpu = min(cpu, vcpus * limit)
        if stored is not None and stored.at is not None and stored.at <= edge:
            cpu = min(cpu, stored.cpu_seconds + vcpus * (edge - stored.at).total_seconds())
        out["cpu_seconds"] = cpu
    return edge, out


def usage_record(ctx, host: str, entry: dict[str, Any], final: bool = False) -> str:
    """Take one usage reading of a sandbox from the agent on `host` (its periodic tick, or with final=True its owner
    process's last one, at its destroy). What it says is taken only for a sandbox the database places on that host,
    for the owner the database holds; anything else is ignored (a host can never write another host's sandboxes).

    Totals since the claim only ever grow: each counter keeps the larger of the stored and the reading's, and `at` the
    later, so readings that arrive late or twice, or from two agents at once (a restart, two conductors taking two
    casts), never lower them. A final row takes no more periodic readings; a final reading is still taken (one from
    the agent after the conductor froze the row can only raise the totals). A deleted sandbox's readings never count
    past its delete: a reading taken after usage_edge is cut back to the edge first (_clamp_at_delete), periodic or
    final, also on a row the conductor froze. Returns what happened: "inserted", "updated" or "ignored: <why>"."""
    for attempt in range(2):
        try:
            return _usage_record_once(ctx, host, entry, final)
        except db_exc.DBDuplicateEntry:
            # another conductor inserted the first reading at the same moment: this one is an update now
            if attempt:
                raise
    return "ignored: duplicate"                                                # pragma: no cover


@_retry_on_deadlock
def _usage_record_once(ctx, host: str, entry: dict[str, Any], final: bool) -> str:
    configure()
    sid = entry.get("sandbox_id")
    at = usage_time(entry.get("at"))
    if not isinstance(sid, str) or not sid or at is None:
        return "ignored: malformed"
    counters: dict[str, Optional[float]] = {}
    for k in USAGE_COUNTERS:
        ok, v = _counter(entry.get(k))
        if not ok:
            return f"ignored: {k} is not a number of seconds"
        counters[k] = v
    since = usage_time(entry.get("since"))
    now = _now()
    U = models.SandboxUsage
    with _main.writer.using(ctx) as session:
        sb = session.get(models.Sandbox, sid)
        if sb is None:
            return "ignored: no such sandbox"          # its row was purged long ago, or it never existed
        if sb.host != host:
            return "ignored: not on that host"
        if not sb.project_id or entry.get("project_id") != sb.project_id:
            return "ignored: not that owner"
        edge = usage_edge(sb.status, sb.deleted_at)
        if edge is not None and at > edge:
            at, counters = _clamp_at_delete(session.get(U, sid), sb, edge, at, since, counters)

        def grow(col, v: Optional[float]):
            # each SET names its own column only: MariaDB evaluates them left to right and a later one would see an
            # earlier one's new value
            return col if v is None else case((col < v, v), else_=col)

        values: dict[str, Any] = {k: grow(getattr(U, k), v) for k, v in counters.items()}
        values.update(at=case((U.at < at, at), else_=U.at), recorded_at=now, host=host, user_id=sb.user_id,
                      vcpus=sb.vcpus, memory_mb=sb.memory_mb)
        if since is not None:
            values["since"] = func.coalesce(U.since, since)
        q = update(U).where(U.sandbox_id == sid)
        if final:
            values.update(final=True, final_by="agent")
        else:
            q = q.where(U.final == sa_false())
        if session.execute(q.values(**values).execution_options(synchronize_session=False)).rowcount == 1:
            return "updated"
        if session.get(U, sid) is not None:
            return "ignored: final"
        session.add(U(sandbox_id=sid, project_id=sb.project_id, user_id=sb.user_id, host=host, since=since, at=at,
                      final=final, final_by="agent" if final else None, vcpus=sb.vcpus, memory_mb=sb.memory_mb,
                      recorded_at=now, created_at=now, **{k: v or 0.0 for k, v in counters.items()}))
        session.flush()
        return "inserted"


def usage_get(ctx, sandbox_id: str) -> Optional[dict[str, Any]]:
    configure()
    with _main.reader.using(ctx) as session:
        u = session.get(models.SandboxUsage, sandbox_id)
        return to_dict(u) if u is not None else None


def usage_existing(ctx, sandbox_ids: list[str]) -> set[str]:
    """Which of these sandboxes have a usage row."""
    configure()
    U = models.SandboxUsage
    found: set[str] = set()
    with _main.reader.using(ctx) as session:
        for i in range(0, len(sandbox_ids), 500):
            found.update(session.scalars(select(U.sandbox_id).where(U.sandbox_id.in_(sandbox_ids[i:i + 500]))).all())
    return found


def usage_list_query(project_id: str, since: Optional[datetime.datetime] = None):
    """The statement usage_list runs: up to three parts with no OR, each a range of one index, so a read touches only
    the rows it answers, not the project's 90 days of final rows (review of 971255b: the OR of three columns under
    the project_id index read every one of them). Open rows: (project_id, final) of either project index; final rows
    read since: sandbox_usage_project_at_idx; final rows written since: sandbox_usage_project_recorded_idx. A final row
    both read and written since is in two parts; UNION (not UNION ALL) answers it once. Sorted by sandbox id."""
    U = models.SandboxUsage
    open_rows = select(U).where(U.project_id == project_id, U.final == sa_false())
    if since is None:
        return open_rows.order_by(U.sandbox_id)
    q = union(open_rows,
              select(U).where(U.project_id == project_id, U.final == sa_true(), U.at >= since),
              select(U).where(U.project_id == project_id, U.final == sa_true(), U.recorded_at >= since))
    return q.order_by(q.selected_columns.sandbox_id)


def usage_list(ctx, project_id: str, since: Optional[datetime.datetime] = None) -> list[dict[str, Any]]:
    """A project's usage rows that are not final, and those read (`at`) or written (`recorded_at`) at or after `since`.
    The second time matters: a final reading taken just before a reader's last read can reach the database after it,
    with an `at` before that read; by its write it is still in the next answer, so the reader sees the final totals.
    It is also how a reader sees a row the conductor froze: the freeze keeps `at` (when the totals were read) and
    writes `recorded_at`."""
    configure()
    U = models.SandboxUsage
    with _main.reader.using(ctx) as session:
        q = select(U).from_statement(usage_list_query(project_id, since))
        return [to_dict(u) for u in session.scalars(q).all()]


@_retry_on_deadlock
def usage_freeze(ctx, before: datetime.datetime, limit: int = 1000) -> int:
    """Freeze (final) the usage rows of sandboxes deleted before `before`, or whose rows are gone, that never got a
    final reading (their host was down at the delete, or the agent's last cast was lost): their totals are the last
    reading taken. Returns how many."""
    configure()
    U, S = models.SandboxUsage, models.Sandbox
    with _main.writer.using(ctx) as session:
        ids = session.scalars(
            select(U.sandbox_id).outerjoin(S, S.id == U.sandbox_id)
            .where(U.final == sa_false(), or_(S.id.is_(None), and_(S.status == "deleted", S.deleted_at < before)))
            .limit(limit)).all()
        if not ids:
            return 0
        return session.execute(update(U).where(U.sandbox_id.in_(ids), U.final == sa_false())
                               .values(final=True, final_by="conductor", recorded_at=_now())
                               .execution_options(synchronize_session=False)).rowcount


@_retry_on_deadlock
def usage_purge(ctx, before: datetime.datetime, batch_size: int = PURGE_BATCH) -> int:
    """Remove one batch of final usage rows last written before `before` (through sandbox_usage_final_idx)."""
    configure()
    U = models.SandboxUsage
    with _main.writer.using(ctx) as session:
        ids = session.scalars(select(U.sandbox_id).where(U.final == sa_true(), U.recorded_at < before)
                              .limit(batch_size)).all()
        if not ids:
            return 0
        return session.execute(delete(U).where(U.sandbox_id.in_(ids), U.final == sa_true())
                               .execution_options(synchronize_session=False)).rowcount
