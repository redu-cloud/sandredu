"""SSH keys of a sandbox (docs/ssh.md): the authorized keys a user gives, checked, and what is written into the guest.

Only plain public keys: `<type> <base64> [comment]`. A line with options (`command=`, `from=`, ...) is refused, as is
anything that would make another line of the keys file.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import struct
from typing import Any

TYPES = ("ssh-ed25519", "ssh-rsa", "ecdsa-sha2-nistp256", "ecdsa-sha2-nistp384", "ecdsa-sha2-nistp521",
         "sk-ssh-ed25519@openssh.com", "sk-ecdsa-sha2-nistp256@openssh.com")
MAX_KEYS = 32
MAX_LINE = 16 * 1024
MAX_COMMENT = 256

SSHD_CONFIG = """# sandredu's SSH server configuration (docs/ssh.md), written at each change of the sandbox's keys
Port 22
HostKey /etc/sandredu/ssh/ssh_host_ed25519_key
HostKey /etc/sandredu/ssh/ssh_host_ecdsa_key
PidFile /run/sandredu-sshd.pid
AuthorizedKeysFile /etc/sandredu/ssh/authorized_keys
PermitRootLogin prohibit-password
PubkeyAuthentication yes
PasswordAuthentication no
KbdInteractiveAuthentication no
UsePAM no
StrictModes yes
PermitUserEnvironment no
X11Forwarding no
AllowAgentForwarding no
AllowTcpForwarding yes
GatewayPorts no
PrintMotd no
Subsystem sftp internal-sftp
"""

# POSIX sh, run by the guest agent as root: $1 is set or clear, $2 is 1 to end the SSH sessions open now. Its last line
# says how it ended ("sandredu-ssh: ended" before it when it ended sessions).
#
# set: the owner process wrote the new keys file and configuration into $D/new, and gives its host keys on stdin
# ("sandredu-hostkey <file>" before each private key): written here under umask 077, so no other user of the guest can
# read one while it is made (the guest agent's file write creates a file before it sets its mode: the check of
# 85a4663). Nothing is moved into place unless the template has sshd (review of 792338a, R6: "409 and nothing
# changes"). Sessions end when $2 is 1 or when the keys file in place holds a line the new one does not (the owner
# process's memory of the keys is not the only record: a fork's new owner process has none; a key whose comment
# changed counts as removed). A running sshd re-reads its configuration and host keys (HUP).
# clear: sshd stopped, its sessions ended, every file of sandredu's SSH removed (host keys too: the owner process keeps
# them and writes them again at the next set). A fork's or a snapshot's sandbox runs it at its claim.
#
# The pid file's process is signalled only when it is an sshd (its executable, or its name where the template has no
# readlink): a pid reused by another process is left alone.
SCRIPT = r"""
exec 3>&- 4>&- 5>&- 6>&- 7>&- 8>&- 9>&-
set -u
D=/etc/sandredu/ssh
N=$D/new
PIDF=/run/sandredu-sshd.pid
P=
SSHD=$(command -v sshd 2>/dev/null || true)
[ -n "$SSHD" ] || { [ -x /usr/sbin/sshd ] && SSHD=/usr/sbin/sshd; }
ours() {
  P=$(cat "$PIDF" 2>/dev/null) || return 1
  case "$P" in ''|*[!0-9]*) return 1;; esac
  E=$(readlink "/proc/$P/exe" 2>/dev/null) || E=$(cat "/proc/$P/comm" 2>/dev/null) || return 1
  case "${E##*/}" in sshd|sshd-session|"sshd (deleted)"|"sshd-session (deleted)") return 0;; esac
  return 1
}
# The process $1 as its stat file says now, in PP (parent), SD (session) and ST (start time); false when it is gone. A
# process may name itself anything (comm: spaces, parentheses, newlines), so the file is read whole, with builtins only,
# and cut after its last ") " (the review of 27 Nov: a name holding a newline and ") 1 <pid> 1 <session>" passed for
# another process's child before).
stat_of() {
  PP=; SD=; ST=; s=
  { while IFS= read -r x || [ -n "$x" ]; do s="$s$x
"; done < "/proc/$1/stat"; } 2>/dev/null
  case "$s" in *") "*) ;; *) return 1;; esac
  set -- ${s##*) }
  [ $# -ge 20 ] || return 1
  PP=$2; SD=$4; ST=${20}
}
# every process now: "pid parent session start" lines
snap() { for d in /proc/[0-9]*; do stat_of "${d#/proc/}" && echo "${d#/proc/} $PP $SD $ST"; done; }
# End the SSH sessions of sshd's master $1, and with $2 = 1 the master too. Its sessions are every process under the
# master (each connection's sshd and what its session runs) and every process in a session one of those started
# (OpenSSH runs a session's command in a session of its own, so a command left running once its connection's sshd
# ended has init as its parent: measured with OpenSSH 9.6 in a microVM, RUNLOG 2026-11-27), and the children of
# those. Each pass reads every process once and works on that list (the review of 27 Nov: scanning /proc again until
# nothing new appeared never ended while a session kept starting processes, and the revoke failed open); each one
# found is stopped (SIGSTOP: it starts nothing more) after its start time is read again (a pid used again is left
# alone), and passes go on until one finds nothing new (at most 20); then every stopped one is killed. Never sessions
# 0 and 1, the master's own (its connections' processes are found as its descendants), this script's, pid 1, this
# script or its parent. Not found: a process whose session no longer holds anything under the master (`cmd &` or
# `nohup cmd &` once the command's shell ended, `setsid`, a daemon).
end_sessions() {
  m=$1; whole=${2:-0}
  stat_of "$m" || { echo "sandredu-ssh: ended"; return 0; }
  msid=$SD
  stat_of "$$"; own=$SD
  [ "$whole" = 1 ] && kill -STOP "$m" 2>/dev/null
  stopped=" "; n=0
  while [ "$n" -lt 20 ]; do
    n=$((n + 1)); S=$(snap); T=" $m "; sids=" "; grew=1
    while [ "$grew" = 1 ]; do
      grew=0
      while read -r p pp sd st; do
        case "$T" in *" $p "*) continue;; esac
        case "$p" in 1|"$$"|"$PPID") continue;; esac
        case "$T" in *" $pp "*) ;; *) case "$sids" in *" $sd "*) ;; *) continue;; esac;; esac
        T="$T$p "; grew=1
        case "$sd" in ""|0|1|"$msid"|"$own") ;; *) case "$sids" in *" $sd "*) ;; *) sids="$sids$sd ";; esac;; esac
      done <<EOF
