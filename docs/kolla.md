# Kolla images and the Kolla-Ansible role

Refs pinned in `docs/upstream-refs.md`. Labels: **code**, **measured**, **inferred**.

## What sandredu adds

| Piece | In this repo | Upstream home when proposed |
|---|---|---|
| Image templates `sandredu-base`, `sandredu-api`, `sandredu-conductor`, `sandredu-agent` | `kolla/docker/sandredu/*/Dockerfile.j2` | `kolla@2026.2+: kolla/docker/sandredu/` (2025.1 and 2026.1: `docker/sandredu/`) |
| Source entry for `sandredu-base` | `kolla/kolla-build.conf` (`[sandredu-base] type=local`) | `kolla/common/sources.yaml` (2026.2+) or `sources.py` (2025.1, 2026.1) |
| Service user uid/gid | created in the base Dockerfile (42496) | `kolla/common/users.py` entry `sandredu-user: 42496` (highest used is 42495, code: `kolla@stable/2026.2:kolla/common/users.py:354`) |
| Role `sandredu` (api + conductor + agent) | `kolla/ansible/roles/sandredu/` | `kolla-ansible: ansible/roles/sandredu/` |
| Play | `kolla/ansible/sandredu.yml` | an "Apply role sandredu" play in `ansible/site.yml` like cyborg's (code: `kolla-ansible@stable/2026.2:ansible/site.yml:857`) plus `enable_sandredu` in its `group_by` list |
| Group vars (enable flag, ports) | `kolla/ansible/group_vars/sandredu.yml` | `ansible/group_vars/all/sandredu.yml` (2026.1+); a block in `ansible/group_vars/all.yml` (2025.1) |
| Inventory groups | `kolla/ansible/inventory-snippet.ini` | `ansible/inventory/{all-in-one,multinode}` like `[cyborg-agent:children] compute` (code: `kolla-ansible@stable/2026.2:ansible/inventory/all-in-one:398`) |
| Passwords | `kolla/ansible/passwords-snippet.yml` | `etc/kolla/passwords.yml` |
| Out-of-tree install | `kolla/ansible/install-into-kolla-ansible.sh` | not needed upstream |

## How the pieces work (code)

- **Out-of-tree images**: `kolla-build --docker-dir` adds template directories (code:
  `kolla@stable/2026.2:kolla/common/config.py:229`), and kolla-build registers source options for an image it does
  not know, so `[sandredu-base]` in a build config works (code: `kolla@stable/2026.2:kolla/image/kolla_worker.py:789`).
  Measured in the VM: `--skip-parents` also skips a matched image that has children, so `sandredu-base` never builds
  that way; the working recipe pulls the published `base` and `openstack-base` and uses `--skip-existing`
  (`kolla/kolla-build.conf`, RUNLOG 00:44-00:45).
- **Out-of-tree play**: `kolla-ansible <action> --playbook <file>` runs a user playbook with Kolla-Ansible's inventory,
  globals, `globals.d` and passwords (code: `kolla-ansible@stable/2026.2:kolla_ansible/cli/commands.py:30-36`, same
  in `unmaintained/2025.1`). Ansible resolves `group_vars`, `library`, `action_plugins`, `filter_plugins` and
  `roles` relative to the playbook directory (inferred from Ansible's documented behaviour; confirmed when the deploy
  in the VM runs), so the installer copies the role and play next to `site.yml`.
- **API under uWSGI**: Kolla-Ansible 2026.1+ runs Python API services with uWSGI through the shared
  `service-uwsgi-config` role; `module = <service.wsgi>` (code: `kolla-ansible@stable/2026.2:ansible/roles/cyborg/tasks/config.yml:63`,
  `ansible/roles/service-uwsgi-config/templates/uwsgi.ini.j2:29`). sandredu provides
  `sandredu.wsgi.api:application`. In 2025.1 cyborg-api still ran its own server (code:
  `kolla-ansible@unmaintained/2025.1:ansible/roles/cyborg/templates/cyborg-api.json.j2:2` versus
  `@stable/2026.1:...:2` and `@stable/2026.2:...:2`).
