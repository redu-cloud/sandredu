# Contributing to sandredu

Thanks for looking. sandredu is an OpenStack service, so it follows OpenStack's habits: oslo libraries, pbr, a
generated configuration sample, secure RBAC policy defaults, Alembic migrations. This page is how to work on it.

## Set up

```
git clone https://github.com/redu-cloud/sandredu.git && cd sandredu
python3 -m venv .venv
.venv/bin/pip install -c https://releases.openstack.org/constraints/upper/2026.2 -e ".[test]"
```

Python 3.11 or newer for the 2026.2 constraints (3.10 works with the 2025.1 ones). pbr takes the version from git;
in a tree without `.git`, set `PBR_VERSION=0.2.0`.

## Run the tests

```
.venv/bin/python -m pytest -q -p no:cacheprovider tests
# the same on MariaDB, as a cloud has it (locks and index hints are for MariaDB only); each test makes and drops its database:
SANDREDU_TEST_DB=mysql+pymysql://root:PASSWORD@127.0.0.1:3306 .venv/bin/python -m pytest -q -p no:cacheprovider tests
```

or with tox, as in other OpenStack projects: `tox -e py3` (unit), `tox -e functional`, `tox -e pep8` (ruff and the
dash check), `tox -e genconfig`, `tox -e genpolicy`. `TOX_CONSTRAINTS_FILE` selects other constraints, for example
`https://releases.openstack.org/constraints/upper/2025.1`. System packages are listed in `bindep.txt`.

- `tests/unit/`: the whole control plane in one process with fakes (a fake engine, a fake Placement, SQLite,
  direct calls instead of RabbitMQ): API, conductor, agent, owner process (also over its real socket), data path,
  quotas, policy, Python client, OSC plugin, `sandredu-manage`, and `docs/reference/openapi.yaml` against the
  routes. About a minute (323 tests at c6f1bfe). Line coverage (coverage.py, not in the test requirements):
  `.venv/bin/python -m coverage run --source=sandredu -m pytest -q -p no:cacheprovider tests` then `coverage
  report`; 81% of `sandredu/` at c6f1bfe (2026-11-07, unit and functional tests on a host with KVM; 80% at
  78ac421). The `cmd/` entry points run in subprocesses (tests and deployments), which coverage does not follow.
- `scripts/ci-local.sh` runs CI's checks on this machine (all but other Python versions and the Rust build);
  use it before a push while GitHub's runners do not run.
- Every failing test is also appended, with the time, to `.cache/test-failures.log` (`tests/conftest.py`), so a run
  whose output was cut still names what failed. Look there before calling a failure that did not repeat unknown.
- An API change that adds or removes a route, or a field of a sandbox, template, exec result or event, also changes
  `docs/reference/openapi.yaml` (its test fails otherwise) and `docs/reference/api.md`.
- A new configuration option also goes into `etc/sandredu/sandredu.conf.sample` (`tox -e genconfig`; CI checks
  it). If the generator also rewrites help text of other libraries because your venv has other versions than CI's,
  commit only your option's part.
- `tests/functional/`: real Firecracker and Cloud Hypervisor VMs on `/dev/kvm` (restore, claim, exec, files,
  fork, guest events, idle pause, Landlock), skipped where KVM or the VMM binaries are missing.
- Run them in one process (no `-n`): several tests start threads and servers.
- Do not call `monkeypatch.undo()` inside a test: the autouse fixture in `tests/conftest.py` uses the same
  `monkeypatch` for the test's fresh database, and undoing it brought back the module's original database facade
  (a flaky 500 in CI, 2026-11-07). Put back the one thing you patched with another `monkeypatch.setattr`.
- Temporary directories: use the `short_tmp` fixture (`tests/conftest.py`) when a path must stay short for a Unix
  socket; it removes them after the test. `tempfile.mkdtemp` without cleanup left 26 GiB of VM files in /tmp.

There is no GitHub CI (removed 2026-11-19). Before each push, run `scripts/ci-local.sh`: `ruff` for errors and
unused imports, checks that the configuration and policy samples are current, that no file has an em or en dash,
that links and `#anchors` between the Markdown files resolve (`tools/check_docs.py`), that YAML parses, and the test
suite on this machine's Python. It does not run other Python versions or constraint sets, or build the Rust guest
agent (the script's header says how).

## The guest agent

```
cd guest && cargo build --release -j 4 --target x86_64-unknown-linux-musl
```

A static binary that runs as PID 1 in the VM and talks to the host over vsock (`guest/src/`). Crate checksums are
pinned in `guest/Cargo.lock`.

## A full cloud for testing

`scripts/vm-create.sh` builds a libvirt VM with a Kolla-Ansible all-in-one OpenStack 2026.2 and sandredu in it
(8 GB RAM, 4 vCPUs, nested KVM); `scripts/vm-ssh.sh`, `scripts/vm-sync-devmode.sh --restart` (Kolla dev mode: your
working tree in the containers) and `scripts/vm-stop.sh` drive it. `tools/measure_first_command.py` measures create
to first command. Not needed for most changes: the unit tests cover the control plane.

New owner-process code reaches a Kolla host only when `sandredu_vmm` restarts (it is the parent of the owner
processes, `docs/kolla.md`).

## Making changes

- **Configuration options**: add them to `sandredu/conf/__init__.py` (or the module's own list, registered in
  `list_opts()`), with help text, and descriptions for `choices`. Paths default to `$state_path/...`. Then
  regenerate the sample and commit it:

  ```
  oslo-config-generator --config-file etc/sandredu/sandredu-config-generator.conf
  oslopolicy-sample-generator --config-file etc/sandredu/sandredu-policy-generator.conf
  ```

- **Policy**: rules live in `sandredu/common/policies.py`, with secure RBAC defaults (`reader`, `member`,
  `admin`).
- **Database**: a new Alembic revision in `sandredu/db/migration/versions/`; `sandredu-manage db sync` applies it.
  Never edit a released revision.
- **API**: keep [docs/reference/api.md](docs/reference/api.md) in step; errors are JSON with the HTTP code that the
  reference lists.
- **Engines**: [docs/contributor/engine-plugins.md](docs/contributor/engine-plugins.md).
- **Decision seam** (size, placement, warm sets): [docs/decision-seam.md](docs/decision-seam.md).
- **Kolla role**: `kolla/ansible/roles/sandredu/`; options that operators set become variables in its defaults.

## Style

- Python: what ruff's error checks accept, the existing module layout, type hints on public functions.
- Docs and comments: plain words, short sentences, no em or en dashes (CI rejects them). Name the file and line
  instead of describing it.
- Claims in docs are labeled: **measured** (a command ran; say where the output is), **code** (cited as
  `path:line`, upstream as `repo@ref:path:line` with refs from [docs/upstream-refs.md](docs/upstream-refs.md)) or
  **inferred** (say what would settle it).
- A failed or skipped step is reported as failed or skipped.

## Commits and pull requests

- Small commits with a message that says what changed and why; mention what was measured.
- Open a pull request against `main`; the template asks what you changed, how you tested it, and which docs you
  touched.
- Contributions are under the Apache License 2.0 ([LICENSE](LICENSE)).

## Where things are written down

- [docs/build-map.md](docs/build-map.md): every piece of OpenStack code sandredu adds or touches, at pinned refs.
