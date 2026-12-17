#!/usr/bin/env bash
# install-mac.sh — Install Video Loop 4K on macOS (Apple Silicon & Intel)
# Installs ffmpeg (via Homebrew if missing), builds a self-contained
# Video Loop 4K.app bundle with pywebview (native WKWebView) in /Applications
# (or ~/Applications if /Applications is not writable).
set -euo pipefail

REPO_DIR="$(cd "$(dirname "$0")" && pwd)"
if [ -n "${APP_DIR:-}" ]; then
  TARGET_APP="$APP_DIR"
elif [ -w "/Applications" ]; then
  TARGET_APP="/Applications/Video Loop 4K.app"
else
  TARGET_APP="$HOME/Applications/Video Loop 4K.app"
fi

RES_DIR="$TARGET_APP/Contents/Resources"
VENV_DIR="$RES_DIR/.venv"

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

# 2. Build self-contained macOS .app bundle
echo "==> Creating $TARGET_APP..."
mkdir -p "$TARGET_APP/Contents/MacOS" "$RES_DIR"

cp "$REPO_DIR/app.py" "$RES_DIR/app.py"
cp "$REPO_DIR/ui.html" "$RES_DIR/ui.html"
cp "$REPO_DIR/chassis-plate.png" "$RES_DIR/chassis-plate.png"
cp "$REPO_DIR/video-loop" "$RES_DIR/video-loop"
chmod +x "$RES_DIR/app.py" "$RES_DIR/video-loop"

ICON_PLIST=""
if [ -f "$REPO_DIR/AppIcon.icns" ]; then
  cp "$REPO_DIR/AppIcon.icns" "$RES_DIR/AppIcon.icns"
  ICON_PLIST=$'  <key>CFBundleIconFile</key>\n  <string>AppIcon</string>'
fi

# 3. Create / update embedded Python virtualenv & install pywebview
PY="${PYTHON3:-$(command -v python3)}"
echo "==> Setting up Python environment in $VENV_DIR ($PY)..."
if [ ! -x "$VENV_DIR/bin/python" ]; then
  "$PY" -m venv "$VENV_DIR"
fi
"$VENV_DIR/bin/pip" install --upgrade pip >/dev/null
"$VENV_DIR/bin/pip" install -r "$REPO_DIR/requirements-mac.txt"

cat > "$TARGET_APP/Contents/Info.plist" <<PLIST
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
${ICON_PLIST}
  <key>NSHighResolutionCapable</key>
  <true/>
</dict>
</plist>
PLIST

cat > "$TARGET_APP/Contents/MacOS/video-loop-4k" <<'EOF'
#!/usr/bin/env bash
export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:$PATH"
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
RES_DIR="$(cd "$SCRIPT_DIR/../Resources" && pwd)"
exec "$RES_DIR/.venv/bin/python" "$RES_DIR/app.py" "$@"
EOF
chmod +x "$TARGET_APP/Contents/MacOS/video-loop-4k"

# Refresh LaunchServices icon/app registration
touch "$TARGET_APP"
LSREG="/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister"
if [ -x "$LSREG" ]; then
  "$LSREG" -f "$TARGET_APP" >/dev/null 2>&1 || true
fi

# 4. Also install CLI symlinks in ~/.local/bin
mkdir -p "$HOME/.local/bin"
ln -sf "$TARGET_APP/Contents/MacOS/video-loop-4k" "$HOME/.local/bin/video-loop-4k"
ln -sf "$RES_DIR/video-loop" "$HOME/.local/bin/video-loop"

echo ""
echo "Gata! Poți deschide aplicația din:"
echo "  $TARGET_APP"
echo "sau din terminal:"
echo "  open \"$TARGET_APP\""
