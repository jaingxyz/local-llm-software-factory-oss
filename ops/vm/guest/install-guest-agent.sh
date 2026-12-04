#!/bin/bash
# install-guest-agent.sh — GUEST ONLY (factory-101). Run inside the VM, from the read-only bootstrap ISO:
#
#   sudo /Volumes/FACTORY_AGENT/install-guest-agent.sh
#
# Verifies the pinned Tart guest agent archive (guest-agent.pin next to this script), installs the binary as
# /usr/local/bin/tart-guest-agent and loads the LaunchDaemon com.factory.tart-guest-agent, which runs
# `tart-guest-agent --run-rpc` as the `factory` user. RPC only: no vdagent, no clipboard.
# Refuses to run on anything that is not a guest with a `factory` user.
#
# Exit: 0 installed, 2 not root / no factory user, 3 pin invalid, 4 hash mismatch, 5 binary not found.
set -euo pipefail

SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PIN="$SRC/guest-agent.pin"
LABEL="com.factory.tart-guest-agent"
DEST_BIN="/usr/local/bin/tart-guest-agent"
DEST_PLIST="/Library/LaunchDaemons/$LABEL.plist"

if [ "$(id -u)" -ne 0 ]; then
  echo "install-guest-agent: run with sudo inside the VM" >&2
  exit 2
fi
if ! id factory >/dev/null 2>&1; then
  echo "install-guest-agent: no 'factory' user; this must run inside the factory VM" >&2
  exit 2
fi

pin_value() { awk -F= -v k="$1" '$1 == k { sub(/^[^=]*=/, ""); print; exit }' "$PIN"; }
ASSET="$(pin_value asset)"
SHA="$(pin_value sha256)"
if [ -z "$ASSET" ] || [ "$ASSET" = UNSET ] || ! [[ "$SHA" =~ ^[0-9a-f]{64}$ ]]; then
  echo "install-guest-agent: guest-agent.pin is not filled in; refusing" >&2
  exit 3
fi
GOT="$(shasum -a 256 "$SRC/$ASSET" | awk '{print $1}')"
if [ "$GOT" != "$SHA" ]; then
  echo "install-guest-agent: SHA-256 mismatch for $ASSET; refusing" >&2
  exit 4
fi

WORK="$(mktemp -d /tmp/tart-guest-agent.XXXXXX)"
trap 'rm -rf "$WORK"' EXIT
tar -xf "$SRC/$ASSET" -C "$WORK"
BIN="$(find "$WORK" -type f -name tart-guest-agent | head -n 1)"
if [ -z "$BIN" ]; then
  echo "install-guest-agent: tart-guest-agent binary not found in $ASSET" >&2
  exit 5
fi

install -d -o root -g wheel -m 0755 /usr/local/bin
install -o root -g wheel -m 0755 "$BIN" "$DEST_BIN"
FACTORY_HOME=~factory
install -d -o factory -g staff -m 0755 "$FACTORY_HOME/Library/Logs"
install -o root -g wheel -m 0644 "$SRC/$LABEL.plist" "$DEST_PLIST"
launchctl bootout "system/$LABEL" 2>/dev/null || true
launchctl bootstrap system "$DEST_PLIST"
launchctl enable "system/$LABEL"
echo "installed $DEST_BIN and $DEST_PLIST (--run-rpc as factory)"
