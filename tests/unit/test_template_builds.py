"""Template builds through the API and a conductor (docs/oci-templates.md): a fake registry on localhost (Docker Hub's
token flow, an index, blobs redirected to another host), a fake Glance, and the real API, conductor and builder."""

import base64
import http.server
import json
import threading
import time

import pytest

from sandredu.common import context
from sandredu.conf import CONF
from sandredu.db import api as db
from sandredu.templates import oci
from sandredu.templates import service as tservice
from tests.unit import oci_fixtures as fx
from tests.unit.test_api_flow import call, stack  # noqa: F401  (stack is a fixture)


class FakeRegistry:
    """A registry with a bearer token flow, an optional private repository (basic credentials for the token) and an
    option to send blobs to a CDN on another host name. Records what each request carried."""

    def __init__(self, images: dict, cdn: bool = False, private: bool = False, realm: str = "",
                 token_status: int = 200, redirect_manifests_to: str = "", token_redirect: str = ""):
        self.images = images            # "repo:tag" -> fx.image(...)
        self.cdn = cdn
        self.private = private
        self.realm = realm              # the login URL its challenge names (default: its own /token)
        self.token_status = token_status
        self.redirect_manifests_to = redirect_manifests_to
        self.token_redirect = token_redirect      # its login answers with a redirect there
        self.seen: list[tuple[str, str, dict]] = []
        reg = self

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, status, body=b"", headers=None):
                self.send_response(status)
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):  # noqa: N802
                host = self.headers.get("Host", "")
                reg.seen.append((host, self.path, dict(self.headers)))
                if self.path.startswith("/page"):          # any web page: 200, HTML, no login
                    return self._send(200, b"<html>a page</html>", {"Content-Type": "text/html"})
                if self.path.startswith("/token") and reg.token_redirect:
                    return self._send(302, headers={"Location": reg.token_redirect})
                if self.path.startswith("/token"):
                    if reg.private and self.headers.get("Authorization") != "Basic " + base64.b64encode(
                            b"regbot:s3cret").decode():
                        return self._send(401)
                    if reg.token_status != 200:
                        return self._send(reg.token_status)
                    return self._send(200, json.dumps({"token": "good-token"}).encode())
                if self.path.startswith("/cdn/"):
                    d = self.path[len("/cdn/"):]
                    for img in reg.images.values():
                        if d in img["blobs"]:
                            return self._send(200, img["blobs"][d])
                    return self._send(404)
                if self.headers.get("Authorization") != "Bearer good-token":
                    realm = reg.realm or f"http://{self.headers.get('Host')}/token"     # on its own host
                    return self._send(401, headers={"WWW-Authenticate": f'Bearer realm="{realm}",service="fake"'})
                parts = self.path.split("/")      # /v2/<repo...>/manifests/<ref> or /blobs/<digest>
                kind, ref = parts[-2], parts[-1]
                repo = "/".join(parts[2:-2])
                if kind == "manifests":
                    if reg.redirect_manifests_to:
                        return self._send(307, headers={"Location": reg.redirect_manifests_to})
                    if ref.startswith("sha256:"):
                        for img in reg.images.values():
                            if ref in img["blobs"]:
                                media = json.loads(img["blobs"][ref]).get("mediaType")
                                return self._send(200, img["blobs"][ref], {"Content-Type": media})
                        return self._send(404)
                    img = reg.images.get(f"{repo}:{ref}")
                    if img is None:
                        return self._send(404)
                    if "index" in img:
                        return self._send(200, img["index"],
                                          {"Content-Type": "application/vnd.oci.image.index.v1+json"})
                    return self._send(200, img["manifest"],
                                      {"Content-Type": "application/vnd.oci.image.manifest.v1+json"})
                if kind == "blobs":
                    if reg.cdn:
                        port = self.server.server_address[1]
                        return self._send(307, headers={"Location": f"http://localhost:{port}/cdn/{ref}"})
                    for img in reg.images.values():
                        if ref in img["blobs"]:
                            return self._send(200, img["blobs"][ref])
                return self._send(404)

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def _with_index(img):
    other = json.dumps({"schemaVersion": 2, "config": {}, "layers": []}).encode()
    index = json.dumps({"schemaVersion": 2, "mediaType": "application/vnd.oci.image.index.v1+json", "manifests": [
        {"mediaType": "application/vnd.oci.image.manifest.v1+json", "digest": "sha256:" + "0" * 64, "size": 10,
         "platform": {"os": "linux", "architecture": "arm64"}},
        {"mediaType": "application/vnd.oci.image.manifest.v1+json", "digest": img["digest"],
         "size": len(img["manifest"]), "platform": {"os": "linux", "architecture": "amd64"}}]}).encode()
    assert other
    return {**img, "index": index}


