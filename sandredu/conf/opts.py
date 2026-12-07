"""Entry point for oslo-config-generator (namespace `sandredu`)."""

from sandredu import conf


def list_opts():
    return conf.list_opts()
