#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-2.0-or-later
set -Eeuo pipefail

stage='prepare disposable guest'
smoke_error() {
    printf 'Smoke test failed during %s (line %s, exit %s).\n' "$stage" "$2" "$1" >&2
}
trap 'smoke_error "$?" "$LINENO"' ERR

if [[ $# != 2 || $(uname -m) != aarch64 ]]; then
    echo 'Usage on an ARM64 Linux builder: bash scripts/smoke-image.sh IMAGE LOG_DIR' >&2
    exit 2
fi

repo=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
image=$(realpath -- "$1")
mkdir -p -- "$2"
logs=$(realpath -- "$2")
work=$(mktemp -d -- "$logs/.smoke.XXXXXXXX")
root="$work/root"
loop=''
emulator=''
cleanup() {
    if [[ -n "$emulator" ]]; then
        kill "$emulator" 2>/dev/null || true
        wait "$emulator" 2>/dev/null || true
    fi
    if mountpoint -q "$root"; then
        sudo umount --recursive "$root"
    fi
    if [[ -n "$loop" ]]; then
        sudo losetup --detach "$loop"
    fi
    sudo rm -rf -- "$work"
}
trap cleanup EXIT
umask 077

# The publishable disk is kept untouched. The VM copy has a generic AArch64
# boot kernel and ephemeral login, while all appliance payloads are unchanged.
cp --reflink=auto --sparse=always "$image" "$work/smoke.img"
mkdir "$root"
loop=$(sudo losetup --find --show --partscan "$work/smoke.img")
sudo udevadm settle
sudo mount "${loop}p2" "$root"
sudo mount "${loop}p1" "$root/boot/firmware"
# Check every overlay path, including the filesystem root, before first boot.
(
    cd "$repo/overlay"
    find . -print0 | while IFS= read -r -d '' entry; do
        if [[ $(sudo stat -c '%u:%g' -- "$root/$entry") != 0:0 ]]; then
            echo "Unexpected image ownership: $entry" >&2
            exit 1
        fi
    done
)

for filesystem in dev proc sys; do
    sudo mount --rbind "/$filesystem" "$root/$filesystem"
    sudo mount --make-rslave "$root/$filesystem"
done
sudo mv "$root/etc/resolv.conf" "$root/etc/resolv.conf.saved"
sudo cp -L /etc/resolv.conf "$root/etc/resolv.conf"
printf '#!/bin/sh\nexit 101\n' | sudo tee "$root/usr/sbin/policy-rc.d" >/dev/null
sudo chmod 0755 "$root/usr/sbin/policy-rc.d"
in_vm() {
    sudo chroot "$root" env DEBIAN_FRONTEND=noninteractive SYSTEMD_OFFLINE=1 "$@"
}
stage='verify signed APT source and project package upgrade resolution'
in_vm apt-get -o APT::Update::Error-Mode=any update >"$logs/smoke-apt.log" 2>&1
manifest="$root/usr/local/share/doc/rpt-advanced-image/packages.json"
python3 -B "$repo/scripts/inputs.py" package-names "$manifest" >"$work/project-package-names"
mapfile -t archive_packages <"$work/project-package-names"
in_vm apt-cache madison "${archive_packages[@]}" >"$work/project-apt-versions"
cat "$work/project-apt-versions" >>"$logs/smoke-apt.log"
python3 -B "$repo/scripts/inputs.py" verify-apt "$manifest" "$work/project-apt-versions"
sudo install -m 0644 "$repo/scripts/inputs.py" "$root/run/rpt-verify.py"
in_vm python3 -I /run/rpt-verify.py verify-signed /usr/local/share/doc/rpt-advanced-image/packages.json
in_vm env LC_ALL=C apt-get --simulate --no-remove install "${archive_packages[@]}" 2>>"$logs/smoke-apt.log" |
    tee "$work/upgrade-plan" >>"$logs/smoke-apt.log"
python3 -B "$repo/scripts/inputs.py" verify-plan "$manifest" "$work/upgrade-plan"
in_vm env LC_ALL=C apt-get --simulate -o DPkg::Lock::Timeout=60 -o Dpkg::Options::=--force-confold --with-new-pkgs -y upgrade \
    2>>"$logs/smoke-apt.log" | tee "$work/first-boot-plan" >>"$logs/smoke-apt.log"
python3 -B "$repo/scripts/inputs.py" verify-plan "$manifest" "$work/first-boot-plan"

stage='install generic kernel into disposable guest'
in_vm apt-get install -y --no-install-recommends linux-image-arm64 >"$logs/smoke-kernel.log" 2>&1
kernel=$(sudo find "$root/boot" -maxdepth 1 -type f -name 'vmlinuz-*-arm64' -print | sort -V | tail -1)
[[ -n "$kernel" ]]
initrd=${kernel/vmlinuz-/initrd.img-}
# The Pi's initramfs defaults target its physical storage, not QEMU's disk.
printf '%s\n' virtio_pci virtio_blk virtio_net | sudo tee -a "$root/etc/initramfs-tools/modules" >/dev/null
in_vm update-initramfs -u -k "${kernel##*/vmlinuz-}" >>"$logs/smoke-kernel.log" 2>&1
in_vm lsinitramfs "/boot/${initrd##*/}" >"$logs/smoke-initramfs.log"
grep -Eq '/virtio_blk\.ko(\.(xz|zst|gz))?$' "$logs/smoke-initramfs.log"
test -f "$initrd"
sudo install -o "$(id -u)" -g "$(id -g)" -m 0600 "$kernel" "$work/vmlinuz"
sudo install -o "$(id -u)" -g "$(id -g)" -m 0600 "$initrd" "$work/initrd.img"

stage='prepare the disposable first-boot APT fixture'
# Keep the release package versions pinned while testing the first-boot unit.
sudo systemctl --root="$root" is-enabled rpt-advanced-image-apt.timer | tee "$logs/smoke-first-boot-apt.log"
apt_state=/var/lib/rpt-advanced-image-apt
sudo test ! -e "$root$apt_state/complete"
sudo install -d -m 0755 "$root$apt_state"
sudo touch "$root$apt_state/fail-update"
sudo install -D -m 0755 "$repo/scripts/first-boot-apt-stub.sh" \
    "$root/usr/local/libexec/rpt-advanced-image/smoke-bin/apt-get"
sudo install -d -m 0755 "$root/etc/systemd/system/rpt-advanced-image-apt.service.d"
sudo tee "$root/etc/systemd/system/rpt-advanced-image-apt.service.d/smoke.conf" >/dev/null <<'UNIT'
[Service]
Environment=PATH=/usr/local/libexec/rpt-advanced-image/smoke-bin:/usr/sbin:/usr/bin:/sbin:/bin
RestartSec=1s
UNIT

ssh-keygen -q -t ed25519 -N '' -f "$work/operator"
openssl rand -hex 24 >"$work/password"
password_hash=$(openssl passwd -6 -stdin <"$work/password")
if in_vm getent passwd pi >/dev/null; then
    # Give the disposable card a userconf and let Raspberry Pi OS consume it.
    printf 'rpt-smoke:%s\n' "$password_hash" | sudo tee "$root/boot/firmware/userconf.txt" >/dev/null
    sudo systemctl --root="$root" enable userconfig.service
    in_vm install -o pi -g pi -d -m 0700 /home/pi/.ssh
    sudo install -o 1000 -g 1000 -m 0600 "$work/operator.pub" "$root/home/pi/.ssh/authorized_keys"
else
    in_vm useradd --uid 1000 --user-group --create-home --shell /bin/bash --groups sudo rpt-smoke
    printf 'rpt-smoke:%s\n' "$password_hash" | in_vm chpasswd --encrypted
    in_vm install -o rpt-smoke -g rpt-smoke -d -m 0700 /home/rpt-smoke/.ssh
    sudo install -o 1000 -g 1000 -m 0600 "$work/operator.pub" "$root/home/rpt-smoke/.ssh/authorized_keys"
fi
unset password_hash
# Install only into the disposable copy. Both probes import the same frame reader.
sudo install -d -m 0755 "$root/opt/rpt-image-smoke"
sudo install -m 0644 "$repo/scripts/smoke-login.py" "$repo/scripts/smoke-api-recovery.py" \
    "$repo/scripts/smoke_status.py" "$repo/scripts/inputs.py" "$root/opt/rpt-image-smoke/"
printf '%s\n' 'rpt-smoke ALL=(ALL) NOPASSWD: ALL' | sudo tee "$root/etc/sudoers.d/99-rpt-image-smoke" >/dev/null
sudo chmod 0440 "$root/etc/sudoers.d/99-rpt-image-smoke"
printf '%s\n' rpt-image-smoke | sudo tee "$root/etc/hostname" >/dev/null
printf '%s\n' '127.0.1.1 rpt-image-smoke' | sudo tee -a "$root/etc/hosts" >/dev/null
root_uuid=$(sudo blkid -s UUID -o value "${loop}p2")
sudo mv -Tf "$root/etc/resolv.conf.saved" "$root/etc/resolv.conf"
sudo rm -f -- "$root/usr/sbin/policy-rc.d"
sudo sync
sudo umount --recursive "$root"
sudo losetup --detach "$loop"
loop=''

qemu-system-aarch64 -machine virt -cpu cortex-a72 -accel tcg,thread=multi -m 2048 -smp 2 \
    -display none -monitor none -serial "file:$logs/smoke-serial.log" -no-reboot \
    -drive "file=$work/smoke.img,if=virtio,format=raw" \
    -kernel "$work/vmlinuz" -initrd "$work/initrd.img" \
    -append "root=UUID=$root_uuid console=ttyAMA0 rw rootwait" \
    -netdev 'user,id=net,hostfwd=tcp:127.0.0.1:10022-:22,hostfwd=tcp:127.0.0.1:10080-:80,hostfwd=tcp:127.0.0.1:10443-:443' \
    -device virtio-net-pci,netdev=net,romfile= >"$logs/smoke-qemu.log" 2>&1 &
emulator=$!

remote=(ssh -T -i "$work/operator" -p 10022 -o BatchMode=yes -o ConnectTimeout=3
        -o StrictHostKeyChecking=accept-new -o "UserKnownHostsFile=$work/known_hosts"
        rpt-smoke@127.0.0.1)

stage='wait for appliance activation over SSH'
for _ in {1..72}; do
    if ! kill -0 "$emulator" 2>/dev/null; then
        echo 'The direct-kernel QEMU guest exited before becoming ready.' >&2
        cat "$logs/smoke-qemu.log" >&2
        tail -60 "$logs/smoke-serial.log" >&2
        exit 1
    fi
    if "${remote[@]}" 'sudo test -f /var/lib/rpt-advanced/image-activated &&
        systemctl is-active --quiet rpt-advanced-management.service &&
        systemctl is-active --quiet rpt-advanced-api.service &&
        sudo mountpoint --quiet /mnt/rpt-advanced-backups &&
        systemctl is-active --quiet rpt-advanced-oauth.service' 2>/dev/null; then
        break
    fi
    sleep 5
done

stage='verify controller, services, timers, and firewall'
"${remote[@]}" 'sh -seu' >"$logs/smoke-services.log" <<'SH'
    if ! sudo test -f /var/lib/rpt-advanced/image-activated; then
        # Restrict public diagnostics to systemd result fields and known labels.
        for unit in rpt-advanced.service rpt-advanced-api.service \
            rpt-advanced-image-activate.service rpt-advanced-image-provision.service \
            rpt-advanced-media.service rpt-advanced-speech.service; do
            echo "Boot status for $unit" >&2
            systemctl show "$unit" -p ActiveState -p SubState -p Result -p NRestarts \
                -p ExecMainCode -p ExecMainStatus >&2 || :
        done
        for path in /run/rpt-advanced-control /run/rpt-advanced-control/api.sock \
            /run/rpt-advanced-media /run/rpt-advanced-speech /var/lib/rpt-advanced; do
            if sudo test -e "$path"; then
                sudo stat -c '%n %a %u:%g' "$path" >&2 || :
            else
                echo "Missing service path $path" >&2
            fi
        done
        sudo journalctl -b -u rpt-advanced.service -u rpt-advanced-image-activate.service \
            -u rpt-advanced-media.service -u rpt-advanced-speech.service \
            --no-pager -o cat 2>/dev/null | LC_ALL=C awk '
            /standalone product startup failed/ { seen["product startup"]++ }
            /standalone product shutdown failed/ { seen["product shutdown"]++ }
            /cannot load required provider/ { seen["load provider"]++ }
            /cannot initialize required provider/ { seen["initialize provider"]++ }
            /required provider .* (has (no|an incompatible|an incomplete))/ { seen["provider interface"]++ }
            /cannot open shared object file/ { seen["shared object"]++ }
            /ervice provisioning|configuration invalid|invalid configuration/ { seen["configuration"]++ }
            /Permission denied|permission denied/ { seen["permission denied"]++ }
            /No such file or directory/ { seen["missing path"]++ }
            /Connection refused/ { seen["connection refused"]++ }
            /[Tt]imed out|[Tt]imeout/ { seen["timeout"]++ }
            /[Pp]anicked at/ { seen["panic"]++ }
            /[Ss]peech/ { seen["speech"]++ }
            /[Mm]edia/ { seen["media"]++ }
            /[Cc]atalog/ { seen["catalog"]++ }
            /[Rr]ead-only file system/ { seen["read-only path"]++ }
            /^rpt-advanced: / { seen["controller diagnostic"]++ }
            END { for (kind in seen) print "Boot category", kind, seen[kind] }
        ' >&2 || :
    fi
    sudo test -f /var/lib/rpt-advanced/image-activated
    sudo test -f /etc/rpt-advanced-management/enabled
    sudo test -f /etc/rpt-advanced-management/station-probe
    sudo test -f /etc/rpt-advanced-management/station-recovery
    sudo test ! -e /etc/rpt_advanced/external-api
    sudo test -f /etc/rpt_advanced/api-client-pins.json
    sudo test -S /run/rpt-advanced-control/api.sock
    credentials() {
        pid=$(systemctl show -p MainPID --value "$1")
        test "$pid" -gt 1
        echo "/proc/$pid/root/run/credentials/$1"
    }
    station=$(credentials rpt-advanced.service)
    listener=$(credentials rpt-advanced-api.service)
    sudo test -f "$station/rpt-advanced.aead.image-key-1"
    for identity in client-ca operator-leaf proxy-leaf probe-leaf; do
        sudo test -f "$station/rpt-advanced.tls.$identity"
        sudo test -f "$listener/rpt-advanced.tls.$identity"
    done
    for identity in server-leaf issuer server-key; do
        sudo test ! -e "$station/rpt-advanced.tls.$identity"
        sudo test -f "$listener/rpt-advanced.tls.$identity"
    done
    sudo test -f "$listener/rpt-advanced.tls.api-profile"
    sudo test ! -e "$listener/rpt-advanced.aead.image-key-1"
    for service in "$station" "$listener"; do
        sudo test ! -e "$service/rpt-advanced.backup-key"
        sudo test ! -e "$service/rpt-advanced.cli.client-key"
    done
    sudo test ! -e /etc/rpt-advanced-management/first-boot
    for unit in ssh.service nginx.service nftables.service rpt-advanced.service rpt-advanced-api.service \
        rpt-advanced-accounts.service rpt-advanced-dex.service rpt-advanced-oauth.service \
        rpt-advanced-management.service rpt-advanced-management-job.socket \
        rpt-advanced-management-tick.timer rpt-advanced-watchdog-renew.timer; do
        systemctl is-active --quiet "$unit"
    done
    python3 -I /opt/rpt-image-smoke/inputs.py verify-gateway-sockets /usr/local/share/doc/rpt-advanced-image/packages.json
    sudo test -S /run/rpt-advanced-accounts/management.sock
    sudo mountpoint --quiet /mnt/rpt-advanced-backups
    sudo nft list chain inet rpt_advanced_image input
    sudo nft list chain inet rpt_advanced_oidc require_console_proxy
    dpkg-query -W rpt-advanced rpt-advanced-cli rpt-advanced-console rpt-advanced-watchdog rpt-advanced-management rpt-advanced-api librptadvcontrollerapi1 librptadvstatus1
    test -s /usr/share/doc/rpt-advanced-doc/index.html
    for entry in "8 rpt-advanced" "1 rpt-advanced-cli" "8 rpt-advanced-management" "8 rpt-advanced-store" "5 rpt_advanced.service.json"; do
        section=${entry%% *}
        page=${entry#* }
        file=$(LC_ALL=C man -w "$section" "$page")
        test "$(dpkg-query -S "$file")" = "rpt-advanced-doc: $file"
        rendered=$(LC_ALL=C MANPAGER=cat man "$section" "$page")
        test -n "$rendered"
    done
    systemctl is-enabled rpt-advanced-watchdog.timer
    systemctl is-active rpt-advanced-watchdog.timer
    systemctl is-enabled rpt-advanced-watchdog-renew.timer
    sudo python3 -I /usr/libexec/rpt-advanced-watchdog/watchdog.py --check-only
    sudo rpt-advanced-cli get rpt:health
SH

echo 'PASS: first-boot enrollment, controller service, local API health, and watchdog.'
stage='verify separate management and controller identities'
"${remote[@]}" 'sudo sh -seu' <<'SH'
cd /etc/rpt_advanced/image-credentials/active
request() {
    curl --silent --max-time 10 --noproxy '*' --output /dev/null --write-out '%{http_code}' \
        --cacert ../ca.pem --header 'Accept: application/hal+json' "$@"
}
probe() {
    request --cert probe-leaf-chain.pem --key probe-leaf.key --resolve localhost:8443:127.0.0.1 "$@"
}
test "$(probe https://localhost:8443/api/v1/health/)" = 200
test "$(probe https://localhost:8443/api/v1/)" = 403
test "$(probe -X PUT -H 'Content-Type: application/hal+json' https://localhost:8443/api/v1/health/)" = 403
management() {
    request --resolve management.rpt-advanced.invalid:8445:127.0.0.1 --header 'Host: localhost:8445' \
        https://management.rpt-advanced.invalid:8445/api/v1/management/ "$@"
}
# The authorized proxy still needs a valid browser principal. Other TLS
# identities must get no HTTP response from this listener.
for attempt in $(seq 1 10); do
    proxy_status=$(management --cert appliance-proxy-leaf-chain.pem --key appliance-proxy-leaf.key || :)
    case "$proxy_status" in
        000|503) sleep 1 ;;
        *) break ;;
    esac
done
test "$proxy_status" = 403
test "$(management)" = 000
for leaf in probe-leaf operator-leaf proxy-leaf; do
    test "$(management --cert "$leaf-chain.pem" --key "$leaf.key")" = 000
done
SH
stage='verify first-boot APT scheduling, retry, and completion'
"${remote[@]}" 'sudo sh -se' >>"$logs/smoke-first-boot-apt.log" 2>&1 <<'SH'
state=/var/lib/rpt-advanced-image-apt
unit=rpt-advanced-image-apt.service
for attempt in $(seq 1 45); do
    if test -f "$state/complete"; then break; fi
    sleep 1
done
journalctl -b -u "$unit" --no-pager
test -f "$state/complete"
systemctl restart "$unit"
diff - "$state/apt-calls" <<'CALLS'
-o APT::Update::Error-Mode=any update
-o APT::Update::Error-Mode=any update
-o DPkg::Lock::Timeout=60 -o Dpkg::Options::=--force-confold --with-new-pkgs -y upgrade
CALLS
SH

stage='read first-boot trust anchor'
"${remote[@]}" 'cat /etc/rpt_advanced/appliance-ca.pem' >"$work/appliance-ca.pem"
stage='fetch HTTPS console with first-boot trust anchor'
domain=rpt-image-smoke.local
curl --fail --silent --show-error --retry 5 --retry-connrefused --cacert "$work/appliance-ca.pem" \
    --connect-to "$domain:443:127.0.0.1:10443" "https://$domain/" >"$work/browser.html"
stage='compare served and packaged console HTML'
"${remote[@]}" 'cat /usr/share/rpt-advanced-console/www/index.html' >"$work/packaged.html"
cmp -- "$work/packaged.html" "$work/browser.html"
stage='locate console JavaScript asset'
bundle=$(sed -nE 's|.*src="(\.)?(/assets/[A-Za-z0-9._-]+\.js)".*|\2|p' "$work/browser.html" | sed -n '1p')
[[ "$bundle" =~ ^/assets/[A-Za-z0-9._-]+\.js$ ]]
stage='fetch and compare console JavaScript asset'
curl --fail --silent --show-error --cacert "$work/appliance-ca.pem" \
    --connect-to "$domain:443:127.0.0.1:10443" "https://$domain$bundle" >"$work/browser.js"
"${remote[@]}" "cat /usr/share/rpt-advanced-console/www$bundle" >"$work/packaged.js"
cmp -- "$work/packaged.js" "$work/browser.js"
sha256sum "$work/browser.js" | awk -v asset="$bundle" '{print $1, asset}' >"$logs/console-bundle.sha256"
stage='verify HTTP redirects to HTTPS'
curl --fail --silent --show-error --head --connect-to "$domain:80:127.0.0.1:10080" \
    "http://$domain/" | grep -qi "^location: https://$domain/"
stage='verify signed-out API rejects unauthenticated access'
api_status=$(curl --silent --show-error --output /dev/null --write-out '%{http_code}' \
    --cacert "$work/appliance-ca.pem" --connect-to "$domain:443:127.0.0.1:10443" \
    "https://$domain/api/v1/")
[[ "$api_status" == 401 ]]
api_status=$(curl --silent --show-error --output /dev/null --write-out '%{http_code}' \
    --cacert "$work/appliance-ca.pem" --connect-to "$domain:443:127.0.0.1:10443" \
    "https://$domain/api/v1/management/")
[[ "$api_status" == 401 ]]

stage='verify browser PAM login and authenticated API'
browser_sign_in() {
    "${remote[@]}" "install -m 0600 /dev/stdin /home/rpt-smoke/smoke-password" <"$work/password" || return
    "${remote[@]}" "python3 -EsB /opt/rpt-image-smoke/smoke-login.py $domain /home/rpt-smoke/smoke-password ${1:-check}"
}
browser_sign_in submit
stage='verify the admitted backup receipt across a management restart'
"${remote[@]}" 'sudo systemctl restart rpt-advanced-management.service'
browser_sign_in receipt
stage='recover a submitted station reload after the API loses its response'
"${remote[@]}" 'sudo python3 -EsB /opt/rpt-image-smoke/smoke-api-recovery.py'
stage='verify the current browser loses authority while accounts is stopped'
station_id=$("${remote[@]}" 'systemctl show rpt-advanced.service -p InvocationID --value')
api_id=$("${remote[@]}" 'systemctl show rpt-advanced-api.service -p InvocationID --value')
browser_sign_in accounts
test "$station_id" = "$("${remote[@]}" 'systemctl show rpt-advanced.service -p InvocationID --value')"
test "$api_id" = "$("${remote[@]}" 'systemctl show rpt-advanced-api.service -p InvocationID --value')"
stage='verify management receipt replay and synchronous reload with the controller API stopped'
prior=$("${remote[@]}" "sudo rpt-advanced-cli get rpt:health" | python3 -c 'import json,sys,uuid; print(uuid.UUID(json.load(sys.stdin)["status"]["active_revision"]))')
"${remote[@]}" 'sudo systemctl stop rpt-advanced-api.service'
browser_sign_in offline
"${remote[@]}" 'sudo sh -se' <<'SH'
test "$(systemctl is-active rpt-advanced-api.service)" = inactive
systemctl reload rpt-advanced.service
test "$(systemctl is-active rpt-advanced-api.service)" = inactive
test -S /run/rpt-advanced-control/api.sock
python3 -I - <<'PY'
import errno
import socket

with socket.socket() as peer:
    peer.settimeout(2)
    if peer.connect_ex(("127.0.0.1", 8443)) != errno.ECONNREFUSED:
        raise SystemExit("Port 8443 did not close with the API service")
PY
systemctl start rpt-advanced-api.service
for attempt in $(seq 1 30); do
    if rpt-advanced-cli get rpt:health >/dev/null 2>&1; then exit 0; fi
    sleep 1
done
exit 1
SH
test "$station_id" = "$("${remote[@]}" 'systemctl show rpt-advanced.service -p InvocationID --value')"
test "$api_id" != "$("${remote[@]}" 'systemctl show rpt-advanced-api.service -p InvocationID --value')"
"${remote[@]}" "sudo rpt-advanced-cli get rpt:health" | python3 -c '
import json, sys, uuid
state = json.load(sys.stdin)["status"]
if (state["historical_activation"] != "confirmed"
        or str(uuid.UUID(state["active_revision"])) == sys.argv[1]
        or state["active_revision"] != state["desired_revision"]):
    raise SystemExit("Reload did not publish and activate a fresh revision.")
' "$prior"
stage='verify independent discovery, stale write rejection and receipt replay with the controller stopped'
api_id=$("${remote[@]}" 'systemctl show rpt-advanced-api.service -p InvocationID --value')
"${remote[@]}" 'sudo systemctl stop rpt-advanced.service'
"${remote[@]}" 'sudo python3 -EsB /opt/rpt-image-smoke/smoke-api-recovery.py --station-offline'
browser_sign_in offline
"${remote[@]}" 'sudo sh -se' <<'SH'
test "$(systemctl is-active rpt-advanced.service)" = inactive
systemctl start rpt-advanced.service
for attempt in $(seq 1 30); do
    if rpt-advanced-cli get rpt:health >/dev/null 2>&1; then break; fi
    sleep 1
done
before=$(systemctl show rpt-advanced.service -p InvocationID --value)
systemctl stop rpt-advanced-management.service
rpt-advanced-cli get rpt:health >/dev/null
test "$(systemctl show rpt-advanced.service -p InvocationID --value)" = "$before"
systemctl start rpt-advanced-management.service
SH
test "$api_id" = "$("${remote[@]}" 'systemctl show rpt-advanced-api.service -p InvocationID --value')"

stage='verify station crash recovery and certificate renewal'
"${remote[@]}" 'sudo sh -se' <<'SH'
cd /etc/rpt_advanced/image-credentials
invocation() { systemctl show "$1.service" -p InvocationID --value; }
revision() {
    timeout 5 rpt-advanced-cli get rpt:health | python3 -I -c '
import json, sys, uuid
state = json.load(sys.stdin)["status"]
if state["historical_activation"] != "confirmed" or state["active_revision"] != state["desired_revision"]:
    raise SystemExit("Station has no confirmed active revision")
print(uuid.UUID(state["active_revision"]))'
}
before=$(invocation rpt-advanced)
listener=$(invocation rpt-advanced-api)
test -n "$before"
test -n "$listener"
saved=$(revision)
# Only the disposable guest runs this interruption. Exercise systemd cleanup
# without the Rust listener's destructor and require a new station process.
systemctl kill --kill-whom=main --signal=SIGKILL rpt-advanced.service
recovered=
for attempt in $(seq 1 60); do
    after=$(invocation rpt-advanced)
    if test -n "$after" && test "$after" != "$before" && test -S /run/rpt-advanced-control/api.sock &&
        recovered=$(revision 2>/dev/null); then
        break
    fi
    sleep 1
done
test "$recovered" = "$saved"
test "$(invocation rpt-advanced-api)" = "$listener"
echo 'PASS: station restarted with original revision and surviving API.'

# Exercise renewal on the disposable guest, trusting the original root.
station=$(invocation rpt-advanced)
listener=$(invocation rpt-advanced-api)
test -n "$station"
test -n "$listener"
before=$(revision)
pins=$(sha256sum /etc/rpt_advanced/api-client-pins.json)
old=$(readlink active)
store_before=$(sha256sum rpt-advanced.aead.image-key-1 rpt-advanced.backup-key)
systemctl start rpt-advanced-watchdog-renew.service
test "$(readlink active)" = "$old"
# Hold the original operator identity open across unlink without copying a key.
exec 3<active/operator-leaf-chain.pem 4<active/operator-leaf.key
old_probe() {
    curl --silent --max-time 10 --noproxy '*' --output /dev/null --write-out '%{http_code}' \
        --cert /proc/self/fd/3 --key /proc/self/fd/4 --cacert ca.pem --header 'Accept: application/hal+json' \
        --resolve localhost:8443:127.0.0.1 https://localhost:8443/api/v1/health/
}
test "$(old_probe)" = 200
python3 -I /usr/libexec/rpt-advanced-watchdog/pki.py renew --force 3<&- 4<&-
test "$(readlink active)" != "$old"
test "$(sha256sum rpt-advanced.aead.image-key-1 rpt-advanced.backup-key)" = "$store_before"
test ! -e "$old"
test "$(invocation rpt-advanced)" = "$station"
test "$(invocation rpt-advanced-api)" != "$listener"
test "$(sha256sum /etc/rpt_advanced/api-client-pins.json)" != "$pins"
test "$(revision)" = "$before"
old_status=$(old_probe || :)
exec 3<&- 4<&-
test "$old_status" = 403 || test "$old_status" = 401 || test "$old_status" = 503 || test "$old_status" = 000
test "$(revision)" = "$before"
echo 'PASS: unchanged station and active revision, renewed operator identity and retired leaf refused.'
SH
stage='verify original trust and browser login after renewal'
"${remote[@]}" 'cat /etc/rpt_advanced/appliance-ca.pem' >"$work/renewed-ca.pem"
cmp -- "$work/appliance-ca.pem" "$work/renewed-ca.pem"
curl --fail --silent --show-error --cacert "$work/appliance-ca.pem" \
    --connect-to "$domain:443:127.0.0.1:10443" "https://$domain/" >"$work/renewed.html"
cmp -- "$work/packaged.html" "$work/renewed.html"
echo 'PASS: forced renewal, unchanged trust anchor, and HTTPS console after renewal.'
browser_sign_in
printf '%s\n' 'PASS: ARM64 guest boot, signed APT refresh, project package upgrade simulation, first-boot APT retry and completion with a stub, SSH, HTTP redirect, HTTPS console, PAM sign-in, HAL authentication, firewall, watchdog, and certificate renewal.' \
    | tee "$logs/smoke-result.txt"
cat "$logs/console-bundle.sha256" >>"$logs/smoke-result.txt"
