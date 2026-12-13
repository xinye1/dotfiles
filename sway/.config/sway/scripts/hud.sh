#!/bin/sh
# hud.sh — change the volume or the screen brightness, then show the new
# level on the HUD overlay, scripts/hud_osd.py (PLAYBOOK §9.34).
#
#   hud.sh volume up|down|mute
#   hud.sh brightness up|down
#
# hud_osd.py owns the FIFO: it creates it at start, opened read-write, and
# removes it when it cannot draw. This side only writes, under two rules:
#
#  1. A writer opening a FIFO with no reader blocks forever. If the overlay
#     has died, every key press would leave a hung process behind, so the
#     write runs under `timeout`. The HUD is decoration: the change itself has
#     already happened before it, and nothing here may stop or delay that.
#  2. Write only to an existing FIFO (`-p`). `>` on a missing path creates a
#     regular file, which then shadows the FIFO until the overlay restarts.
#
# sh has no function-local variables; every name here is used by one function
# only, so none can clobber another.

fifo="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/hud.fifo"

show() {
    [ -p "$fifo" ] || return 0
    timeout 1 sh -c 'printf "%s\n" "$1" >"$2"' sh "$1" "$fifo" || true
}

volume() {
    case $1 in
        up)   pamixer -u -i 2 ;;
        down) pamixer -u -d 2 ;;
        mute) pamixer --toggle-mute ;;
        *)    echo "usage: hud.sh volume up|down|mute" >&2; exit 2 ;;
    esac
    # pamixer exits 1 from --get-volume when the level is 0, so its status
    # means nothing here; the output is checked instead.
    level=$(pamixer --get-volume 2>/dev/null)
    case $level in
        '' | *[!0-9]*) return 0 ;;
    esac
    if [ "$(pamixer --get-mute 2>/dev/null)" = true ]; then
        show "$level muted"
    else
        show "$level"
    fi
}

brightness() {
    case $1 in
        up)   brightnessctl -c backlight set +5% ;;
        down) brightnessctl -c backlight set 5%- ;;
        *)    echo "usage: hud.sh brightness up|down" >&2; exit 2 ;;
    esac
    # -m prints `device,class,current,percent%,max` for the first backlight;
    # the fourth field is the level. Anything that is not a plain number
    # (no backlight, an unexpected format) shows nothing.
    row=$(brightnessctl -c backlight -m 2>/dev/null)
    row=${row#*,}; row=${row#*,}; row=${row#*,}
    pct=${row%%,*}; pct=${pct%\%}
    case $pct in
        '' | *[!0-9]*) return 0 ;;
    esac
    show "$pct brightness"
}

case $1 in
    volume)     volume "$2" ;;
    brightness) brightness "$2" ;;
    *)          echo "usage: hud.sh volume up|down|mute | brightness up|down" >&2; exit 2 ;;
esac