@pytest.fixture
def builds(stack, tmp_path, monkeypatch):  # noqa: F811
    from sandredu.common import glance

    guest = tmp_path / "sandredu-guest"
    guest.write_bytes(b"\x7fELF fake guest agent\n")
    CONF.set_override("enabled", True, group="template_builds")
    CONF.set_override("guest_agent_path", str(guest), group="template_builds")
    CONF.set_override("kernel_image_id", "kernel-1", group="template_builds")
    CONF.set_override("work_dir", str(tmp_path / "builds"), group="template_builds")
    CONF.set_override("engine", "fake", group="template_builds")
    uploads, deleted = [], []

    def upload(path, name, owner, properties=None):
        data = open(path, "rb").read()
        uploads.append({"name": name, "owner": owner, "bytes": len(data), "properties": properties})
        return {"id": f"image-{len(uploads)}", "status": "active", "size": len(data)}

    monkeypatch.setattr(glance, "upload", upload)
    monkeypatch.setattr(glance, "delete", lambda image_id: deleted.append(image_id) or True)
    monkeypatch.setattr(glance, "check_template_images", lambda ctx, images: None)
    # the build's pull runs in a child process (sandredu/templates/child.py): its test overrides go there
    monkeypatch.setattr(tservice, "CHILD_TEST", {"allow_http": True, "any_address": True})
    regs = []

    def registry(images, **kw):
        r = FakeRegistry(images, **kw)
        regs.append(r)
        return r

    yield {**stack, "uploads": uploads, "deleted": deleted, "registry": registry, "guest": guest}
    for r in regs:
        r.close()


def _wait_build(app, bid, project="p1", timeout=20):
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        st, r = call(app, "GET", f"/v1/templates/builds/{bid}", project=project)
        assert st == 200, r
        if r["build"]["status"] in ("done", "failed"):
            return r["build"]
        time.sleep(0.05)
    raise AssertionError(f"build {bid} did not end: {r}")


def _start(builds, body, project="p1"):
    st, r = call(builds["app"], "POST", "/v1/templates/builds", body, project=project)
    return st, r


def _image(name):
    return fx.image([fx.layer([fx.member("usr", "dir"), fx.member("usr/bin", "dir"),
                               fx.member("bin", "symlink", target="usr/bin"), fx.member("sbin", "symlink",
                                                                                         target="usr/bin"),
                               fx.member("usr/bin/sh", data=b"#!fake\n", mode=0o755),
                               fx.member("etc", "dir"), fx.member("etc/os-release", data=name.encode())])],
                    env=["PATH=/opt/tool/bin:/usr/bin:/bin", "TOOL_HOME=/opt/tool"])


def test_a_build_pulls_with_a_token_unpacks_uploads_and_registers_a_private_template(builds):
    img = _with_index(_image("tool"))
    reg = builds["registry"]({"team/tool:1.0": img}, cdn=True)
    # the registry as 127.0.0.1, its CDN as localhost: another host, which must not get the registry's token
    st, r = _start(builds, {"name": "my-tool", "image": f"127.0.0.1:{reg.port}/team/tool:1.0", "vcpus": 2,
                            "memory_mb": 1024})
    assert st == 202 and r["build"]["status"] in ("queued", "pulling", "unpacking", "building", "uploading",
                                                  "registering", "done"), r
    b = _wait_build(builds["app"], r["build"]["id"])
    assert b["status"] == "done", b
    assert b["digest"] == img["digest"] and b["template_id"] and b["rootfs_image_id"] == "image-1"
    assert b["sizes"]["files"] > 5 and b["sizes"]["rootfs_bytes"] == builds["uploads"][0]["bytes"]
    assert "conductor" not in b                                          # admins only
    up = builds["uploads"][0]
    # the service project's image, the project named in a property (the review of 63f4cb5, finding 2)
    assert up["owner"] is None and up["properties"]["sandredu_project"] == "p1"
    assert up["properties"]["sandredu_source_digest"] == img["digest"]
    st, t = call(builds["app"], "GET", f"/v1/templates/{b['template_id']}")
    t = t["template"]
    assert (t["name"], t["visibility"], t["rootfs_image_id"], t["kernel_image_id"], t["vcpus"], t["memory_mb"]) == \
        ("my-tool", "private", "image-1", "kernel-1", 2, 1024), t
    assert call(builds["app"], "GET", f"/v1/templates/{b['template_id']}", project="p2")[0] == 404
    # the token went only to the registry; the CDN on another host name got the blobs without it
    cdn = [h for host, path, h in reg.seen if path.startswith("/cdn/")]
    assert cdn and all("Authorization" not in h for h in cdn)
    assert any(path.startswith("/v2/team/tool/manifests/sha256:") for _, path, _ in reg.seen)   # amd64 picked
    assert "final tree" in b["log"] and "done: template" in b["log"]
    import pathlib
    assert not list(pathlib.Path(CONF.template_builds.work_dir).iterdir())     # nothing left behind


