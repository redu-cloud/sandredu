# Scripts

Each script's first comment lines say what it does and how to call it. The ones in `scripts/` run on the host as
the normal user (no root); the ones in `scripts/vm/` run inside the test VM `sandredu-aio`, where the cloud-init user
has sudo. Measurement and check tools that talk to a cloud are in [`tools/`](../tools/README.md).

## Host

| Script | What |
|---|---|
| `vm-create.sh`, `vm-stop.sh`, `vm-destroy.sh` | the test VM's life: create (checks free memory and disk first), shut down, remove with its volumes (only libvirt objects named `sandredu-*`) |
| `vm-nested.sh off\|on\|status` | nested virtualization for the test VM: `off` hides the CPU's svm or vmx flag from the guest (a `<feature policy='disable'>` in the domain's `<cpu>`), so the VM has no KVM, as a VirtualBox VM without nested VT-x/AMD-V; the VM must be shut off, the XML before is kept in `.vm/` |
| `vm-ssh.sh`, `vm-scp.sh` | a shell or a command in the VM; copy files into it |
| `vm-sync-src.sh` | the working tree and the VM scripts and tools into the VM (`~/sandredu-src`, `~/sandredu-scripts`) |
| `vm-sync-devmode.sh [--restart \| --restart-all]` | the working tree into Kolla's dev-mode source directory; `--restart` restarts API, conductor and agent; `--restart-all` the vmm first too, which ends every sandbox on the host |
| `vm-deploy.sh [--restart \| --restart-all \| --sync-only] [COMMIT]` | HEAD (or COMMIT's files, through `git archive`, for a branch measured before it merges) into the VM in dev mode (both syncs above, then the restart, or none), refused while the deployed paths differ from HEAD (without COMMIT); records the commit in `/opt/stack/sandredu/DEPLOYED_COMMIT` |
| `vm-fetch-measurements.sh` | a result directory of the VM into `docs/measurements` with a prefix |
| `mem-watchdog.sh` | shuts the VM down if the host's available memory drops under 3 GB; keep it running while the VM runs |
| `post-soak2.sh` | after the second 2025.1 soak: its files and summaries into `docs/measurements`, then the deploy and the 2025.1 checks |
| `post-release-soak.sh` | after the 2026.2 release soak: its result files, by name, into `docs/measurements` and the soak report |
| `after-soak-auto.sh [minutes]` | waits for the release soak's end, then `post-release-soak.sh`, `vm-deploy.sh --restart` and `vm/after-release-soak.sh` in the VM, in that order; its log in `.vm/` |
| `after-chain-auto.sh [hours]` | waits for the post-soak chain's end, then `post-after-release.sh`, `vm-sync-src.sh`, and in the VM `vm/mixed-modes-cold.sh` and `vm/soak-renames-off.sh`; its log in `.vm/` |
| `post-p24-check.sh` | after `vm/p24-default-check.sh`: its files by name into `docs/measurements/vm_2026.2_p24_defaults_*`, and each arm's summary |
| `post-after-release.sh` | after `vm/after-release-soak.sh`: the result files of its runs, by name, into `docs/measurements`, and the A-B table (`tools/ab_table.py`) |
| `fetch-downloads.sh` | Firecracker, Cloud Hypervisor and the Ubuntu image from official sources, checked against published checksums |
| `build-template.sh` | a template root filesystem (Ubuntu 24.04, Node.js, the guest agent) without root |
| `fetch-upstream.sh`, `cite.sh` | upstream repositories at the pinned refs, and `repo@ref:path:line` citations from them |
| `ci-local.sh [--no-tests]` | CI's checks on this machine (ruff, samples, no dashes, docs links, YAML, the wheel, the tests), for when GitHub's runners do not run |
| `record-pypi-hashes.sh` | the sha256 of every PyPI file a virtualenv was installed from (`docs/downloads/`) |

## Inside the VM

| Script | What |
|---|---|
| `kolla-aio-setup.sh` | OpenStack all-in-one with Kolla-Ansible (`RELEASE=2026.2` or `2025.1`), phase by phase |
| `sandredu-deploy.sh` | sandredu's images, role, network, deploy and template on that cloud |
| `switch-back-2026.2.sh` | from the 2025.1 deployment back to 2026.2 |
| `manual-install-test.sh` | the manual install guide, step by step, next to the Kolla cloud (`--restore` goes back) |
| `measure-set.sh` | the measurement set: warm creates on both engines, exec, cold, burst, isolation |
| `measure-2025.1.sh`, `measure-2025.1-fixed.sh`, `ab-prefault.sh`, `after-*.sh` | the runs of 2026-11-07, in the order the run log describes |
| `soak-run.sh`, `soak-sample.py` | a soak with a resource sampler beside it and a consistency check after it |
| `ch-confinement-check.sh`, `placement-check.sh` | how a Cloud Hypervisor VMM is confined; that sandbox allocations reduce what Nova can schedule |
| `tls-data-path-check.sh` | the data path over TLS deployed by Kolla with a test CA, its checks, `--revert` (run 2026-11-07) |
| `second-agent.sh`, `two-hosts-run.sh` | a second agent and vmm in the same VM as another host (`MODE2=dedicated` for its own root provider), and the two-host check around it (run in shared mode 2026-11-08) |
| `libvirt-mdevctl-check.sh`, `park-check.sh`, `park-soak.sh` | Nova's libvirtd under sandbox churn with and without `mdevctl` (issue #19); interface moves between namespaces; a soak with `[agent] park_pool_ports` |
| `release-measure.sh`, `final-soak.sh` | the release's numbers (quiet-host runs, the measurement set, idle resume); the release's 8-hour soak with memory reports and libvirtd samples |
| `soak-renames-off.sh [hours]` | the soak proposal P24 waited for: `[agent] rename_pool_ports = false` through `final-soak.sh`, with zone checks before and after and the end state of zones and interfaces |
| `p24-default-check.sh [minutes per arm]` | after P24: the code's port defaults under churn, first with `park_pool_ports` on (the VM's setting), then with it off too (the shipped defaults); zone checks, pool hits, warnings, parked interfaces and libvirtd's mdevctl threads per arm; nova_libvirt restarted at the end |
| `soak-malloc-arenas.sh [hours] [arenas]` | issue #17's experiment: `[DEFAULT] malloc_arena_max` (branch `malloc-arenas`, deployed with `vm-deploy.sh --restart COMMIT`) in the API, conductor and agent, through `final-soak.sh`, with the soak without renames as the baseline; stops before the soak unless each service logs the cap |
| `t6-checks.sh [creates per engine] [minutes]` | `docs/next-tasks.md` T6: cold creates on a quiet host per engine (where the owner start goes, the guest's connect), then a short churn with neutron-server's CPU and port-status log lines per cycle (issue #20) |
| `second-conductor.sh setup\|start\|failover\|stop\|teardown` | issue #14 in one VM: a second conductor beside Kolla's (host `sandredu-aio-c2`, from the manual install's virtualenv) and a failover of the warm-planning lease between them, a graceful stop one way and a SIGKILL the other |
| `qemu-e2e.sh no-kvm\|switch\|run\|restore\|compare` | the qemu engine where there is no KVM (run with nested virtualization off): proof that the VM has no KVM, the agent's image with QEMU and the engines set to qemu, then end to end (`tools/check_engine_e2e.py`, link-local refused, isolation) and create to first command, warm and cold, and exec latency; `restore` puts the engines back; `compare` measures Firecracker the same way once KVM is back |
| `unsupported-checks.sh [output directory]` | the refusals of unsupported setups on the real cloud: the agent's host check (as deployed, a missing bridge, a chassis of another name, no QEMU binary) and its entry point refusing to start; ports (IPv4 only, a failed binding refused, IPv6-only refused); a qcow2 template refused; the Kolla precheck (ML2/OVS, cgroup v1); the image guards rendered by Kolla; then Firecracker end to end |
| `network-integration-checks.sh [output directory]` | sandboxes in OpenStack networking: on a network of the project's, the default group (sandboxes reach each other), a group chosen at create (they do not), the project's own port with a fixed IP, a floating IP reached from the VM, the port released and kept after the delete, list filters; the cloud's sandbox network still isolated; the agent and the Kolla precheck refusing an empty sandbox security group |
| `background-exec-checks.sh [output directory]` | background commands (issue #13) on the real cloud: streamed output, TERM and group kills, output past the 1 MiB kept, the idle-pause guard, the list and the event log (`tools/check_background_exec.py`); the waiting exec's latency beside it |
| `cinder-lvm-setup.sh [GB]` | Cinder with its LVM driver over iSCSI for the test cloud: a loop device as the volume group `cinder-volumes` (a unit attaches it at boot), the host's iscsid off, Kolla's iscsi and cinder roles, sandredu's role again |
| `volume-checks.sh [output directory]` | Cinder volumes on Firecracker sandboxes (`tools/check_volumes.py`), then the warm path with the volume slots every Firecracker snapshot carries |
| `warm-network-ab.sh [iterations per arm] [template] [output directory] [gap seconds]` | warm VMs on a network of the project's ([`docs/warm-networks.md`](../docs/warm-networks.md), section 8): `[api] warm_network_attach` off, on, off with create to first command on that network in each arm, a plain warm claim beside it in the arm that has it on, one moved sandbox's port as Neutron has it, the warnings of each arm; with a gap, that many seconds of quiet before each create; the rendered configurations restored and the network deleted after; when Neutron's uwsgi log gives each request's start in milliseconds (set by hand for the run), each arm's window of Neutron's logs for `tools/neutron_overlap.py` |
| `warm-refill-held-ab.sh [iterations per arm] [template] [output directory] [warm VMs of the copy]` | moved creates back to back with the option on in every arm, from a private copy of the template keeping enough warm VMs for an arm: the conductor's warm planning as configured, held back, as configured; each arm's window of Neutron's logs as above; the configurations restored, the copy and the network deleted after |
| `neutron-window.py <from> <to> <output prefix>` | neutron-server's request log (with the millisecond log format) and its own log cut to a window as two compact files, UUIDs cut to 8 characters (with sudo) |
| `mixed-modes-cold.sh` | cold creates while hosts in two capacity modes are usable (a dedicated second host): the conductor's query per mode with the other modes' traits forbidden (issue #21) |
| `rename-ab.sh`, `warm-demand-run.sh`, `after-release-soak.sh` | `[agent] rename_pool_ports` on, off, on with conntrack zone checks; warm sets sized from demand (P21); the chain of both after the release soak |
| `rootfs-swap-guest.sh`, `flatten-image.sh` | a rootfs with a new guest agent; an image rebuilt as one layer |
| `neutron-hash-ring-fix.sh` | Neutron's OVN hash ring after a VM reboot |

## Three PCs

For the three-PC test, run on the PCs (node 1 has the source):

| Script | What |
|---|---|
| `three-node/bg.sh start\|wait\|tail NAME` | a long job detached from the serial console, its log in `~/3n/logs/NAME.log` and its exit code in `NAME.exit` |
| `three-node/fill-config.sh VALUES` | `kolla/three-node/` copied to `~/3n/config/` with every placeholder filled from one file of values; refuses a missing value or a placeholder left |
| `three-node/libvirt-sample.sh INTERVAL COUNT NODE...` | issue #19: Nova's libvirtd threads, mdevctl threads, its container's processes and nova-compute's errors on each PC over SSH |
