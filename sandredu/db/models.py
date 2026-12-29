"""Database models (SQLAlchemy 2.0, MariaDB in Kolla, SQLite in tests)."""

from __future__ import annotations

import datetime

from sqlalchemy import JSON, BigInteger, Boolean, DateTime, Double, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.dialects import mysql
from sqlalchemy import false as sa_false
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)


class Base(DeclarativeBase):
    pass


class Template(Base):
    """A sandbox template: a root filesystem (Glance image) plus a kernel, for one engine."""

    __tablename__ = "templates"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    name: Mapped[str] = mapped_column(String(255), index=True)
    project_id: Mapped[str] = mapped_column(String(64), index=True)
    visibility: Mapped[str] = mapped_column(String(16), default="private")   # private | public
    engine: Mapped[str] = mapped_column(String(32), default="firecracker")
    rootfs_image_id: Mapped[str | None] = mapped_column(String(36), nullable=True)   # Glance image
    kernel_image_id: Mapped[str | None] = mapped_column(String(36), nullable=True)   # Glance image (aki)
    local_path: Mapped[str | None] = mapped_column(String(1024), nullable=True)      # pre-seeded on hosts
    boot_args: Mapped[str] = mapped_column(Text, default="")
    warmup: Mapped[list | None] = mapped_column(JSON, nullable=True)                 # argv run before snapshot
    vcpus: Mapped[int] = mapped_column(Integer, default=1)
    memory_mb: Mapped[int] = mapped_column(Integer, default=512)
    disk_gb: Mapped[int] = mapped_column(Integer, default=4)
    status: Mapped[str] = mapped_column(String(16), default="active")
    extra: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime.datetime] = mapped_column(DateTime, default=_now)
    updated_at: Mapped[datetime.datetime | None] = mapped_column(DateTime, nullable=True, onupdate=_now)
    __table_args__ = (UniqueConstraint("project_id", "name", name="uniq_templates0project_id0name"),)


class Host(Base):
    """A host running sandredu-agent."""

    __tablename__ = "hosts"
    name: Mapped[str] = mapped_column(String(255), primary_key=True)
    engines: Mapped[list | None] = mapped_column(JSON, nullable=True)
    fingerprints: Mapped[dict | None] = mapped_column(JSON, nullable=True)     # engine -> host fingerprint
    compute_rp_uuid: Mapped[str | None] = mapped_column(String(36), nullable=True)
    sandredu_rp_uuid: Mapped[str | None] = mapped_column(String(36), nullable=True)
    capacity: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    snapshots: Mapped[dict | None] = mapped_column(JSON, nullable=True)        # template id -> snapshot state
    data_url: Mapped[str | None] = mapped_column(String(255), nullable=True)   # agent's direct data path (P14)
    # "<template id>:<vcpus>c<memory_mb>m" -> {"failures", "retry_at"}: warm builds paused after failures (issue #7)
    warm_backoff: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    disabled: Mapped[bool] = mapped_column(Boolean, default=False)
    last_seen: Mapped[datetime.datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime.datetime] = mapped_column(DateTime, default=_now)