def test_a_private_image_needs_its_credentials_which_are_never_kept(builds):
    reg = builds["registry"]({"team/secret:1": _image("secret")}, private=True)
    st, r = _start(builds, {"name": "no-creds", "image": f"localhost:{reg.port}/team/secret:1"})
    b = _wait_build(builds["app"], r["build"]["id"])
    assert b["status"] == "failed" and "anonymous pull" in b["error"], b
    st, r = _start(builds, {"name": "with-creds", "image": f"localhost:{reg.port}/team/secret:1",
                            "registry_auth": {"username": "regbot", "password": "s3cret"}})
    assert st == 202, r
    b = _wait_build(builds["app"], r["build"]["id"])
    assert b["status"] == "done", b
    from sandredu.common import context
    from sandredu.db import api as db
    rows = json.dumps([dict(x, created_at=None, updated_at=None, started_at=None, finished_at=None)
                       for x in db.template_build_list(context.get_admin_context())], default=str)
    assert "s3cret" not in rows and "regbot" not in rows


def test_one_build_per_project_at_a_time_and_names_must_be_free(builds, monkeypatch):
    gate = threading.Event()
    real = tservice.run_build

    def slow(ctx, b, auth=None):
        gate.wait(10)
        return real(ctx, b, auth)

    monkeypatch.setattr(tservice, "run_build", slow)
    reg = builds["registry"]({"a/b:1": _image("x")})
    st, r1 = _start(builds, {"name": "one", "image": f"localhost:{reg.port}/a/b:1"})
    assert st == 202
    st, r = _start(builds, {"name": "two", "image": f"localhost:{reg.port}/a/b:1"})
    assert st == 409 and "one build at a time" in r["errors"][0]["detail"], r
    assert _start(builds, {"name": "other", "image": f"localhost:{reg.port}/a/b:1"}, project="p2")[0] == 202
    gate.set()
    assert _wait_build(builds["app"], r1["build"]["id"])["status"] == "done"
    st, r = _start(builds, {"name": "one", "image": f"localhost:{reg.port}/a/b:1"})
    assert st == 409 and "already exists" in r["errors"][0]["detail"], r


def test_requests_are_checked_and_scoped(builds):
    for body in ({"image": "x"}, {"name": "", "image": "x"}, {"name": "n", "image": "UPPER"},
                 {"name": "n", "image": "x", "vcpus": 0}, {"name": "n", "image": "x", "registry_auth": {"u": 1}},
                 {"name": "n\x01", "image": "x"}):
        st, r = _start(builds, body)
        assert st == 400, (body, r)
    assert call(builds["app"], "POST", "/v1/templates/builds", {"name": "n", "image": "x"}, roles="reader")[0] == 403
    reg = builds["registry"]({"a/b:1": _image("x")})
    st, r = _start(builds, {"name": "mine", "image": f"localhost:{reg.port}/a/b:1"})
    bid = r["build"]["id"]
    assert call(builds["app"], "GET", f"/v1/templates/builds/{bid}", project="p2")[0] == 404
    assert call(builds["app"], "DELETE", f"/v1/templates/builds/{bid}", project="p2")[0] == 404
    st, lst = call(builds["app"], "GET", "/v1/templates/builds", project="p2")
    assert lst["builds"] == []
    _wait_build(builds["app"], bid)
    st, lst = call(builds["app"], "GET", "/v1/templates/builds")
    assert [b["id"] for b in lst["builds"]] == [bid] and "log" not in lst["builds"][0]
    assert call(builds["app"], "DELETE", f"/v1/templates/builds/{bid}")[0] == 204      # forgotten
    assert call(builds["app"], "GET", f"/v1/templates/builds/{bid}")[0] == 404
    CONF.set_override("enabled", False, group="template_builds")
    assert _start(builds, {"name": "n", "image": "x"})[0] == 501
    CONF.set_override("enabled", True, group="template_builds")
    CONF.set_override("allowed_registries", ["docker.io"], group="template_builds")
    st, r = _start(builds, {"name": "n", "image": f"localhost:{reg.port}/a/b:1"})
    assert st == 400 and "not one this cloud builds from" in r["errors"][0]["detail"]


