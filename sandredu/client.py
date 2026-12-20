"""A small Python client for the sandredu API, on a keystoneauth session (what python-openstackclient,
openstacksdk and every OpenStack service already use). The endpoint comes from the Keystone catalog, service type
`sandbox`.

    from keystoneauth1 import session
    from sandredu.client import Client
    c = Client(session.Session(auth=...))
    sb = c.sandbox_create("ubuntu-node")
    print(c.sandbox_exec(sb["id"], ["node", "-v"])["stdout"])
"""

from __future__ import annotations

from typing import IO, Any, Iterator, Optional

SERVICE_TYPE = "sandbox"
# One request carries at most this many bytes of a file (the API's MAX_FILE_BYTES); a longer file goes in parts
FILE_PART_BYTES = 12 * 1024 * 1024 - 64 * 1024


class APIError(Exception):
    def __init__(self, status: int, method: str, path: str, body: Any):
        self.status = status
        self.body = body
        detail = body
        if isinstance(body, dict) and body.get("errors"):
            e = body["errors"][0]
            detail = f"{e.get('title')}: {e.get('detail')}"
        super().__init__(f"{method} {path}: HTTP {status}: {detail}")


class Client:
    def __init__(self, session: Any, endpoint: Optional[str] = None, interface: Optional[str] = None,
                 region_name: Optional[str] = None):
        from keystoneauth1 import adapter

        self.http = adapter.Adapter(session=session, service_type=SERVICE_TYPE, interface=interface,
                                    region_name=region_name, endpoint_override=endpoint)

    # -- transport --------------------------------------------------------------------------------------------
    def request(self, method: str, path: str, json: Any = None, data: Optional[bytes] = None,
                params: Optional[dict[str, Any]] = None, ok: tuple[int, ...] = (200, 201, 204)) -> Any:
        kw: dict[str, Any] = {"raise_exc": False}
        if json is not None:
            kw["json"] = json
        if data is not None:
            kw["data"] = data
            kw["headers"] = {"Content-Type": "application/octet-stream"}
        if params:
            kw["params"] = {k: v for k, v in params.items() if v is not None}
        r = self.http.request(path, method, **kw)
        body: Any = r.content
        if r.headers.get("Content-Type", "").startswith("application/json") and r.content:
            body = r.json()
        if r.status_code not in ok:
            raise APIError(r.status_code, method, path, body)
        return body

    # -- sandboxes ----------------------------------------------------------------------------------------------
    def sandbox_create(self, template: str, **fields: Any) -> dict[str, Any]:
        body = {"template": template, **{k: v for k, v in fields.items() if v is not None}}
        return self.request("POST", "/v1/sandboxes", json=body)["sandbox"]

    def sandbox_list(self, all_projects: bool = False, **filters: Any) -> list[dict[str, Any]]:
        """Filters: status and metadata (a value or a list of them, repeated in the query), name, template, limit,
        marker (docs/reference/api.md)."""
        params = {"all_projects": "1" if all_projects else None,
                  **{k: v for k, v in filters.items() if v is not None}}
        return self.request("GET", "/v1/sandboxes", params=params)["sandboxes"]

    def sandbox_get(self, sandbox_id: str) -> dict[str, Any]:
        return self.request("GET", f"/v1/sandboxes/{sandbox_id}")["sandbox"]

    def sandbox_delete(self, sandbox_id: str) -> None:
        self.request("DELETE", f"/v1/sandboxes/{sandbox_id}")

    def sandbox_exec(self, sandbox_id: str, argv: list[str], **fields: Any) -> dict[str, Any]:
        body = {"argv": argv, **{k: v for k, v in fields.items() if v is not None}}
        return self.request("POST", f"/v1/sandboxes/{sandbox_id}/exec", json=body)

    # -- background commands (exec with wait false) ----------------------------------------------------------
    def exec_start(self, sandbox_id: str, argv: list[str], **fields: Any) -> dict[str, Any]:
        """Start a command and return at once: {id, status, pid, ...}."""
        body = {"argv": argv, "wait": False, **{k: v for k, v in fields.items() if v is not None}}
        return self.request("POST", f"/v1/sandboxes/{sandbox_id}/exec", json=body, ok=(202,))["exec"]

    def exec_get(self, sandbox_id: str, exec_id: str, stdout_offset: int = 0, stderr_offset: int = 0,
                 wait_ms: Optional[int] = None) -> dict[str, Any]:
        return self.request("GET", f"/v1/sandboxes/{sandbox_id}/execs/{exec_id}",
                            params={"stdout_offset": stdout_offset, "stderr_offset": stderr_offset,
                                    "wait_ms": wait_ms})["exec"]

    def exec_list(self, sandbox_id: str) -> list[dict[str, Any]]:
        return self.request("GET", f"/v1/sandboxes/{sandbox_id}/execs")["execs"]

    def exec_kill(self, sandbox_id: str, exec_id: str, signal: Optional[str] = None) -> dict[str, Any]:
        return self.request("DELETE", f"/v1/sandboxes/{sandbox_id}/execs/{exec_id}", params={"signal": signal},
                            ok=(202,))["exec"]

    def exec_follow(self, sandbox_id: str, exec_id: str, wait_ms: int = 10000) -> Iterator[tuple[str, Any]]:
        """The command's output as it comes: ("stdout" or "stderr", text), and ("exit", the command) at the end.
        Each request waits up to `wait_ms` for more (a long poll)."""
        off = {"stdout_offset": 0, "stderr_offset": 0}
        while True:
            x = self.exec_get(sandbox_id, exec_id, wait_ms=wait_ms, **off)
            for kind in ("stdout", "stderr"):
                if x.get(kind):
                    yield kind, x[kind]
                off[f"{kind}_offset"] = x.get(f"{kind}_next", off[f"{kind}_offset"])
            if x["status"] != "running" and not x.get("stdout_more") and not x.get("stderr_more"):
                yield "exit", x
                return

    # -- volumes of a running sandbox (docs/volumes.md) -------------------------------------------------------
    def volume_attach(self, sandbox_id: str, volume_id: str, mount_path: Optional[str] = None,
                      format: Optional[bool] = None) -> dict[str, Any]:  # noqa: A002 - the API's field name
        """Attach a Cinder volume of yours and mount it in the guest (default /mnt/volumes/<id>; a blank one is
        formatted as ext4 unless `format` is False): {volume_id, mount_path, guest_device, formatted, status}."""
        body: dict[str, Any] = {"id": volume_id}
        if mount_path is not None:
            body["mount_path"] = mount_path
        if format is not None:
            body["format"] = format
        return self.request("POST", f"/v1/sandboxes/{sandbox_id}/volumes", json=body)["volume"]

    def volume_detach(self, sandbox_id: str, volume_id: str, force: bool = False) -> None:
        """The guest unmounts it, then it is detached. In use in the guest: APIError 409 naming what holds it,
        unless `force`, which kills that first."""
        self.request("DELETE", f"/v1/sandboxes/{sandbox_id}/volumes/{volume_id}",
                     params={"force": "true" if force else None})

    def volume_list(self, sandbox_id: str) -> list[dict[str, Any]]:
        return self.request("GET", f"/v1/sandboxes/{sandbox_id}/volumes")["volumes"]

    def file_put(self, sandbox_id: str, path: str, data: bytes, mode: Optional[str] = None) -> dict[str, Any]:
        """Write a file: one PUT when it fits in one request, else in parts (file_upload). {path, bytes}."""
        if len(data) <= FILE_PART_BYTES:
            return self.request("PUT", f"/v1/sandboxes/{sandbox_id}/files", data=data,
                                params={"path": path, "mode": mode})
        import io

        return self.file_upload(sandbox_id, path, io.BytesIO(data), mode=mode)

    def file_patch(self, sandbox_id: str, path: str, data: bytes, offset: int) -> dict[str, Any]:
        """Write `data` at `offset` into an existing file in the sandbox, in place (decision D27): {path, bytes,
        offset, size}. Never creates or truncates the file. An offset past its end: APIError 416 (the detail and
        Content-Range give its size). An API from before: APIError 405; a template or host from before: 501."""
        return self.request("PATCH", f"/v1/sandboxes/{sandbox_id}/files", data=data,
                            params={"path": path, "offset": int(offset)})

    def file_upload(self, sandbox_id: str, path: str, src: IO[bytes], mode: Optional[str] = None,
                    part_bytes: int = FILE_PART_BYTES) -> dict[str, Any]:
        """A file of any size from `src`, a binary file object read one part at a time (never whole into memory):
        the first part with PUT, which creates or replaces the file with `mode`, the others with PATCH at their
        offsets (decision D27). {path, bytes}. Until the last part is written, the file in the sandbox holds what
        came so far. After a failure it holds a beginning of the source, as long as its size says (a Range read
        answers it), and file_patch can go on from there."""
        part_bytes = max(1, min(int(part_bytes), FILE_PART_BYTES))
        url = f"/v1/sandboxes/{sandbox_id}/files"
        first = src.read(part_bytes)
        r = self.request("PUT", url, data=first, params={"path": path, "mode": mode})
        total = len(first)
        while True:
            part = src.read(part_bytes)
            if not part:
                break
            try:
                self.file_patch(sandbox_id, path, part, total)
            except APIError as e:
                if e.status == 405:
                    raise APIError(405, "PATCH", url, {"errors": [{
                        "title": "Method Not Allowed",
                        "detail": f"this cloud's sandredu API cannot take a file in parts (longer than "
                                  f"{FILE_PART_BYTES} bytes); {path} in the sandbox holds its first {total} bytes"}]}) \
                        from e
                raise
            total += len(part)
        return {"path": (r or {}).get("path", path), "bytes": total}

    def file_get(self, sandbox_id: str, path: str, part_bytes: int = 8 * 1024 * 1024,
                 limit_bytes: int = 1 << 30) -> bytes:
        """The whole file, read in parts of `part_bytes` with Range requests (one request for a small file). An
        API from before ranged reads ignores Range and answers 200 with what it read. A file that goes on past
        `limit_bytes` (1 GiB by default; /dev/zero never ends) raises ValueError."""
        url = f"/v1/sandboxes/{sandbox_id}/files"
        out = bytearray()
        while True:
            start = len(out)
            if start >= limit_bytes:
                raise ValueError(f"{path} is longer than {limit_bytes} bytes (limit_bytes)")
            r = self.http.request(url, "GET", params={"path": path}, raise_exc=False,
                                  headers={"Range": f"bytes={start}-{start + part_bytes - 1}"})
            if r.status_code == 200:
                if start:
                    # an API process that ignores Range answered after others gave parts (a rolling upgrade): its
                    # body starts at 0, so it cannot be appended
                    raise APIError(200, "GET", url, "the API ignored Range after answering parts; try again")
                return r.content
            if r.status_code == 416:            # nothing at or after `start`: an empty file, or the end was reached
                return bytes(out)
            if r.status_code != 206:
                body: Any = r.content
                if r.headers.get("Content-Type", "").startswith("application/json") and r.content:
                    body = r.json()
                raise APIError(r.status_code, "GET", url, body)
            out += r.content
            total = (r.headers.get("Content-Range") or "").rpartition("/")[2]
            if not r.content or (total.isdigit() and len(out) >= int(total)):
                return bytes(out)

    def sandbox_action(self, sandbox_id: str, action: str) -> dict[str, Any]:
        return self.request("POST", f"/v1/sandboxes/{sandbox_id}/action", json={"action": action})

    def sandbox_move(self, sandbox_id: str, host: Optional[str] = None) -> dict[str, Any]:
        """Move a sandbox to another host (decision D26; admins): saved, carried over TLS and restored there, as it was.
        `host`: the new host, else the cloud picks one. Answers once the move ended: {action, result} with the hosts and
        the time the sandbox was held."""
        return self.request("POST", f"/v1/sandboxes/{sandbox_id}/action",
                            json={"action": "move", **({"host": host} if host else {})})

    def sandbox_suspend(self, sandbox_id: str) -> dict[str, Any]:
        """Suspend to disk (decision D14, item 4): its memory and disks to its host's disk and its VM ended, so it holds
        no memory; it wakes on sandbox_action(id, "resume") or on its next command (an exec, a file)."""
        return self.sandbox_action(sandbox_id, "suspend")

    def sandbox_egress_rules(self, sandbox_id: str, rules: list[dict[str, Any]]) -> dict[str, Any]:
        """Replace a running or paused sandbox's egress rules (each with source "net" and kind "egress.connect"; an
        empty list removes them); its other rules stay. Returns the action's answer: `sandbox`, and `result` with the
        new rules' ids, count and sha256, the event log record's seq and the open connections closed."""
        return self.request("POST", f"/v1/sandboxes/{sandbox_id}/action",
                            json={"action": "egress_rules", "rules": rules})

    # -- a floating IP for a sandbox on a network of the owner's (decision D14) -------------------------------
    def floating_ip_create(self, sandbox_id: str, floating_network_id: Optional[str] = None,
                           keep_on_delete: bool = False) -> dict[str, Any]:
        """A floating IP on the sandbox's port, in the caller's project; asking again answers the one it has. With
        keep_on_delete the sandbox's delete detaches it and leaves it in the project, instead of deleting it."""
        body: dict[str, Any] = {"floating_network_id": floating_network_id} if floating_network_id else {}
        if keep_on_delete:
            body["keep_on_delete"] = True
        return self.request("POST", f"/v1/sandboxes/{sandbox_id}/floating_ip", json=body,
                            ok=(200, 201))["floating_ip"]

    def floating_ip_delete(self, sandbox_id: str) -> None:
        self.request("DELETE", f"/v1/sandboxes/{sandbox_id}/floating_ip")

    # -- user snapshots and fork (decision D14) ---------------------------------------------------------------
    def snapshot_create(self, sandbox_id: str, name: Optional[str] = None) -> dict[str, Any]:
        """A snapshot of a running or paused sandbox: its memory and disks, kept on its host."""
        return self.request("POST", f"/v1/sandboxes/{sandbox_id}/snapshots",
                            json={"name": name} if name else {})["snapshot"]

    def snapshot_list(self, all_projects: bool = False) -> list[dict[str, Any]]:
        return self.request("GET", "/v1/snapshots", params={"all_projects": "1" if all_projects else None})["snapshots"]

    def snapshot_get(self, snapshot_id: str) -> dict[str, Any]:
        return self.request("GET", f"/v1/snapshots/{snapshot_id}")["snapshot"]

    def snapshot_delete(self, snapshot_id: str) -> None:
        self.request("DELETE", f"/v1/snapshots/{snapshot_id}")

    def sandbox_create_from_snapshot(self, snapshot_id: str, **fields: Any) -> dict[str, Any]:
        """A sandbox started from a snapshot, on its host, with its template and size."""
        body = {"snapshot": snapshot_id, **{k: v for k, v in fields.items() if v is not None}}
        return self.request("POST", "/v1/sandboxes", json=body)["sandbox"]

    def sandbox_fork(self, sandbox_id: str, **fields: Any) -> dict[str, Any]:
        """A new sandbox from this one as it is now; returns the action's answer with `sandbox`, the new one."""
        body = {"action": "fork", **{k: v for k, v in fields.items() if v is not None}}
        return self.request("POST", f"/v1/sandboxes/{sandbox_id}/action", json=body)

    def sandbox_extend(self, sandbox_id: str, timeout_s: int) -> dict[str, Any]:
        """Keep a running, paused or suspended sandbox until `timeout_s` seconds from now, never sooner than it already
        ends and at most the cloud's [api] max_lifetime_days (365 by default) after it began. Never shortens it:
        repeated, it moves the end to timeout_s from the repeat. 0, on a cloud without a lifetime cap: no end."""
        return self.request("POST", f"/v1/sandboxes/{sandbox_id}/action",
                            json={"action": "extend", "timeout_s": int(timeout_s)})

    def sandbox_resize(self, sandbox_id: str, vcpus: Optional[int] = None,
                       memory_mb: Optional[int] = None) -> dict[str, Any]:
        """A running sandbox to another size within its template's elastic range (docs/elastic.md); returns the
        action's answer with the sandbox at its new size. APIError 502 when the guest reached less than asked."""
        body: dict[str, Any] = {"action": "resize"}
        if vcpus is not None:
            body["vcpus"] = int(vcpus)
        if memory_mb is not None:
            body["memory_mb"] = int(memory_mb)
        return self.request("POST", f"/v1/sandboxes/{sandbox_id}/action", json=body)

    def sandbox_events(self, sandbox_id: str, since: int = 0, limit: int = 1000) -> list[dict[str, Any]]:
        return self.request("GET", f"/v1/sandboxes/{sandbox_id}/events",
                            params={"since": since, "limit": limit})["events"]

    def sandbox_events_all(self, sandbox_id: str, page: int = 10000):
        """Every record of a sandbox's event log, in order, page by page (destroyed sandboxes too, while the host
        keeps the archived log: [agent] events_retention_hours, or for long_retention_projects the full log and then
        its summary)."""
        since = 0
        while True:
            batch = self.sandbox_events(sandbox_id, since=since, limit=page)
            yield from batch
            if len(batch) < page:
                return
            since = batch[-1]["seq"]

    # -- templates ----------------------------------------------------------------------------------------------
    # -- terminals and SSH (docs/terminal.md, docs/ssh.md) ---------------------------------------------------------
    def terminal_token(self, sandbox_id: str, **fields: Any) -> dict[str, Any]:
        return self.request("POST", f"/v1/sandboxes/{sandbox_id}/terminal", json=fields)["terminal"]

    def ssh_token(self, sandbox_id: str, **fields: Any) -> dict[str, Any]:
        return self.request("POST", f"/v1/sandboxes/{sandbox_id}/ssh", json=fields)["ssh"]

    def ssh_keys_get(self, sandbox_id: str) -> dict[str, Any]:
        return self.request("GET", f"/v1/sandboxes/{sandbox_id}/ssh_keys")["ssh"]

    def ssh_keys_set(self, sandbox_id: str, keys: list[str]) -> dict[str, Any]:
        return self.request("PUT", f"/v1/sandboxes/{sandbox_id}/ssh_keys", json={"keys": keys})["ssh"]

    def ssh_keys_delete(self, sandbox_id: str) -> None:
        self.request("DELETE", f"/v1/sandboxes/{sandbox_id}/ssh_keys")

    # -- templates from container images (docs/oci-templates.md) ---------------------------------------------------
    def template_build(self, name: str, image: str, **fields: Any) -> dict[str, Any]:
        return self.request("POST", "/v1/templates/builds", json={"name": name, "image": image, **fields})["build"]

    def template_build_get(self, build_id: str) -> dict[str, Any]:
        return self.request("GET", f"/v1/templates/builds/{build_id}")["build"]

    def template_create(self, **fields: Any) -> dict[str, Any]:
        return self.request("POST", "/v1/templates", json={k: v for k, v in fields.items() if v is not None})[
            "template"]

    def template_list(self) -> list[dict[str, Any]]:
        return self.request("GET", "/v1/templates")["templates"]

    def template_get(self, template_id: str) -> dict[str, Any]:
        return self.request("GET", f"/v1/templates/{template_id}")["template"]

    def template_delete(self, template_id: str) -> None:
        self.request("DELETE", f"/v1/templates/{template_id}")

    # -- hosts (admin) ------------------------------------------------------------------------------------------
    def host_list(self) -> list[dict[str, Any]]:
        return self.request("GET", "/v1/hosts")["hosts"]

    def host_set(self, name: str, disabled: bool) -> dict[str, Any]:
        return self.request("PATCH", f"/v1/hosts/{name}", json={"disabled": disabled})["host"]

    def host_save(self, name: str, wait_s: Optional[int] = None) -> dict[str, Any]:
        """Every sandbox on a disabled host saved to its disk before the host's maintenance (decision D20)."""
        body = {"action": "save", **({"wait_s": int(wait_s)} if wait_s is not None else {})}
        return self.request("POST", f"/v1/hosts/{name}/action", json=body)["result"]

    def host_restore(self, name: str, force: bool = False) -> dict[str, Any]:
        """The host's saved sandboxes restored after its maintenance (the agent also does it by itself)."""
        return self.request("POST", f"/v1/hosts/{name}/action", json={"action": "restore", "force": bool(force)})[
            "result"]