class Sandbox(Base):
    """One sandbox. Warm VMs are rows too (status `warm`, no owner yet); a create claims one."""

    __tablename__ = "sandboxes"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    project_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    user_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    template_id: Mapped[str] = mapped_column(String(36), index=True)
    engine: Mapped[str] = mapped_column(String(32))
    host: Mapped[str | None] = mapped_column(String(255), nullable=True, index=True)
    vcpus: Mapped[int] = mapped_column(Integer)
    memory_mb: Mapped[int] = mapped_column(Integer)
    disk_gb: Mapped[int] = mapped_column(Integer)
    # warm | building | claiming | running | paused | suspended | deleting | deleted | error
    status: Mapped[str] = mapped_column(String(16), index=True)
    network_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    port_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    ip_address: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # a floating IP sandredu made for it with the owner's token (decision D14; migration 0011): deleted with the
    # sandbox (or detached and left to the owner, floating_ip_keep), and kept on the deleted row until that succeeded,
    # so the reconciler can try again
    floating_ip_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    floating_ip_address: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # asked with keep_on_delete: the sandbox's delete detaches its floating IP and leaves it in the owner's project
    # (the owner releases it once nothing forwards to it), instead of deleting it
    floating_ip_keep: Mapped[bool] = mapped_column(Boolean, default=False, server_default=sa_false())
    timeout_s: Mapped[int | None] = mapped_column(Integer, nullable=True)
    expires_at: Mapped[datetime.datetime | None] = mapped_column(DateTime, nullable=True)
    metadata_: Mapped[dict | None] = mapped_column("metadata", JSON, nullable=True)
    decision: Mapped[dict | None] = mapped_column(JSON, nullable=True)   # what the seam decided, and why
    # Cinder volumes attached (docs/volumes.md): {volume_id, mount_path, status, guest_device, formatted, fault},
    # changed under the row's lock only (db.sandbox_volumes_change), never with `decision`, which other writers
    # replace whole (migration 0008)
    volumes: Mapped[list | None] = mapped_column(JSON, nullable=True)
    fault: Mapped[str | None] = mapped_column(Text, nullable=True)
    timings: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime.datetime] = mapped_column(DateTime, default=_now)
    claimed_at: Mapped[datetime.datetime | None] = mapped_column(DateTime, nullable=True)
    # when a conductor took a warm claim's post-claim work (allocation to the owner, create.end): taken once
    # (sandbox_take_post_claim), so create.end goes out once (migration 0006)
    post_claim_at: Mapped[datetime.datetime | None] = mapped_column(DateTime, nullable=True)
    # when an API worker took a resize of it (docs/elastic.md): one at a time (sandbox_take_resize; migration 0009)
    resizing_at: Mapped[datetime.datetime | None] = mapped_column(DateTime, nullable=True)
    deleted_at: Mapped[datetime.datetime | None] = mapped_column(DateTime, nullable=True)
    # A warm VM plugged into a project's own network ([seam] warm_on_networks, docs/warm-networks.md section 11;
    # migration 0017): the project it was built for (its port is in that project; its row has no owner until a create
    # of that project claims it) and the security groups its port carries (db.groups_key). Null on every other row.
    warm_project_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    warm_groups: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # the warm claim's index (migration 0017 replaced sandboxes_warm_idx): a claim on the sandbox network asks
    # warm_project_id IS NULL, one onto a project's network all seven columns: both are index range reads
    __table_args__ = (Index("sandboxes_warm_net_idx", "status", "template_id", "vcpus", "memory_mb", "warm_project_id",
                            "network_id", "warm_groups"),
                      # a claim on one host ([seam] place_by_cpu; migration 0018)
                      Index("sandboxes_warm_host_idx", "status", "template_id", "vcpus", "memory_mb", "warm_project_id",
                            "host"),
                      Index("sandboxes_deleted_idx", "status", "deleted_at"),
                      Index("sandboxes_claimed_idx", "claimed_at"))


class Snapshot(Base):
    """A user snapshot of a sandbox (decision D14): its memory and disks, kept on the host it was taken on (a memory
    snapshot restores only on a CPU like that host's), from which new sandboxes start. A fork is one taken and used
    at once, then deleted."""

    __tablename__ = "snapshots"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    project_id: Mapped[str] = mapped_column(String(64), index=True)
    user_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    sandbox_id: Mapped[str] = mapped_column(String(36), index=True)       # the sandbox it was taken of
    template_id: Mapped[str] = mapped_column(String(36))
    engine: Mapped[str] = mapped_column(String(32))
    host: Mapped[str] = mapped_column(String(255), index=True)
    host_fingerprint: Mapped[str | None] = mapped_column(String(255), nullable=True)
    vcpus: Mapped[int] = mapped_column(Integer)
    memory_mb: Mapped[int] = mapped_column(Integer)
    disk_gb: Mapped[int] = mapped_column(Integer)
    # on the host's disk: 64 bits, as the memory file alone of a 2 GiB sandbox is past a 32-bit integer (review of
    # d3b45e6, finding 1)
    size_bytes: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    # creating | available | deleting | deleted | error
    status: Mapped[str] = mapped_column(String(16), index=True)
    fault: Mapped[str | None] = mapped_column(Text, nullable=True)
    # a fork's snapshot (taken and used at once, then deleted): not counted against the project's snapshots
    fork: Mapped[bool] = mapped_column(Boolean, default=False, server_default=sa_false())
    created_at: Mapped[datetime.datetime] = mapped_column(DateTime, default=_now)
    # the last change of status: how the conductor tells a snapshot left in creating or deleting by a stopped API
    # worker from one still under way
    updated_at: Mapped[datetime.datetime | None] = mapped_column(DateTime, nullable=True, default=_now, onupdate=_now)
    deleted_at: Mapped[datetime.datetime | None] = mapped_column(DateTime, nullable=True)


class SnapshotCopy(Base):
    """A copy of a user snapshot on another host than the one it was taken on (docs/snapshots-any-host.md): sandboxes
    start from it there once it is ready. Goes with the snapshot's delete."""

    __tablename__ = "snapshot_copies"
    snapshot_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    host: Mapped[str] = mapped_column(String(255), primary_key=True, index=True)
    status: Mapped[str] = mapped_column(String(16))                       # copying | ready | failed
    attempts: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    fault: Mapped[str | None] = mapped_column(Text, nullable=True)
    updated_at: Mapped[datetime.datetime] = mapped_column(DateTime, default=_now, onupdate=_now)