def test_a_registry_on_a_private_address_is_refused_without_naming_what_it_resolved_to(builds, monkeypatch):
    monkeypatch.setattr(tservice, "CHILD_TEST", {})                          # the real address check
    for image in ("10.0.0.5:5000/a/b:1", "localhost:5000/a/b:1", "no-such-host.invalid/a/b:1"):
        st, r = _start(builds, {"name": "n" + str(abs(hash(image)) % 1000), "image": image})
        assert st == 202, r
        b = _wait_build(builds["app"], r["build"]["id"])
        assert b["status"] == "failed" and "not a host this cloud can reach" in b["error"], b
        assert "127.0.0.1" not in json.dumps(b) and "10.0.0.5]" not in json.dumps(b)


def test_a_redirect_to_a_private_address_is_refused(builds, monkeypatch):
    img = _image("x")
    reg = builds["registry"]({"a/b:1": img}, cdn=True)
    # the registry itself is allowed (as a public one would be); its CDN host name resolves to a private address
    monkeypatch.setattr(tservice, "CHILD_TEST", {"allow_http": True, "allow_ips": ["127.0.0.1"],
                                                 "resolve": {"localhost": "10.9.9.9"}})
    st, r = _start(builds, {"name": "redir", "image": f"127.0.0.1:{reg.port}/a/b:1"})
    b = _wait_build(builds["app"], r["build"]["id"])
    # refused; which host and why stay in the conductor's log (redu's review of 892a71a, item 3)
    assert b["status"] == "failed" and b["error"] == oci.ELSEWHERE, b
    assert "localhost" not in json.dumps(b) and "10.9.9.9" not in json.dumps(b), b


def test_a_failed_registration_deletes_the_uploaded_image_and_cleans_up(builds, monkeypatch):
    from oslo_db import exception as db_exc

    from sandredu.db import api as db

    reg = builds["registry"]({"a/b:1": _image("x")})
    real = db.template_create

    def taken(ctx, values):
        raise db_exc.DBDuplicateEntry()

    monkeypatch.setattr(db, "template_create", taken)
    st, r = _start(builds, {"name": "race", "image": f"localhost:{reg.port}/a/b:1"})
    b = _wait_build(builds["app"], r["build"]["id"])
    monkeypatch.setattr(db, "template_create", real)
    assert b["status"] == "failed" and "made meanwhile" in b["error"] and builds["deleted"] == ["image-1"], b
    import pathlib
    assert not list(pathlib.Path(CONF.template_builds.work_dir).iterdir())


def test_an_internal_failure_says_fixed_words_and_a_cancel_stops_a_build(builds, monkeypatch):
    reg = builds["registry"]({"a/b:1": _image("x")})

    with monkeypatch.context() as m:
        m.setattr(tservice, "CHILD_TEST", {"allow_http": True, "any_address": True, "crash": True})
        st, r = _start(builds, {"name": "boom", "image": f"localhost:{reg.port}/a/b:1"})
        b = _wait_build(builds["app"], r["build"]["id"])
    assert b["status"] == "failed" and b["error"] == tservice.INTERNAL and "/srv/internal" not in json.dumps(b)
    # a cancel while running: the child's whole session is killed
    monkeypatch.setattr(tservice, "CHILD_TEST", {"allow_http": True, "any_address": True, "sleep": 60})
    st, r = _start(builds, {"name": "cancel-me", "image": f"localhost:{reg.port}/a/b:1"})
    assert st == 202, r
    time.sleep(1.0)
    t0 = time.monotonic()
    st, c = call(builds["app"], "DELETE", f"/v1/templates/builds/{r['build']['id']}")
    assert st == 202 and c["build"]["cancel_requested"]
    b = _wait_build(builds["app"], r["build"]["id"])
    assert b["status"] == "failed" and b["error"] == "the build was cancelled", b
    assert time.monotonic() - t0 < 10


