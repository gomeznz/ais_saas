#!/usr/bin/env bash
# Builds the AIS node package:  node/dist/aisnode_<version>_all.deb
# Works on any Debian-based machine, including the Pi itself.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
VERSION="$(sed -n 's/^VERSION = "\(.*\)"$/\1/p' "$HERE/aisnode.py")"
[ -n "$VERSION" ] || { echo "Could not read VERSION from aisnode.py" >&2; exit 1; }
PKG="$(mktemp -d)"; trap 'rm -rf "$PKG"' EXIT; chmod 755 "$PKG"
P="$HERE/packaging"

install -D -m 755 "$HERE/aisnode.py"               "$PKG/usr/lib/aisnode/aisnode.py"
install -D -m 755 "$P/aisnode-install-decoder"     "$PKG/usr/sbin/aisnode-install-decoder"
install -D -m 644 "$P/aisnode.service"             "$PKG/usr/lib/systemd/system/aisnode.service"
install -D -m 644 "$P/aisnode-decoder.service"     "$PKG/usr/lib/systemd/system/aisnode-decoder.service"
install -D -m 644 "$P/60-aisnode-rtlsdr.rules"     "$PKG/usr/lib/udev/rules.d/60-aisnode-rtlsdr.rules"
install -D -m 644 "$P/aisnode-rtlsdr.conf"         "$PKG/usr/lib/modprobe.d/aisnode-rtlsdr.conf"
install -D -m 644 "$HERE/../README.md"             "$PKG/usr/share/doc/aisnode/README.md"
install -d -m 755 "$PKG/DEBIAN"
for f in postinst prerm postrm; do install -m 755 "$P/$f" "$PKG/DEBIAN/$f"; done
cat > "$PKG/DEBIAN/control" <<EOF
Package: aisnode
Version: $VERSION
Section: hamradio
Priority: optional
Architecture: all
Depends: python3 (>= 3.9), curl, ca-certificates
Maintainer: Advanced Systems Integration 2022 Limited <asi@asiltd.co.nz>
Homepage: https://github.com/gomeznz/ais_saas
Description: AIS receiver node agent for an RTL-SDR
 Runs the AIS-catcher decoder on an RTL-SDR dongle and forwards the AIS
 messages it hears to an AIS Platform server over an outbound HTTPS
 connection. Set up from its own web page on port 8080.
EOF
mkdir -p "$HERE/dist"
OUT="$HERE/dist/aisnode_${VERSION}_all.deb"
dpkg-deb --build --root-owner-group "$PKG" "$OUT" >/dev/null
echo "$OUT"
