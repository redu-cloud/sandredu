"""Default API policies (oslo.policy), written for the secure-RBAC personas: project reader, project member,
admin, and the service role for service-to-service calls. Operators override them in policy.yaml."""

from __future__ import annotations

from oslo_policy import policy

ADMIN = "role:admin"
PROJECT_MEMBER = "role:member and project_id:%(project_id)s"
PROJECT_READER = "role:reader and project_id:%(project_id)s"
ADMIN_OR_MEMBER = f"({ADMIN}) or ({PROJECT_MEMBER})"
ADMIN_OR_READER = f"({ADMIN}) or ({PROJECT_READER})"
# the front service's service user, and nobody else: never role:admin, which on some clouds has been cloud-wide
# (docs/direct-pause-resume.md, S5)
DIRECT = "role:sandredu_direct"

SANDBOX = "/v1/sandboxes"

rules = [
    policy.RuleDefault("context_is_admin", ADMIN, "Admin of the deployment."),
    policy.DocumentedRuleDefault(
        name="sandredu:sandbox:create", check_str=ADMIN_OR_MEMBER, scope_types=["project"],
        description="Create a sandbox (claims a warm VM when one fits).",
        operations=[{"path": SANDBOX, "method": "POST"}]),
    policy.DocumentedRuleDefault(
        name="sandredu:sandbox:create:host", check_str=ADMIN, scope_types=["project"],
        description="Name the host a new sandbox starts on (`host` of a create or a fork), which may be a disabled one: to "
                    "try a host before it takes anybody's sandboxes. Beside sandredu:sandbox:create, not instead of it.",
        operations=[{"path": SANDBOX, "method": "POST"}, {"path": SANDBOX + "/{id}/action", "method": "POST"}]),
    policy.DocumentedRuleDefault(
        name="sandredu:sandbox:list", check_str=ADMIN_OR_READER, scope_types=["project"],
        description="List sandboxes of the project.", operations=[{"path": SANDBOX, "method": "GET"}]),
    policy.DocumentedRuleDefault(
        name="sandredu:sandbox:list:all_projects", check_str=ADMIN, scope_types=["project"],
        description="List sandboxes of every project.",
        operations=[{"path": SANDBOX + "?all_projects=1", "method": "GET"}]),
    policy.DocumentedRuleDefault(
        name="sandredu:sandbox:get", check_str=ADMIN_OR_READER, scope_types=["project"],
        description="Show a sandbox.", operations=[{"path": SANDBOX + "/{id}", "method": "GET"}]),
    policy.DocumentedRuleDefault(
        name="sandredu:sandbox:delete", check_str=ADMIN_OR_MEMBER, scope_types=["project"],
        description="Delete a sandbox.", operations=[{"path": SANDBOX + "/{id}", "method": "DELETE"}]),
    policy.DocumentedRuleDefault(
        name="sandredu:sandbox:exec", check_str=ADMIN_OR_MEMBER, scope_types=["project"],
        description="Run a command in a sandbox, and list, read or stop its background commands.",
        operations=[{"path": SANDBOX + "/{id}/exec", "method": "POST"},
                    {"path": SANDBOX + "/{id}/execs", "method": "GET"},
                    {"path": SANDBOX + "/{id}/execs/{exec_id}", "method": "GET"},
                    {"path": SANDBOX + "/{id}/execs/{exec_id}", "method": "DELETE"}]),
    policy.DocumentedRuleDefault(
        name="sandredu:sandbox:files", check_str=ADMIN_OR_MEMBER, scope_types=["project"],
        description="Read and write files in a sandbox.",
        operations=[{"path": SANDBOX + "/{id}/files", "method": "GET"},
                    {"path": SANDBOX + "/{id}/files", "method": "PUT"}]),
    policy.DocumentedRuleDefault(
        name="sandredu:sandbox:secrets", check_str=ADMIN_OR_MEMBER, scope_types=["project"],
        description="Give a sandbox secrets bound to hosts, at create or with the action secrets: the guest gets "
                    "placeholders, the egress proxy swaps them for the values on the way to the bound hosts "
                    "(docs/secrets.md).",
        operations=[{"path": SANDBOX, "method": "POST"}, {"path": SANDBOX + "/{id}/action", "method": "POST"}]),
    policy.DocumentedRuleDefault(
        name="sandredu:sandbox:ssh", check_str=ADMIN_OR_MEMBER, scope_types=["project"],
        description="Set or revoke a sandbox's authorized SSH keys, and SSH to it through the engine (a one-time token "
                    "for sandredu-wsproxy; docs/ssh.md). Reading its keys is sandredu:sandbox:get.",
        operations=[{"path": SANDBOX + "/{id}/ssh_keys", "method": "PUT"},
                    {"path": SANDBOX + "/{id}/ssh_keys", "method": "DELETE"},
                    {"path": SANDBOX + "/{id}/ssh", "method": "POST"}]),
    policy.DocumentedRuleDefault(
        name="sandredu:sandbox:terminal", check_str=ADMIN_OR_MEMBER, scope_types=["project"],
        description="Open a terminal (a PTY session over a websocket) in a sandbox: a one-time token for "
                    "sandredu-wsproxy (docs/terminal.md).",
        operations=[{"path": SANDBOX + "/{id}/terminal", "method": "POST"}]),
    policy.DocumentedRuleDefault(
        name="sandredu:sandbox:action", check_str=ADMIN_OR_MEMBER, scope_types=["project"],
        description="The actions on a sandbox: pause, resume, suspend (to disk), fork, extend, idle_pause, "
                    "end_sessions (its terminal and SSH sessions ended); resize, egress_rules, secrets and suspend "
                    "need a rule of their own as well.",
        operations=[{"path": SANDBOX + "/{id}/action", "method": "POST"}]),
    policy.DocumentedRuleDefault(
        name="sandredu:direct:lease", check_str=DIRECT, scope_types=["project"],
        description="Send the leases of direct pause and resume (docs/direct-pause-resume.md, section 7): the front "
                    "service's lease leader only. Refused for everyone while [api] direct_state_ops is off.",
        operations=[{"path": "/v1/direct/leases", "method": "POST"}]),
    policy.DocumentedRuleDefault(
        name="sandredu:sandbox:direct_revoke", check_str=DIRECT, scope_types=["project"],
        description="Revoke a sandbox's direct endpoint token, for every operation (the action direct_revoke; "
                    "docs/direct-pause-resume.md, 7.6), on a sandbox of any project: the front service only. Served "
                    "whatever [api] direct_state_ops says.",
        operations=[{"path": SANDBOX + "/{id}/action", "method": "POST"}]),
    policy.DocumentedRuleDefault(
        name="sandredu:sandbox:direct_gap_close", check_str=DIRECT, scope_types=["project"],
        description="Close a gap in a sandbox's direct call records that no read can fill (the action "
                    "direct_gap_close; docs/direct-pause-resume.md, section 9), on a sandbox of any project: the "
                    "front service, for its operator.",
        operations=[{"path": SANDBOX + "/{id}/action", "method": "POST"}]),
    policy.DocumentedRuleDefault(
        name="sandredu:sandbox:suspend", check_str=ADMIN_OR_MEMBER, scope_types=["project"],
        description="Suspend a sandbox to disk (the action suspend; decision D14, item 4), checked as well as "
                    "sandredu:sandbox:action. Set it to \"!\" while a conductor from before suspend still runs: "
                    "such a conductor destroys a suspended sandbox as an orphan (docs/admin/operator-guide.md, "
                    "section 10).",
        operations=[{"path": SANDBOX + "/{id}/action", "method": "POST"}]),
    policy.DocumentedRuleDefault(
        name="sandredu:sandbox:egress_rules", check_str=ADMIN_OR_MEMBER, scope_types=["project"],
        description="Replace a running or paused sandbox's egress rules (the action egress_rules), checked as well as "
                    "sandredu:sandbox:action.",
        operations=[{"path": SANDBOX + "/{id}/action", "method": "POST"}]),
    policy.DocumentedRuleDefault(
        name="sandredu:sandbox:resize", check_str=ADMIN_OR_MEMBER, scope_types=["project"],
        description="Resize a running sandbox within its template's elastic range (the action resize; "
                    "docs/elastic.md).",
        operations=[{"path": SANDBOX + "/{id}/action", "method": "POST"}]),
    policy.DocumentedRuleDefault(
        name="sandredu:sandbox:volumes", check_str=ADMIN_OR_MEMBER, scope_types=["project"],
        description="Attach a Cinder volume to a running sandbox, or detach one (listing them is "
                    "sandredu:sandbox:get).",
        operations=[{"path": SANDBOX + "/{id}/volumes", "method": "POST"},
                    {"path": SANDBOX + "/{id}/volumes/{volume_id}", "method": "DELETE"}]),
    policy.DocumentedRuleDefault(
        name="sandredu:sandbox:events", check_str=ADMIN_OR_READER, scope_types=["project"],
        description="Read a sandbox's event log.",
        operations=[{"path": SANDBOX + "/{id}/events", "method": "GET"}]),
    policy.DocumentedRuleDefault(
        name="sandredu:sandbox:floating_ip", check_str=ADMIN_OR_MEMBER, scope_types=["project"],
        description="Give a sandbox on a network of the project's a floating IP (made with the caller's token, in the "
                    "project's quota), or take it away (decision D14).",
        operations=[{"path": SANDBOX + "/{id}/floating_ip", "method": "POST"},
                    {"path": SANDBOX + "/{id}/floating_ip", "method": "DELETE"}]),
    policy.DocumentedRuleDefault(
        name="sandredu:snapshot:create", check_str=ADMIN_OR_MEMBER, scope_types=["project"],
        description="Take a snapshot of a running or paused sandbox: its memory and disks, kept on its host "
                    "(decision D14). Starting a sandbox from a snapshot is sandredu:sandbox:create.",
        operations=[{"path": SANDBOX + "/{id}/snapshots", "method": "POST"}]),
    policy.DocumentedRuleDefault(
        name="sandredu:snapshot:get", check_str=ADMIN_OR_READER, scope_types=["project"],
        description="Show or list snapshots.",
        operations=[{"path": "/v1/snapshots", "method": "GET"}, {"path": "/v1/snapshots/{id}", "method": "GET"}]),
    policy.DocumentedRuleDefault(
        name="sandredu:snapshot:delete", check_str=ADMIN_OR_MEMBER, scope_types=["project"],
        description="Delete a snapshot (sandboxes started from it keep running).",
        operations=[{"path": "/v1/snapshots/{id}", "method": "DELETE"}]),
    policy.DocumentedRuleDefault(
        name="sandredu:sandbox:fork", check_str=ADMIN_OR_MEMBER, scope_types=["project"],
        description="Fork a running or paused sandbox: a new sandbox from its memory and disks as they are now "
                    "(the action fork; decision D14). The new sandbox is also checked against "
                    "sandredu:sandbox:create.",
        operations=[{"path": SANDBOX + "/{id}/action", "method": "POST"}]),
    policy.DocumentedRuleDefault(
        name="sandredu:usage:get", check_str=ADMIN_OR_READER, scope_types=["project"],
        description="Read what sandboxes used since their claim, for billing by busy time: one sandbox's totals "
                    "(deleted ones too), or those of the project's sandboxes (decision D14, item 3).",
        operations=[{"path": SANDBOX + "/{id}/usage", "method": "GET"}, {"path": "/v1/usage", "method": "GET"}]),
    policy.DocumentedRuleDefault(
        name="sandredu:usage:list:project_id", check_str=ADMIN, scope_types=["project"],
        description="Read the sandbox usage of another project than the token's (GET /v1/usage?project_id=).",
        operations=[{"path": "/v1/usage?project_id={project_id}", "method": "GET"}]),
    policy.DocumentedRuleDefault(
        name="sandredu:template:build", check_str=ADMIN_OR_MEMBER, scope_types=["project"],
        description="Build a private template of the project from a container image, or cancel or forget one of its "
                    "builds (docs/oci-templates.md). Reading builds is sandredu:template:get.",
        operations=[{"path": "/v1/templates/builds", "method": "POST"},
                    {"path": "/v1/templates/builds/{id}", "method": "DELETE"}]),
    policy.DocumentedRuleDefault(
        name="sandredu:template:create", check_str=ADMIN_OR_MEMBER, scope_types=["project"],
        description="Register a template (private to the project).",
        operations=[{"path": "/v1/templates", "method": "POST"}]),
    policy.DocumentedRuleDefault(
        name="sandredu:template:publicize", check_str=ADMIN, scope_types=["project"],
        description="Make a template public.", operations=[{"path": "/v1/templates", "method": "POST"}]),
    policy.DocumentedRuleDefault(
        name="sandredu:template:get", check_str=ADMIN_OR_READER, scope_types=["project"],
        description="Show or list templates (public templates are checked against the caller's project).", operations=[{"path": "/v1/templates", "method": "GET"}]),
    policy.DocumentedRuleDefault(
        name="sandredu:template:delete", check_str=ADMIN_OR_MEMBER, scope_types=["project"],
        description="Delete a template.", operations=[{"path": "/v1/templates/{id}", "method": "DELETE"}]),
    policy.DocumentedRuleDefault(
        name="sandredu:host:list", check_str=ADMIN, scope_types=["project"],
        description="List sandredu hosts and their warm sets.", operations=[{"path": "/v1/hosts", "method": "GET"}]),
    policy.DocumentedRuleDefault(
        name="sandredu:metrics:get", check_str=ADMIN, scope_types=["project"],
        description="Read the service's metrics in Prometheus text format (counts from the database).",
        operations=[{"path": "/v1/metrics", "method": "GET"}]),
    policy.DocumentedRuleDefault(
        name="sandredu:host:update", check_str=ADMIN, scope_types=["project"],
        description="Disable or enable a host (a disabled host gets no new sandboxes and loses its warm VMs).",
        operations=[{"path": "/v1/hosts/{name}", "method": "PATCH"}]),
]


def list_rules():
    return rules