def test_a_conductor_restart_fails_its_unfinished_builds(builds):
    from sandredu.common import context
    from sandredu.db import api as db

    ctx = context.get_admin_context()
    b = db.template_build_create(ctx, {"project_id": "p1", "name": "x", "image": "a/b:1", "status": "unpacking",
                                       "conductor": "ctl"})
    q = db.template_build_create(ctx, {"project_id": "p2", "name": "y", "image": "a/b:1", "status": "queued"})
    tservice.BuildRunner("ctl").interrupted()
    assert db.template_build_get(ctx, b["id"])["status"] == "failed"
    assert "interrupted" in db.template_build_get(ctx, b["id"])["error"]
    assert db.template_build_get(ctx, q["id"])["status"] == "queued"


def test_the_log_keeps_its_last_64_kib():
    from sandredu.common import context
    from sandredu.db import api as db

    ctx = context.get_admin_context()
    b = db.template_build_create(ctx, {"project_id": "p9", "name": "x", "image": "a/b:1", "status": "queued"})
    for i in range(2000):
        db.template_build_update(ctx, b["id"], {}, log=f"line {i:05d} " + "x" * 60 + "\n")
    log = db.template_build_get(ctx, b["id"])["log"]
    assert len(log) <= 64 * 1024 + 100 and log.startswith("[earlier lines dropped]\n") and "line 01999" in log


# -- the security review of 0998aab ----------------------------------------------------------------------------------

def test_f1_links_chained_through_links_cannot_grow_paths_without_bound(tmp_path):
    """The review's attack: links whose targets are long paths, chained, give each member a path of tens of KiB."""
    long = "d" * 200 + "/" + "e" * 200
    members = [fx.member("d" * 200, "dir"), fx.member("d" * 200 + "/" + "e" * 200, "dir"),
               fx.member("s1", "symlink", target=long)]
    for i in range(2, 30):
        members.append(fx.member("/".join(f"s{j}" for j in range(1, i)) + f"/s{i}", "symlink", target=long))
    members.append(fx.member("/".join(f"s{j}" for j in range(1, 30)) + "/leaf", data=b"x"))
    tree = oci.Tree(oci.Limits())
    import io
    import tarfile
    with tarfile.open(fileobj=io.BytesIO(__import__("gzip").decompress(fx.layer(members))), mode="r|") as tf:
        with pytest.raises(oci.BuildError, match="longer than 4096 bytes"):
            tree.apply_layer(tf, 0)


def test_f1_f2_a_build_that_needs_too_much_memory_fails_in_its_child_and_the_conductor_goes_on(builds, monkeypatch):
    # the child's address space is [template_builds] max_memory_mb: a build that needs more ends there (a big file
    # needs no memory: the builder streams it; what does is a tree of many long paths, capped on its own above)
    CONF.set_override("max_memory_mb", 512, group="template_builds")
    monkeypatch.setattr(tservice, "CHILD_TEST", {"allow_http": True, "any_address": True, "allocate_mb": 1024})
    reg = builds["registry"]({"a/big:1": _image("x")})
    st, r = _start(builds, {"name": "big", "image": f"localhost:{reg.port}/a/big:1"})
    b = _wait_build(builds["app"], r["build"]["id"], timeout=60)
    assert b["status"] == "failed" and ("memory" in b["error"] or "CPU" in b["error"]), b
    import pathlib
    assert not list(pathlib.Path(CONF.template_builds.work_dir).iterdir())


def test_f4_a_project_has_a_cap_on_built_templates_and_a_deleted_one_takes_its_image(builds):
    CONF.set_override("max_templates_per_project", 1, group="template_builds")
    reg = builds["registry"]({"a/b:1": _image("x")})
    st, r = _start(builds, {"name": "first", "image": f"localhost:{reg.port}/a/b:1"})
    b = _wait_build(builds["app"], r["build"]["id"])
    assert b["status"] == "done", b
    st, r = _start(builds, {"name": "second", "image": f"localhost:{reg.port}/a/b:1"})
    assert st == 413 and "max_templates_per_project" in r["errors"][0]["detail"], r
    assert call(builds["app"], "DELETE", f"/v1/templates/{b['template_id']}")[0] == 204
    assert builds["deleted"] == [b["rootfs_image_id"]]
    assert _start(builds, {"name": "second", "image": f"localhost:{reg.port}/a/b:1"})[0] == 202


