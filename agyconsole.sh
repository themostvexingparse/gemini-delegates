#!/bin/sh
# Opens agyconsole (the live console for agyfleet Gemini agents) on macOS and Linux.
#   agyconsole.sh [REPO]          open it in a NEW terminal window (default REPO: the current directory)
#   agyconsole.sh --here [REPO]   run it in this terminal
# Window: macOS -> iTerm2 if it is the current terminal, else Terminal.app. Linux -> $AGYCONSOLE_TERMINAL,
# $TERMINAL, then the first installed of x-terminal-emulator, gnome-terminal, konsole, kitty, alacritty, wezterm,
# foot, xfce4-terminal, xterm. Inside tmux it opens a tmux window instead. With no display it prints the command.
set -eu
HERE=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)

HERE_MODE=0
if [ "${1:-}" = "--here" ]; then HERE_MODE=1; shift; fi
REPO=$(CDPATH='' cd -- "${1:-.}" && pwd)

PY=""
for py in ${AGYFLEET_PYTHON:-} python3 python; do
    if command -v "$py" >/dev/null 2>&1 && "$py" -c 'import textual' 2>/dev/null; then PY=$py; break; fi
done
if [ -z "$PY" ]; then
    echo "agyconsole: needs Python 3.10+ with Textual: pip install textual" >&2
    exit 1
fi
PY=$(command -v "$PY")

if [ "$HERE_MODE" = 1 ]; then
    exec "$PY" "$HERE/agyconsole.py" "$REPO"
fi

# single-quote for a POSIX shell: ' -> '\''
q() { printf "'%s'" "$(printf '%s' "$1" | sed "s/'/'\\\\''/g")"; }
CMD="$(q "$PY") $(q "$HERE/agyconsole.py") $(q "$REPO")"
opened() { echo "agyconsole opened for $REPO ($1)"; exit 0; }

if [ -n "${TMUX:-}" ] && command -v tmux >/dev/null 2>&1; then
    tmux new-window -n agyconsole "$CMD" && opened "tmux window"
fi

case "$(uname -s)" in
Darwin)
    # AppleScript string: escape backslashes and double quotes
    AS_CMD=$(printf '%s' "$CMD" | sed 's/\\/\\\\/g; s/"/\\"/g')
    if [ "${TERM_PROGRAM:-}" = "iTerm.app" ]; then
        osascript -e "tell application \"iTerm\" to create window with default profile command \"$AS_CMD\"" \
            >/dev/null && opened "iTerm2"
    fi
    osascript -e "tell application \"Terminal\"" -e "do script \"$AS_CMD\"" -e "activate" -e "end tell" \
        >/dev/null && opened "Terminal.app"
    ;;
*)
    if [ -n "${DISPLAY:-}${WAYLAND_DISPLAY:-}" ]; then
        for t in ${AGYCONSOLE_TERMINAL:-} ${TERMINAL:-} x-terminal-emulator gnome-terminal konsole kitty alacritty \
                 wezterm foot xfce4-terminal xterm; do
            command -v "$t" >/dev/null 2>&1 || continue
            case "$(basename "$t")" in
                gnome-terminal) set -- "$t" --title=agyconsole -- sh -c "$CMD" ;;
                wezterm)        set -- "$t" start -- sh -c "$CMD" ;;
                kitty)          set -- "$t" --title agyconsole sh -c "$CMD" ;;
                *)              set -- "$t" -e sh -c "$CMD" ;;
            esac
            nohup "$@" >/dev/null 2>&1 &
            opened "$(basename "$t")"
        done
    fi
    ;;
esac

echo "agyconsole: no terminal window could be opened (no display, tmux or supported terminal found)."
echo "Run it yourself in a terminal:"
echo "  $CMD"
exit 0
