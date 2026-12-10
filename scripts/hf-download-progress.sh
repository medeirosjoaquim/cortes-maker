#!/usr/bin/env bash
# Show live progress of a Hugging Face model download into the local HF cache.
#
# Usage: scripts/hf-download-progress.sh [repo_id] [interval_seconds]
#   default repo: unsloth/Qwen3-4B-Instruct-2507-bnb-4bit, default interval: 2
#
# Works with any repo: it reads the expected size from the HF API.
# Progress is estimated two ways and the larger wins:
#   - on disk: the cache folder (finished files are symlinks into the shared blob store,
#     so du -L; the file being written is blobs/*.incomplete);
#   - on the wire: bytes received by the network interfaces since this script started.
# The second matters because HF's Xet transfer buffers chunks in memory and writes the
# file in bursts, so the file on disk can sit still while data is arriving.
# (Network bytes include any other traffic on the machine, so treat it as an estimate.)

set -u
REPO="${1:-unsloth/Qwen3-4B-Instruct-2507-bnb-4bit}"
INTERVAL="${2:-2}"
HUB="${HF_HUB_CACHE:-${HF_HOME:-$HOME/.cache/huggingface}/hub}"
DIR="$HUB/models--${REPO//\//--}"

# Expected total: weights + configs/tokenizer (what our snapshot_download fetches).
TOTAL=$(curl -fsS "https://huggingface.co/api/models/$REPO?blobs=true" 2>/dev/null | python3 -c '
import json, sys, fnmatch
d = json.load(sys.stdin)
pats = ["*.json", "*.safetensors", "tokenizer*", "*.jinja", "merges.txt", "vocab.json"]
print(sum(s.get("size") or 0 for s in d.get("siblings", [])
          if any(fnmatch.fnmatch(s["rfilename"], p) for p in pats)))' 2>/dev/null)
TOTAL=${TOTAL:-0}

human() { numfmt --to=iec --suffix=B --format="%.1f" "$1" 2>/dev/null || echo "${1}B"; }

size_now() { [ -d "$DIR" ] && du -sbL "$DIR" 2>/dev/null | cut -f1 || echo 0; }
rx_now() { awk 'NR>2 && $1 !~ /^ *lo:/ {s+=$2} END{printf "%d", s}' /proc/net/dev; }

echo "repo:  $REPO"
echo "cache: $DIR"
[ "$TOTAL" -gt 0 ] && echo "total: $(human "$TOTAL")" || echo "total: unknown (API unreachable)"
echo

disk0=$(size_now); rx0=$(rx_now)
prev_rx=$rx0; prev_t=$(date +%s.%N)
while true; do
  sleep "$INTERVAL"
  disk=$(size_now); rx=$(rx_now); t=$(date +%s.%N)
  # estimate = what was on disk at start + what arrived since, or the disk size if larger
  now=$(( disk0 + rx - rx0 )); [ "$disk" -gt "$now" ] && now=$disk
  [ "$TOTAL" -gt 0 ] && [ "$now" -gt "$TOTAL" ] && now=$TOTAL
  speed=$(awk -v a="$prev_rx" -v b="$rx" -v t0="$prev_t" -v t1="$t" 'BEGIN{d=t1-t0; s=(d>0)?(b-a)/d:0; if(s<0)s=0; printf "%d", s}')
  incomplete=$(find "$DIR/blobs" -name '*.incomplete' 2>/dev/null | wc -l)

  if [ "$TOTAL" -gt 0 ]; then
    pct=$(awk -v n="$now" -v t="$TOTAL" 'BEGIN{p=100*n/t; if(p>100)p=100; printf "%.1f", p}')
    filled=$(awk -v p="$pct" 'BEGIN{printf "%d", p/2.5}')
    bar=$(printf '%*s' "$filled" '' | tr ' ' '#')$(printf '%*s' $((40 - filled)) '' | tr ' ' '.')
    if [ "$speed" -gt 0 ]; then
      eta=$(awk -v n="$now" -v t="$TOTAL" -v s="$speed" 'BEGIN{r=(t-n)/s; if(r<0)r=0; printf "%dm%02ds", r/60, r%60}')
    else
      eta="--"
    fi
    printf '\r[%s] %5s%%  ~%9s / %-9s  %9s/s  ETA %-8s  (on disk %s)  ' "$bar" "$pct" "$(human "$now")" "$(human "$TOTAL")" "$(human "$speed")" "$eta" "$(human "$disk")"
  else
    printf '\r%9s downloaded  %9s/s' "$(human "$now")" "$(human "$speed")"
  fi

  if [ "$incomplete" -eq 0 ] && [ "$TOTAL" -gt 0 ] && [ "$disk" -ge $((TOTAL * 99 / 100)) ]; then
    printf '\n\ndone: %s is fully downloaded.\n' "$REPO"
    exit 0
  fi
  prev_rx=$rx; prev_t=$t
done
