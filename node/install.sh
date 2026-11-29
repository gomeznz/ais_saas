#!/usr/bin/env bash
# Installs the AIS node agent on a Raspberry Pi (Raspberry Pi OS / Debian / Ubuntu).
# Run from this folder:   sudo ./install.sh
set -euo pipefail

if [ "$(id -u)" -ne 0 ]; then
  echo "Run this with sudo:  sudo ./install.sh" >&2
  exit 1
fi
HERE="$(cd "$(dirname "$0")" && pwd)"

echo "== 1/4  AIS-catcher (the decoder)"
if command -v AIS-catcher >/dev/null 2>&1; then
  echo "   already installed: $(command -v AIS-catcher)"
else
  apt-get update -qq
  apt-get install -y -qq curl ca-certificates
  # Official installer from the AIS-catcher project (prebuilt package).
  # (The " -p" inside the quotes is how the project documents it: use the prebuilt package.)
  bash -c "$(curl -fsSL https://raw.githubusercontent.com/jvde-github/AIS-catcher/main/scripts/aiscatcher-install) -p"
fi
# The installer sets AIS-catcher up as its own service. This agent runs AIS-catcher
# itself, so that service must not hold the dongle.
for svc in ais-catcher aiscatcher; do
  systemctl disable --now "$svc.service" >/dev/null 2>&1 || true
done

echo "== 2/4  RTL-SDR access"
# Stop the kernel's DVB TV driver from claiming the dongle.
cat > /etc/modprobe.d/aisnode-rtlsdr.conf <<'EOF'
blacklist dvb_usb_rtl28xxu
blacklist rtl2832
blacklist rtl2830
EOF
# Let the plugdev group open RTL2832U dongles.
cat > /etc/udev/rules.d/60-aisnode-rtlsdr.rules <<'EOF'
SUBSYSTEMS=="usb", ATTRS{idVendor}=="0bda", ATTRS{idProduct}=="2838", MODE="0660", GROUP="plugdev"
SUBSYSTEMS=="usb", ATTRS{idVendor}=="0bda", ATTRS{idProduct}=="2832", MODE="0660", GROUP="plugdev"
EOF
udevadm control --reload-rules || true
udevadm trigger || true
modprobe -r dvb_usb_rtl28xxu >/dev/null 2>&1 || true

echo "== 3/4  Agent"
getent group plugdev >/dev/null || groupadd plugdev
id aisnode >/dev/null 2>&1 || useradd --system --home /var/lib/aisnode --shell /usr/sbin/nologin -G plugdev aisnode
usermod -a -G plugdev aisnode
install -d -o aisnode -g aisnode -m 750 /var/lib/aisnode
install -d /opt/aisnode
install -m 755 "$HERE/aisnode.py" /opt/aisnode/aisnode.py
install -m 644 "$HERE/aisnode.service" /etc/systemd/system/aisnode.service

echo "== 4/4  Service"
systemctl daemon-reload
systemctl enable aisnode.service >/dev/null
systemctl restart aisnode.service

IP="$(hostname -I 2>/dev/null | awk '{print $1}')"
echo
echo "Done. Open the node's setup page from another computer on the same network:"
echo "    http://${IP:-<this-pi-address>}:8080"
echo "Enter the server address and the node key from the platform's Nodes page."
