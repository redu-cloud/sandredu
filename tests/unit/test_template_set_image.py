"""A live template's root filesystem replaced in place (sandredu-manage template set-image): its id and name stay,
its hosts' snapshots carry its images' generation (a new one for new images, none for images never replaced), and
the warm plans replace its warm VMs built from the old images; running sandboxes keep theirs. A new image passes the
rules a template's create applies, with the template's own project as the caller."""

import time
import uuid

import pytest

from sandredu.agent.templates import TemplateStore
from sandredu.cmd import manage
from sandredu.common import context, exception, glance
from sandredu.db import api as db
from tests.unit.test_api_flow import call, stack, wait_warm  # noqa: F401  (stack is a fixture)
from tests.unit.test_suspend import _sandbox, _shim

def _ctx():
    return context.get_admin_context()


def _uuid():
    return str(uuid.uuid4())


@pytest.fixture
def images(stack, monkeypatch):
    """A fake Glance: id -> image. The agent "downloads" an image by writing its id into the file."""
    known = {}

    def image(image_id):
        if image_id not in known:
            raise exception.NotFound(f"image {image_id} not found")
        return known[image_id]

    monkeypatch.setattr(glance, "image", image)
    monkeypatch.setattr(glance, "member_status", lambda i, p: known[i].get("_member", "pending"))
    stack["agent"].templates.glance_download = lambda image_id, dest: dest.write_text(image_id)

    def add(owner="p1", visibility="private", disk_format="raw", status="active", member=None):
        i = _uuid()                         # set-image takes Glance ids only
        known[i] = {"id": i, "owner": owner, "visibility": visibility, "disk_format": disk_format,
                    "status": status, **({"_member": member} if member else {})}
        return i
    add.known = known
    return add


def _node(stack, images):
    """A public template "node" of project p1 booting Glance images, with its warm VMs ready."""
    rootfs, kernel = images(), images()
    st, body = call(stack["app"], "POST", "/v1/templates", {"name": "node", "engine": "fake", "rootfs_image_id": rootfs,
                                                            "kernel_image_id": kernel, "vcpus": 1, "memory_mb": 512,
                                                            "visibility": "public"}, roles="admin,member,reader")
    assert st == 201, body
    stack["conductor"].plan_warm()
    wait_warm(2)
    return db.template_get(_ctx(), body["template"]["id"])


def _warm(stack):
    return [s for s in db.sandbox_list(_ctx(), statuses=["warm"], include_warm=True) if s.get("project_id") is None]


def test_set_image_replaces_the_images_in_place_and_names_their_generation(stack, images):
    t = _node(stack, images)
    rootfs, kernel = images(), images()
    out = manage.template_set_image(_ctx(), t["id"], rootfs, kernel)
    row = db.template_get(_ctx(), t["id"])
    assert row["id"] == t["id"] and row["name"] == "node"
    assert (row["rootfs_image_id"], row["kernel_image_id"]) == (rootfs, kernel)
    gen = manage.image_generation(rootfs, kernel)
    assert row["extra"]["image_generation"] == gen and out["after"]["generation"] == gen
    assert out["before"] == {"rootfs": t["rootfs_image_id"], "kernel": t["kernel_image_id"], "generation": None}
    # back: the old images, another generation (hosts build snapshots again; nothing else changes)
    back = manage.template_set_image(_ctx(), t["id"], t["rootfs_image_id"], t["kernel_image_id"])
    assert back["after"]["generation"] == manage.image_generation(t["rootfs_image_id"], t["kernel_image_id"]) != gen
    # the kernel it has when none is given
    same_kernel = manage.template_set_image(_ctx(), t["id"], rootfs)
    assert same_kernel["after"]["kernel"] == t["kernel_image_id"]
    with pytest.raises(exception.Invalid):
        manage.template_set_image(_ctx(), t["id"], "not-an-image")
    db.template_update(_ctx(), t["id"], {"status": "deleted"})
    with pytest.raises(exception.Conflict):
        manage.template_set_image(_ctx(), t["id"], rootfs)