def test_f5_a_restart_deletes_an_uploaded_image_and_what_builds_left_on_disk(builds):
    import pathlib

    from sandredu.common import context
    from sandredu.db import api as db

    ctx = context.get_admin_context()
    b = db.template_build_create(ctx, {"project_id": "p1", "name": "x", "image": "a/b:1", "status": "registering",
                                       "conductor": "ctl", "rootfs_image_id": "image-orphan"})
    work = pathlib.Path(CONF.template_builds.work_dir)
    (work / b["id"] / "layers").mkdir(parents=True)
    (work / b["id"] / "layers" / "0.tar").write_bytes(b"x" * 1000)
    tservice.BuildRunner("ctl").interrupted()
    assert builds["deleted"] == ["image-orphan"] and not list(work.iterdir())
    assert db.template_build_get(ctx, b["id"])["status"] == "failed"


def test_f7_a_failure_after_the_template_was_made_takes_the_template_back(builds, monkeypatch):
    from sandredu.db import api as db

    reg = builds["registry"]({"a/b:1": _image("x")})
    real = db.template_build_update

    def fail_done(ctx, bid, values, log=None, only_if=None):
        if values.get("status") == "done":
            raise RuntimeError("the database went away")
        return real(ctx, bid, values, log=log, only_if=only_if)

    monkeypatch.setattr(db, "template_build_update", fail_done)
    st, r = _start(builds, {"name": "late", "image": f"localhost:{reg.port}/a/b:1"})
    b = _wait_build(builds["app"], r["build"]["id"])
    assert b["status"] == "failed" and builds["deleted"] == ["image-1"]
    st, lst = call(builds["app"], "GET", "/v1/templates")
    assert not [t for t in lst["templates"] if t["name"] == "late"]


def test_f11_registry_credentials_are_sealed_for_the_cast_and_opened_by_the_conductor():
    CONF.set_override("secret", "a-data-path-secret", group="data_path")
    sealed = tservice.seal_auth({"username": "regbot", "password": "s3cret"})
    assert set(sealed) == {"sealed"} and "s3cret" not in json.dumps(sealed) and "regbot" not in json.dumps(sealed)
    assert tservice.open_auth(sealed) == {"username": "regbot", "password": "s3cret"}


def test_f12_the_log_is_capped_in_bytes():
    from sandredu.common import context
    from sandredu.db import api as db

    ctx = context.get_admin_context()
    b = db.template_build_create(ctx, {"project_id": "p8", "name": "x", "image": "a/b:1", "status": "queued"})
    for i in range(400):
        db.template_build_update(ctx, b["id"], {}, log="€" * 200 + "\n")
    assert len(db.template_build_get(ctx, b["id"])["log"].encode()) <= 64 * 1024


def test_f14_a_whiteout_with_no_name_removes_nothing():
    tree = oci.Tree(oci.Limits())
    import io
    import tarfile
    for i, members in enumerate(([fx.member("keep", data=b"x")], [fx.member(".wh.", data=b"")])):
        with tarfile.open(fileobj=io.BytesIO(__import__("gzip").decompress(fx.layer(members))), mode="r|") as tf:
            tree.apply_layer(tf, i)
    assert "keep" in tree.entries and "" in tree.entries


@pytest.mark.parametrize("ip", ["::7f00:1", "fec0::1", "3fff::1"])
def test_f15_more_address_ranges_are_not_public(ip):
    assert not oci.public_address(ip)


# -- redu's security and money review of 892a71a ------------------------------------------------------------------
def test_redu1_forgetting_a_build_does_not_free_its_bytes_under_the_cap(builds):
    """The cap counts each built template's own size: forgetting its build (or the engine keeping only the last
    builds) used to drop it from the sum, so "build, forget, repeat" went past the cap."""
    CONF.set_override("max_gb_per_project", 1, group="template_builds")
    reg = builds["registry"]({"a/b:1": _image("x")})
    st, r = _start(builds, {"name": "first", "image": f"localhost:{reg.port}/a/b:1"})
    b = _wait_build(builds["app"], r["build"]["id"])
    assert b["status"] == "done", b
    ctx = context.get_admin_context()
    t = db.template_get(ctx, b["template_id"])
    # as if its root filesystem were 2 GiB (the fake image is a few KiB), in both records
    big = 2 * 1024 ** 3
    db.template_update(ctx, t["id"], {"extra": {**t["extra"], "source": {**t["extra"]["source"], "rootfs_bytes": big}}})
    db.template_build_update(ctx, b["id"], {"sizes": {**b["sizes"], "rootfs_bytes": big}})
    st, r = _start(builds, {"name": "second", "image": f"localhost:{reg.port}/a/b:1"})
    assert st == 413 and "max_gb_per_project" in r["errors"][0]["detail"], r
    assert call(builds["app"], "DELETE", f"/v1/templates/builds/{b['id']}")[0] == 204      # forgotten
    st, r = _start(builds, {"name": "second", "image": f"localhost:{reg.port}/a/b:1"})
    assert st == 413 and "max_gb_per_project" in r["errors"][0]["detail"], r