- **The agent container** is privileged with `/dev`, `/run/netns` (shared), `/run/openvswitch` (shared, the host OVS
  socket that Kolla's `openvswitch_vswitchd` also mounts, measured in the VM), `/lib/modules` and the local state
  directory `/var/lib/sandredu` (templates, snapshot memory files, sandbox disks: local disk by design, P5).
- **The vmm container** has the host's cgroup namespace and `/sys/fs/cgroup`, as `nova_libvirt` (`cgroupns_mode: host`), so that the
  VMs' cgroup is beside Nova's and not below the container's: only there does a weight let Nova's VMs go first ([placement.md](placement.md#novas-vms-first)).
  It keeps a process namespace of its own, whose end is what ends the VMs with it. The group's name comes by the environment
  (`SANDREDU_VMM_VMS_CGROUP`): the vmm of an older image ignores it, and would not start with an option it does not know.

## Upgrades and the owner processes (measured)

- Owner processes are children of `sandredu_vmm` (P9). A process keeps the code it started with, and `sandredu_vmm`
  spawns new ones with the code installed in its own container. So new owner-process code (for example the guest
  MTU change, RUNLOG 02:50 to 02:59) reaches a host only when `sandredu_vmm` is recreated, and recreating it ends
  every owner process on that host (its children die with the container). Agent, API and conductor upgrades do not
  touch running sandboxes (measured: agent restart, RUNLOG 01:22).
- Kolla-Ansible recreates a container when its image changes, so an image upgrade of `sandredu_vmm` is the moment
  the owner processes end. Since decision D20 ("Save and restore", Q11) the sandboxes need not end with them: save
  the host's sandboxes first (`openstack sandbox host save <host>`, the host disabled), upgrade, and the agent restores
  them under the new vmm, with the same id, port, address, secrets and event log; running ones carry on (operator
  guide, section 3, "Maintenance without ending sandboxes"). The agent restores only under another vmm than the save's
  (its pid, start time and the host's boot id), because Kolla may restart the agent before it recreates the vmm.
  Owner processes from before D20 do not know the save: the first upgrade to it still ends them, so drain those hosts
  as before: `PATCH /v1/hosts/<host> {"disabled": true}` (admin); the conductor's next warm plan creates nothing there
  and removes its warm VMs, the scheduler places nothing there, running sandboxes keep working; `GET /v1/hosts` shows
  `sandboxes: 0` once they have ended. Then upgrade that host and send `{"disabled": false}`. Disabling wakes the warm
  planning at once (`API.host_update`), which deletes the host's warm VMs within `[conductor] warm_plan_min_gap_s`; a
  create can still claim one of them until then.
- Owner processes that outlive the container (for example transient systemd units on the host, as libvirt's QEMU
  processes do) would avoid even the pause of a save; a reboot would still end them. Save and restore was chosen
  (D20).

## Differences across releases that touch sandredu (code unless marked)

| Topic | 2025.1 | 2026.1 | 2026.2 / master | Effect on sandredu |
|---|---|---|---|---|
| Kolla image tree | `docker/<project>/` | `docker/` | `kolla/docker/` | template path; content is the same |
| Kolla sources | `kolla/common/sources.py` | `sources.py` | `kolla/common/sources.yaml` | where `sandredu-base` source is declared |
| Kolla-Ansible group_vars | one file `group_vars/all.yml` | directory `group_vars/all/*.yml` | same as 2026.1 | installer handles both |
| API process | services run their own server (cyborg-api) | uWSGI via `service-uwsgi-config` | same | sandredu ships a WSGI module; on 2025.1 the role still uses uWSGI (the role exists there too) |
| uWSGI request threads | `service-uwsgi-config` has no `threads` option (only `enable-threads = true`, `uwsgi.ini.j2:5`) | `threads = {{ service_uwsgi_config_threads }}` when defined (`uwsgi.ini.j2:36-37`) | same as 2026.1 | the role writes its own copy of the template (`templates/sandredu-api-uwsgi.ini.j2`) with `threads = sandredu_api_threads` on every release |
| uWSGI HTTP router timeout | no `http-timeout` (uWSGI's 60 s default) | none | none | a 75 s exec ended after 60.3 s (measured on 2025.1); the role's template sets `http-timeout = sandredu_api_request_timeout` (3660 s), and HAProxy's client and server timeouts for sandredu's frontends to the same (Kolla's default is `1m`) |
| Agent data path port 9071, backend TLS copy | port free; `service-cert-copy` copies `<project>-cert.pem`/`-key.pem` when `<project>_enable_tls_backend` | same | same | P14 works the same on all three (code, `service-cert-copy/defaults/main.yml:4`) |
| `--use-test-images` precheck | absent | present | present | measured: 2026.2 prechecks refuse quay.io test images without the flag (`ansible/roles/prechecks/tasks/registry_checks.yml`) |
| Zun role | present | removed | removed | sandredu does not depend on it |
| Redis role / Valkey | redis role present, valkey present | redis role removed | removed | a cloud with `enable_redis: "yes"` must move to Valkey on an upgrade to 2026.x (not sandredu's change, but on the same upgrade path) |
| ProxySQL default | `enable_proxysql: "yes"` | `"{{ enable_mariadb }}"` | same | the role uses `sandredu_database_shard_root_user` like cyborg to create the database; the service's own database user reaches ProxySQL only through the role's `loadbalancer` tasks, which `kolla/ansible/sandredu.yml` runs on the loadbalancer hosts before the role (they also write HAProxy's frontends; missing until 2026-11-12, the single-node VM had HAProxy and ProxySQL off) |
| OVN metadata agent image | `neutron-ovn-metadata-agent` | `neutron-metadata-agent` (the `-ovn-` image tag is absent on quay.io for 2025.2 and 2026.1 too, measured) | the container `neutron_ovn_metadata_agent` runs image `neutron-metadata-agent:2026.2-ubuntu-noble` (measured in the VM) | none |
| `kolla_set_configs`: `directories` and modes | no `directories` step; modes of `config_files` and `permissions` as in 2026.1 (kolla@8f0dd4c:`docker/base/set_configs.py:374-376`) | `create_directories` (`set_configs.py:344-354`) applies each entry's mode through `set_perms`, which turns a 4-character mode into its first character, `o`, then the rest before `int(perm, base=0)` (`:394-396`) | `[0-7]{3,4}` or `0o[0-7]{3,4}` (kolla@f1061fd:`kolla/docker/base/set_configs.py:452-461`) | `"2775"` stopped the bootstrap containers on 2026.1 (measured on Kolla-Ansible 22.2.0 by the coordinating session, reported 2026-11-14); the role writes `"0o2775"`, which all three read as 0o2775 (`tests/unit/test_kolla_role_configs.py`) |

The table rows were checked with `git cat-file`/`git show` at the pinned refs (RUNLOG 00:4x entries).

## Local deployment (measured, see RUNLOG for times)

`scripts/vm/sandredu-deploy.sh` runs in the VM: `buildenv` (kolla in a venv: stable/2026.2 at `f1061fd` from git,
because 23.0.0 from PyPI renders a Cloud Archive suite that answers 404; `kolla==20.6.0` for 2025.1; podman
socket), `images` (kolla-build), `role` (install into Kolla-Ansible, kolla-genpwd), `network` (Neutron `public` flat
on physnet1 and `sandredu-sandboxes` Geneve with a router), `deploy` (`kolla-ansible deploy --playbook
.../sandredu.yml`), `template` (rootfs and kernel images into Glance).
