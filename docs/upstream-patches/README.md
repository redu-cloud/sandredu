# Upstream patch drafts

Written against `master` at the commits in `docs/upstream-refs.md` (nova 7f4ec7ea, placement 180e7e4e,
kolla-ansible 1746993a) and tested
locally in throwaway venvs with master's upper-constraints. Not submitted anywhere.

| Patch | What it fixes | Tested (measured, 2026-11-07) |
|---|---|---|
| `nova-0001-audit-skip-foreign-consumer-types.diff` | `nova-manage placement audit --delete` deleted allocations that another service (sandredu, `consumer_type: SANDBOX`) made against a compute node provider (`nova/cmd/manage.py` FIXME at master:2656). The audit now reads the consumer type (placement 1.38) of each suspected orphan and skips types other than INSTANCE, MIGRATION and `unknown` (allocations written before 1.38, as nova writes them). Adds `SchedulerReportClient.get_consumer_type()`. | the existing `test_check_orphaned_allocations_for_provider` (adapted) and a new `test_check_orphaned_allocations_skips_foreign_consumer_types` pass; the new test FAILS on unpatched code ("_delete_allocations_from_consumer called 2 times") |
| `kolla-ansible-0001-podman-compare-normalised-volume-paths.diff` | With podman, a dev-mode volume built as `kolla_dev_repos_directory ~ '/<project>'` is `/opt/stack//<project>`, podman stores the bind source as `/opt/stack/<project>`, and `PodmanWorker.compare_volumes` compares the raw strings, so `service-check-containers` recreates every dev-mode container on every deploy (measured with `sandredu_vmm`, RUNLOG 03:04 and 03:14). The comparison now normalises absolute paths. | new `test_compare_volumes_double_slash_neg` FAILS on unpatched master and passes with the patch; all 138 podman worker tests pass, 2 skipped (`python -m unittest tests.kolla_container_tests.test_podman_worker`, module_utils linked as `tests/link-module-utils.sh` does), 2026-11-07 04:22 |
| `placement-0001-rp-allocations-consumer-type.diff` | Microversion 1.40: `consumer_type` per consumer in `GET /resource_providers/{uuid}/allocations`, so services sharing a provider can tell consumers apart in one call (lets the nova audit and the resource tracker skip foreign consumers without one call per consumer). Loads `consumer_type_id` in the provider allocation query, version history, gabbi test, release note. | full placement suite: 1734 passed, 16 skipped, 0 failed (`stestr --test-path=./placement/tests run --concurrency 2`) |

Drafts added later on 2026-11-07, from the 2025.1 deploy:

| Patch | What it fixes | Tested |
|---|---|---|
| `oslo.messaging-0001-backport-2025.1-reply-wait.diff` | Every RPC `call` on oslo.messaging 14.8.0 to 18.1.x waits for its reply in 0.5 s steps (`ReplyWaiters.get` polls and sleeps 0.5 s), so OpenStack 2024.1 to 2026.1 services pay at least half a second per call (measured on 2025.1: 504.9 ms median per call, 10 to 12 ms on 2026.2). Upstream reverted it on master in 40eb4af (bug 2147539, released in 18.2.0). This is that commit cherry-picked onto `unmaintained/2025.1` (5ae4ef6), applied without conflicts; `stable/2025.2` and `stable/2026.1` need the same. | not run here: oslo.messaging's test requirements (oslotest and others) are not installed. sandredu carries the same change at start (`sandredu/common/rpc.py:fix_reply_wait`), measured: 13.1 ms per call on 2025.1 |
| `kolla-ansible-0002-service-uwsgi-config-http-timeout.diff` | `service-uwsgi-config` writes no `http-timeout`, so uWSGI's HTTP router ends any request after 60 s without a byte (measured: a 75 s sandredu exec ended after 60.3 s). Adds an optional `service_uwsgi_config_http_timeout` and a release note, against master 1746993a. | the template rendered with Jinja2 without the variable (no line) and with it (`http-timeout = 3660`); Kolla's own tests not run |

Not drafted (small, no code risk): service-types-authority entry `sandbox`; os-traits `OWNER_SANDREDU`; Kolla
`users.py` uid 42496 and `sources.yaml` entry; the Kolla-Ansible role and play (the files are in `kolla/`).