# a time to the microsecond on MariaDB too, whose DATETIME keeps whole seconds unless asked (usage times are compared
# with a reader's `since`)
PreciseDateTime = DateTime().with_variant(mysql.DATETIME(fsp=6), "mysql", "mariadb")


class SandboxUsage(Base):
    """What a claimed sandbox used since its claim (decision D14, item 3; GET /v1/sandboxes/{id}/usage and GET
    /v1/usage), as its owner process counted it: cumulative totals written by the conductor at every usage tick of the
    agent and at the sandbox's destroy (final), so they outlive the VM, an agent restart and the sandbox's delete and
    its row's purge (migration 0014). Totals only ever grow, and a final row no longer changes, except that a final
    reading from the agent that comes after the conductor froze the row is still taken (it can only raise them). No
    reading counts past the sandbox's delete (db.usage_edge): one taken later is cut back to it."""

    __tablename__ = "sandbox_usage"
    sandbox_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(64), index=True)
    user_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    host: Mapped[str | None] = mapped_column(String(255), nullable=True)
    since: Mapped[datetime.datetime | None] = mapped_column(PreciseDateTime, nullable=True)   # the claim
    at: Mapped[datetime.datetime] = mapped_column(PreciseDateTime)          # when the owner process read the totals
    final: Mapped[bool] = mapped_column(Boolean, default=False, server_default=sa_false())
    vcpus: Mapped[int | None] = mapped_column(Integer, nullable=True)
    memory_mb: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # 64-bit floats: a month of seconds with milliseconds has ten digits, more than a MariaDB FLOAT keeps
    cpu_seconds: Mapped[float] = mapped_column(Double, default=0.0)
    paused_seconds: Mapped[float] = mapped_column(Double, default=0.0)
    suspended_seconds: Mapped[float] = mapped_column(Double, default=0.0)
    wall_seconds: Mapped[float] = mapped_column(Double, default=0.0)
    # who froze it: "agent" (its owner process's last reading) or "conductor" (no final reading came in time)
    final_by: Mapped[str | None] = mapped_column(String(16), nullable=True)
    recorded_at: Mapped[datetime.datetime] = mapped_column(PreciseDateTime, default=_now)   # last written (our clock)
    created_at: Mapped[datetime.datetime] = mapped_column(DateTime, default=_now)
    # the purge's (final, recorded_at), and GET /v1/usage's: a project's open rows and its final ones read or written
    # since a time, each a range of one index (db.usage_list; migration 0015)
    __table_args__ = (Index("sandbox_usage_final_idx", "final", "recorded_at"),
                      Index("sandbox_usage_project_at_idx", "project_id", "final", "at"),
                      Index("sandbox_usage_project_recorded_idx", "project_id", "final", "recorded_at"))


class TemplateBuild(Base):
    """A template built from a container image (docs/oci-templates.md): its request, where it is, its log and what it
    made. The conductor that runs it writes it; any API process answers for it (migration 0016)."""

    __tablename__ = "template_builds"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(64), index=True)
    user_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    name: Mapped[str] = mapped_column(String(255))                      # the template it registers
    image: Mapped[str] = mapped_column(String(512))                     # the reference as asked
    status: Mapped[str] = mapped_column(String(16), default="queued")
    digest: Mapped[str | None] = mapped_column(String(80), nullable=True)
    params: Mapped[dict | None] = mapped_column(JSON, nullable=True)     # vcpus, memory_mb, disk_gb
    conductor: Mapped[str | None] = mapped_column(String(255), nullable=True)
    template_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    rootfs_image_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    error: Mapped[str | None] = mapped_column(String(255), nullable=True)
    log: Mapped[str | None] = mapped_column(Text, nullable=True)
    sizes: Mapped[dict | None] = mapped_column(JSON, nullable=True)      # download, unpacked, rootfs bytes; files
    cancel: Mapped[bool] = mapped_column(Boolean, default=False, server_default=sa_false())
    created_at: Mapped[datetime.datetime] = mapped_column(DateTime, default=_now)
    updated_at: Mapped[datetime.datetime | None] = mapped_column(DateTime, nullable=True, onupdate=_now)
    started_at: Mapped[datetime.datetime | None] = mapped_column(DateTime, nullable=True)
    finished_at: Mapped[datetime.datetime | None] = mapped_column(DateTime, nullable=True)


class Lease(Base):
    """Which conductor runs a periodic task while several run (Kolla puts one on every controller): warm planning
    and reconciliation each have one holder, renewed every pass, taken over when it expires."""

    __tablename__ = "leases"

    name: Mapped[str] = mapped_column(String(64), primary_key=True)
    holder: Mapped[str] = mapped_column(String(255), nullable=False)
    expires_at: Mapped[datetime.datetime] = mapped_column(DateTime, nullable=False)
