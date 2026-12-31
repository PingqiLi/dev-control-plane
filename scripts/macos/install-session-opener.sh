#!/bin/sh
# User-local, on-demand handler for TaskBoard's Antigravity links.
set -eu
umask 077
cd "$(dirname "$0")"
dest="$HOME/Applications/DCP Session Opener.app"
mkdir -p "$HOME/Applications"
if [ -e "$dest" ]; then
    echo "Move the existing $dest aside before installing another copy." >&2
    exit 1
fi
build=$(mktemp -d "$HOME/Applications/.dcp-opener.XXXXXXXX")
trap 'rm -rf "$build"' EXIT
bundle="$build/DCP Session Opener.app"
mkdir -p "$bundle/Contents/MacOS"
xcrun swiftc -parse-as-library -O SessionOpener.swift -o "$bundle/Contents/MacOS/SessionOpener"
cat > "$bundle/Contents/Info.plist" <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<plist version="1.0"><dict>
  <key>CFBundleIdentifier</key><string>dev.dcp.SessionOpener</string>
  <key>CFBundleName</key><string>DCP Session Opener</string>
  <key>CFBundleExecutable</key><string>SessionOpener</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleVersion</key><string>1</string>
  <key>LSUIElement</key><true/>
  <key>CFBundleURLTypes</key><array><dict>
    <key>CFBundleTypeRole</key><string>Viewer</string>
    <key>CFBundleURLSchemes</key><array><string>dcp-session</string></array>
  </dict></array>
</dict></plist>
PLIST
codesign --sign - "$bundle"
mv "$bundle" "$dest"
/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister -f "$dest"
echo "$dest"
