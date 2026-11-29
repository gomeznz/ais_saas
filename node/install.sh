#!/usr/bin/env bash
# Builds the AIS node package from this folder and installs it.
#   sudo ./install.sh
set -euo pipefail
if [ "$(id -u)" -ne 0 ]; then echo "Run this with sudo:  sudo ./install.sh" >&2; exit 1; fi
HERE="$(cd "$(dirname "$0")" && pwd)"
DEB="$("$HERE/build-deb.sh")"
apt-get install -y "$DEB"
