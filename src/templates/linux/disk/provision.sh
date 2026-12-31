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
command -v apt-get >/dev/null 2>&1
command -v dpkg-query >/dev/null 2>&1
. /etc/os-release
case " ${ID:-} ${ID_LIKE:-} " in
    *" debian "*|*" ubuntu "*) ;;
    *)
        echo "Expected an APT/Debian-family guest, got ${ID:-unknown}" >&2
        exit 1
        ;;
esac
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

mode=auto
if test -f "$inputs/package-mode"; then
    mode=$(cat "$inputs/package-mode")
fi
download=
sources=
use_local=0
case "$mode" in
    offline)
        set -- "$inputs"/*.deb "$inputs"/repo/*.deb
        if ! { test -f "$1" || test -f "$2"; } || test -e "$inputs/update"; then
            echo "Offline package mode requires local packages and cannot update the OS" >&2
            exit 1
        fi
        use_local=1
        echo "Package mode is offline; installing from local packages only" >&2
        if test -e "$inputs/on-demand"; then
            sources="-o Dir::Etc::sourcelist=$local_list -o Dir::Etc::sourceparts=-"
            apt_install $sources update
        else
            download=--no-download
        fi
        ;;
    online)
        if ! sudo apt-get -o APT::Update::Error-Mode=any -o Acquire::Retries=2 update; then
            echo "APT repositories are unreachable and package mode is online" >&2
            exit 1
        fi
        ;;
    auto)
        use_local=1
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
        ;;
    *)
        echo "Unknown package mode: $mode" >&2
        exit 1
        ;;
esac
if test -e "$inputs/update"; then
    apt_install -y upgrade
fi

set --
while IFS= read -r package; do
    set -- "$@" "$package"
done < "$inputs/packages"
if test "$use_local" = 1 && ! test -e "$inputs/on-demand"; then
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
