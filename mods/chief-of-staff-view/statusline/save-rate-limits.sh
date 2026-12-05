#!/usr/bin/env bash
# Save the plan's rate limits from a Claude Code status line's input to rate-limits.json in the session's config
# folder (~/.claude, or another CLAUDE_CONFIG_DIR's), for chief-of-staff-view's limits line. Each account keeps its
# own file, so a status line shared between config folders doesn't mix accounts. Pipe the status line's input in;
# it prints nothing, and leaves the file as it was when the input has no rate_limits.
#   printf '%s' "$input" | bash .../save-rate-limits.sh
input=$(cat)
transcript=$(printf '%s' "$input" | jq -r '.transcript_path // empty' 2>/dev/null)
case $transcript in
  */projects/*) dir=${transcript%%/projects/*} ;;
  *) dir=${CLAUDE_CONFIG_DIR:-$HOME/.claude} ;;
esac
out="$dir/rate-limits.json"
printf '%s' "$input" | jq -ce 'select(.rate_limits) | {rate_limits, at: now}' > "$out.tmp" 2>/dev/null \
  && mv "$out.tmp" "$out" || rm -f "$out.tmp"
