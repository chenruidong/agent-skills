#!/bin/bash
# deploy.sh: build an iOS app, install it on an iPhone (on LAN or over Tailscale), and launch it.
#
#   scripts/deploy.sh                 # Release build, install, launch
#   scripts/deploy.sh --no-build      # install the last build
#   DEVICE=<udid> scripts/deploy.sh   # target another phone
set -euo pipefail

export DEVELOPER_DIR="${DEVELOPER_DIR:-/Applications/Xcode.app/Contents/Developer}"
DEVICE="${DEVICE:-<PHONE_UDID>}"
PROJECT="MyApp.xcodeproj"
SCHEME="MyApp"
BUNDLE="com.example.myapp"
RELAY_LABEL="local.iphone-tailnet"
RELAY_LOG="$HOME/.config/iphone-tailnet/relay.log"

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
APP="$ROOT/build/dd/Build/Products/Release-iphoneos/${SCHEME}.app"
LOG="$ROOT/build/deploy.log"
mkdir -p "$ROOT/build"

if [ "${1:-}" != "--no-build" ]; then
  echo "building…"
  if ! xcodebuild -project "$ROOT/$PROJECT" -scheme "$SCHEME" -configuration Release \
       -destination 'generic/platform=iOS' -derivedDataPath "$ROOT/build/dd" \
       -allowProvisioningUpdates build > "$LOG" 2>&1; then
    grep -E "error:" "$LOG" | head -20
    echo "build failed (full log: $LOG)"
    exit 1
  fi
fi

if ! xcrun devicectl list devices 2>/dev/null | grep "$DEVICE" | grep -qE " (available|connected)"; then
  echo "the phone isn't available: is it on Wi-Fi and Tailscale, and is the relay running?"
  echo "  launchctl print gui/$UID/$RELAY_LABEL | grep state"
  echo "  tail $RELAY_LOG"
  exit 1
fi

install() { xcrun devicectl device install app --device "$DEVICE" "$APP" 2>&1 | grep -E "installationURL|ERROR|error" | head -3; }
echo "installing…"
out="$(install)"
if ! grep -q installationURL <<<"$out"; then
  # Over the tailnet the phone's tunnel port may have moved past the relay's
  # window; the relay has seen the new one now, so a second try connects.
  echo "$out"; echo "retrying…"; sleep 2
  out="$(install)"
  grep -q installationURL <<<"$out" || { echo "$out"; exit 1; }
fi
echo "installed"

if xcrun devicectl device process launch --device "$DEVICE" --terminate-existing "$BUNDLE" > /dev/null 2>&1; then
  echo "launched"
else
  echo "installed but not launched: unlock the phone and run it from the home screen"
fi
