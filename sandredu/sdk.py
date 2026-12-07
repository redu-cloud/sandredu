"""openstacksdk support: `conn.sandbox.<call>` the way other OpenStack services are used from Python.

openstacksdk has no built-in proxy for the `sandbox` service type, so sandredu ships one and registers it on a
connection:

    import openstack
    from sandredu.sdk import SandboxService

    conn = openstack.connect(cloud="mycloud")
    conn.add_service(SandboxService(service_type="sandbox"))
    sb = conn.sandbox.create_sandbox(template="ubuntu-node")
    out = conn.sandbox.execute(sb, ["node", "-v"])
    conn.sandbox.delete_sandbox(sb)

The resources follow the REST API (docs/reference/api.md); the client in sandredu.client offers the same calls on a
plain keystoneauth session.
"""

from __future__ import annotations

from typing import Any, Optional

from openstack import proxy, resource, service_description, utils


class Sandbox(resource.Resource):
    resource_key = "sandbox"
    resources_key = "sandboxes"
    base_path = "/sandboxes"   # relative to the versioned endpoint: discovery already appends /v1

    allow_create = True
    allow_fetch = True
    allow_delete = True
    allow_list = True

    _query_mapping = resource.QueryParameters("all_projects", "status", "name", "template", "metadata")

    # create
    template = resource.Body("template")
    env = resource.Body("env", type=dict)
    network_id = resource.Body("network_id")
    security_groups = resource.Body("security_groups", type=list)
    port_id = resource.Body("port_id")
    volumes = resource.Body("volumes", type=list)
    timeout_s = resource.Body("timeout_s", type=int)
    # shown
    name = resource.Body("name")
    status = resource.Body("status")
    template_id = resource.Body("template_id")
    engine = resource.Body("engine")
    host = resource.Body("host")                        # admins only (docs/reference/api.md)
    vcpus = resource.Body("vcpus", type=int)
    memory_mb = resource.Body("memory_mb", type=int)
    disk_gb = resource.Body("disk_gb", type=int)
    ip_address = resource.Body("ip_address")
    project_id = resource.Body("project_id")
    metadata = resource.Body("metadata", type=dict)
    timings = resource.Body("timings", type=dict)
    fault = resource.Body("fault")
    fault_details = resource.Body("fault_details")      # admins only (docs/reference/api.md)
    created_at = resource.Body("created_at")
    expires_at = resource.Body("expires_at")

    def execute(self, session, argv: list[str], **kwargs: Any) -> dict[str, Any]:
        """POST /v1/sandboxes/{id}/exec: {exit_code, stdout, stderr, ...}."""
        url = utils.urljoin(self.base_path, self.id, "exec")
        resp = session.post(url, json={"argv": list(argv), **{k: v for k, v in kwargs.items() if v is not None}})
        self._translate_response(resp, has_body=False)
        return resp.json()

    def start_exec(self, session, argv: list[str], **kwargs: Any) -> dict[str, Any]:
        """POST /v1/sandboxes/{id}/exec with wait false: a background command, {id, status, pid, ...}."""
        url = utils.urljoin(self.base_path, self.id, "exec")
        body = {"argv": list(argv), "wait": False, **{k: v for k, v in kwargs.items() if v is not None}}
        resp = session.post(url, json=body)
        self._translate_response(resp, has_body=False)
        return resp.json()["exec"]

    def get_exec(self, session, exec_id: str, **params: Any) -> dict[str, Any]:
        """GET /v1/sandboxes/{id}/execs/{exec_id}: its state and output after stdout_offset and stderr_offset
        (wait_ms: a long poll)."""
        url = utils.urljoin(self.base_path, self.id, "execs", exec_id)
        resp = session.get(url, params={k: v for k, v in params.items() if v is not None})
        self._translate_response(resp, has_body=False)
        return resp.json()["exec"]

    def kill_exec(self, session, exec_id: str, signal: str = "KILL") -> dict[str, Any]:
        """DELETE /v1/sandboxes/{id}/execs/{exec_id}: signal its process group."""
        url = utils.urljoin(self.base_path, self.id, "execs", exec_id)
        resp = session.delete(url, params={"signal": signal})
        self._translate_response(resp, has_body=False)
        return resp.json()["exec"]

    def action(self, session, name: str, **fields: Any) -> dict[str, Any]:
        """POST /v1/sandboxes/{id}/action: pause, resume, suspend (to disk; decision D14, item 4), resize (vcpus,
        memory_mb; docs/elastic.md) or extend (timeout_s)."""
        url = utils.urljoin(self.base_path, self.id, "action")
        resp = session.post(url, json={"action": name, **{k: v for k, v in fields.items() if v is not None}})
        self._translate_response(resp, has_body=False)
        return resp.json()

    def attach_volume(self, session, volume_id: str, **kwargs: Any) -> dict[str, Any]:
        """POST /v1/sandboxes/{id}/volumes: attach a Cinder volume and mount it (mount_path, format)."""
        url = utils.urljoin(self.base_path, self.id, "volumes")
        resp = session.post(url, json={"id": volume_id, **{k: v for k, v in kwargs.items() if v is not None}})
        self._translate_response(resp, has_body=False)
        return resp.json()["volume"]

    def detach_volume(self, session, volume_id: str, force: bool = False) -> None:
        """DELETE /v1/sandboxes/{id}/volumes/{volume_id}: unmount and detach (force: kill what holds it)."""
        url = utils.urljoin(self.base_path, self.id, "volumes", volume_id)
        resp = session.delete(url, params={"force": "true"} if force else None)
        self._translate_response(resp, has_body=False)

    def events(self, session, since: int = 0, limit: int = 1000) -> list[dict[str, Any]]:
        url = utils.urljoin(self.base_path, self.id, "events")
        resp = session.get(url, params={"since": since, "limit": limit})
        self._translate_response(resp, has_body=False)
        return resp.json().get("events", [])