def test_redu1_a_built_template_keeps_its_root_filesystems_size(builds):
    reg = builds["registry"]({"a/b:1": _image("x")})
    st, r = _start(builds, {"name": "first", "image": f"localhost:{reg.port}/a/b:1"})
    b = _wait_build(builds["app"], r["build"]["id"])
    t = db.template_get(context.get_admin_context(), b["template_id"])
    assert t["extra"]["source"]["rootfs_bytes"] == b["sizes"]["rootfs_bytes"] > 0


def test_redu1_a_template_made_by_hand_cannot_claim_a_builds_source(builds):
    st, r = call(builds["app"], "POST", "/v1/templates",
                 {"name": "forged", "engine": "fake", "local_path": "/nonexistent", "vcpus": 1, "memory_mb": 512,
                  "extra": {"source": {"build": "x", "rootfs_bytes": -10 ** 12}}}, roles="admin,member,reader")
    assert st == 400 and "extra.source" in r["errors"][0]["detail"], r


def test_redu3_a_login_on_another_host_is_not_followed(builds):
    """The realm comes from the registry: on any host it made the control plane fetch whatever a tenant's registry
    named, and the build's error showed its status (redu's review of 892a71a, item 3)."""
    other = builds["registry"]({})                       # standing for any other host
    reg = builds["registry"]({"a/b:1": _image("x")}, realm=f"http://127.0.0.1:{other.port}/token")
    st, r = _start(builds, {"name": "t", "image": f"localhost:{reg.port}/a/b:1"})
    assert st == 202, r
    b = _wait_build(builds["app"], r["build"]["id"])
    assert b["status"] == "failed" and "login to another host" in b["error"], b
    assert other.seen == []                              # never asked


def _log(b, reg):
    """The build's log without its registry's port: a random one may hold the very number a test looks for (34015 held 401)."""
    return (b.get("log") or "").replace(f":{reg.port}/", "/")


def test_redu3_the_login_services_status_is_not_shown(builds):
    reg = builds["registry"]({"a/b:1": _image("x")}, token_status=503)
    st, r = _start(builds, {"name": "t", "image": f"localhost:{reg.port}/a/b:1"})
    b = _wait_build(builds["app"], r["build"]["id"])
    assert b["status"] == "failed" and b["error"] == "the registry's login gave no token", b
    assert "503" not in b["error"] and "503" not in _log(b, reg)


def test_redu3_what_happens_where_the_registry_sends_a_build_is_not_shown(builds):
    other = builds["registry"]({})
    for target in (f"http://127.0.0.1:{other.port}/some/path", "http://127.0.0.1:1/closed"):
        reg = builds["registry"]({"a/b:1": _image("x")}, redirect_manifests_to=target)
        st, r = _start(builds, {"name": "t", "image": f"localhost:{reg.port}/a/b:1"})
        b = _wait_build(builds["app"], r["build"]["id"])
        assert b["status"] == "failed" and b["error"] == oci.ELSEWHERE, b
        assert "127.0.0.1" not in _log(b, reg) and "401" not in _log(b, reg), b["log"]
    assert any(path == "/some/path" for _, path, _ in other.seen)     # followed, but its answer stays here


def test_redu3_known_registries_may_log_in_elsewhere_and_operators_may_add_more():
    f = oci.Fetcher()
    hub = oci.Registry(oci.parse_reference("ubuntu:24.04"), f)
    assert hub.login_hosts == {"registry-1.docker.io", "auth.docker.io"}
    own = oci.Registry(oci.parse_reference("registry.example.com/a/b:1"), f)
    assert own.login_hosts == {"registry.example.com"}
    added = oci.Registry(oci.parse_reference("registry.example.com/a/b:1"), f,
                         auth_hosts={"registry.example.com": "login.example.com"})
    assert added.login_hosts == {"registry.example.com", "login.example.com"}


