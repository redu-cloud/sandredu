"""python-openstackclient plugin: `openstack sandbox ...` (entry point group `openstack.cli.extension`)."""

from __future__ import annotations

from osc_lib import utils

DEFAULT_API_VERSION = "1"
API_VERSION_OPTION = "os_sandbox_api_version"
API_NAME = "sandbox"
API_VERSIONS = {"1": "sandredu.client.Client"}


def make_client(instance):
    """The sandredu client on the session, region and interface openstackclient already set up."""
    cls = utils.get_client_class(API_NAME, instance._api_version[API_NAME], API_VERSIONS)
    return cls(instance.session, interface=instance.interface, region_name=instance.region_name)


def build_option_parser(parser):
    parser.add_argument(
        "--os-sandbox-api-version",
        metavar="<sandbox-api-version>",
        default=utils.env("OS_SANDBOX_API_VERSION", default=DEFAULT_API_VERSION),
        help="sandredu API version, default=%s (Env: OS_SANDBOX_API_VERSION)" % DEFAULT_API_VERSION,
    )
    return parser
