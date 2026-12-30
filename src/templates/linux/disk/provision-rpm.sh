#!/bin/sh
set -eu
if command -v cloud-init >/dev/null 2>&1; then
    sudo cloud-init status --wait
fi
command -v dnf >/dev/null 2>&1
command -v rpm >/dev/null 2>&1
. /etc/os-release
case " ${ID:-} ${ID_LIKE:-} " in
    *" rhel "*|*" fedora "*|*" centos "*) ;;
    *)
        echo "Expected a DNF/RHEL-family guest, got ${ID:-unknown}" >&2
        exit 1
        ;;
esac
expected_arch=x86_64
test "$IMAGE_FACTORY_ARCHITECTURE" != arm64 || expected_arch=aarch64
test "$(rpm --eval '%{_arch}')" = "$expected_arch"

inputs=/tmp/image-factory-inputs
mode=auto
if test -f "$inputs/package-mode"; then
    mode=$(cat "$inputs/package-mode")
fi
disable=
erase=
use_local=0
set -- "$inputs"/*.rpm
case "$mode" in
    offline)
        if ! test -f "$1" || test -e "$inputs/update"; then
            echo "Offline package mode requires local RPM packages and cannot update the OS" >&2
            exit 1
        fi
        use_local=1
        echo "Package mode is offline; installing from local packages only" >&2
        disable=--disablerepo=*
        # Full packages replace their minimal variants, such as curl-minimal.
        erase=--allowerasing
        ;;
    online)
        if ! sudo dnf -q --setopt='*.skip_if_unavailable=False' --setopt='*.retries=2' makecache; then
            echo "DNF repositories are unreachable and package mode is online" >&2
            exit 1
        fi
        ;;
    auto)
        use_local=1
        # Without a repository, install only the local packages supplied to the build.
        if test -f "$1" && ! sudo dnf -q --setopt='*.skip_if_unavailable=False' --setopt='*.retries=2' makecache; then
            if test -e "$inputs/update"; then
                echo "DNF repositories are unreachable and this build needs them" >&2
                exit 1
            fi
            echo "DNF repositories are unreachable; installing from local packages only" >&2
            disable=--disablerepo=*
            # Full packages replace their minimal variants, such as curl-minimal.
            erase=--allowerasing
        fi
        ;;
    *)
        echo "Unknown package mode: $mode" >&2
        exit 1
        ;;
esac
if test -e "$inputs/update"; then
    sudo dnf -y upgrade
fi

set --
while IFS= read -r package; do
    case "$package" in
        *=*) set -- "$@" "${package%%=*}-${package#*=}" ;;
        *) set -- "$@" "$package" ;;
    esac
done < "$inputs/packages"
if test "$use_local" = 1; then
    for rpm_file in "$inputs"/*.rpm; do
        if test -f "$rpm_file"; then
            set -- "$@" "$rpm_file"
        fi
    done
fi
sudo dnf ${disable:+"$disable"} -y install $erase "$@"

record_package() {
    name=$1
    version=$2
    versions=$(rpm -q --qf '%{VERSION}-%{RELEASE}\n' -- "$name")
    if test -n "$version"; then
        printf '%s\n' "$versions" | grep -Fx -- "$version" >/dev/null
    else
        version=$(printf '%s\n' "$versions" | sort -V | tail -n 1)
    fi
    printf 'IMAGE_FACTORY_PACKAGE %s %s\n' "$name" "$version"
}

while IFS= read -r package; do
    case "$package" in
        *=*) record_package "${package%%=*}" "${package#*=}" ;;
        *) record_package "$package" '' ;;
    esac
done < "$inputs/packages"
for rpm_file in "$inputs"/*.rpm; do
    if test -f "$rpm_file"; then
        name=$(rpm -qp --qf '%{NAME}' "$rpm_file")
        version=$(rpm -qp --qf '%{VERSION}-%{RELEASE}' "$rpm_file")
        record_package "$name" "$version"
    fi
done

rm -rf -- "$inputs"
sudo install -m 0700 /tmp/image-factory-finalize /run/image-factory-finalize
rm /tmp/image-factory-finalize
