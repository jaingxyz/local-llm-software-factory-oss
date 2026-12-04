#!/bin/bash
# build-guest-agent-iso.sh <downloaded-archive> <out.iso> — host side (factory-101).
#
# Builds the read-only bootstrap ISO that carries the pinned official Tart guest agent into the VM.
# It refuses unless ops/vm/guest-agent.pin is filled in and the archive's SHA-256 matches it.
# The ISO holds only: the archive, guest-agent.pin, install-guest-agent.sh and the LaunchDaemon plist.
# No credentials, no host files. Changes nothing on the host except writing <out.iso>.
#
# Exit: 0 built, 2 usage, 3 pin unset/invalid, 4 archive name or hash mismatch, 5 hdiutil failed.
set -euo pipefail

if [ "$#" -ne 2 ]; then
  echo "usage: build-guest-agent-iso.sh <downloaded-archive> <out.iso>" >&2
  exit 2
fi
ARCHIVE="$1"
OUT="$2"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PIN="$HERE/guest-agent.pin"

pin_value() { awk -F= -v k="$1" '$1 == k { sub(/^[^=]*=/, ""); print; exit }' "$PIN"; }
VERSION="$(pin_value version)"
ASSET="$(pin_value asset)"
SHA="$(pin_value sha256)"
if [ -z "$VERSION" ] || [ "$VERSION" = UNSET ] || [ -z "$ASSET" ] || [ "$ASSET" = UNSET ] \
   || ! [[ "$SHA" =~ ^[0-9a-f]{64}$ ]]; then
  echo "build-guest-agent-iso: ops/vm/guest-agent.pin is not filled in (version, asset, sha256); refusing" >&2
  exit 3
fi
if [ ! -f "$ARCHIVE" ] || [ "$(basename "$ARCHIVE")" != "$ASSET" ]; then
  echo "build-guest-agent-iso: archive must be the pinned asset $ASSET" >&2
  exit 4
fi
GOT="$(shasum -a 256 "$ARCHIVE" | awk '{print $1}')"
if [ "$GOT" != "$SHA" ]; then
  echo "build-guest-agent-iso: SHA-256 mismatch for $ASSET (got $GOT, pinned $SHA); refusing" >&2
  exit 4
fi

STAGE="$(mktemp -d "${TMPDIR:-/tmp}/factory-agent-iso.XXXXXX")"
trap 'chmod -R u+w "$STAGE" 2>/dev/null; rm -rf "$STAGE"' EXIT
cp "$ARCHIVE" "$STAGE/$ASSET"
cp "$PIN" "$STAGE/guest-agent.pin"
cp "$HERE/guest/install-guest-agent.sh" "$STAGE/install-guest-agent.sh"
cp "$HERE/guest/com.factory.tart-guest-agent.plist" "$STAGE/com.factory.tart-guest-agent.plist"
chmod 0444 "$STAGE"/*
chmod 0555 "$STAGE/install-guest-agent.sh"

rm -f "$OUT"
if ! hdiutil makehybrid -iso -joliet -default-volume-name FACTORY_AGENT -o "$OUT" "$STAGE"; then
  echo "build-guest-agent-iso: hdiutil makehybrid failed" >&2
  exit 5
fi
echo "built $OUT (tart-guest-agent $VERSION)"
shasum -a 256 "$OUT"