$S
EOF
    done
    new=0
    while read -r p pp sd st; do
      [ "$p" = "$m" ] && continue
      case "$T" in *" $p "*) ;; *) continue;; esac
      case "$stopped" in *" $p:$st "*) continue;; esac
      stat_of "$p" && [ "$ST" = "$st" ] || continue
      kill -STOP "$p" 2>/dev/null && { stopped="$stopped$p:$st "; new=1; }
    done <<EOF
$S
EOF
    [ "$new" = 1 ] || break
  done
  for e in $stopped; do
    p=${e%%:*}
    stat_of "$p" && [ "$ST" = "${e#*:}" ] && kill -KILL "$p" 2>/dev/null
  done
  [ "$whole" = 1 ] && kill -KILL "$m" 2>/dev/null
  echo "sandredu-ssh: ended"
}
if [ "$1" = clear ]; then
  rm -f "$D/authorized_keys"                 # no login with any key from here on, whatever happens next
  if ours; then end_sessions "$P" 1; fi
  rm -rf "$N"
  rm -f "$PIDF" "$D/authorized_keys" "$D/sshd_config" "$D"/ssh_host_*
  echo "sandredu-ssh: stopped"; exit 0
fi
if [ -z "$SSHD" ] || [ ! -x "$SSHD" ]; then rm -rf "$N"; echo "sandredu-ssh: no-sshd"; exit 3; fi
mkdir -p "$N" || { echo "sandredu-ssh: write-failed"; exit 4; }
umask 077
F=
while IFS= read -r line; do
  case "$line" in
    "sandredu-hostkey ssh_host_ed25519_key"|"sandredu-hostkey ssh_host_ecdsa_key")
      F="$N/${line#sandredu-hostkey }"; rm -f "$F"; : > "$F" || { echo "sandredu-ssh: write-failed"; exit 4; };;
    *) if [ -n "$F" ]; then printf '%s\n' "$line" >> "$F" || { echo "sandredu-ssh: write-failed"; exit 4; }; fi;;
  esac
done
umask 022
END=$2
if [ -f "$D/authorized_keys" ] && [ -f "$N/authorized_keys" ] && \
   grep -qvxF -f "$N/authorized_keys" "$D/authorized_keys" 2>/dev/null; then END=1; fi
for f in ssh_host_ed25519_key ssh_host_ecdsa_key sshd_config authorized_keys; do
  if [ -f "$N/$f" ]; then mv -f "$N/$f" "$D/$f" || { echo "sandredu-ssh: write-failed"; exit 4; }; fi
