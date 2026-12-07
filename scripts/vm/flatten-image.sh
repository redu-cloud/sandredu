#!/usr/bin/env bash
# Runs INSIDE the VM: rebuild an image as one clean layer with the same config (Env, Cmd, Entrypoint, User,
# WorkingDir, Labels), for images whose manifest podman cannot rewrite (mixed Docker and OCI layer media types).
set -euo pipefail
SRC="$1"; DST="$2"
cfg=$(sudo podman image inspect "$SRC" --format '{{json .Config}}')
mapfile -t changes < <(python3 - "$cfg" <<'PY'
import json, sys
c = json.loads(sys.argv[1])
for e in c.get("Env") or []:
    print("ENV " + e)
if c.get("Entrypoint"):
    print("ENTRYPOINT " + json.dumps(c["Entrypoint"]))
if c.get("Cmd"):
    print("CMD " + json.dumps(c["Cmd"]))
if c.get("User"):
    print("USER " + c["User"])
if c.get("WorkingDir"):
    print("WORKDIR " + c["WorkingDir"])
for k, v in (c.get("Labels") or {}).items():
    print("LABEL " + json.dumps(k) + "=" + json.dumps(v))
PY
)
args=()
for ch in "${changes[@]}"; do args+=(--change "$ch"); done
cid=$(sudo podman create "$SRC" true)
sudo podman export "$cid" | sudo podman import "${args[@]}" - "$DST" >/dev/null
sudo podman rm "$cid" >/dev/null
echo "$DST: $(sudo podman image inspect "$DST" --format '{{.Size}} bytes, {{len .RootFS.Layers}} layer(s), user {{.Config.User}}, cmd {{.Config.Cmd}}')"
