# Kolla images and Kolla-Ansible role for sandredu

- `docker/sandredu/`: Kolla image templates (`sandredu-base`, `-api`, `-conductor`, `-agent`), in the layout Kolla
  2026.x uses (`kolla/docker/<project>/<image>/Dockerfile.j2`). Build out of tree:
  `kolla-build --engine podman --docker-dir kolla/docker --config-file kolla/kolla-build.conf --skip-parents sandredu`.
- `ansible/`: the role (`roles/sandredu`, modelled on `cyborg`), its playbook, group vars, inventory and password
  snippets, and `install-into-kolla-ansible.sh`, which drops them into an installed Kolla-Ansible so that
  `kolla-ansible deploy --playbook <share>/ansible/sandredu.yml` works. Upstream, the same files become a
  kolla-ansible patch (see `docs/kolla.md`).
- The role writes the API's uWSGI file from its own template (`roles/sandredu/templates/sandredu-api-uwsgi.ini.j2`,
  a copy of Kolla's `service-uwsgi-config` template) to set request threads on every release and an HTTP router
  timeout as long as the longest exec; it also raises HAProxy's client and server timeouts for sandredu
  (`sandredu_api_request_timeout`, 3660 s). Kolla's defaults (no `http-timeout`, so 60 s; HAProxy `1m`) ended a
  75 s exec after 60.3 s (measured, RUNLOG 2026-11-07 11:21).

- [three-node/](three-node/README.md): the configuration for the three-PC test:
  inventory hosts and builder, 2025.1 globals shaped like redu's, sandredu overrides, nova-libvirt without mdevctl.
