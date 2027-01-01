#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-2.0-or-later
set -Eeuo pipefail

if [[ $# != 2 || $(uname -m) != aarch64 ]]; then
    echo 'Usage on an ARM64 Linux builder: bash scripts/build-image.sh packages.json OUTPUT_DIR' >&2
    exit 2
fi

repo=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
manifest=$(realpath -- "$1")
mkdir -p -- "$2"
output=$(realpath -- "$2")
build=$(mktemp -d -- "$output/.build.XXXXXXXX")
image="$build/rpt-advanced-pi-arm64.img"
target="$build/root"
loop=''
dex_container=''
cleanup() {
    if [[ -n "$dex_container" ]]; then
        docker rm -f "$dex_container" >/dev/null
    fi
    if mountpoint -q "$target"; then
        sudo umount --recursive "$target"
    fi
    if [[ -n "$loop" ]]; then
        sudo losetup --detach "$loop"
    fi
    sudo rm -rf -- "$build"
}
trap cleanup EXIT

python3 "$repo/scripts/inputs.py" validate "$manifest"
python3 "$repo/scripts/inputs.py" packages "$manifest" "$build/packages"
python3 "$repo/scripts/inputs.py" upstream raspberry_pi_os "$build/base.img.xz"
python3 "$repo/scripts/inputs.py" upstream sa818 "$build/sa818"
python3 "$repo/scripts/inputs.py" upstream oauth2_proxy "$build/oauth2-proxy.tar.gz"
dex_image=$(python3 "$repo/scripts/inputs.py" value dex image)
docker pull --platform linux/arm64 "$dex_image"
dex_container=$(docker create --platform linux/arm64 --label rpt-advanced.image-build=true "$dex_image")
docker cp "$dex_container:/usr/local/bin/dex" "$build/dex"
docker cp "$dex_container:/srv/dex/web" "$build/dex-web"
oauth_version=$(python3 "$repo/scripts/inputs.py" value oauth2_proxy version)
tar -xOf "$build/oauth2-proxy.tar.gz" "oauth2-proxy-v${oauth_version}.linux-arm64/oauth2-proxy" >"$build/oauth2-proxy"

xz -dc "$build/base.img.xz" | dd of="$image" bs=4M conv=sparse status=none
truncate -s +2G "$image"
mkdir -- "$target"
loop=$(sudo losetup --find --show --partscan "$image")
sudo udevadm settle
sudo growpart "$loop" 2
sudo partx -u "$loop"
sudo udevadm settle
# The upstream filesystem can require a forced offline check before resizing.
fsck_status=0
sudo e2fsck -f -p "${loop}p2" || fsck_status=$?
(( fsck_status <= 1 ))
sudo resize2fs "${loop}p2"
sudo mount "${loop}p2" "$target"
sudo mount "${loop}p1" "$target/boot/firmware"

for filesystem in dev proc sys; do
    sudo mount --rbind "/$filesystem" "$target/$filesystem"
    sudo mount --make-rslave "$target/$filesystem"
done

# Use the build host's resolver only while installing the signed OS dependencies.
sudo mv -T "$target/etc/resolv.conf" "$target/etc/resolv.conf.rpt-image"
sudo cp -L /etc/resolv.conf "$target/etc/resolv.conf"
if [[ -e "$target/usr/sbin/policy-rc.d" ]]; then
    sudo mv -T "$target/usr/sbin/policy-rc.d" "$target/usr/sbin/policy-rc.d.rpt-image"
fi
printf '#!/bin/sh\nexit 101\n' | sudo tee "$target/usr/sbin/policy-rc.d" >/dev/null
sudo chmod 0755 "$target/usr/sbin/policy-rc.d"
sudo mkdir -p "$target/run/rpt-image-packages"
sudo cp -- "$build/packages/"*.deb "$target/run/rpt-image-packages/"

in_image() {
    sudo chroot "$target" env DEBIAN_FRONTEND=noninteractive SYSTEMD_OFFLINE=1 "$@"
}

[[ $(in_image dpkg --print-architecture) == arm64 ]]
grep -q '^VERSION_CODENAME=trixie$' "$target/etc/os-release"
in_image apt-get update
in_image sh -eu <<'SH'
    apt-get install -y --no-install-recommends \
        /run/rpt-image-packages/*.deb \
        nginx nftables openssh-server avahi-daemon network-manager openssl sudo \
        nfs-common cifs-utils fuse3 rclone \
        python3-serial ca-certificates curl man-db
    for login in rpt-console-proxy rpt-advanced-dex rpt-advanced-oauth; do
        if ! getent passwd "$login" >/dev/null; then
            useradd --system --user-group --no-create-home --shell /usr/sbin/nologin "$login"
        fi
    done
SH

# The unprivileged checkout owner must never own /, /etc or boot services.
sudo bash "$repo/scripts/overlay-ownership.sh" install "$target"
sudo install -o root -g root -m 0644 "$repo/inputs/watchdog.json" \
    "$target/etc/rpt-advanced-watchdog/watchdog.json"
sudo install -D -o root -g root -m 0644 "$repo/inputs/watchdog-image-order.conf" \
    "$target/etc/systemd/system/rpt-advanced-watchdog.service.d/image-order.conf"
sudo install -m 0755 "$build/sa818" "$target/usr/local/bin/sa818"
sudo install -m 0755 "$build/dex" "$target/usr/local/bin/dex"
sudo install -m 0755 "$build/oauth2-proxy" "$target/usr/local/bin/oauth2-proxy"
sudo install -d -m 0755 "$target/usr/local/share/rpt-advanced-dex"
sudo cp -a "$build/dex-web" "$target/usr/local/share/rpt-advanced-dex/web"
sudo chown -R root:root "$target/usr/local/share/rpt-advanced-dex"
sudo chmod -R a+rX "$target/usr/local/share/rpt-advanced-dex"
in_image sa818 --help >/dev/null
in_image /usr/local/bin/dex version >/dev/null
in_image /usr/local/bin/oauth2-proxy --version >/dev/null
sudo sed -i 's/^user www-data;$/user rpt-console-proxy;/' "$target/etc/nginx/nginx.conf"
sudo grep -x 'user rpt-console-proxy;' "$target/etc/nginx/nginx.conf" >/dev/null
sudo ln -sf /usr/share/rpt-advanced/nginx/controller-http.conf "$target/etc/nginx/conf.d/rpt-advanced-http.conf"
sudo ln -sf /usr/share/rpt-advanced-management/nginx/http.conf "$target/etc/nginx/conf.d/rpt-advanced-management-http.conf"
in_image test -f /usr/libexec/rpt-advanced-watchdog/pki.py
in_image test -x /usr/bin/rpt-advanced-management
in_image test -x /usr/bin/rpt-advanced-api
in_image test -x /usr/bin/rpt-advanced-store
[[ $(in_image dpkg-query -S /usr/bin/rpt-advanced-store) == 'rpt-advanced-management: /usr/bin/rpt-advanced-store' ]]
sudo rm -f -- "$target/etc/nginx/sites-enabled/default"
sudo rm -f -- "$target/etc/ssh/sshd_not_to_be_run"
# The API package leaves activation to the appliance once provisioning is ordered.
[[ $(sudo systemctl --root="$target" is-enabled rpt-advanced-api.service) == disabled ]]
sudo systemctl --root="$target" enable \
    ssh.service avahi-daemon.service nftables.service \
    rpt-advanced-image-provision.service rpt-advanced-image-activate.service \
    rpt-advanced.service rpt-advanced-api.service rpt-advanced-accounts.service nginx.service \
    rpt-advanced-dex.service rpt-advanced-oauth.service rpt-advanced-watchdog.timer \
    rpt-advanced-watchdog-renew.timer rpt-advanced-image-apt.timer \
    rpt-advanced-management.service rpt-advanced-management-job.socket \
    rpt-advanced-management-tick.timer rpt-advanced-management-destination.service \
    rpt-advanced-management-finish.service

sudo install -d -m 0755 "$target/usr/local/share/doc/rpt-advanced-image"
sudo install -m 0644 "$repo/COPYING" "$target/usr/local/share/doc/rpt-advanced-image/COPYING"
sudo install -m 0644 "$repo/notices/"*.txt "$target/usr/local/share/doc/rpt-advanced-image/"
sudo install -m 0644 "$manifest" "$target/usr/local/share/doc/rpt-advanced-image/packages.json"
sudo install -m 0644 "$repo/inputs/upstream.json" "$target/usr/local/share/doc/rpt-advanced-image/upstream.json"
in_image dpkg-query -W -f="\${binary:Package}\t\${Version}\t\${source:Package}\t\${source:Version}\n" >"$build/debian-package-inventory.tsv"
python3 - "$manifest" "$build/debian-package-inventory.tsv" <<'PY'
import json
import sys
from pathlib import Path

manifest = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
installed = {}
for row in Path(sys.argv[2]).read_text(encoding="utf-8").splitlines():
    name, version, *_ = row.split("\t")
    installed[name.partition(":")[0]] = version
for package in manifest["packages"]:
    name = package["package"]
    if installed.get(name) != package["version"]:
        raise SystemExit(f"The image did not install the pinned version of {name}")
PY
sudo install -m 0644 "$build/debian-package-inventory.tsv" "$target/usr/local/share/doc/rpt-advanced-image/debian-package-inventory.tsv"
in_image apt-get clean
sudo rm -rf -- "$target/run/rpt-image-packages"
sudo find "$target/var/lib/apt/lists" -mindepth 1 -maxdepth 1 -type f -delete
sudo mv -Tf "$target/etc/resolv.conf.rpt-image" "$target/etc/resolv.conf"
if [[ -e "$target/usr/sbin/policy-rc.d.rpt-image" ]]; then
    sudo mv -Tf "$target/usr/sbin/policy-rc.d.rpt-image" "$target/usr/sbin/policy-rc.d"
else
    sudo rm -f -- "$target/usr/sbin/policy-rc.d"
fi

# Raspberry Pi OS ships a locked placeholder for Imager to rename. Never
# allow a usable default login or an authorized key in the distributed image.
first_user=$(in_image getent passwd 1000 || true)
if [[ -n "$first_user" ]]; then
    identity=$(cut -d: -f1,3,6,7 <<<"$first_user")
    if [[ "$identity" != 'pi:1000:/home/pi:/usr/sbin/nologin' ||
          $(in_image passwd -S pi | cut -d' ' -f2) != L ]] ||
       sudo test -s "$target/home/pi/.ssh/authorized_keys" ||
       sudo test -s "$target/home/pi/.ssh/authorized_keys2"; then
        echo 'Image contains an unexpected or usable UID 1000 account' >&2
        exit 1
    fi
fi
for generated in rpt_advanced.service.json accounts.env image-credentials appliance-ca.pem image-provisioned image-identity.json recovered-store external-api api-client-pins.json; do
    if sudo test -e "$target/etc/rpt_advanced/$generated"; then
        printf 'Image unexpectedly contains generated appliance material: %s\n' "$generated" >&2
        exit 1
    fi
done
sudo test ! -e "$target/etc/rpt-advanced-management/enabled"
sudo install -d -m 0700 "$target/etc/rpt-advanced-management"
sudo install -m 0600 /dev/null "$target/etc/rpt-advanced-management/first-boot"
sudo rm -f -- "$target/etc/ssh/"ssh_host_* "$target/var/lib/systemd/random-seed"
sudo truncate -s 0 "$target/etc/machine-id"
sudo bash "$repo/scripts/overlay-ownership.sh" verify "$target"
sudo sync
sudo umount --recursive "$target"
sudo losetup --detach "$loop"
loop=''
mv -T -- "$image" "$output/rpt-advanced-pi-arm64.img"
install -m 0644 "$build/debian-package-inventory.tsv" "$output/debian-package-inventory.tsv"
install -m 0644 "$manifest" "$output/packages.json"
