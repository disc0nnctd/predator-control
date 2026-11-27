#!/bin/sh
# One-time root setup for the Control Centre's Drives tab and system-unit buttons on dcmini.
# Run:  sudo sh ~/predator-control/deploy/dcmini-root/install.sh
set -eu
HERE=$(dirname "$(readlink -f "$0")")
apt-get install -y hd-idle smartmontools hdparm
install -o root -g root -m 0755 "$HERE/cc-root" /usr/local/sbin/cc-root
TMP=$(mktemp)
echo 'notdc ALL=(root) NOPASSWD: /usr/local/sbin/cc-root' > "$TMP"
visudo -cf "$TMP"
install -o root -g root -m 0440 "$TMP" /etc/sudoers.d/control-centre
rm -f "$TMP"
# 20 min spin-down for both external Seagates (change later from the Drives tab)
for d in $(lsblk -dno NAME,TRAN | awk '$2=="usb"{print $1}'); do /usr/local/sbin/cc-root spindown "$d" 20; done
echo "done: cc-root installed, hd-idle running: $(systemctl is-active hd-idle)"
