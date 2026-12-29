"""`remote` seam: the decisions come from a model service over HTTP, with sandredu's latency budget kept.

This is the reference for how a closed model (redu's, decision D4) plugs into the one seam without a second
prediction path and without slowing a create down:

- `size()` runs on every create, so it never waits for the network: it applies a size policy the model service
  publishes (`GET {url}/v1/policy`), fetched in the background every `policy_refresh_s` and cached. Without a
  policy yet, or for templates the policy does not name, the default seam answers. (Question Q3, option (a).)
- `place()` (cold creates, warm fills) and `warm_targets()` (every warm plan) ask the service
  (`POST {url}/v1/place`, `POST {url}/v1/warm-targets`) with a timeout and fall back to the default seam on any
  error or timeout. Placement still decides what fits: the service only orders the candidates it is given, and
  answers naming hosts outside them are ignored.
- `observe()` queues outcomes and a background thread posts them in batches (`POST {url}/v1/events`); a full queue
  drops the oldest, never blocks.

Requests carry the same HMAC signature as the agent data path (`X-Sandredu-Auth`, `sandredu.common.datapath`) when
`[seam_remote] secret` is set. Policy format:
  {"templates": {"<template id or name>": {"vcpus": 2, "memory_mb": 1024, "disk_gb": 8}}, "default": {...}}
"""

from __future__ import annotations

import collections
import dataclasses
import json
import logging
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Optional

from oslo_config import cfg

from sandredu.common.datapath import HEADER, sign
from sandredu.conf import CONF
from sandredu.seam import base
from sandredu.seam.default import DefaultSeam

LOG = logging.getLogger(__name__)

opts = [
    cfg.StrOpt("url", default="", help="Base URL of the model service."),
    cfg.StrOpt("secret", secret=True, default="", help="HMAC secret shared with the model service (optional)."),
    cfg.IntOpt("policy_refresh_s", default=30, help="How often the size policy is fetched in the background."),
    cfg.IntOpt("place_timeout_ms", default=200, help="Timeout for place(); the default seam answers after it."),
    cfg.IntOpt("warm_timeout_ms", default=2000, help="Timeout for warm_targets(); the default answers after it."),
    cfg.IntOpt("events_batch", default=200, help="observe(): events per POST."),
    cfg.IntOpt("events_queue", default=10000, help="observe(): queued events kept at most (oldest dropped)."),
]
CONF.register_opts(opts, group="seam_remote")

_SIZE_FIELDS = ("vcpus", "memory_mb", "disk_gb")


def _plain(obj: Any) -> Any:
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        # not dataclasses.asdict: it keeps tuple keys (CloudView.warm), which JSON cannot carry
        return {f.name: _plain(getattr(obj, f.name)) for f in dataclasses.fields(obj)}
    if isinstance(obj, dict):
        return {(k if isinstance(k, str) else "|".join(map(str, k))): _plain(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set, frozenset)):
        return [_plain(v) for v in obj]
    return obj


