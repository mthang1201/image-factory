#!/bin/sh
# Executed over fresh SSH access inside a disposable clone.
set -eu
if cloud-init status --help >/dev/null 2>&1; then
    rc=0
    cloud-init status --wait >&2 || rc=$?
    if test "$rc" -ne 0; then
        echo "cloud-init status --wait exited with code $rc" >&2
        echo "--- cloud-init status --long ---" >&2
        cloud-init status --long >&2 || true
        if test -r /run/cloud-init/result.json; then
            echo "--- /run/cloud-init/result.json ---" >&2
            cat /run/cloud-init/result.json >&2 || true
            echo "" >&2
        fi
        if test -r /var/log/cloud-init.log; then
            echo "--- /var/log/cloud-init.log (recent ERROR/WARN/Traceback) ---" >&2
            grep -E 'ERROR|WARN|Traceback' /var/log/cloud-init.log 2>/dev/null | tail -n 40 >&2 || true
        fi
        if test "$rc" -ne 2; then
            exit "$rc"
        fi
    fi
elif test -d /run/systemd/system && systemctl list-unit-files cloud-final.service >/dev/null 2>&1; then
    deadline=$(($(date +%s) + 180))
    while test "$(date +%s)" -lt "$deadline"; do
        state=$(systemctl show -p ActiveState cloud-final.service 2>/dev/null | cut -d= -f2)
        case "$state" in
            activating|reloading) sleep 1 ;;
            *) break ;;
        esac
    done
fi
if command -v cloud-id >/dev/null 2>&1; then
    test "$(cloud-id)" = nocloud
else
    grep -qi nocloud /var/lib/cloud/instance/datasource
fi
if cloud-init query --help >/dev/null 2>&1; then
    test "$(cloud-init query instance_id)" = "$1"
else
    test "$(cat /var/lib/cloud/data/instance-id)" = "$1"
fi
if getent passwd factory-build >/dev/null || test -e /home/factory-build; then
    echo "Build account or home survived generalization" >&2
    exit 1
fi
if grep -qs factory-build /etc/sudoers.d/90-cloud-init-users ||
    test -n "$(find /var/lib/cloud/instances -maxdepth 1 -name 'iid-build-*' -print -quit)"; then
    echo "Build sudo rule or cloud-init instance survived generalization" >&2
    exit 1
fi
family=$4
. /etc/os-release
case "$family" in
    apt)
        command -v dpkg-query >/dev/null 2>&1
        case " ${ID:-} ${ID_LIKE:-} " in
            *" debian "*|*" ubuntu "*) ;;
            *) echo "Expected an APT/Debian-family guest, got ${ID:-unknown}" >&2; exit 1 ;;
        esac
        ;;
    dnf)
        command -v rpm >/dev/null 2>&1
        case " ${ID:-} ${ID_LIKE:-} " in
            *" rhel "*|*" fedora "*|*" centos "*) ;;
            *) echo "Expected a DNF/RHEL-family guest, got ${ID:-unknown}" >&2; exit 1 ;;
        esac
        ;;
    *)
        echo "Unknown guest package family: $family" >&2
        exit 1
        ;;
esac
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
shift 4
for requested in cloud-init qemu-guest-agent "$@"; do
    package=${requested%%=*}
    if test "$family" = apt; then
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
