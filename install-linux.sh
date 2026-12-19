#!/usr/bin/env bash
# install-linux.sh — Install Video Loop 4K launchers on Linux (Fedora / Debian / Arch)
set -euo pipefail

REPO_DIR="$(cd "$(dirname "$0")" && pwd)"

mkdir -p "$HOME/.local/bin" "$HOME/.local/share/video-loop-4k" "$HOME/.local/share/applications"

ln -sf "$REPO_DIR/app.py" "$HOME/.local/share/video-loop-4k/app.py"
ln -sf "$REPO_DIR/video-loop" "$HOME/.local/bin/video-loop"

cat > "$HOME/.local/bin/video-loop-4k" <<EOF
#!/bin/sh
exec python3 "$REPO_DIR/app.py" "\$@"
EOF
chmod +x "$HOME/.local/bin/video-loop-4k"

ICON_PATH="$REPO_DIR/icon.png"
[ -f "$ICON_PATH" ] || ICON_PATH="video-x-generic"

cat > "$HOME/.local/share/applications/video-loop-4k.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=Video Loop 4K
Comment=Clipuri încetinite, trim IN/OUT, loop seamless pe toată piesa, export 4K
Exec=$HOME/.local/bin/video-loop-4k
Icon=$ICON_PATH
Terminal=false
Categories=AudioVideo;Video;
StartupWMClass=video-loop-4k
EOF

if [ -d "$HOME/Desktop" ]; then
  cp "$HOME/.local/share/applications/video-loop-4k.desktop" "$HOME/Desktop/video-loop-4k.desktop"
  chmod +x "$HOME/Desktop/video-loop-4k.desktop"
fi

echo "Gata! Poți porni Video Loop 4K din meniul de aplicații sau cu: video-loop-4k"
