"""The engine validates tokens without their service catalog (3 Dec 2026, redu's speed session; the Kolla role's
`sandredu_include_service_catalog`, default false).

keystonemiddleware 13.0.2 (code: keystonemiddleware/auth_token/__init__.py:701, _identity.py:51): with its
include_service_catalog on (its default), each token is validated with its whole service catalog, kept so in memcached
(encrypted, [keystone_authtoken] memcache_security_strategy), and every request is given it as an X-Service-Catalog
header. Pinned here:
- the role's default is false and its config template writes it into [keystone_authtoken], as oslo.config reads it;
- nothing in sandredu reads a caller's catalog: its only catalog read is oslo.limit's own credentials' (common/quota.py,
  the endpoint id of this service), and its service clients find their endpoints through their own credentials
  (api/app.py _caller_neutron, _caller_cinder). So the change alters no behaviour. Code that starts reading a caller's
  catalog fails the last test: turn the role's default back on with it.
"""

import pathlib
import re

import jinja2
import yaml

ROOT = pathlib.Path(__file__).resolve().parents[2]
ROLE = ROOT / "kolla" / "ansible" / "roles" / "sandredu"


def _authtoken_line(name: str) -> str:
    tpl = (ROLE / "templates" / "sandredu.conf.j2").read_text()
    section = tpl.split("[keystone_authtoken]\n", 1)[1].split("\n[", 1)[0]
    lines = [line for line in section.splitlines() if line.split("=")[0].strip() == name]
    assert len(lines) == 1, lines
    return lines[0]


def test_the_role_asks_for_tokens_without_their_catalog():
    defaults = yaml.safe_load((ROLE / "defaults" / "main.yml").read_text())
    assert defaults["sandredu_include_service_catalog"] is False
    line = _authtoken_line("include_service_catalog")
    # as Ansible renders a YAML false
    assert jinja2.Template(line).render(**defaults) == "include_service_catalog = False"


def test_keystonemiddleware_reads_the_rendered_line_as_off(tmp_path):
    from keystonemiddleware.auth_token import _opts
    from oslo_config import cfg

    conf_file = tmp_path / "sandredu.conf"
    conf_file.write_text("[keystone_authtoken]\n" + jinja2.Template(_authtoken_line("include_service_catalog")).render(
        sandredu_include_service_catalog=False) + "\n")
    conf = cfg.ConfigOpts()
    conf.register_opts(_opts._OPTS, group="keystone_authtoken")
    conf(["--config-file", str(conf_file)], project="sandredu-test")
    assert conf.keystone_authtoken.include_service_catalog is False


def test_nothing_reads_a_callers_catalog():
    pattern = re.compile(r"service.?catalog", re.I)
    hits = []
    for path in sorted((ROOT / "sandredu").rglob("*.py")):
        for number, line in enumerate(path.read_text().splitlines(), 1):
            if pattern.search(line):
                hits.append((path.relative_to(ROOT).as_posix(), line.strip()))
    # oslo.limit's own credentials' catalog: the endpoint id of this service, not a caller's
    assert [h for h in hits if not (h[0] == "sandredu/common/quota.py"
                                    and "auth.get_access(sess).service_catalog" in h[1])] == []
