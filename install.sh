#!/bin/sh
set -eu

if [ "$(id -u)" -eq 0 ]; then
    printf '%s\n' 'Run the installer as your desktop user, without sudo.' >&2
    exit 1
fi
for dependency in python3 openssl systemctl; do
    if ! command -v "$dependency" >/dev/null 2>&1; then
        printf 'Kronosync requires %s.\n' "$dependency" >&2
        exit 1
    fi
done
python3 -c 'import sys; sys.exit("Kronosync needs Python 3.10 or newer.") if sys.version_info < (3, 10) else None'
project_dir=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)

if [ -f "$project_dir/build.py" ]; then
    python3 "$project_dir/build.py"
    binary="$project_dir/dist/kronosync.pyz"
else
    binary="$project_dir/kronosync.pyz"
fi
if [ ! -f "$binary" ]; then
    printf '%s\n' 'Extract the entire release archive and run install.sh from it.' >&2
    exit 1
fi

config_dir="$HOME/.config"
data_dir="$HOME/.local/share"
if [ -n "${XDG_CONFIG_HOME:-}" ]; then
    config_dir="$XDG_CONFIG_HOME"
fi
if [ -n "${XDG_DATA_HOME:-}" ]; then
    data_dir="$XDG_DATA_HOME"
fi
bin="$HOME/.local/bin/kronosync"
unit="$config_dir/systemd/user/kronosync.service"
enabled=no
if [ ! -f "$unit" ] || systemctl --user is-enabled --quiet kronosync.service; then
    enabled=yes
fi
active=no
if systemctl --user is-active --quiet kronosync.service; then
    active=yes
fi
mkdir -p "$(dirname -- "$bin")" "$(dirname -- "$unit")" \
    "$data_dir/applications" "$data_dir/icons/hicolor/scalable/apps"

temp_binary=$(mktemp "$bin.XXXXXXXX")
trap 'rm -f -- "$temp_binary"' EXIT HUP INT TERM
install -m 0755 "$binary" "$temp_binary"
mv -f -- "$temp_binary" "$bin"

icon="$project_dir/kronosync/web/icon.svg"
if [ ! -f "$icon" ]; then
    icon="$project_dir/icon.svg"
fi
install -m 0644 "$icon" "$data_dir/icons/hicolor/scalable/apps/kronosync.svg"

cat > "$unit" <<'UNIT'
[Unit]
Description=Kronosync non-Steam playtime sync
After=network.target

[Service]
ExecStart="%h/.local/bin/kronosync" serve
Restart=on-failure
RestartSec=4
UMask=0077
NoNewPrivileges=true

[Install]
WantedBy=default.target
UNIT

python3 - "$data_dir/applications/kronosync.desktop" "$bin" <<'PY'
from pathlib import Path
import sys

file, executable = sys.argv[1:]
executable = executable.replace("\\", "\\\\\\\\").replace('"', '\\\\"')
for character in ("$", chr(96)):
    executable = executable.replace(character, "\\\\" + character)
executable = executable.replace("%", "%%")
Path(file).write_text(
    "[Desktop Entry]\nType=Application\nName=Kronosync\n"
    "Comment=Sync non-Steam playtime between your Linux devices\n"
    f'Exec="{executable}" open\n'
    "Icon=kronosync\nTerminal=false\nStartupNotify=true\nCategories=Game;Utility;\n"
)
PY

if systemctl --user daemon-reload; then
    if [ "$enabled" = yes ]; then
        systemctl --user enable kronosync.service
    fi
    if [ "$active" = yes ]; then
        systemctl --user restart kronosync.service
    elif [ "$enabled" = yes ]; then
        systemctl --user start kronosync.service
    fi
else
    printf '%s\n' 'Installed files. Log into your Linux desktop and rerun the installer to enable the user service.' >&2
    exit 1
fi
printf '%s\n' 'Kronosync installed. Open it from your applications menu.'
