"""A template build's pull and conversion in a process of its own (security review of 0998aab, findings 1 to 3).

The conductor starts `python -m sandredu.templates.child` in a new session, writes the build's spec (with the registry
credentials, which never reach argv, the environment, the database or a log) on its stdin, and reads JSON lines from
its stdout: {"step"}, {"log"}, then {"result"} or {"error", "detail"}. This process limits itself first (address
space, CPU seconds, a lower priority, open files), so an image that makes the builder use memory or CPU without end
ends here, not in the conductor, and the conductor's own threads never wait on it; the conductor kills the whole
session at its deadline or a cancel.
"""

from __future__ import annotations

import json
import os
import resource
import sys


def _emit(obj: dict) -> None:
    sys.stdout.write(json.dumps(obj, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def main() -> int:
    spec = json.loads(sys.stdin.read(1024 * 1024) or "{}")
    mem = int(spec.get("max_memory_mb") or 3072) * 1024 * 1024
    cpu = int(spec.get("max_cpu_s") or 3600)
    resource.setrlimit(resource.RLIMIT_AS, (mem, mem))
    resource.setrlimit(resource.RLIMIT_CPU, (cpu, cpu + 5))
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    if soft < hard:
        resource.setrlimit(resource.RLIMIT_NOFILE, (hard, hard))
    try:
        os.nice(10)
    except OSError:
        pass

    from sandredu.templates import build as tbuild
    from sandredu.templates import oci

    def log(line: str) -> None:
        _emit({"log": str(line)[:4000]})

    try:
        src = spec["image"]
        if src.startswith("oci-archive:"):
            source = oci.OCIArchive(src[len("oci-archive:"):])
        else:
            ref = oci.parse_reference(src)
            t = spec.get("test") or {}
            allow = t.get("allow_ips")
            fetcher = oci.Fetcher(deny_cidrs=tuple(spec.get("deny_cidrs") or ()),
                                  address_ok=(lambda ip: True) if t.get("any_address") else
                                  ((lambda ip: ip in allow) if allow else None),
                                  allow_http=bool(t.get("allow_http")), resolve_override=t.get("resolve"))
            if t.get("crash"):
                raise RuntimeError("/srv/internal/path in a test crash")
            if t.get("allocate_mb"):
                hold = bytearray(int(t["allocate_mb"]) * 1024 * 1024)      # tests: what the address space allows
                del hold
            if t.get("sleep"):
                import time
                time.sleep(float(t["sleep"]))
            source = oci.Registry(ref, fetcher, auth=spec.get("auth"), log=log,
                                  auth_hosts=spec.get("auth_hosts") or {})
        limits = oci.Limits(**spec["limits"])
        b = tbuild.Builder(spec["work"], spec["guest_agent"], limits=limits,
                           max_rootfs_gb=int(spec.get("max_rootfs_gb") or 20), log=log)
        r = b.rootfs(source, on_step=lambda s: _emit({"step": s}))
        _emit({"result": {"rootfs": str(r.rootfs), "digest": r.digest, "config": r.config,
                          "download_bytes": r.download_bytes, "unpacked_bytes": r.unpacked_bytes,
                          "rootfs_bytes": r.rootfs_bytes, "files": r.files, "skipped": r.skipped}})
        return 0
    except oci.BuildError as e:
        _emit({"error": e.reason, "detail": repr(e.detail)[:2000]})
        return 1
    except MemoryError:
        _emit({"error": "the image needs more memory to build than this cloud gives a build "
                        "([template_builds] max_memory_mb)"})
        return 1


if __name__ == "__main__":
    sys.exit(main())