done
rm -rf "$N"
rm -f "$D"/ssh_host_*_key.pub
mkdir -p /run/sshd && chmod 0755 /run/sshd
# without PAM, sshd refuses an account locked with "!" even by key: no password at all instead ("*")
if [ -w /etc/shadow ] && grep -q '^root:!' /etc/shadow; then sed -i 's/^root:![^:]*:/root:*:/' /etc/shadow; fi
if ours; then
  [ "$END" = 1 ] && end_sessions "$P" 0
  kill -HUP "$P" 2>/dev/null
else
  rm -f "$PIDF"
  "$SSHD" -f "$D/sshd_config" >/dev/null 2>&1 || { echo "sandredu-ssh: sshd-failed"; exit 4; }
fi
echo "sandredu-ssh: ok"
"""

# the host keys the owner process makes for a sandbox (review of 792338a, finding 1: the guest printed them, and a
# guest could print as many as it liked into the database and every view): the file each goes to, and its type
HOST_KEY_FILES = (("ssh_host_ed25519_key", "ssh-ed25519"), ("ssh_host_ecdsa_key", "ecdsa-sha2-nistp256"))


def new_host_keys() -> list[dict[str, Any]]:
    """A sandbox's SSH host keys, made by the owner process (never by the guest, whose output is not trusted): for
    each, the file name in the guest, the private key in OpenSSH's format (sshd's HostKey file, written 0600), and the
    public key with its fingerprint (what the API shows and known_hosts pins)."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec, ed25519

    out = []
    for name, kind in HOST_KEY_FILES:
        priv = ed25519.Ed25519PrivateKey.generate() if kind == "ssh-ed25519" else ec.generate_private_key(ec.SECP256R1())
        pem = priv.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.OpenSSH,
                                 serialization.NoEncryption())
        pub = priv.public_key().public_bytes(serialization.Encoding.OpenSSH,
                                             serialization.PublicFormat.OpenSSH).decode()
        k = parse_key(pub)
        out.append({"file": name, "private": pem, "type": k["type"], "key": k["key"], "fingerprint": k["fingerprint"]})
    return out


class KeyError_(ValueError):
    """A key that cannot be used, said in fixed words (keys are public, but a line can be anything)."""


def fingerprint(blob: bytes) -> str:
    return "SHA256:" + base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip("=")


def parse_key(line: Any) -> dict[str, str]:
    if not isinstance(line, str) or not line.strip() or len(line) > MAX_LINE:
        raise KeyError_("a key is one line of an authorized_keys file")
    if any(ord(c) < 0x20 or ord(c) == 0x7F for c in line):
        raise KeyError_("a key has a control character (a line break?)")
    parts = line.strip().split(None, 2)
    if len(parts) < 2 or parts[0] not in TYPES:
        raise KeyError_("a key must start with its type (ssh-ed25519, ecdsa-sha2-..., ssh-rsa, sk-...): no options")
    try:
        blob = base64.b64decode(parts[1], validate=True)
    except (binascii.Error, ValueError):
        raise KeyError_("a key's base64 is not valid")
    try:
        (n,) = struct.unpack(">I", blob[:4])
        inner = blob[4:4 + n].decode("ascii")
    except (struct.error, UnicodeDecodeError):
        raise KeyError_("a key's data is not an SSH public key")
    if inner != parts[0]:
        raise KeyError_("a key's type does not match its data")
    comment = parts[2].strip() if len(parts) > 2 else ""
    if len(comment) > MAX_COMMENT or not all(0x20 <= ord(c) < 0x7F for c in comment):
        raise KeyError_(f"a key's comment must be printable ASCII, at most {MAX_COMMENT} characters")
    return {"type": parts[0], "key": f"{parts[0]} {parts[1]}", "comment": comment, "fingerprint": fingerprint(blob)}


def parse(keys: Any) -> list[dict[str, str]]:
    if not isinstance(keys, list) or len(keys) > MAX_KEYS:
        raise KeyError_(f"keys must be a list of at most {MAX_KEYS} public keys")
    out, seen = [], set()
    for line in keys:
        k = parse_key(line)
        if k["fingerprint"] not in seen:
            seen.add(k["fingerprint"])
            out.append(k)
    return out


def authorized_keys(keys: list[dict[str, str]]) -> bytes:
    return "".join(f"{k['key']} {k['comment']}".rstrip() + "\n" for k in keys).encode()
