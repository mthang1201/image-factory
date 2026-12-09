#!/bin/sh
# Executed over fresh SSH access inside a disposable clone.
set -eu
cloud-init status --wait >&2
test "$(cloud-id)" = nocloud
test "$(cloud-init query instance_id)" = "$1"
if getent passwd factory-build >/dev/null || test -e /home/factory-build; then
    echo "Build account or home survived generalization" >&2
    exit 1
fi
if grep -qs factory-build /etc/sudoers.d/90-cloud-init-users ||
    test -n "$(find /var/lib/cloud/instances -maxdepth 1 -name 'iid-build-*' -print -quit)"; then
    echo "Build sudo rule or cloud-init instance survived generalization" >&2
    exit 1
fi
distro=$4
. /etc/os-release
test "$ID" = "$distro"
if test -n "$5"; then
    case "$distro" in
        ubuntu) test "${VERSION_ID:-}" = "$5" ;;
        debian)
            if test "$5" = 14 && test -z "${VERSION_ID:-}"; then
                test "${VERSION_CODENAME:-}" = forky
            else
                test "${VERSION_ID:-}" = "$5"
            fi
            ;;
        *) test "${VERSION_ID%%.*}" = "$5" ;;
    esac
fi
for key_file in /root/.ssh/authorized_keys "/home/$3/.ssh/authorized_keys"; do
    case "$key_file" in
        /root/*) expected_key= ;;
        *) expected_key=$2 ;;
    esac
    keys=
    if test -e "$key_file"; then
        keys=$(awk 'NF && $1 !~ /^#/ { print $2 }' "$key_file")
    fi
    if test "$keys" != "$expected_key"; then
        echo "Unexpected authorized keys in $key_file" >&2
        exit 1
    fi
done
shift 5
for requested in cloud-init qemu-guest-agent "$@"; do
    package=${requested%%=*}
    if test "$distro" = ubuntu || test "$distro" = debian; then
        test "$(dpkg-query -W -f='${db:Status-Status}' "$package")" = installed
        installed=$(dpkg-query -W -f='${Version}' "$package")
    else
        installed=$(rpm -q --qf '%{VERSION}-%{RELEASE}\n' -- "$package")
    fi
    if test "${package%:amd64}" = docker.io; then
        systemctl is-active --quiet docker
    fi
    case "$requested" in
        *=*) printf '%s\n' "$installed" | grep -Fx -- "${requested#*=}" >/dev/null ;;
    esac
done
systemctl is-active --quiet qemu-guest-agent
cat /etc/machine-id
ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub | awk '{print $2}'
