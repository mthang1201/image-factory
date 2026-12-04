#!/bin/sh
set -eu
sudo cloud-init status --wait
. /etc/os-release
test "$ID" = ubuntu && test "$VERSION_ID" = 24.04 || exit 1
test "$(dpkg --print-architecture)" = amd64
inputs=/tmp/image-factory-inputs
apt_install() {
    sudo env DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=180 "$@"
}
sudo apt-get -o APT::Update::Error-Mode=any -o Acquire::Retries=2 update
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
apt_install -y install --no-install-recommends "$@"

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
