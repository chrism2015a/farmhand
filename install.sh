#!/bin/sh
# Installs or updates Farmhand on Debian 12+ or Ubuntu 24.04+ (an LXC is fine). Run as root.
set -eu
[ "$(id -u)" = 0 ] || { echo "Run this as root."; exit 1; }
cd "$(dirname "$0")"
apt-get update -q
apt-get install -y -q python3 python3-venv ca-certificates
id farmhand >/dev/null 2>&1 || useradd -r -s /usr/sbin/nologin -d /var/lib/farmhand farmhand
install -d -o farmhand -g farmhand -m 700 /var/lib/farmhand
mkdir -p /opt/farmhand
rm -rf /opt/farmhand/app
cp -r app requirements.txt /opt/farmhand/
[ -x /opt/farmhand/venv/bin/python ] || python3 -m venv /opt/farmhand/venv
/opt/farmhand/venv/bin/pip install -q --upgrade -r /opt/farmhand/requirements.txt
cp deploy/farmhand.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable -q farmhand
systemctl restart farmhand
sleep 3
echo
echo "Farmhand runs at http://$(hostname -I | awk '{print $1}'):8095"
[ ! -f /var/lib/farmhand/setup-code ] || echo "Setup code for the first sign-in: $(cat /var/lib/farmhand/setup-code)"
