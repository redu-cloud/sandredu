#!/usr/bin/env python3
"""Which sandredu code a host runs: one SHA-256 over the package's Python files (their paths and bytes), the same for
an installed package and for a commit of this repository. Kolla's images install sandredu with a fixed version
(PBR_VERSION), so the version string does not say which commit they were built from; this does.

On a host, for the code a container has installed (stdin: the container needs nothing of this repository):
    sudo podman exec -i sandredu_api python3 - < tools/code_fingerprint.py
For a commit, in this repository:
    tools/code_fingerprint.py --commit 5286dc5
For a directory that holds the package (a checkout, an unpacked archive):
    tools/code_fingerprint.py --path /path/to/checkout

A running owner process keeps the code it started with: the fingerprint of the sandredu_vmm container says what new
owner processes get, not what older ones run (docs/admin/rollout-since-5286dc5.md, step 0).
"""

import argparse
import hashlib
import pathlib
import subprocess
import sys
import tarfile
import tempfile


def fingerprint(package_dir: pathlib.Path) -> tuple[str, int]:
    h = hashlib.sha256()
    files = sorted(p for p in package_dir.rglob("*.py") if "__pycache__" not in p.parts)
    for p in files:
        h.update(p.relative_to(package_dir).as_posix().encode() + b"\0" + p.read_bytes() + b"\0")
    return h.hexdigest(), len(files)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--commit", help="a commit of this repository (run inside it)")
    ap.add_argument("--path", help="a directory holding sandredu/ (a checkout or an unpacked archive)")
    a = ap.parse_args()
    if a.commit:
        with tempfile.TemporaryDirectory() as d:
            data = subprocess.run(["git", "archive", "--format=tar", a.commit, "sandredu"], check=True,
                                  capture_output=True).stdout
            tar = pathlib.Path(d) / "src.tar"
            tar.write_bytes(data)
            with tarfile.open(tar) as t:
                t.extractall(pathlib.Path(d) / "src", filter="data")
            digest, n = fingerprint(pathlib.Path(d) / "src" / "sandredu")
        where = f"commit {a.commit}"
    elif a.path:
        digest, n = fingerprint(pathlib.Path(a.path) / "sandredu")
        where = a.path
    else:
        import sandredu
        root = pathlib.Path(sandredu.__file__).resolve().parent
        digest, n = fingerprint(root)
        where = f"installed at {root} (version {getattr(sandredu, '__version__', '?')})"
    print(f"{digest}  {n} files  {where}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
