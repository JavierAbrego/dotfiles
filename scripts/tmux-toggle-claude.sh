#!/usr/bin/env bash
# Toggle the visibility of Claude Code panes in tmux without killing them.
#
# Hidden panes are parked (alive) in a detached session and later restored to
# the window they came from, on the same side and with the same width.
#
# Usage: tmux-toggle-claude.sh [window|all] [pane_id]
#   window (default): toggle the Claude panes of the current window
#   all:              toggle the Claude panes of every window in the session
set -euo pipefail

STASH="${CLAUDE_STASH_SESSION:-bg}"
# Claude Code shows up in pane_current_command as its version (e.g. 2.1.347)
CLAUDE_RE="${CLAUDE_PANE_RE:-^(claude|[0-9]+\.[0-9]+\.[0-9]+)$}"
SCOPE="${1:-window}"
# Pane the key was pressed in (the binding passes #{pane_id}); defaults to the current one
ORIGIN_PANE="${2:-${TMUX_PANE:-}}"

read -r session window <<<"$(tmux display-message -p ${ORIGIN_PANE:+-t "$ORIGIN_PANE"} '#{session_id} #{window_id}')"

visible_claude_panes() {
  local -a target
  if [[ $SCOPE == all ]]; then target=(-s -t "$session"); else target=(-t "$window"); fi
  tmux list-panes "${target[@]}" -F '#{pane_id} #{pane_current_command}' \
    | awk -v re="$CLAUDE_RE" '$2 ~ re { print $1 }'
}

# Prints "<pane_id> <origin_window_id>" for every parked pane that belongs to the scope
hidden_claude_panes() {
  tmux has-session -t "=$STASH" 2>/dev/null || return 0
  local -a session_windows
  mapfile -t session_windows < <(tmux list-windows -t "$session" -F '#{window_id}')
  tmux list-panes -s -t "=$STASH" -F '#{pane_id} #{@claude_origin}' \
    | while read -r pane origin; do
        [[ -n $origin ]] || continue
        if [[ $SCOPE == all ]]; then
          [[ " ${session_windows[*]} " == *" $origin "* ]] && echo "$pane $origin"
        else
          [[ $origin == "$window" ]] && echo "$pane $origin"
        fi
      done
}

hide_pane() {
  local pane=$1 win left width count
  read -r win left width count <<<"$(tmux display-message -p -t "$pane" \
    '#{window_id} #{pane_at_left} #{pane_width} #{window_panes}')"
  # A pane that is alone in its window cannot be hidden without the window vanishing
  ((count > 1)) || return 1
  tmux has-session -t "=$STASH" 2>/dev/null || tmux new-session -d -s "$STASH" -n hold
  tmux set-option -p -t "$pane" @claude_origin "$win"
  tmux set-option -p -t "$pane" @claude_at_left "$left"
  tmux set-option -p -t "$pane" @claude_width "$width"
  tmux break-pane -d -s "$pane" -t "=$STASH:"
}

restore_pane() {
  local pane=$1 win=$2 left width target
  read -r left width <<<"$(tmux display-message -p -t "$pane" '#{@claude_at_left} #{@claude_width}')"
  if [[ $left == 1 ]]; then
    target=$(tmux list-panes -t "$win" -F '#{pane_id} #{pane_at_left}' | awk '$2 == 1 { print $1; exit }')
    tmux join-pane -d -h -f -b -l "$width" -s "$pane" -t "$target"
  else
    target=$(tmux list-panes -t "$win" -F '#{pane_id} #{pane_at_right}' | awk '$2 == 1 { print $1; exit }')
    tmux join-pane -d -h -f -l "$width" -s "$pane" -t "$target"
  fi
  tmux set-option -p -t "$pane" -u @claude_origin
}

cleanup_stash() {
  tmux has-session -t "=$STASH" 2>/dev/null || return 0
  if [[ $(tmux list-panes -s -t "=$STASH" -F '#{@claude_origin}' | grep -c .) -eq 0 ]]; then
    tmux kill-session -t "=$STASH"
  fi
}

mapfile -t visible < <(visible_claude_panes)

if ((${#visible[@]} > 0)); then
  skipped=0
  for pane in "${visible[@]}"; do
    hide_pane "$pane" || skipped=$((skipped + 1))
  done
  ((skipped == 0)) || tmux display-message "Skipped $skipped pane(s) that are alone in their window"
  exit 0
fi

mapfile -t hidden < <(hidden_claude_panes)
if ((${#hidden[@]} == 0)); then
  tmux display-message "Nothing to toggle"
  exit 0
fi

last=""
for entry in "${hidden[@]}"; do
  read -r pane win <<<"$entry"
  restore_pane "$pane" "$win"
  [[ $win == "$window" ]] && last=$pane
done
# When restoring into the current window, put the focus back on Claude
[[ -n $last ]] && tmux select-pane -t "$last"
cleanup_stash