class Template(resource.Resource):
    resource_key = "template"
    resources_key = "templates"
    base_path = "/templates"

    allow_create = True
    allow_fetch = True
    allow_delete = True
    allow_list = True

    _query_mapping = resource.QueryParameters("all_projects")

    name = resource.Body("name")
    status = resource.Body("status")
    engine = resource.Body("engine")
    visibility = resource.Body("visibility")
    rootfs_image_id = resource.Body("rootfs_image_id")
    kernel_image_id = resource.Body("kernel_image_id")
    boot_args = resource.Body("boot_args")
    warmup = resource.Body("warmup", type=list)
    vcpus = resource.Body("vcpus", type=int)
    memory_mb = resource.Body("memory_mb", type=int)
    disk_gb = resource.Body("disk_gb", type=int)
    extra = resource.Body("extra", type=dict)
    project_id = resource.Body("project_id")
    created_at = resource.Body("created_at")


class Proxy(proxy.Proxy):
    """conn.sandbox: sandboxes and templates."""

    # -- sandboxes
    def sandboxes(self, **query):
        return self._list(Sandbox, **query)

    def create_sandbox(self, **attrs) -> Sandbox:
        # sandredu's API takes a flat body ({"template": ...}), as Placement's does; answers are wrapped
        return self._get_resource(Sandbox, None, **attrs).create(self, prepend_key=False)

    def get_sandbox(self, sandbox) -> Sandbox:
        return self._get(Sandbox, sandbox)

    def delete_sandbox(self, sandbox, ignore_missing: bool = True) -> Optional[Sandbox]:
        return self._delete(Sandbox, sandbox, ignore_missing=ignore_missing)

    def execute(self, sandbox, argv: list[str], **kwargs: Any) -> dict[str, Any]:
        return self._get_resource(Sandbox, sandbox).execute(self, argv, **kwargs)

    def pause_sandbox(self, sandbox) -> dict[str, Any]:
        return self._get_resource(Sandbox, sandbox).action(self, "pause")

    def resume_sandbox(self, sandbox) -> dict[str, Any]:
        return self._get_resource(Sandbox, sandbox).action(self, "resume")

    def suspend_sandbox(self, sandbox) -> dict[str, Any]:
        """Its memory and disks to its host's disk, its VM ended: it holds no memory, and wakes on resume or on its next
        command."""
        return self._get_resource(Sandbox, sandbox).action(self, "suspend")

    def set_sandbox_egress_rules(self, sandbox, rules: list) -> dict[str, Any]:
        """Its egress rules (source "net", kind "egress.connect") replaced while it runs or is paused; [] removes them."""
        return self._get_resource(Sandbox, sandbox).action(self, "egress_rules", rules=list(rules))

    def extend_sandbox(self, sandbox, timeout_s: int) -> dict[str, Any]:
        """It lives until timeout_s seconds from now, never shorter than it already would, at most the cloud's [api]
        max_lifetime_days (365 by default) after it began. 0, on a cloud without a lifetime cap: no end."""
        return self._get_resource(Sandbox, sandbox).action(self, "extend", timeout_s=int(timeout_s))

    def resize_sandbox(self, sandbox, vcpus: Optional[int] = None, memory_mb: Optional[int] = None) -> dict[str, Any]:
        """Within its template's elastic range (docs/elastic.md)."""
        return self._get_resource(Sandbox, sandbox).action(self, "resize", vcpus=vcpus, memory_mb=memory_mb)

    def sandbox_events(self, sandbox, since: int = 0, limit: int = 1000) -> list[dict[str, Any]]:
        return self._get_resource(Sandbox, sandbox).events(self, since=since, limit=limit)

    def attach_volume(self, sandbox, volume_id: str, **kwargs: Any) -> dict[str, Any]:
        return self._get_resource(Sandbox, sandbox).attach_volume(self, volume_id, **kwargs)

    def detach_volume(self, sandbox, volume_id: str, force: bool = False) -> None:
        self._get_resource(Sandbox, sandbox).detach_volume(self, volume_id, force=force)

    # -- templates
    def templates(self, **query):
        return self._list(Template, **query)

    def create_template(self, **attrs) -> Template:
        return self._get_resource(Template, None, **attrs).create(self, prepend_key=False)

    def get_template(self, template) -> Template:
        return self._get(Template, template)

    def delete_template(self, template, ignore_missing: bool = True) -> Optional[Template]:
        return self._delete(Template, template, ignore_missing=ignore_missing)


class SandboxService(service_description.ServiceDescription):
    """Register with conn.add_service(SandboxService(service_type="sandbox"))."""

    supported_versions = {"1": Proxy}
