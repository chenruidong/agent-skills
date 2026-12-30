#!/bin/bash
# relay.sh: make an iPhone on another network, reachable over Tailscale, look
# local to Xcode, so `xcrun devicectl` can install and launch apps on it.
set -u
CONF="${IPHONE_TAILNET_CONF:-$HOME/.config/iphone-tailnet/device.env}"
# shellcheck disable=SC1090
source "$CONF" || { echo "no $CONF"; exit 1; }
HERE="$(cd "$(dirname "$0")" && pwd)"

if [ -z "${BIND_IF:-}" ]; then
  BIND_IF="$(/sbin/route -n get default 2>/dev/null | /usr/bin/awk '/interface:/ {print $2; exit}')"
  case "$BIND_IF" in
    en*) ;;
    *) BIND_IF="en0" ;;
  esac
fi
MAC_IP="${BIND_IP:-$(/sbin/ifconfig "$BIND_IF" 2>/dev/null | /usr/bin/awk '/inet / {print $2; exit}')}"
[ -n "$MAC_IP" ] || { echo "$BIND_IF has no IPv4 address"; exit 1; }
echo "advertising $INSTANCE as $SPOOF_HOSTNAME on $BIND_IF ($MAC_IP) -> $PHONE_IP"

[ "$HERE/advertise" -nt "$HERE/advertise.c" ] || /usr/bin/clang -O2 -o "$HERE/advertise" "$HERE/advertise.c" || exit 1

pids=()
trap 'kill "${pids[@]}" 2>/dev/null' EXIT
read -r -a txt_args <<< "$PAIR_TXT"
"$HERE/advertise" "$BIND_IF" "$INSTANCE" _remotepairing._tcp "$PAIR_PORT" "$SPOOF_HOSTNAME" "$MAC_IP" "${txt_args[@]}" &
pids+=($!)
IPHONE_TAILNET_CONF="$CONF" BIND_IF="$BIND_IF" BIND_IP="$MAC_IP" /usr/bin/python3 -u "$HERE/tunnel_relay.py" &
pids+=($!)

# Either one ending means the setup is broken: stop, and let launchd restart both.
# (macOS's bash 3.2 has no `wait -n`.)
while kill -0 "${pids[0]}" 2>/dev/null && kill -0 "${pids[1]}" 2>/dev/null; do sleep 5; done
exit 1
