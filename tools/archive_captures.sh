#!/bin/bash
# archive_captures.sh check|archive [KEEP] [STORE]
# The MCP server refuses new captures at 2000 stored ones (STORE_FULL).
# check: count; archive: keep the newest KEEP (default 200), move the rest to
# STORE-archive/<time>/ on the same disk. Nothing is deleted.
set -eu
MAX=2000; WARN=1800
cmd=${1:-check}; keep=${2:-200}; store=${3:-$HOME/.local/share/oscilloagent/captures}
[ -d "$store" ] || { echo "No capture store: $store"; exit 1; }
list() { find "$store" -mindepth 1 -maxdepth 1 -type d -regextype posix-extended \
  -regex '.*/[0-9]{8}T[0-9]{6}Z-[0-9a-f]{8}' -printf '%f\n' | sort; }
n=$(list | wc -l)
case $cmd in
check)
  echo "Captures: $n of $MAX ($store)"
  if [ "$n" -ge "$WARN" ]; then echo "Almost full: run $0 archive"; exit 3; fi ;;
archive)
  case $keep in ''|*[!0-9]*) echo "KEEP must be a number"; exit 2;; esac
  move=$((n - keep))
  if [ "$move" -le 0 ]; then echo "Captures: $n, nothing to move (keeping $keep)."; exit 0; fi
  dest="$store-archive/$(date +%Y%m%d-%H%M%S)"
  mkdir -p -m 700 "$dest"
  list | head -n "$move" | while IFS= read -r id; do mv -- "$store/$id" "$dest/"; done
  echo "Moved $move to $dest, remaining $(list | wc -l). The server no longer finds moved IDs."
  ;;
*) echo "usage: $0 check|archive [KEEP] [STORE]"; exit 2;;
esac