def test_a_new_image_must_be_one_the_templates_project_could_use(stack, images):
    t = _node(stack, images)
    refused = {
        "unknown": _uuid(),
        "queued": images(status="queued"),
        "qcow2": images(disk_format="qcow2"),
        "another project's private image": images(owner="p2"),
        "shared with p1, not accepted": images(owner="p2", visibility="shared", member="pending"),
    }
    for why, image_id in refused.items():
        with pytest.raises(exception.Invalid):
            manage.template_set_image(_ctx(), t["id"], image_id)
        assert db.template_get(_ctx(), t["id"])["rootfs_image_id"] == t["rootfs_image_id"], why
    for image_id in (images(), images(owner="p2", visibility="public"),
                     images(owner="p2", visibility="shared", member="accepted")):
        assert manage.template_set_image(_ctx(), t["id"], image_id)["after"]["rootfs"] == image_id
    # a kernel the template has already is not looked up again (here: gone from Glance meanwhile)
    kernel = db.template_get(_ctx(), t["id"])["kernel_image_id"]
    images.known.pop(kernel)
    assert manage.template_set_image(_ctx(), t["id"], images())["after"]["kernel"] == kernel
    with pytest.raises(exception.Invalid):                   # a kernel image must be raw or aki
        manage.template_set_image(_ctx(), t["id"], images(), images(disk_format="qcow2"))


def test_a_template_booting_local_files_has_no_images_to_replace(stack, images):
    st, body = call(stack["app"], "POST", "/v1/templates", {"name": "local", "engine": "fake",
                                                            "local_path": str(stack["tdir"]), "visibility": "public"},
                    roles="admin,member,reader")
    assert st == 201, body
    with pytest.raises(exception.Invalid):
        manage.template_set_image(_ctx(), body["template"]["id"], images())


def test_the_generation_is_not_given_through_the_api(stack, images):
    st, r = call(stack["app"], "POST", "/v1/templates",
                 {"name": "forged", "engine": "fake", "rootfs_image_id": images(), "kernel_image_id": images(),
                  "extra": {"image_generation": "abc123abc123"}})
    assert st == 400 and "extra.image_generation" in r["errors"][0]["detail"], r


def test_a_snapshots_key_is_unchanged_for_images_never_replaced_and_new_for_new_ones(tmp_path):
    import hashlib

    store = TemplateStore.__new__(TemplateStore)
    t = {"id": "6f1c2a10-0000-4000-8000-000000000001", "extra": {"warm": 1}}
    key = store.snapshot_key(t, 1, 1024, False, "fp1")
    # the key's form before generations: what every host has on disk now, so no snapshot is built again at the deploy
    full = f"{t['id']}-1c1024m-nonet-fp1"
    assert key == f"{t['id'][:8]}-1c1024m-x-{hashlib.sha256(full.encode()).hexdigest()[:10]}"
    t2 = {**t, "extra": {"warm": 1, "image_generation": "abc123abc123"}}
    t3 = {**t, "extra": {"warm": 1, "image_generation": "def456def456"}}
    assert len({key, store.snapshot_key(t2, 1, 1024, False, "fp1"), store.snapshot_key(t3, 1, 1024, False, "fp1")}) == 3


def test_warm_vms_built_from_the_old_images_are_replaced_and_running_sandboxes_keep_theirs(stack, images):
    t = _node(stack, images)
    sid = _sandbox(stack)                                       # running from the old images
    stack["conductor"].plan_warm()
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and len([s for s in _warm(stack) if s["status"] == "warm"]) < 2:
        time.sleep(0.05)
    old = {s["id"] for s in _warm(stack)}
    assert old and all((s.get("decision") or {}).get("image_generation") is None for s in _warm(stack))
    store = stack["agent"].templates
    assert (store.idir / t["rootfs_image_id"] / "rootfs.ext4").read_text() == t["rootfs_image_id"]
    new_rootfs = images()
    out = manage.template_set_image(_ctx(), t["id"], new_rootfs)
    gen = out["after"]["generation"]
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        stack["conductor"].plan_warm()
        warm = _warm(stack)
        if warm and not ({s["id"] for s in warm} & old) and \
                all((s.get("decision") or {}).get("image_generation") == gen for s in warm) and \
                len([s for s in warm if s["status"] == "warm"]) >= 2:
            break
        time.sleep(0.1)
    warm = _warm(stack)
    assert not ({s["id"] for s in warm} & old), "warm VMs from the old images are still there"
    assert warm and all((s.get("decision") or {}).get("image_generation") == gen for s in warm)
    # the host fetched the new image for the new snapshot
    assert (store.idir / new_rootfs / "rootfs.ext4").read_text() == new_rootfs
    # the sandbox from before goes on, untouched
    assert db.sandbox_get(_ctx(), sid)["status"] == "running" and _shim(stack, sid).state == "running"
    st, r = call(stack["app"], "POST", f"/v1/sandboxes/{sid}/exec", {"argv": ["echo", "still"]})
    assert st == 200 and r["stdout"] == "still\n", r
    # a create now gets one of the warm VMs built from the new images
    fresh = {s["id"] for s in warm if s["status"] == "warm"}
    st, r = call(stack["app"], "POST", "/v1/sandboxes", {"template": "node"})
    assert st == 201, r
    stack["app"].drain()
    assert r["sandbox"]["timings"]["path"] == "warm" and r["sandbox"]["id"] in fresh, r


