#!/bin/sh
set -eu
if command -v cloud-init >/dev/null 2>&1; then
    if cloud-init status --help >/dev/null 2>&1; then
        rc=0
        sudo cloud-init status --wait || rc=$?
        if test "$rc" -ne 0 && test "$rc" -ne 2; then
            exit "$rc"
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
fi
if command -v dnf >/dev/null 2>&1; then
    pkg_mgr=dnf
elif command -v yum >/dev/null 2>&1; then
    pkg_mgr=yum
else
    echo "Neither dnf nor yum is available" >&2
    exit 1
fi
command -v rpm >/dev/null 2>&1
. /etc/os-release
case " ${ID:-} ${ID_LIKE:-} " in
    *" rhel "*|*" fedora "*|*" centos "*) ;;
    *)
        echo "Expected a DNF/YUM/RHEL-family guest, got ${ID:-unknown}" >&2
        exit 1
        ;;
esac
expected_arch=x86_64
test "$IMAGE_FACTORY_ARCHITECTURE" != arm64 || expected_arch=aarch64
test "$(rpm --eval '%{_arch}')" = "$expected_arch"

rewrite_centos_eol_repos() {
    case "${ID:-}:${VERSION_ID:-}" in
        centos:7|centos:7.*|centos:8|centos:8.*) ;;
        *) return 0 ;;
    esac
    for repo_file in /etc/yum.repos.d/CentOS-*.repo; do
        if test -f "$repo_file" && grep -qs '^[[:space:]]*mirrorlist=.*mirrorlist\.centos\.org' "$repo_file"; then
            sudo sed -i \
                -e '/^[[:space:]]*mirrorlist=.*mirrorlist\.centos\.org/s/^/#/' \
                -e 's|^[[:space:]]*#[[:space:]]*baseurl=http://mirror\.centos\.org/|baseurl=https://vault.centos.org/|' \
                -e 's|^[[:space:]]*#[[:space:]]*baseurl=https://mirror\.centos\.org/|baseurl=https://vault.centos.org/|' \
                -e 's|^[[:space:]]*baseurl=http://mirror\.centos\.org/|baseurl=https://vault.centos.org/|' \
                -e 's|^[[:space:]]*baseurl=https://mirror\.centos\.org/|baseurl=https://vault.centos.org/|' \
                "$repo_file"
        fi
    done
}

rpm_makecache() {
    if test "$pkg_mgr" = dnf; then
        sudo dnf -q --setopt='*.skip_if_unavailable=False' --setopt='*.retries=2' makecache
    else
        sudo yum -q --setopt=skip_if_unavailable=0 --setopt=retries=2 makecache fast
    fi
}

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
        if test "$pkg_mgr" = dnf; then
            erase=--allowerasing
        fi
        ;;
    online)
        rewrite_centos_eol_repos
        if ! rpm_makecache; then
            echo "$pkg_mgr repositories are unreachable and package mode is online" >&2
            exit 1
        fi
        ;;
    auto)
        use_local=1
        rewrite_centos_eol_repos
        # Without a repository, install only the local packages supplied to the build.
        if test -f "$1" && ! rpm_makecache; then
            if test -e "$inputs/update"; then
                echo "$pkg_mgr repositories are unreachable and this build needs them" >&2
                exit 1
            fi
            echo "$pkg_mgr repositories are unreachable; installing from local packages only" >&2
            disable=--disablerepo=*
            # Full packages replace their minimal variants, such as curl-minimal.
            if test "$pkg_mgr" = dnf; then
                erase=--allowerasing
            fi
        fi
        ;;
    *)
        echo "Unknown package mode: $mode" >&2
        exit 1
        ;;
esac
if test -e "$inputs/update"; then
    sudo "$pkg_mgr" -y upgrade
fi

set --
while IFS= read -r package; do
    test -n "$package" || continue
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
if test "$#" -gt 0; then
    sudo "$pkg_mgr" ${disable:+"$disable"} -y install $erase "$@"
fi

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
    test -n "$package" || continue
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
