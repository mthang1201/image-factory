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
download=
if ! sudo apt-get -o APT::Update::Error-Mode=any -o Acquire::Retries=2 update; then
    # Without a repository, only the local packages supplied to the build can be installed.
    set -- "$inputs"/*.deb
    if ! test -f "$1" || test -e "$inputs/update"; then
        echo "APT repositories are unreachable and this build needs them" >&2
        exit 1
    fi
    echo "APT repositories are unreachable; installing from local packages only" >&2
    download=--no-download
fi
if test -e "$inputs/update"; then
    apt_install -y upgrade
fi

set --
while IFS= read -r package; do
    set -- "$@" "$package"
done < "$inputs/packages"
for deb in "$inputs"/*.deb; do
    if test -f "$deb"; then
        chmod 644 "$deb"
        set -- "$@" "$deb"
    fi
done
# APT's sandbox user needs to traverse the directory to read the local packages.
chmod 755 "$inputs"
apt_install -y install $download --no-install-recommends "$@"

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
