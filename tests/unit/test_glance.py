import hashlib

import pytest

from sandredu.common import exception, glance


class _R:
    def __init__(self, status, body=None, content=b""):
        self.status_code, self._body, self._content = status, body, content

    def json(self):
        return self._body

    def iter_content(self, chunk_size):
        for i in range(0, len(self._content), 3):
            yield self._content[i:i + 3]


def _fake(monkeypatch, served: bytes, meta: dict):
    class A:
        @staticmethod
        def get(path, stream=False, raise_exc=False):
            if path.endswith("/file"):
                return _R(200, content=served)
            return _R(200, {"id": "img", **meta})
    monkeypatch.setattr(glance, "_adapter", lambda: A)


def test_download_checks_glance_multihash(tmp_path, monkeypatch):
    data = b"rootfs bytes"
    _fake(monkeypatch, data, {"os_hash_algo": "sha512", "os_hash_value": hashlib.sha512(data).hexdigest()})
    r = glance.download("img", tmp_path / "ok")
    assert r == {"bytes": len(data), "hash_algo": "sha512", "verified": True}
    assert (tmp_path / "ok").read_bytes() == data


def test_download_of_a_changed_image_fails_and_leaves_no_file(tmp_path, monkeypatch):
    _fake(monkeypatch, b"tampered", {"os_hash_algo": "sha512", "os_hash_value": hashlib.sha512(b"orig").hexdigest()})
    with pytest.raises(exception.SandreduException, match="does not match its sha512"):
        glance.download("img", tmp_path / "bad")
    assert not (tmp_path / "bad").exists()


def test_download_falls_back_to_md5_checksum(tmp_path, monkeypatch):
    data = b"older image"
    _fake(monkeypatch, data, {"checksum": hashlib.md5(data).hexdigest()})
    assert glance.download("img", tmp_path / "f")["hash_algo"] == "md5"