# -- the review of the fixes for redu's review (63f4cb5) -------------------------------------------------------------
def test_review_a_login_redirecting_off_its_login_hosts_is_not_followed(builds):
    """A login on the registry's own host could redirect anywhere, and the token a host there gave went on to the
    tenant's registry: a read channel out of any URL that hands the control plane's address a token."""
    victim = builds["registry"]({})
    reg = builds["registry"]({"a/b:1": _image("x")}, token_redirect=f"http://127.0.0.1:{victim.port}/token?q=1")
    st, r = _start(builds, {"name": "t", "image": f"localhost:{reg.port}/a/b:1"})
    b = _wait_build(builds["app"], r["build"]["id"])
    assert b["status"] == "failed" and b["error"] == oci.OFF_LOGIN, b
    assert victim.seen == []                                  # never asked
    assert "127.0.0.1" not in json.dumps(b)


def test_review_what_another_host_sends_is_told_in_fixed_words(builds):
    other = builds["registry"]({})
    reg = builds["registry"]({"a/b:1": _image("x")}, redirect_manifests_to=f"http://127.0.0.1:{other.port}/page")
    st, r = _start(builds, {"name": "t", "image": f"localhost:{reg.port}/a/b:1"})
    b = _wait_build(builds["app"], r["build"]["id"])
    assert b["status"] == "failed" and b["error"] == oci.ELSEWHERE, b       # not "the manifest is not JSON"
    assert "JSON" not in json.dumps(b) and "127.0.0.1" not in json.dumps(b)


def test_review_a_built_image_is_the_service_projects_so_a_tenant_cannot_keep_it(builds):
    reg = builds["registry"]({"a/b:1": _image("x")})
    st, r = _start(builds, {"name": "t", "image": f"localhost:{reg.port}/a/b:1"})
    assert _wait_build(builds["app"], r["build"]["id"])["status"] == "done"
    up = builds["uploads"][-1]
    assert up["owner"] is None and up["properties"]["sandredu_project"] == "p1", up


def test_review_a_build_that_raced_past_the_cap_fails_at_registration(builds, monkeypatch):
    CONF.set_override("max_templates_per_project", 1, group="template_builds")
    real = tservice.built_room_short
    # the API's check before the build passed (a racing build had not registered yet); the registration's check runs
    monkeypatch.setattr(tservice, "built_room_short",
                        lambda ctx, project_id, add_count=0, add_bytes=0:
                        real(ctx, project_id, add_count, add_bytes) if add_count else None)
    ctx = context.get_admin_context()
    db.template_create(context.RequestContext(project_id="p1", user_id="alice"), {
        "name": "raced", "project_id": "p1", "visibility": "private", "engine": "fake", "rootfs_image_id": "img-x",
        "kernel_image_id": "k", "local_path": None, "boot_args": "", "warmup": None, "vcpus": 1, "memory_mb": 512,
        "disk_gb": 1, "status": "active", "extra": {"source": {"build": "other", "rootfs_bytes": 1024}}})
    reg = builds["registry"]({"a/b:1": _image("x")})
    st, r = _start(builds, {"name": "second", "image": f"localhost:{reg.port}/a/b:1"})
    assert st == 202, r
    b = _wait_build(builds["app"], r["build"]["id"])
    assert b["status"] == "failed" and "over its cap" in b["error"] and "max_templates_per_project" in b["error"], b
    assert builds["deleted"] == [builds["uploads"][-1] and f"image-{len(builds['uploads'])}"]
    assert [t["name"] for t in db.template_list(ctx, project_id="p1") if t.get("status") == "active"] == ["raced"]


def test_review_login_hosts_for_docker_hubs_other_names_and_operators_pairs_with_ports():
    f = oci.Fetcher()
    for name in ("index.docker.io/library/ubuntu:24.04", "registry.hub.docker.com/library/ubuntu:24.04"):
        assert "auth.docker.io" in oci.Registry(oci.parse_reference(name), f).login_hosts
    CONF.set_override("auth_hosts", ["myreg.example.com:5050=login.example.com", "nonsense"], group="template_builds")
    assert tservice.auth_hosts() == {"myreg.example.com": "login.example.com"}
    r = oci.Registry(oci.parse_reference("myreg.example.com:5050/a/b:1"), f, auth_hosts=tservice.auth_hosts())
    assert r.login_hosts == {"myreg.example.com", "login.example.com"}
