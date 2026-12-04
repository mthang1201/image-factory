#!/bin/sh
# Runs as a transient root service after Packer releases the SSH session.
set -eu
loginctl terminate-user factory-build || true
userdel --remove --force factory-build
rm -f /etc/sudoers.d/90-cloud-init-users /etc/sudoers.d/91-image-factory /root/.ssh/authorized_keys
apt-get clean
rm -rf /var/lib/apt/lists/*
# Installer state can contain seed data and can override cloud networking.
rm -rf /var/log/installer
rm -f /etc/cloud/cloud.cfg.d/subiquity-disable-cloudinit-networking.cfg
cloud-init clean --logs --seed --machine-id --configs network
rm -f /etc/ssh/ssh_host_* /var/lib/systemd/random-seed
sync
systemctl poweroff
