# Downloads and their checksums (rule 7)

Release binaries and images are in RUNLOG with their sha256 and the checksum they were checked against
(Firecracker, Cloud Hypervisor, Ubuntu cloud image and squashfs, Node.js, libatomic1). This directory holds the
rest:

| File | What |
|---|---|
| `sandredu-venv.sha256`, `venv-master-constraints.sha256`, `venv-uc-2026.2.sha256` | PyPI files of the host test venvs (sandredu's dependencies at current releases and at OpenStack master's upper-constraints) |
| `venv-nova.sha256`, `venv-placement.sha256` | PyPI files of the venvs used to test the nova and placement patches (master upper-constraints) |
| `venv-kolla-ansible.sha256` | PyPI files of the venv used to test the Kolla-Ansible patch |
| `venv-uc-2025.1.sha256`, `venv-tox.sha256` | PyPI files of the host venv with OpenStack 2025.1 upper-constraints and of the venv that holds tox |
| `vm-kolla-venv.sha256`, `vm-kolla-build-venv.sha256` | PyPI files of Kolla-Ansible and kolla-build venvs inside the VM (kolla itself from git at a pinned commit, see RUNLOG) |
| `vm-kolla-venv-2025.1.sha256`, `vm-kolla-build-venv-2025.1.sha256` | PyPI files of the Kolla-Ansible 20.6.0 and kolla 20.6.0 venvs for the 2025.1 deploy inside the VM (hashed in the VM the same way, 2026-11-07 10:0x UTC) |
| `venv-wsproxy.sha256` | wsproto 1.3.2 and h11 0.16.0 from PyPI (OpenStack 2026.2 upper constraints), for sandredu-wsproxy, downloaded with `pip download --no-deps --only-binary=:all:` on 2026-11-22 between 21:31 and 21:37 UTC, checked against PyPI's published sha256, installed from those files into the host test venv |
| `dev-coverage.sha256` | coverage 7.17.2 from PyPI, downloaded on its own and installed from that file into the host test venv for a coverage run (2026-11-07 11:5x UTC) |
| `desktop-browser-packages.txt` | every package and version in the desktop-browser template's root filesystem (`dpkg-query`, 2026-11-19 02:18 UTC build): Ubuntu archive packages and Firefox from packages.mozilla.org, all checked by apt's signatures; the base tarball and the Mozilla key are in RUNLOG 2026-11-19 |
| `vm-container-images.txt` | digest of every container image in the VM: 32 from quay.io/openstack.kolla, 4 built locally (`localhost/sandredu/*`), none from elsewhere |

pip does not keep the hashes of index installs, so `scripts/record-pypi-hashes.sh` fetched the same pinned versions
again (2026-11-07 04:23 UTC, mostly from pip's cache) and hashed the files; each list has one file per pinned
package. Editable installs (sandredu, nova, placement from their checkouts) are not PyPI downloads.

The fetched files themselves were deleted after hashing (2026-11-07 06:04 UTC, to keep the host above its disk
floor); the `.sha256` lists are the record, and `pip download --require-hashes` with them fetches the same files.
