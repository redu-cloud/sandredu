"""Glance access for templates: who may use an image, and a download that checks Glance's hash.

The agent downloads template images with sandredu's service user, which can read every image. So the API checks, at
template create, that the caller's project may use each image the way Glance itself would let it: public or
community images, the project's own images, and shared images the project accepted. Admins are not limited.
"""

from __future__ import annotations

import hashlib
import pathlib
from typing import Any, Optional

from keystoneauth1 import loading as ks_loading

from sandredu.common import exception
from sandredu.conf import CONF

_ADAPTER = None


def _adapter():
    global _ADAPTER
    if _ADAPTER is None:
        auth = ks_loading.load_auth_from_conf_options(CONF, "glance")
        sess = ks_loading.load_session_from_conf_options(CONF, "glance", auth=auth)
        _ADAPTER = ks_loading.load_adapter_from_conf_options(CONF, "glance", session=sess, auth=auth,
                                                             service_type="image")
    return _ADAPTER


def image(image_id: str) -> dict[str, Any]:
    r = _adapter().get(f"/v2/images/{image_id}", raise_exc=False)
    if r.status_code == 404:
        raise exception.NotFound(f"image {image_id} not found")
    if r.status_code != 200:
        raise exception.SandreduException(f"Glance: GET image {image_id}: {r.status_code}")
    return r.json()


def member_status(image_id: str, project_id: str) -> str | None:
    r = _adapter().get(f"/v2/images/{image_id}/members/{project_id}", raise_exc=False)
    return r.json().get("status") if r.status_code == 200 else None


def project_may_use(img: dict[str, Any], project_id: str | None, is_admin: bool = False) -> bool:
    """Glance's image visibility as its API reference defines it: public and community images for everyone, shared
    images for accepted members, private images for the owner."""
    if is_admin:
        return True
    vis = img.get("visibility")
    if vis in ("public", "community"):
        return True
    if project_id and img.get("owner") == project_id:
        return True
    if vis == "shared" and project_id:
        return member_status(img["id"], project_id) == "accepted"
    return False


# What a template's images must be (docs/glance.md). The agent uses the files as they are, so a qcow2 root filesystem
# or kernel was accepted at template create and failed at the first warm VM.
TEMPLATE_DISK_FORMATS = {"rootfs": ("raw",), "kernel": ("aki", "raw")}


def check_template_images(ctx, images: dict[str, Optional[str]]) -> None:
    """`images` maps a template role (rootfs, kernel) to an image id. Refuse images the caller's project could not use
    itself (unknown and hidden images look the same, 404), then images whose disk_format sandredu cannot boot (400)."""
    from sandredu.common import policy

    is_admin = policy.is_admin(ctx)
    for role, image_id in images.items():
        if not image_id:
            continue
        try:
            img = image(image_id)
        except exception.NotFound:
            img = None
        if img is None or not project_may_use(img, ctx.project_id, is_admin):
            raise exception.NotFound(f"image {image_id} not found")
        allowed = TEMPLATE_DISK_FORMATS.get(role)
        if allowed and img.get("disk_format") not in allowed:
            raise exception.Invalid(reason=f"image {image_id} has disk_format {img.get('disk_format')}: a template's "
                                           f"{role} must be {' or '.join(allowed)} (docs/glance.md)")


def download(image_id: str, dest: pathlib.Path) -> dict[str, Any]:
    """Stream the image file to dest and check it against Glance's os_hash_algo/os_hash_value (multihash, sha512 by
    default) or, for images without one, the md5 `checksum`. A mismatch removes the file and raises."""
    meta = image(image_id)
    algo = meta.get("os_hash_algo")
    want = meta.get("os_hash_value")
    if not (algo and want) and meta.get("checksum"):
        algo, want = "md5", meta["checksum"]
    h = hashlib.new(algo) if algo else None
    r = _adapter().get(f"/v2/images/{image_id}/file", stream=True, raise_exc=False)
    if r.status_code != 200:
        raise exception.SandreduException(f"Glance: download of image {image_id}: {r.status_code}")
    size = 0
    try:
        with open(dest, "wb") as f:
            for chunk in r.iter_content(chunk_size=4 * 1024 * 1024):
                f.write(chunk)
                size += len(chunk)
                if h is not None:
                    h.update(chunk)
        if h is not None and h.hexdigest() != want:
            raise exception.SandreduException(
                f"Glance: image {image_id} does not match its {algo} ({h.hexdigest()[:16]}... != {want[:16]}...)")
    except BaseException:
        pathlib.Path(dest).unlink(missing_ok=True)
        raise
    return {"bytes": size, "hash_algo": algo, "verified": h is not None}


def upload(path: str, name: str, owner: Optional[str], properties: Optional[dict[str, str]] = None) -> dict[str, Any]:
    """A raw private image from a file, as sandredu's service user, checked against Glance's hash once stored: of the
    project `owner` (an admin may set an image's owner), or, with None, of the service user's own project. A failure
    deletes the image it made and raises."""
    a = _adapter()
    body = {"name": name, "disk_format": "raw", "container_format": "bare", "visibility": "private",
            **({"owner": owner} if owner else {}), **(properties or {})}
    r = a.post("/v2/images", json=body, raise_exc=False)
    if r.status_code not in (200, 201):
        raise exception.SandreduException(f"Glance: image create: {r.status_code}")
    img = r.json()
    image_id = img["id"]
    try:
        h = hashlib.sha512()
        size = 0
        with open(path, "rb") as f:
            while True:
                chunk = f.read(4 * 1024 * 1024)
                if not chunk:
                    break
                h.update(chunk)
                size += len(chunk)
        with open(path, "rb") as f:
            r = a.put(f"/v2/images/{image_id}/file", data=f, raise_exc=False,
                      headers={"Content-Type": "application/octet-stream"})
        if r.status_code not in (200, 201, 204):
            raise exception.SandreduException(f"Glance: upload of image {image_id}: {r.status_code}")
        meta = image(image_id)
        if meta.get("status") != "active" or int(meta.get("size") or -1) != size:
            raise exception.SandreduException(f"Glance: image {image_id} is {meta.get('status')} with "
                                              f"{meta.get('size')} bytes after an upload of {size}")
        if meta.get("os_hash_algo") == "sha512" and meta.get("os_hash_value") != h.hexdigest():
            raise exception.SandreduException(f"Glance: image {image_id} does not match what was uploaded")
        return meta
    except BaseException:
        delete(image_id)
        raise


def delete(image_id: str) -> bool:
    """Delete an image (a build's, on failure). False when Glance did not."""
    try:
        r = _adapter().delete(f"/v2/images/{image_id}", raise_exc=False)
        return r.status_code in (204, 404)
    except Exception:  # noqa: BLE001
        return False
