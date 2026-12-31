#!/bin/sh
# Runs as a transient root service after Packer releases the SSH session.
set -eu
if test -c /dev/console && test -w /dev/console; then
    exec >>/dev/console 2>&1
fi

current_step="startup"
on_exit() {
    rc=$?
    if test "$rc" -ne 0; then
        printf 'image-factory-finalize: FAILED (exit %s) at step: %s\n' "$rc" "$current_step"
    fi
}
trap on_exit EXIT

step() {
    current_step=$1
    printf 'image-factory-finalize: %s\n' "$current_step"
}

has_user_procs() {
    uid=$1
    if command -v pgrep >/dev/null 2>&1; then
        pgrep -u factory-build >/dev/null 2>&1
        return $?
    fi
    for status_file in /proc/[0-9]*/status; do
        test -r "$status_file" || continue
        if grep -Eq "^Uid:[[:space:]]+$uid([[:space:]]|$)" "$status_file" 2>/dev/null; then
            return 0
        fi
    done
    return 1
}

manual_cloud_init_clean() {
    rm -rf /var/lib/cloud/*
    rm -f /var/log/cloud-init.log /var/log/cloud-init-output.log
    rm -f /etc/netplan/50-cloud-init.yaml /etc/network/interfaces.d/50-cloud-init.cfg
}

step "terminating factory-build sessions"
loginctl terminate-user factory-build || true
if id factory-build >/dev/null 2>&1; then
    build_uid=$(id -u factory-build)
    waited=0
    while test "$waited" -lt 5 && has_user_procs "$build_uid"; do
        sleep 1
        waited=$((waited + 1))
    done
    if command -v pkill >/dev/null 2>&1; then
        pkill -9 -u factory-build || true
    elif has_user_procs "$build_uid"; then
        for status_file in /proc/[0-9]*/status; do
            test -r "$status_file" || continue
            if grep -Eq "^Uid:[[:space:]]+$build_uid([[:space:]]|$)" "$status_file" 2>/dev/null; then
                pid=${status_file#/proc/}
                pid=${pid%/status}
                kill -9 "$pid" 2>/dev/null || true
            fi
        done
    fi
fi

step "removing factory-build account"
if id factory-build >/dev/null 2>&1; then
    userdel --force factory-build
fi
rm -rf /home/factory-build /var/spool/mail/factory-build /var/mail/factory-build
rm -f /etc/sudoers.d/90-cloud-init-users /etc/sudoers.d/91-image-factory /root/.ssh/authorized_keys

step "cleaning package manager cache"
if command -v dnf >/dev/null 2>&1; then
    dnf clean all
elif command -v yum >/dev/null 2>&1; then
    yum clean all
else
    apt-get clean
    rm -rf /var/lib/apt/lists/*
fi

# Installer state can contain seed data and can override cloud networking.
step "cleaning installer and cloud-init state"
rm -rf /var/log/installer
rm -f /etc/cloud/cloud.cfg.d/subiquity-disable-cloudinit-networking.cfg
clean_help=$(cloud-init clean --help 2>/dev/null || true)
case "$clean_help" in
    *--configs*--machine-id*|*--machine-id*--configs*)
        if ! cloud-init clean --logs --seed --machine-id --configs network; then
            printf 'image-factory-finalize: cloud-init clean --logs --seed --machine-id --configs network failed; falling back to --logs --seed --machine-id\n'
            if ! cloud-init clean --logs --seed --machine-id; then
                printf 'image-factory-finalize: cloud-init clean --logs --seed --machine-id failed; cleaning /var/lib/cloud manually\n'
                manual_cloud_init_clean
            else
                rm -f /etc/netplan/50-cloud-init.yaml /etc/network/interfaces.d/50-cloud-init.cfg
            fi
        fi
        ;;
    *)
        if test -n "$clean_help"; then
            if ! cloud-init clean --logs; then
                printf 'image-factory-finalize: cloud-init clean --logs failed; cleaning /var/lib/cloud manually\n'
                manual_cloud_init_clean
            fi
        else
            manual_cloud_init_clean
        fi
        rm -rf /var/lib/cloud/seed
        rm -f /etc/netplan/50-cloud-init.yaml /etc/network/interfaces.d/50-cloud-init.cfg
        ;;
esac

step "resetting machine-id, SSH host keys, and random seed"
rm -f /var/lib/dbus/machine-id
: > /etc/machine-id
if test -d /var/lib/dbus; then
    ln -s /etc/machine-id /var/lib/dbus/machine-id
fi
rm -f /etc/ssh/ssh_host_* /var/lib/systemd/random-seed

step "syncing disks and powering off"
sync
systemctl poweroff
