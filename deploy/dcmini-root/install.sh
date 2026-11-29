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
# Seagate USB cases block SMART under uas: use usb-storage for them (takes effect on next plug-in / reboot)
printf '%s\n' '# Seagate USB cases: usb-storage instead of uas so smartctl can read full SMART' \
  'options usb-storage quirks=0bc2:2037:u,0bc2:ab26:u' > /etc/modprobe.d/seagate-smart.conf
update-initramfs -u
# Drives come and go cleanly: udev mounts them on plug-in; drive-hook stops/starts the containers using them and alerts Discord
install -o root -g root -m 0755 "$HERE/drive-hook" /usr/local/sbin/drive-hook
install -o root -g root -m 0644 "$HERE/drive-hook@.service" /etc/systemd/system/
install -o root -g root -m 0644 "$HERE/99-external-drives.rules" /etc/udev/rules.d/
udevadm control --reload
systemctl daemon-reload
systemctl enable drive-hook@mnt-expansion.service drive-hook@mnt-seagate.service
# 20 min spin-down for both external Seagates (change later from the Drives tab)
for d in $(lsblk -dno NAME,TRAN | awk '$2=="usb"{print $1}'); do /usr/local/sbin/cc-root spindown "$d" 20; done
echo "done: cc-root installed, hd-idle running: $(systemctl is-active hd-idle)"
