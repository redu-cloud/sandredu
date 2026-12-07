"""The decision seam. `load()` returns the configured plugin (stevedore namespace `sandredu.seam`)."""

from __future__ import annotations

from sandredu.conf import CONF

_seam = None


def load():
    global _seam
    if _seam is None:
        name = CONF.seam.driver
        try:
            from stevedore import driver

            _seam = driver.DriverManager("sandredu.seam", name, invoke_on_load=True).driver
        except Exception:  # noqa: BLE001 - source checkout without entry points
            if name == "default":
                from sandredu.seam.default import DefaultSeam

                _seam = DefaultSeam()
            elif name == "remote":
                from sandredu.seam.remote import RemoteSeam

                _seam = RemoteSeam()
            else:
                raise
    return _seam


def reset() -> None:
    global _seam
    _seam = None
