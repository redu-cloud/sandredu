"""An in-memory Placement good enough for sandredu's client: providers, inventories, traits, allocations,
generations, allocation candidates over a two-level tree (root + sandredu child)."""

from __future__ import annotations

import json
import re
import urllib.parse
import uuid


class Resp:
    def __init__(self, status, body=None):
        self.status_code = status
        self._body = body
        self.content = b"" if body is None else json.dumps(body).encode()
        self.text = self.content.decode()

    def json(self):
        return self._body


class FakePlacement:
    def __init__(self):
        self.rps = {}            # uuid -> {name, uuid, parent, generation, inv: {}, traits: set()}
        self.allocs = {}         # consumer -> {rp: {rc: n}}, project, user, gen, type
        self.classes = set()
        self.traits = set()

    def add_root(self, name, uuid, inv):
        self.rps[uuid] = {"name": name, "uuid": uuid, "parent": None, "generation": 0, "inv": inv,
                          "traits": {"COMPUTE_NODE"}}

    def _rp_json(self, rp):
        root = rp
        while root["parent"]:
            root = self.rps[root["parent"]]
        return {"uuid": rp["uuid"], "name": rp["name"], "generation": rp["generation"],
                "parent_provider_uuid": rp["parent"], "root_provider_uuid": root["uuid"]}

    def used(self, rp, rc):
        return sum(a["allocations"].get(rp, {}).get(rc, 0) for a in self.allocs.values())

    def request(self, url, method, json=None, headers=None, raise_exc=False):
        u = urllib.parse.urlparse(url)
        q = urllib.parse.parse_qs(u.query)
        path = u.path
        if method == "GET" and path == "/resource_providers":
            rps = list(self.rps.values())
            if "name" in q:
                rps = [r for r in rps if r["name"] == q["name"][0]]
            if "in_tree" in q:
                root = q["in_tree"][0]
                rps = [r for r in rps if self._rp_json(r)["root_provider_uuid"] == root]
            return Resp(200, {"resource_providers": [self._rp_json(r) for r in rps]})
        m = re.fullmatch(r"/resource_providers/([^/]+)", path)
        if m and method == "GET":
            rp = self.rps.get(m.group(1))
            return Resp(200, self._rp_json(rp)) if rp else Resp(404, {"errors": []})
        if m and method == "DELETE":
            if m.group(1) not in self.rps:
                return Resp(404, {"errors": []})
            if any(m.group(1) in a["allocations"] for a in self.allocs.values()):
                return Resp(409, {"errors": [{"code": "placement.resource_provider.inuse"}]})
            del self.rps[m.group(1)]
            return Resp(204)
        if method == "POST" and path == "/resource_providers":
            if json["uuid"] in self.rps:
                return Resp(409, {"errors": []})
            self.rps[json["uuid"]] = {"name": json["name"], "uuid": json["uuid"],
                                      "parent": json.get("parent_provider_uuid"), "generation": 0, "inv": {},
                                      "traits": set()}
            return Resp(200, self._rp_json(self.rps[json["uuid"]]))
        m = re.fullmatch(r"/resource_classes/(\w+)", path)
        if m and method == "PUT":
            self.classes.add(m.group(1))
            return Resp(204)
        m = re.fullmatch(r"/traits/(\w+)", path)
        if m and method == "PUT":
            self.traits.add(m.group(1))
            return Resp(204)
        m = re.fullmatch(r"/resource_providers/([^/]+)/(inventories|traits)", path)
        if m and method == "PUT":
            rp = self.rps[m.group(1)]
            if json["resource_provider_generation"] != rp["generation"]:
                return Resp(409, {"errors": [{"code": "placement.concurrent_update"}]})
            if m.group(2) == "inventories":
                rp["inv"] = {k: v["total"] for k, v in json["inventories"].items()}
            else:
                rp["traits"] = set(json["traits"])
            rp["generation"] += 1
            return Resp(200, {})
        if method == "GET" and path == "/allocation_candidates":
            out = self.candidates(q)
            return Resp(400 if "errors" in out else 200, out)
        m = re.fullmatch(r"/resource_providers/([^/]+)/allocations", path)
        if m and method == "GET":
            rp = m.group(1)
            return Resp(200, {"allocations": {c: {"resources": a["allocations"][rp]}
                                              for c, a in self.allocs.items() if rp in a["allocations"]}})
        m = re.fullmatch(r"/allocations/([^/]+)", path)
        if m and method == "GET":
            a = self.allocs.get(m.group(1))
            if not a:
                return Resp(200, {"allocations": {}})
            return Resp(200, {"allocations": {rp: {"resources": r} for rp, r in a["allocations"].items()},
                              "consumer_generation": a["gen"], "project_id": a["project"], "user_id": a["user"],
                              "consumer_type": a["type"]})
        if m and method == "PUT":
            c = m.group(1)
            cur = self.allocs.get(c)
            if (cur["gen"] if cur else None) != json.get("consumer_generation"):
                return Resp(409, {"errors": [{"code": "placement.concurrent_update"}]})
            new = {rp: a["resources"] for rp, a in json["allocations"].items()}
            for rp, res in new.items():
                for rc, n in res.items():
                    cap = self.rps[rp]["inv"].get(rc, 0)
                    used = self.used(rp, rc) - (cur["allocations"].get(rp, {}).get(rc, 0) if cur else 0)
                    if used + n > cap:
                        return Resp(409, {"errors": [{"code": "placement.undefined_code",
                                                      "detail": "Unable to allocate inventory"}]})
            self.allocs[c] = {"allocations": new, "project": json["project_id"], "user": json["user_id"],
                              "gen": (cur["gen"] + 1) if cur else 1, "type": json.get("consumer_type")}
            return Resp(204)
        if m and method == "DELETE":
            return Resp(204) if self.allocs.pop(m.group(1), None) else Resp(404, {"errors": []})
        raise AssertionError(f"unhandled {method} {url}")

    def candidates(self, q):
        """Placement's semantics, simplified: the unnumbered group takes each class from the first provider of the
        tree with room (classes may come from different providers, as in Placement); each numbered group takes all
        its classes from one provider that has its required traits and none of its forbidden ones (`!`), and every
        such provider makes a candidate of its own; in_tree<N> keeps the tree of that provider (an unknown one: no
        candidates; not a UUID: 400); `limit` candidates at most. A custom trait nobody made answers 400, as in
        Placement."""
        def parse(key):
            if key not in q:
                return {}
            return {k: int(v) for k, v in (x.split(":") for x in q[key][0].split(","))}
        groups = {}
        for key in q:
            if key.startswith("resources"):
                suffix = key[len("resources"):]
                names = set(q.get("required" + suffix, [""])[0].split(",")) - {""}
                unknown = {t.lstrip("!") for t in names if t.lstrip("!").startswith("CUSTOM_")} - self.traits
                if unknown:
                    return {"errors": [{"status": 400, "detail": f"No such trait(s): {sorted(unknown)}"}]}
                groups[suffix] = (parse(key), {t for t in names if not t.startswith("!")},
                                  {t[1:] for t in names if t.startswith("!")}, q.get("in_tree" + suffix, [None])[0])
        for _s, (_r, _q, _f, in_tree) in groups.items():
            if in_tree is not None:
                try:
                    uuid.UUID(in_tree)
                except ValueError:                          # as Placement's util.normalize_in_tree_qs_params
                    return {"errors": [{"status": 400, "detail": f"Expected a UUID for in_tree: {in_tree}"}]}

        def room(r, res):
            return all(r["inv"].get(rc, 0) - self.used(r["uuid"], rc) >= n for rc, n in res.items())
        ars, summaries = [], {}
        for root in [r for r in self.rps.values() if r["parent"] is None]:
            tree = [r for r in self.rps.values() if self._rp_json(r)["root_provider_uuid"] == root["uuid"]]
            if any(t is not None and (t not in self.rps or self._rp_json(self.rps[t])["root_provider_uuid"]
                                      != root["uuid"]) for _s, (_r, _q, _f, t) in groups.items()):
                continue                                    # an unknown in_tree provider: no candidates, no error
            # the unnumbered group: each class from the first provider of the tree with room
            base, ok = {}, True
            if "" in groups:
                res, required, forbidden, _t = groups[""]
                for rc, n in res.items():
                    rp = next((r for r in tree if r["inv"].get(rc, 0) - self.used(r["uuid"], rc) >= n), None)
                    if rp is None:
                        ok = False
                        break
                    base.setdefault(rp["uuid"], {})[rc] = n
                traits = set().union(*[self.rps[u]["traits"] for u in base]) if base else set()
                ok = ok and required <= traits and not forbidden & traits
            if not ok:
                continue
            # each numbered group from one provider: one candidate per provider that can give it, as Placement
            # answers (placement@f4a89d38:placement/objects/allocation_candidate.py:905-952)
            cands = [base]
            for suffix in sorted(x for x in groups if x):
                res, required, forbidden, _t = groups[suffix]
                fits = [r for r in tree if required <= r["traits"] and not forbidden & r["traits"] and room(r, res)]
                cands = [{**{u: dict(v) for u, v in c.items()}, **{r["uuid"]: {**c.get(r["uuid"], {}), **res}}}
                         for c in cands for r in fits]
            for alloc in cands:
                if alloc:
                    ars.append({"allocations": {u: {"resources": r} for u, r in alloc.items()}})
            if any(cands):
                for r in tree:
                    summaries[r["uuid"]] = {"resources": {rc: {"capacity": cap, "used": self.used(r["uuid"], rc)}
                                                          for rc, cap in r["inv"].items()}}
        limit = int(q.get("limit", ["1000"])[0])
        return {"allocation_requests": ars[:limit], "provider_summaries": summaries}
