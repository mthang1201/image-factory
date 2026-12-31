#!/bin/sh
# Runs as a transient root service after Packer releases the SSH session.
set -eu
if test -c /dev/console && test -w /dev/console; then
    exec >>/dev/console 2>&1
fi
loginctl terminate-user factory-build || true
userdel --force factory-build
rm -rf /home/factory-build /var/spool/mail/factory-build /var/mail/factory-build
rm -f /etc/sudoers.d/90-cloud-init-users /etc/sudoers.d/91-image-factory /root/.ssh/authorized_keys
if command -v dnf >/dev/null 2>&1; then
    dnf clean all
elif command -v yum >/dev/null 2>&1; then
    yum clean all
else
    apt-get clean
    rm -rf /var/lib/apt/lists/*
fi
# Installer state can contain seed data and can override cloud networking.
rm -rf /var/log/installer
rm -f /etc/cloud/cloud.cfg.d/subiquity-disable-cloudinit-networking.cfg
clean_help=$(cloud-init clean --help 2>/dev/null || true)
case "$clean_help" in
    *--configs*--machine-id*|*--machine-id*--configs*)
        cloud-init clean --logs --seed --machine-id --configs network
        ;;
    *)
        if test -n "$clean_help"; then
            cloud-init clean --logs
        else
            rm -rf /var/lib/cloud/instances /var/lib/cloud/instance /var/lib/cloud/data /var/lib/cloud/sem
            rm -f /var/log/cloud-init.log /var/log/cloud-init-output.log
        fi
        rm -rf /var/lib/cloud/seed
        rm -f /etc/netplan/50-cloud-init.yaml /etc/network/interfaces.d/50-cloud-init.cfg
        ;;
esac
rm -f /var/lib/dbus/machine-id
: > /etc/machine-id
if test -d /var/lib/dbus; then
    ln -s /etc/machine-id /var/lib/dbus/machine-id
fi
rm -f /etc/ssh/ssh_host_* /var/lib/systemd/random-seed
sync
systemctl poweroff
