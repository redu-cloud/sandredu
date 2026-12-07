#!/usr/bin/env bash
# For the three-PC test, on a PC: run a long job detached from the serial console, so a console that
# drops or logs out does not end a deploy, and so its output (Ansible prints thousands of lines) goes to a file
# instead of the 115200-baud line. Each job NAME has ~/3n/logs/NAME.log and, when it ends, ~/3n/logs/NAME.exit
# holding its exit code.
#   start NAME COMMAND...   start it (refuses while a job of that name runs or left a log: look at it, then rm)
#   wait NAME [SECONDS]     wait up to SECONDS (default 600) for it to end; print its exit code and the log's tail;
#                           exit 0 if it ended with 0, 1 if it ended otherwise, 124 if it still runs
#   tail NAME [LINES]       the log's last LINES (default 5) lines
# Usage: bg.sh start|wait|tail NAME ...
set -u
D="$HOME/3n/logs"
mkdir -p "$D"
act="${1:-}"; name="${2:-}"
[ -n "$act" ] && [ -n "$name" ] || { echo "usage: $0 start|wait|tail NAME ..." >&2; exit 2; }
case "$name" in *[!A-Za-z0-9._-]*) echo "NAME: letters, digits, . _ - only" >&2; exit 2 ;; esac
log="$D/$name.log"; ex="$D/$name.exit"
case "$act" in
start)
  shift 2
  [ $# -gt 0 ] || { echo "start needs a command" >&2; exit 2; }
  [ -e "$log" ] && { echo "$log exists: look at it, then remove it ($ex too) to run $name again" >&2; exit 1; }
  # setsid and nohup: the job leaves the console's session; the exit code lands in NAME.exit when it ends
  setsid nohup bash -c '"$@" > "$0" 2>&1; echo $? > "$0.tmp" && mv "$0.tmp" "${0%.log}.exit"' "$log" "$@" \
    < /dev/null > /dev/null 2>&1 &
  echo "started $name (log $log)"
  ;;
wait)
  secs="${3:-600}"
  for _ in $(seq "$secs"); do [ -e "$ex" ] && break; sleep 1; done
  tail -n 5 "$log" 2>/dev/null | cut -c1-200
  if [ -e "$ex" ]; then
    code=$(cat "$ex"); echo "$name ended with exit code $code"
    [ "$code" = 0 ]; exit $?
  fi
  echo "$name still runs after $secs s"; exit 124
  ;;
tail)
  tail -n "${3:-5}" "$log" | cut -c1-200
  ;;
*)
  echo "usage: $0 start|wait|tail NAME ..." >&2; exit 2 ;;
esac
