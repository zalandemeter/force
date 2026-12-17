#!/bin/sh
# Ctrl+V in a ui window (SPEC §57): Claude Code reads a pasted image from the clipboard of the machine it runs on,
# which a remote host does not have, and the host tmux (a service) has no display to ask either. So the ui, on the
# machine you sit at, takes the image from this clipboard, writes it on the host of the session shown (through its
# tmux: load-buffer from stdin, save-buffer into the tmux socket's private folder; the direct link runs nothing
# else) and pastes the file's path there, which Claude Code attaches as an image. Anything else gets Ctrl+V as it
# was: no image, another pane, a session that is not Claude Code.
# Usage: paste-image.sh <ui socket_path> <window_id> <pane_id> <pane @force_role>
S="$1"; W="$2"; P="$3"; ROLE="$4"
t() { tmux -S "$S" "$@"; }
pass() { t send-keys -t "$P" C-v; exit 0; }
say() { t display-message -d 4000 " $1 "; exit 0; }
MAX=20971520                                         # 20 MiB: more is not a screenshot
[ "$ROLE" = agent ] || pass

TMPD=$(mktemp -d "${TMPDIR:-/tmp}/force-paste.XXXXXX") || pass
trap 'rm -rf "$TMPD"' EXIT
IMG="$TMPD/img"

# a command with a time limit where `timeout` exists (not on macOS)
to() { s="$1"; shift; if command -v timeout >/dev/null 2>&1; then timeout "$s" "$@"; else "$@"; fi; }
# stdin: MIME types, one per line -> the first image type Claude Code takes from a path (png, jpeg, webp, gif)
pick() {
  types=$(tr -d '\r')
  for m in image/png image/jpeg image/webp image/gif; do
    printf '%s\n' "$types" | grep -qx "$m" && { echo "$m"; return 0; }
  done
  return 1
}
ext_of() { case "$1" in image/png) echo png ;; image/jpeg) echo jpg ;; image/webp) echo webp ;; image/gif) echo gif ;; esac; }
# this machine's clipboard image into $IMG; prints its file extension, fails when the clipboard holds none
grab() {
  if [ "$(uname -s)" = Darwin ]; then
    osascript -e 'clipboard info' 2>/dev/null | grep -q 'PNGf' || return 1
    osascript -e 'set d to (the clipboard as «class PNGf»)' \
      -e "set f to open for access POSIX file \"$IMG\" with write permission" \
      -e 'write d to f' -e 'close access f' >/dev/null 2>&1 || return 1
    echo png; return 0
  fi
  if [ -n "${WAYLAND_DISPLAY:-}" ] && command -v wl-paste >/dev/null 2>&1; then
    m=$(to 3 wl-paste --list-types 2>/dev/null | pick) || return 1
    to 30 wl-paste --no-newline --type "$m" >"$IMG" 2>/dev/null || return 1
    ext_of "$m"; return 0
  fi
  if [ -n "${DISPLAY:-}" ] && command -v xclip >/dev/null 2>&1; then
    m=$(to 3 xclip -selection clipboard -o -t TARGETS 2>/dev/null | pick) || return 1
    to 30 xclip -selection clipboard -o -t "$m" >"$IMG" 2>/dev/null || return 1
    ext_of "$m"; return 0
  fi
  if [ -n "${WSL_DISTRO_NAME:-}" ] && command -v powershell.exe >/dev/null 2>&1; then
    # shellcheck disable=SC2016  # PowerShell code, not the shell's
    to 15 powershell.exe -NoProfile -NonInteractive -Sta -Command 'Add-Type -AssemblyName System.Windows.Forms; Add-Type -AssemblyName System.Drawing; $i = [System.Windows.Forms.Clipboard]::GetImage(); if ($null -eq $i) { exit 1 }; $ms = New-Object System.IO.MemoryStream; $i.Save($ms, [System.Drawing.Imaging.ImageFormat]::Png); [Convert]::ToBase64String($ms.ToArray())' \
      2>/dev/null | tr -d '\r\n' | base64 -d >"$IMG" 2>/dev/null || return 1
    echo png; return 0
  fi
  return 1
}

# a desktop without a tool to read its clipboard: Ctrl+V goes on, and in Claude Code a note says what to install
notool=""
if [ "$(uname -s)" != Darwin ] && { [ -n "${WAYLAND_DISPLAY:-}" ] || [ -n "${DISPLAY:-}" ]; } \
   && ! { [ -n "${WAYLAND_DISPLAY:-}" ] && command -v wl-paste >/dev/null 2>&1; } \
   && ! { [ -n "${DISPLAY:-}" ] && command -v xclip >/dev/null 2>&1; } \
   && ! { [ -n "${WSL_DISTRO_NAME:-}" ] && command -v powershell.exe >/dev/null 2>&1; }; then
  notool=1
else
  ext=$(grab) || pass
  [ -s "$IMG" ] || pass
  [ "$(wc -c <"$IMG")" -le "$MAX" ] || say "the image is over 20 MB: not pasted"
fi

# the window's host, as ui-key.sh reads it
NL='
'
vals=$(t display -p -t "$W" "#{@force_host}$NL#{@force_host_tmux}$NL#{@force_nested}")
{ IFS= read -r host; IFS= read -r htmux; IFS= read -r nested; } <<EOF
$vals
EOF
[ -n "$htmux" ] || htmux="tmux -L force"
[ -n "$nested" ] || pass                             # a remote still connecting
# a word for the host's tmux: quoted for the remote shell through plain ssh, as it is otherwise (ui-key.sh)
q() {
  case "$htmux" in
    ssh\ *) printf "'%s'" "$1" ;;
    *)      printf '%s' "$1" ;;
  esac
}
# the pane the client shows, what runs in it, and the tmux socket's folder (private to the user: tmux insists)
info=$($htmux display -p -c "$nested" "$(q '#{pane_id} #{pane_current_command} #{d:socket_path}')" 2>/dev/null)
read -r pane cmd dir <<EOF
$info
EOF
[ -n "$pane" ] || say "${host:-this machine} does not answer"
case "$cmd" in
  claude) ;;
  [0-9]*.[0-9]*.[0-9]*) ;;   # Claude Code's native install: macOS names the program after the binary, its version
  *) pass ;;
esac
if [ -n "$notool" ]; then
  t send-keys -t "$P" C-v
  say "to paste images, install wl-clipboard (Wayland) or xclip (X11) on this machine"
fi
case "$dir" in /*) ;; *) say "image not pasted: no folder for it on ${host:-this machine}" ;; esac
path="$dir/force-paste-$(date +%Y%m%d-%H%M%S)-$$.$ext"
# two calls: the image in and saved as a file, then its path pasted (bracketed, so Claude Code takes it as a paste).
# Not one: save-buffer is done once the bytes are on their way to the tmux client, which writes the file and exits
# when it is written; a path pasted in the same call reached Claude Code while the file was still short (or empty),
# and the API refused the cut-off image
if ! $htmux load-buffer -b force-paste - "$(q ';')" save-buffer -b force-paste "$(q "$path")" "$(q ';')" \
    delete-buffer -b force-paste <"$IMG" >/dev/null 2>&1; then
  say "image not pasted: ${host:-this machine} did not take it"
fi
if ! $htmux set-buffer -b force-paste "$(q "$path")" "$(q ';')" \
    paste-buffer -p -d -b force-paste -t "$(q "$pane")" >/dev/null 2>&1; then
  say "image not pasted: ${host:-this machine} did not take it"
fi
exit 0
