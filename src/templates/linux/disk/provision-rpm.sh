#!/bin/sh
set -eu
if command -v cloud-init >/dev/null 2>&1; then
    sudo cloud-init status --wait
fi
. /etc/os-release
test "$ID" = "$IMAGE_FACTORY_DISTRO"
test "${VERSION_ID%%.*}" = "$IMAGE_FACTORY_RELEASE"
expected_arch=x86_64
test "$IMAGE_FACTORY_ARCHITECTURE" != arm64 || expected_arch=aarch64
test "$(rpm --eval '%{_arch}')" = "$expected_arch"

inputs=/tmp/image-factory-inputs
disable=
erase=
set -- "$inputs"/*.rpm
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
for rpm_file in "$inputs"/*.rpm; do
    if test -f "$rpm_file"; then
        set -- "$@" "$rpm_file"
    fi
done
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