class RemoteSeam(base.DecisionSeam):
    def __init__(self, url: Optional[str] = None, secret: Optional[str] = None, start_threads: bool = True):
        self.url = (url if url is not None else CONF.seam_remote.url).rstrip("/")
        self.secret = secret if secret is not None else CONF.seam_remote.secret
        self.fallback = DefaultSeam()
        self.policy: Optional[dict[str, Any]] = None
        self.policy_at = 0.0
        self.stats = collections.Counter()
        self._events: collections.deque = collections.deque(maxlen=CONF.seam_remote.events_queue)
        self._stop = threading.Event()
        if start_threads and self.url:
            threading.Thread(target=self._policy_loop, daemon=True, name="seam-policy").start()
            threading.Thread(target=self._events_loop, daemon=True, name="seam-events").start()

    # -- transport --------------------------------------------------------------------------------------------
    def _call(self, method: str, path: str, body: Optional[dict[str, Any]], timeout_s: float) -> Any:
        data = json.dumps(body).encode() if body is not None else b""
        req = urllib.request.Request(self.url + path, data=data if body is not None else None, method=method,
                                     headers={"Content-Type": "application/json"})
        if self.secret:
            req.add_header(HEADER, sign(self.secret, method, path, data))
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            return json.loads(resp.read() or b"null")

    # -- size: local, from the published policy ---------------------------------------------------------------
    def refresh_policy(self) -> bool:
        try:
            p = self._call("GET", "/v1/policy", None, 5.0)
        except (OSError, ValueError, urllib.error.URLError) as e:
            self.stats["policy_errors"] += 1
            LOG.warning("seam policy fetch failed: %s", e)
            return False
        if isinstance(p, dict):
            self.policy, self.policy_at = p, time.time()
            return True
        return False

    def _policy_loop(self) -> None:
        while not self._stop.is_set():
            self.refresh_policy()
            self._stop.wait(CONF.seam_remote.policy_refresh_s)

    def size(self, request: base.SandboxRequest, view: base.CloudView) -> base.SizeDecision:
        d = self.fallback.size(request, view)
        p = self.policy or {}
        t = request.template or {}
        rule = (p.get("templates") or {}).get(t.get("id")) or (p.get("templates") or {}).get(t.get("name")) \
            or p.get("default")
        if not rule:
            return d
        for f in _SIZE_FIELDS:
            # what the caller asked for explicitly wins; the policy fills in the rest
            if getattr(request, f) is None and isinstance(rule.get(f), int) and rule[f] > 0:
                setattr(d, f, rule[f])
        d.reason = "remote policy"
        return d

    # -- place and warm targets: remote with a timeout, default on failure -------------------------------------
    def place(self, request, size, candidates, view) -> base.PlaceDecision:
        names = [c.host for c in candidates]
        try:
            r = self._call("POST", "/v1/place", {"request": _plain(request), "size": _plain(size),
                                                 "candidates": _plain(candidates)},
                           CONF.seam_remote.place_timeout_ms / 1000)
            hosts = [h for h in (r or {}).get("hosts", []) if h in names]
            if hosts:
                return base.PlaceDecision(hosts=hosts + [h for h in names if h not in hosts],
                                          reason=str((r or {}).get("reason") or "remote"))
        except (OSError, ValueError, urllib.error.URLError) as e:
            self.stats["place_fallbacks"] += 1
            LOG.info("seam place: remote failed (%s); default ordering", e)
        return self.fallback.place(request, size, candidates, view)

    def warm_targets(self, view: base.CloudView) -> list[base.WarmTarget]:
        try:
            # without the sets on projects' networks ([seam] warm_on_networks): their project, network and group ids
            # are not the remote model's to see, and it plans the sandbox network's sets only (security review of
            # 2 Dec 2026, finding 8)
            plain = _plain(dataclasses.replace(view, network_demand=[], network_warm={}))
            r = self._call("POST", "/v1/warm-targets", {"view": plain}, CONF.seam_remote.warm_timeout_ms / 1000)
            known_hosts = {h["name"] for h in view.hosts}
            known_tpl = {t["id"] for t in view.templates}
            out = []
            for t in (r or {}).get("targets", []):
                if t.get("host") in known_hosts and t.get("template_id") in known_tpl and int(t.get("count", 0)) >= 0:
                    out.append(base.WarmTarget(host=t["host"], template_id=t["template_id"], vcpus=int(t["vcpus"]),
                                               memory_mb=int(t["memory_mb"]), count=int(t["count"]),
                                               reason=str(t.get("reason") or "remote")))
            # warm VMs already on projects' own networks follow the rules from config ([seam] warm_on_networks): the
            # remote model plans the sandbox network's sets only
            return out + base.network_targets(view)
        except (OSError, ValueError, KeyError, TypeError, urllib.error.URLError) as e:
            self.stats["warm_fallbacks"] += 1
            LOG.info("seam warm_targets: remote failed (%s); default targets", e)
            return self.fallback.warm_targets(view)

    # -- observe: queued, posted in batches ---------------------------------------------------------------------
    def observe(self, event: dict[str, Any]) -> None:
        self._events.append(_plain(event))

    def flush_events(self) -> int:
        batch = []
        while self._events and len(batch) < CONF.seam_remote.events_batch:
            batch.append(self._events.popleft())
        if not batch:
            return 0
        try:
            self._call("POST", "/v1/events", {"events": batch}, 5.0)
            return len(batch)
        except (OSError, ValueError, urllib.error.URLError) as e:
            self.stats["events_dropped"] += len(batch)
            LOG.warning("seam events post failed (%s); %d events dropped", e, len(batch))
            return 0

    def _events_loop(self) -> None:
        while not self._stop.is_set():
            self._stop.wait(1.0)
            while self.flush_events():
                pass

    def stop(self) -> None:
        self._stop.set()
