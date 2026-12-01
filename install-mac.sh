#!/usr/bin/env bash
# install-mac.sh — Install Video Loop 4K on macOS (Apple Silicon & Intel)
# Installs ffmpeg (via Homebrew if missing), creates a local Python venv with
# pywebview (native WKWebView), and builds ~/Applications/Video Loop 4K.app.
set -euo pipefail

REPO_DIR="$(cd "$(dirname "$0")" && pwd)"
VENV_DIR="$REPO_DIR/.venv"
APP_DIR="$HOME/Applications/Video Loop 4K.app"

echo "==> Video Loop 4K · macOS Installer"

# 1. Ensure Homebrew & ffmpeg
if ! command -v ffmpeg >/dev/null 2>&1 && [ ! -x /opt/homebrew/bin/ffmpeg ] && [ ! -x /usr/local/bin/ffmpeg ]; then
  if command -v brew >/dev/null 2>&1; then
    echo "==> Installing ffmpeg via Homebrew..."
    brew install ffmpeg
  else
    echo "ERROR: ffmpeg is not installed and Homebrew was not found." >&2
    echo "Install Homebrew from https://brew.sh and run: brew install ffmpeg" >&2
    exit 1
  fi
fi

# 2. Create Python virtualenv & install pywebview
PY="${PYTHON3:-$(command -v python3)}"
echo "==> Setting up Python environment in $VENV_DIR ($PY)..."
"$PY" -m venv "$VENV_DIR"
"$VENV_DIR/bin/pip" install --upgrade pip >/dev/null
"$VENV_DIR/bin/pip" install -r "$REPO_DIR/requirements-mac.txt"

# 3. Build double-clickable macOS .app bundle
echo "==> Creating $APP_DIR..."
mkdir -p "$APP_DIR/Contents/MacOS" "$APP_DIR/Contents/Resources"

cat > "$APP_DIR/Contents/Info.plist" <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN"
  "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleName</key>
  <string>Video Loop 4K</string>
  <key>CFBundleDisplayName</key>
  <string>Video Loop 4K</string>
  <key>CFBundleIdentifier</key>
  <string>com.boggylicious.video-loop-4k</string>
  <key>CFBundleVersion</key>
  <string>2.0</string>
  <key>CFBundleShortVersionString</key>
  <string>2.0</string>
  <key>CFBundleExecutable</key>
  <string>video-loop-4k</string>
  <key>CFBundlePackageType</key>
  <string>APPL</string>
  <key>NSHighResolutionCapable</key>
  <true/>
</dict>
</plist>
PLIST

cat > "$APP_DIR/Contents/MacOS/video-loop-4k" <<EOF
#!/usr/bin/env bash
export PATH="/opt/homebrew/bin:/usr/local/bin:\$PATH"
exec "$VENV_DIR/bin/python" "$REPO_DIR/app.py" "\$@"
EOF
chmod +x "$APP_DIR/Contents/MacOS/video-loop-4k"

# 4. Also install CLI symlink in ~/.local/bin
mkdir -p "$HOME/.local/bin"
ln -sf "$APP_DIR/Contents/MacOS/video-loop-4k" "$HOME/.local/bin/video-loop-4k"
ln -sf "$REPO_DIR/video-loop" "$HOME/.local/bin/video-loop"

echo ""
echo "Gata! Poți deschide aplicația din:"
echo "  $APP_DIR"
echo "sau din terminal:"
echo "  open \"$APP_DIR\""
