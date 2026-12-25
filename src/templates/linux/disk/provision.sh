#!/bin/sh
set -eu
sudo cloud-init status --wait
. /etc/os-release
test "$ID" = "$IMAGE_FACTORY_DISTRO"
if test "$ID" = debian && test "$IMAGE_FACTORY_RELEASE" = 14 && test -z "${VERSION_ID:-}"; then
    test "${VERSION_CODENAME:-}" = forky
else
    test "${VERSION_ID:-}" = "$IMAGE_FACTORY_RELEASE"
fi
test "$(dpkg --print-architecture)" = "$IMAGE_FACTORY_ARCHITECTURE"
inputs=/tmp/image-factory-inputs
apt_install() {
    sudo env DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=180 "$@"
}
# APT's sandbox user needs to read the local packages.
chmod 755 "$inputs"
for deb in "$inputs"/*.deb; do
    if test -f "$deb"; then
        chmod 644 "$deb"
    fi
done

# On demand, the local packages form a repository and APT picks what the build names.
local_list=/etc/apt/sources.list.d/image-factory-local.list
if test -e "$inputs/on-demand"; then
    repo=$inputs/repo
    mkdir -m 755 "$repo"
    for deb in "$inputs"/*.deb; do
        mv "$deb" "$repo/"
    done
    for deb in "$repo"/*.deb; do
        dpkg-deb -f "$deb"
        printf 'Filename: ./%s\nSize: %s\nSHA256: %s\n\n' \
            "${deb##*/}" "$(wc -c < "$deb" | tr -d ' ')" "$(sha256sum "$deb" | cut -d' ' -f1)"
    done > "$repo/Packages"
    chmod 644 "$repo/Packages"
    echo "deb [trusted=yes] file:$repo ./" | sudo tee "$local_list" > /dev/null
fi

download=
sources=
if ! sudo apt-get -o APT::Update::Error-Mode=any -o Acquire::Retries=2 update; then
    # Without a repository, only the local packages supplied to the build can be installed.
    set -- "$inputs"/*.deb "$inputs"/repo/*.deb
    if ! { test -f "$1" || test -f "$2"; } || test -e "$inputs/update"; then
        echo "APT repositories are unreachable and this build needs them" >&2
        exit 1
    fi
    echo "APT repositories are unreachable; installing from local packages only" >&2
    if test -e "$inputs/on-demand"; then
        sources="-o Dir::Etc::sourcelist=$local_list -o Dir::Etc::sourceparts=-"
        apt_install $sources update
    else
        download=--no-download
    fi
fi
if test -e "$inputs/update"; then
    apt_install -y upgrade
fi

set --
while IFS= read -r package; do
    set -- "$@" "$package"
done < "$inputs/packages"
if ! test -e "$inputs/on-demand"; then
    for deb in "$inputs"/*.deb; do
        if test -f "$deb"; then
            set -- "$@" "$deb"
        fi
    done
fi
apt_install $sources -y install $download --no-install-recommends "$@"
sudo rm -f "$local_list"

for requested do
    case "$requested" in
        /*.deb)
            name=$(dpkg-deb -f "$requested" Package)
            version=$(dpkg-deb -f "$requested" Version)
            ;;
        *=*) name=${requested%%=*}; version=${requested#*=} ;;
        *) name=$requested; version= ;;
    esac
    test "$(dpkg-query -W -f='${db:Status-Status}' "$name")" = installed
    installed=$(dpkg-query -W -f='${Version}' "$name")
    test -z "$version" || test "$installed" = "$version"
    printf 'IMAGE_FACTORY_PACKAGE %s %s\n' "$name" "$installed"
done

rm -rf -- "$inputs"
sudo install -m 0700 /tmp/image-factory-finalize /run/image-factory-finalize
rm /tmp/image-factory-finalize