def test_a_template_built_from_a_container_image_keeps_its_image(stack, images):
    # its delete deletes its root filesystem's image and the project's cap counts that image (review of 27 Nov,
    # finding 6): set-image never puts another image under it
    t = _node(stack, images)
    db.template_update(_ctx(), t["id"], {"extra": {"source": {"build": "b1", "rootfs_bytes": 1}}})
    with pytest.raises(exception.Invalid):
        manage.template_set_image(_ctx(), t["id"], images())
    assert db.template_get(_ctx(), t["id"])["rootfs_image_id"] == t["rootfs_image_id"]


def test_a_warm_vm_a_claim_gives_back_keeps_its_record_and_is_not_built_again(stack, images):
    # a create whose larger disk does not fit, or whose network move is refused, gives its warm VM back
    # (db.sandbox_unclaim); its decision was the claim's, so the warm plans took it for a VM of other images (or of
    # another range) and built it again (review of 27 Nov, finding 5)
    t = _node(stack, images)
    manage.template_set_image(_ctx(), t["id"], images())
    t = db.template_get(_ctx(), t["id"])
    gen = t["extra"]["image_generation"]
    vm = db.sandbox_create(_ctx(), {"id": _uuid(), "template_id": t["id"], "engine": "fake", "host": "node1",
                                    "vcpus": 7, "memory_mb": 777, "disk_gb": 1, "status": "warm",
                                    "decision": {"warm": True, "reason": "test", "elastic": None,
                                                 "image_generation": gen, "fingerprint": "fake-cpu-1"}})
    db.host_update(_ctx(), "node1", {"fingerprints": {"fake": "fake-cpu-1"}})        # [firecracker] cpu_template is set
    owner = {"project_id": "p1", "user_id": "u", "name": "n", "decision": {"size": {}, "path": "warm",
                                                                              "elastic": None}}
    claimed = db.sandbox_claim_warm(_ctx(), t["id"], 7, 777, owner)
    assert claimed["id"] == vm["id"] and claimed["decision"]["path"] == "warm"
    assert claimed["decision"]["built"] == {"elastic": None, "image_generation": gen, "fingerprint": "fake-cpu-1"}
    assert db.sandbox_unclaim(_ctx(), vm["id"])
    row = db.sandbox_get(_ctx(), vm["id"])
    assert row["status"] == "warm" and row["project_id"] is None
    assert row["decision"] == {"warm": True, "reason": "a claim given back", "elastic": None, "image_generation": gen,
                               "fingerprint": "fake-cpu-1"}
    stale, _ = stack["conductor"]._warm_generations(_ctx(), {t["id"]: t}, stack["conductor"].view(_ctx()))
    assert vm["id"] not in {s["id"] for rows in stale.values() for s in rows}
    # a claim of a warm VM from before the record (no decision of its own): given back as before, with none
    old = db.sandbox_create(_ctx(), {"id": _uuid(), "template_id": t["id"], "engine": "fake", "host": "node1",
                                     "vcpus": 6, "memory_mb": 666, "disk_gb": 1, "status": "warm", "decision": None})
    assert db.sandbox_claim_warm(_ctx(), t["id"], 6, 666, owner)["id"] == old["id"]
    assert db.sandbox_unclaim(_ctx(), old["id"]) and db.sandbox_get(_ctx(), old["id"])["decision"] is None
    for sid in (vm["id"], old["id"]):
        db.sandbox_update(_ctx(), sid, {"status": "deleted"}, return_row=False)
