#!/usr/bin/env bash
# Local smoke test of the desktop-browser image as a rootless podman container. It boots no VM: the container stands
# in for the guest, and desktop-start runs the way the template's warm-up runs there (as root, a clean environment,
# stdout a pipe, a 120 s limit), then a second time (the agent's prefault run in each warm clone). From the host:
#
#   1. noVNC's pages answer on the published port (6080 in the container)
#   2. with no password set, a VNC login through noVNC's websocket is refused (the template holds no password), and
#      no Firefox runs and no Firefox profile exists (what the memory snapshot would hold)
#   3. desktop-password sets one and starts Firefox (its window is timed); the login succeeds and one frame is saved
#      as a PNG; a wrong password is refused; after many wrong passwords from the one websockify address, the right
#      one still logs in (no lockout of the owner)
#   4. Firefox and the session run as the user "desktop"; the VNC server listens on 127.0.0.1 only
#   5. desktop-stop, then desktop-start brings everything back and the same password still works
#
# Memory (this PC froze under memory exhaustion): it starts only with more than 6 GB available, and a watchdog
# removes the container at once if available memory falls under 3 GB. The container is limited to 2 vCPUs and
# 2048 MB, the template's size. It removes only the container it started (by its name) and never prunes.
#
# Usage: templates/desktop-browser/smoke-test.sh      (after build.sh; IMAGE as there; SMOKE_IDLE_S=0 skips the
#        three minutes of idle CPU measurement)
# Output: <cache>/templates/desktop-browser/smoke/{summary.json, desktop.png, desktop-restarted.png, *.log}
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
MAIN="$(cd "$(git -C "$HERE" rev-parse --path-format=absolute --git-common-dir)/.." && pwd)"
CACHE="${SANDREDU_CACHE:-$MAIN/.cache}"
IMAGE="${IMAGE:-localhost/sandredu-desktop-browser:build}"
CTR="${CTR:-sandredu-desktop-smoke}"
HOST_PORT="${HOST_PORT:-16080}"
OUT="$CACHE/templates/desktop-browser/smoke"
PROBE="$HERE/tools/rfb_probe.py"
GUEST_ENV=(env -i PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin HOME=/root LANG=C.UTF-8 TERM=xterm)
mkdir -p "$OUT"
rm -f "$OUT"/*.png "$OUT"/*.log "$OUT/summary.json"

avail_mb() { awk '/^MemAvailable:/ {print int($2 / 1024)}' /proc/meminfo; }
log() { printf '%s %s\n' "$(date -u +%H:%M:%S)" "$*" | tee -a "$OUT/smoke.log"; }
results=()
check() {   # name, then a command; records pass or fail and goes on
    local name=$1; shift
    if "$@" >>"$OUT/smoke.log" 2>&1; then results+=("\"$name\": \"pass\""); log "PASS $name"
    else results+=("\"$name\": \"FAIL\""); log "FAIL $name"; fi
}

[ "$(avail_mb)" -gt 6144 ] || { echo "smoke-test.sh: $(avail_mb) MB available, need more than 6144" >&2; exit 1; }
podman image exists "$IMAGE" || { echo "smoke-test.sh: no image $IMAGE (run build.sh)" >&2; exit 1; }
if podman container exists "$CTR"; then
    echo "smoke-test.sh: a container named $CTR exists already; remove it first if it is a leftover of this test" >&2
    exit 1
fi

cleanup() {
    [ -n "${WATCHDOG:-}" ] && kill "$WATCHDOG" 2>/dev/null || true
    podman rm -f -t 2 "$CTR" >/dev/null 2>&1 || true
}
trap cleanup EXIT

log "start: $(avail_mb) MB available; image $IMAGE"
# SYS_ADMIN (inside the container's own user namespace) only to change the host name below, as the guest agent
# does at a claim
podman run -d --name "$CTR" --init --hostname sandbox --cap-add SYS_ADMIN --memory 2048m --memory-swap 2048m --cpus 2 --shm-size 512m \
    -p "127.0.0.1:$HOST_PORT:6080" "$IMAGE" sleep infinity >/dev/null

# watchdog: under 3 GB available, remove the container at once
(
    while podman container exists "$CTR" 2>/dev/null; do
        if [ "$(avail_mb)" -lt 3072 ]; then
            echo "watchdog: $(avail_mb) MB available, removing $CTR" >>"$OUT/smoke.log"
            touch "$OUT/MEMORY_STOP"
            podman rm -f -t 0 "$CTR" >/dev/null 2>&1
            exit 0
        fi
        sleep 2
    done
) &
WATCHDOG=$!

warmup() {   # as the guest agent runs a warm-up command: root, clean environment, piped stdout, 120 s
    timeout 120 podman exec "$CTR" "${GUEST_ENV[@]}" setsid -w /usr/local/bin/desktop-start | cat
}
in_ctr() { podman exec "$CTR" "$@"; }
t0=$(date +%s.%N)
check "warmup_first_run_exits_0" warmup
t1=$(date +%s.%N)
check "warmup_second_run_exits_0" warmup
t2=$(date +%s.%N)
log "first run $(awk "BEGIN {printf \"%.1f\", $t1 - $t0}") s, second run $(awk "BEGIN {printf \"%.1f\", $t2 - $t1}") s"
# What the memory snapshot would hold (the template boot and a warm clone run only the warm-up): no Firefox process,
# no Firefox profile, and nothing left of the warm-up's throwaway profile.
check "no_firefox_before_password" sh -c "! podman exec $CTR pgrep -u desktop -f firefox"
# (a profile holds prefs.js; Firefox 160 keeps profiles under ~/.config/mozilla/firefox, older ones ~/.mozilla/firefox)
check "no_firefox_profile_before_password" sh -c "! podman exec $CTR find /home/desktop /root -name prefs.js -print -quit | grep -q ."
check "no_throwaway_profile_left" sh -c "! podman exec $CTR sh -c 'ls -d /tmp/firefox-warm.* 2>/dev/null | grep -q .'"

web() { curl -fsS --max-time 5 "http://127.0.0.1:$HOST_PORT/$1"; }
check "novnc_index_answers" web ""
check "novnc_vnc_html_answers" sh -c "curl -fsS --max-time 5 http://127.0.0.1:$HOST_PORT/vnc.html | grep -q -i novnc"

probe() { python3 -I "$PROBE" --url "ws://127.0.0.1:$HOST_PORT/websockify" "$@"; }
refused() { local rc=0; probe --password "$1" >>"$OUT/smoke.log" 2>&1 || rc=$?; [ "$rc" = 2 ]; }
check "login_refused_before_password_set" refused "nopasswd"

firefox_window() { podman exec "$CTR" setpriv --reuid=1000 --regid=1000 --init-groups env -i DISPLAY=:1 \
    XAUTHORITY=/home/desktop/.Xauthority xwininfo -root -tree 2>/dev/null | grep -q '("Navigator" "firefox")'; }
tp0=$(date +%s.%N)
PW=$(podman exec "$CTR" "${GUEST_ENV[@]}" /usr/local/bin/desktop-password)
tp1=$(date +%s.%N)
[ "${#PW}" = 8 ] && log "desktop-password printed an 8-character password"
# desktop-password starts Firefox in the background: the time to its window is what the first use of a sandbox waits
# for the browser (Firefox is no longer in the snapshot).
firefox_up() { for _ in $(seq 1 300); do firefox_window && return 0; sleep 0.1; done; return 1; }
check "firefox_window_after_password" firefox_up
tp2=$(date +%s.%N)
FIREFOX_START_S=$(awk "BEGIN {printf \"%.1f\", $tp2 - $tp0}")
log "desktop-password returned in $(awk "BEGIN {printf \"%.2f\", $tp1 - $tp0}") s; Firefox's window $FIREFOX_START_S s after it started"
sleep 2      # give the browser a moment to draw its page
check "login_with_password_and_screenshot" probe --password "$PW" --screenshot "$OUT/desktop.png"
check "login_wrong_password_refused" refused "wrong123"
# Every login reaches the VNC server from websockify on 127.0.0.1, so a blacklist by address would let a stranger's
# failures lock the owner out (TigerVNC's default: 5 failures, then 10 s, doubling). 120 wrong passwords, then the
# owner's right one must log in. Also measures how fast one client can try passwords.
WRONG_N=120
strangers() {
    local i rc
    for i in $(seq 1 "$WRONG_N"); do
        rc=0; probe --password "x$i" >/dev/null 2>&1 || rc=$?
        [ "$rc" = 2 ] || { echo "wrong attempt $i: exit $rc (2 = refused)"; return 1; }
    done
}
tb0=$(date +%s.%N)
check "strangers_wrong_passwords_all_refused" strangers
tb1=$(date +%s.%N)
GUESS_PER_S=$(awk "BEGIN {printf \"%.1f\", $WRONG_N / ($tb1 - $tb0)}")
log "$WRONG_N wrong passwords in $(awk "BEGIN {printf \"%.1f\", $tb1 - $tb0}") s: $GUESS_PER_S per second from one client"
check "owner_logs_in_right_after_strangers_failures" probe --password "$PW"

check "firefox_runs_as_desktop" in_ctr pgrep -u desktop -x 'firefox(-bin)?'
check "warmup_after_password_exits_0" warmup
check "one_firefox_after_password_and_warmup" sh -c "[ \"\$(podman exec $CTR pgrep -c -u desktop -x 'firefox(-bin)?')\" = 1 ]"
check "xfce_session_runs_as_desktop" in_ctr pgrep -u desktop -x xfce4-session
check "vnc_server_runs_as_desktop" in_ctr pgrep -u desktop -x Xtigervnc
# 5901 = 0x170D; 0100007F = 127.0.0.1. Listening sockets (state 0A) on 5901 must all be on 127.0.0.1.
vnc_local_only() {
    in_ctr cat /proc/net/tcp /proc/net/tcp6 | awk '$4=="0A" && $2 ~ /:170D$/ {print $2}' | tee -a "$OUT/smoke.log" \
        | { n=0; bad=0; while read -r a; do n=$((n+1)); case "$a" in 0100007F:170D|00000000000000000000000001000000:170D) ;; *) bad=1;; esac; done; [ "$n" -ge 1 ] && [ "$bad" = 0 ]; }
}
check "vnc_listens_on_localhost_only" vnc_local_only

# The guest agent sets the sandbox's own host name at the claim, after the snapshot: X clients started later (an app
# opened from the panel, a second firefox command) must still be let in, and a second firefox command must reach
# the running browser instead of starting another one or refusing the locked profile.
as_desktop() {
    in_ctr setpriv --reuid=1000 --regid=1000 --init-groups env -i HOME=/home/desktop USER=desktop \
        PATH=/usr/local/bin:/usr/bin:/bin DISPLAY=:1 XAUTHORITY=/home/desktop/.Xauthority \
        XDG_RUNTIME_DIR=/run/user/1000 DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/1000/bus "$@"
}
check "hostname_changed_like_a_claim" in_ctr hostname sb-smoke-claimed
check "x_client_after_hostname_change" as_desktop xset q
check "firefox_command_after_hostname_change_exits_0" as_desktop timeout 30 firefox --new-tab about:blank
sleep 2
check "still_one_firefox_after_that" sh -c "[ \"\$(podman exec $CTR pgrep -c -u desktop -x 'firefox(-bin)?')\" = 1 ]"
check "terminal_opens_after_hostname_change" sh -c "podman exec -d $CTR setpriv --reuid=1000 --regid=1000 --init-groups env -i HOME=/home/desktop DISPLAY=:1 XAUTHORITY=/home/desktop/.Xauthority DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/1000/bus xfce4-terminal && sleep 4 && podman exec $CTR pgrep -u desktop -x xfce4-terminal"
check "login_after_hostname_change_and_screenshot" probe --password "$PW" --screenshot "$OUT/desktop-after-claim.png"
in_ctr ps -eo user:10,pid,rss:8,comm >"$OUT/processes.log" 2>&1 || true
# Busy CPU of the idle desktop (what a sandbox is billed for while nobody uses it): the container cgroup's
# usage_usec over a window. Two windows: right after the start (Firefox's own start-up work, which a sandbox restored
# from the snapshot also does) and once settled. Measured, not checked.
busy_cpu() {   # $1: seconds; prints busy CPU seconds per second
    local u0 u1
    u0=$(in_ctr awk '/^usage_usec/ {print $2}' /sys/fs/cgroup/cpu.stat)
    sleep "$1"
    u1=$(in_ctr awk '/^usage_usec/ {print $2}' /sys/fs/cgroup/cpu.stat)
    awk "BEGIN {printf \"%.3f\", ($u1 - $u0) / 1e6 / $1}"
}
IDLE_S=${SMOKE_IDLE_S:-60}     # seconds of each window; 0 skips the measurement (quicker reruns)
if [ "$IDLE_S" -gt 0 ]; then
    IDLE_START=$(busy_cpu "$IDLE_S")
    sleep "$IDLE_S"
    IDLE_SETTLED=$(busy_cpu "$IDLE_S")
else
    IDLE_START=null; IDLE_SETTLED=null
fi
log "idle desktop, busy CPU seconds per second (a whole vCPU = 1): $IDLE_START in the first minute after the checks, $IDLE_SETTLED two minutes later"
podman stats --no-stream --format '{{.MemUsage}} {{.CPUPerc}}' "$CTR" >"$OUT/memory.log" 2>&1 || true
log "container memory: $(cat "$OUT/memory.log")"

check "desktop_stop" in_ctr "${GUEST_ENV[@]}" /usr/local/bin/desktop-stop
check "nothing_left_after_stop" sh -c "! podman exec $CTR pgrep -u desktop"
check "warmup_after_stop_exits_0" warmup
sleep 3
check "login_after_restart_same_password" probe --password "$PW" --screenshot "$OUT/desktop-restarted.png"
podman logs "$CTR" >"$OUT/container.log" 2>&1 || true
in_ctr sh -c 'tail -n 50 /var/log/desktop/*.log' >"$OUT/desktop-logs.log" 2>&1 || true

memory_stop=false; [ -e "$OUT/MEMORY_STOP" ] && memory_stop=true
fails=$(printf '%s\n' "${results[@]}" | grep -c FAIL || true)
{
    printf '{\n  "image": "%s",\n  "memory_watchdog_stopped": %s,\n  "failed": %s,\n  "checks": {\n    ' \
        "$(podman image inspect --format '{{.Id}}' "$IMAGE")" "$memory_stop" "$fails"
    (IFS=$'\n'; echo "${results[*]}") | paste -sd',' | sed 's/,/,\n    /g'
    printf '  },\n  "container_memory": "%s",\n  "idle_busy_cpu_per_s": {"first_minute": %s, "settled": %s},\n' \
        "$(cat "$OUT/memory.log")" "$IDLE_START" "$IDLE_SETTLED"
    printf '  "firefox_window_after_password_s": %s,\n  "wrong_passwords_per_s_one_client": %s,\n  "at": "%s"\n}\n' \
        "$FIREFOX_START_S" "$GUESS_PER_S" "$(date -u +%FT%TZ)"
} >"$OUT/summary.json"
cat "$OUT/summary.json"
log "done: $fails failed; container $CTR removed on exit"
[ "$fails" = 0 ] && [ "$memory_stop" = false ]
