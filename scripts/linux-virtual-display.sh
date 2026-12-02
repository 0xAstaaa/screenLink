#!/usr/bin/env bash
# Add (or remove) a virtual monitor on a Linux/X11 host so ScreenLink can
# stream it to another laptop as an *extended* screen.
#
#   ./scripts/linux-virtual-display.sh add 1920 1080   # create, placed right of the main screen
#   ./scripts/linux-virtual-display.sh remove
#
# Needs an X11 session whose driver exposes a disconnected VIRTUAL output
# (Intel's modesetting/intel drivers usually do). On Wayland, use the
# desktop's own virtual-monitor feature instead (see README).
set -euo pipefail

action="${1:-add}"
width="${2:-1920}"
height="${3:-1080}"
refresh=60

command -v xrandr >/dev/null || { echo "xrandr not found (install x11-xserver-utils)"; exit 1; }
[ "${XDG_SESSION_TYPE:-x11}" = "wayland" ] && echo "Warning: Wayland session detected; this script only works on X11."

virtual=$(xrandr | awk '/^VIRTUAL[0-9-]* /{print $1; exit}')
if [ -z "$virtual" ]; then
  cat <<'EOF'
No VIRTUAL output found on this X server.
Options:
  * Intel GPU: add to /etc/X11/xorg.conf.d/20-intel.conf
        Section "Device"
          Identifier "intelgpu0"
          Driver "intel"
          Option "VirtualHeads" "1"
        EndSection
    then log out and back in.
  * Any GPU: install the evdi kernel module (DisplayLink) or plug in an HDMI "dummy plug".
EOF
  exit 1
fi

primary=$(xrandr | awk '/ connected primary/{print $1; exit}')
[ -z "$primary" ] && primary=$(xrandr | awk '/ connected/{print $1; exit}')
mode="${width}x${height}_screenlink"

case "$action" in
  add)
    if ! xrandr | grep -q "$mode"; then
      # shellcheck disable=SC2046
      xrandr --newmode "$mode" $(cvt "$width" "$height" "$refresh" | awk '/Modeline/{for(i=3;i<=NF;i++) printf "%s ", $i}')
    fi
    xrandr --addmode "$virtual" "$mode"
    xrandr --output "$virtual" --mode "$mode" --right-of "$primary"
    echo "Virtual monitor $virtual (${width}x${height}) added right of $primary."
    echo "Run: python -m screenlink --list-monitors"
    ;;
  remove)
    xrandr --output "$virtual" --off
    xrandr --delmode "$virtual" "$mode" 2>/dev/null || true
    xrandr --rmmode "$mode" 2>/dev/null || true
    echo "Virtual monitor removed."
    ;;
  *)
    echo "usage: $0 add [width height] | remove"; exit 2 ;;
esac
