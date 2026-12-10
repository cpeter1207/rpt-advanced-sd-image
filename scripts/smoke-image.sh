#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-2.0-or-later
set -Eeuo pipefail

stage='prepare disposable guest'
trap 'status=$?; printf "Smoke test failed during %s (line %s, exit %s).\\n" "$stage" "$LINENO" "$status" >&2' ERR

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
in_vm apt-get update >"$logs/smoke-kernel.log" 2>&1
in_vm apt-get install -y --no-install-recommends linux-image-arm64 >>"$logs/smoke-kernel.log" 2>&1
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
        systemctl is-active --quiet rpt-advanced-oauth.service' 2>/dev/null; then
        break
    fi
    sleep 5
done

stage='verify controller, services, timers, and firewall'
"${remote[@]}" 'set -eu
    sudo test -f /var/lib/rpt-advanced/image-activated
    systemctl is-active --quiet ssh.service &&
    systemctl is-active --quiet nginx.service &&
    systemctl is-active --quiet nftables.service &&
    systemctl is-active --quiet rpt-advanced.service &&
    systemctl is-active --quiet rpt-advanced-accounts.service &&
    systemctl is-active --quiet rpt-advanced-dex.service &&
    systemctl is-active --quiet rpt-advanced-oauth.service &&
    sudo nft list chain inet rpt_advanced_image input
    sudo nft list chain inet rpt_advanced_oidc require_console_proxy
    dpkg-query -W rpt-advanced rpt-advanced-cli rpt-advanced-console rpt-advanced-watchdog
    systemctl is-enabled rpt-advanced-watchdog.timer
    systemctl is-active rpt-advanced-watchdog.timer
    systemctl is-enabled rpt-advanced-image-renew.timer
    systemctl is-active rpt-advanced-image-renew.timer
    sudo python3 -I /usr/libexec/rpt-advanced-watchdog/watchdog.py --check-only
    sudo rpt-advanced-cli get rpt:health' >"$logs/smoke-services.log"

echo 'PASS: first-boot enrollment, controller service, local API health, and watchdog.'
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

stage='verify browser PAM login and authenticated API'
# Enable diagnostics only in the disposable guest; report classified errors, never raw logs.
"${remote[@]}" 'sudo sh -se' <<'SH'
grep -qx 'standard_logging = false' /etc/rpt_advanced/oauth2-proxy.cfg
grep -qx 'auth_logging = false' /etc/rpt_advanced/oauth2-proxy.cfg
sed -i -e 's/^standard_logging = false$/standard_logging = true/' \
    -e 's/^auth_logging = false$/auth_logging = true/' /etc/rpt_advanced/oauth2-proxy.cfg
systemctl restart rpt-advanced-oauth.service
for attempt in $(seq 1 25); do
    if curl -fsS http://127.0.0.1:4180/ping > /dev/null 2>&1; then exit 0; fi
    sleep 1
done
exit 1
SH
browser_sign_in() {
    local result
    "${remote[@]}" "install -m 0600 /dev/stdin /home/rpt-smoke/smoke-password" <"$work/password" || return
    if "${remote[@]}" "python3 -I - $domain /home/rpt-smoke/smoke-password" <"$repo/scripts/smoke-login.py"; then
        return 0
    else
        result=$?
    fi
    "${remote[@]}" 'sudo sh -se' <<'SH'
journalctl -u rpt-advanced-oauth.service --since '2 minutes ago' --no-pager -o cat |
    awk '{
      s = tolower($0)
      if (s ~ /error redeeming code/) print "OAuth: code redemption failed"
      if (s ~ /error creating session/) print "OAuth: session enrichment failed"
      if (s ~ /invalid authentication.*unauthorized/) print "OAuth: configured account allowlist declined the session"
      if (s ~ /session validation failed/) print "OAuth: validation declined the supplied session"
      if (s ~ /nonce verification failed|nonce claim does not match/) print "OAuth: signed token nonce did not match"
      if (s ~ /invalid audience|audience does not match/) print "OAuth: token audience check rejected the session"
      if (s ~ /unable to obtain csrf cookie/) print "OAuth: browser did not return its CSRF cookie"
      if (s ~ /csrf token mismatch/) print "OAuth: session state and browser cookie did not match"
      if (s ~ /not verified|isn.t verified/) print "OAuth: provider email was not verified"
      if (s ~ /authenticated via oauth2/) print "OAuth: authenticated and authorized"
      if (s ~ /profile url|userinfo|claim extractor/) print "OAuth: optional claim extraction problem"
      if (s ~ /token exchange failed/) print "OAuth: provider token exchange failed"
      if (s ~ /cannot fetch token/) print "OAuth: provider returned an unsuccessful token response"
      if (s ~ /400 bad request|invalid_request/) print "OAuth: provider considered the token request invalid"
      if (s ~ /401 unauthorized|invalid client credentials/) print "OAuth: token request was unauthorized"
      if (s ~ /403 forbidden/) print "OAuth: token request was forbidden"
      if (s ~ /404 not found/) print "OAuth: provider endpoint was not found"
      if (s ~ /405 method not allowed/) print "OAuth: provider rejected the token request method"
      if (s ~ /502 bad gateway|504 gateway timeout/) print "OAuth: reverse-proxy upstream failed"
      if (s ~ /context deadline exceeded|client.timeout|tls handshake/) print "OAuth: token endpoint timed out or failed TLS handshake"
      if (s ~ /could not verify id_token|id token verification|signature/) print "OAuth: returned ID token did not verify"
      if (s ~ /did not contain an id_token/) print "OAuth: provider returned no ID token"
      if (s ~ /unmarshal|decod|invalid character|expected content-type/) print "OAuth: provider response could not be decoded"
      if (s ~ /redirect.uri|redirect url/) print "OAuth: the provider reported a redirect URL issue"
      if (s ~ /unsupported_grant_type|invalid_scope|unsupported media type/) print "OAuth: provider rejected scope, grant type, or request format"
      if (s ~ /unexpected eof|unexpected end/) print "OAuth: provider closed the response early"
      if (s ~ /nonce|audience|issuer|subject|claim/) print "OAuth: callback reference or token claim validation failed"
      if (s ~ /error saving session/) print "OAuth: session storage failed"
      if (s ~ /error while parsing oauth2 state/) print "OAuth: callback state could not be parsed"
      if (s ~ /x509|unknown authority/) print "OAuth: TLS trust or certificate verification failed"
      if (s ~ /invalid_client|client authentication failed/) print "OAuth: provider rejected client authentication"
      if (s ~ /invalid_grant|code verifier/) print "OAuth: provider rejected the grant or verifier"
      if (s ~ /no such host|connection refused|connection reset|i\/o timeout/) print "OAuth: provider network connection failed"
      if (s ~ /does not have an email|did not have an email|set an email|failed to get email|email claim/) print "OAuth: required email claim could not be found"
    }' | sort -u
journalctl -u rpt-advanced-dex.service --since '2 minutes ago' --no-pager -o cat |
    awk '{
      s = tolower($0)
      if (s ~ /invalid client|invalid_client|client authentication/) print "Dex: client authentication rejected"
      if (s ~ /code challenge|code verifier|pkce/) print "Dex: verifier or challenge status was logged"
      if (s ~ /failed.*token|error.*token/) print "Dex: provider logged a token error"
      if (s ~ /failed.*(code|grant)|invalid_grant/) print "Dex: authorization grant or code error was logged"
      if (s ~ /redirect uri|redirect_uri/) print "Dex: redirect URI status was logged"
    }' | sort -u
SH
    return "$result"
}
login_before=0
browser_sign_in || login_before=$?

stage='verify scheduled and forced certificate renewal'
# Exercise renewal on the disposable guest, trusting the original root.
"${remote[@]}" 'sudo sh -se' <<'SH'
cd /etc/rpt_advanced/image-credentials
old=$(readlink active)
store_before=$(sha256sum rpt-advanced.aead.image-key-1)
systemctl start rpt-advanced-image-renew.service
test "$(readlink active)" = "$old"
python3 -I /usr/local/libexec/rpt-advanced-image/provision.py renew --force
test "$(readlink active)" != "$old"
test "$(sha256sum rpt-advanced.aead.image-key-1)" = "$store_before"
test ! -e "$old"
# Type=simple may return from restart before the controller opens the REST listener.
for attempt in $(seq 1 30); do
    if rpt-advanced-cli get rpt:health > /dev/null 2>&1; then
        echo 'PASS: renewed CLI certificate reached the controller.'
        exit 0
    fi
    sleep 1
done
systemctl show rpt-advanced.service -p ActiveState -p SubState -p Result >&2
rpt-advanced-cli get rpt:health
SH
stage='verify original trust and browser login after renewal'
"${remote[@]}" 'cat /etc/rpt_advanced/appliance-ca.pem' >"$work/renewed-ca.pem"
cmp -- "$work/appliance-ca.pem" "$work/renewed-ca.pem"
curl --fail --silent --show-error --cacert "$work/appliance-ca.pem" \
    --connect-to "$domain:443:127.0.0.1:10443" "https://$domain/" >"$work/renewed.html"
cmp -- "$work/packaged.html" "$work/renewed.html"
echo 'PASS: forced renewal, unchanged trust anchor, and HTTPS console after renewal.'
browser_sign_in
if (( login_before != 0 )); then
    echo 'Linux sign-in failed before renewal; the complete smoke test did not pass.' >&2
    exit "$login_before"
fi
printf '%s\n' 'PASS: ARM64 guest boot, SSH, HTTP redirect, HTTPS console, PAM sign-in, HAL authentication, firewall, watchdog, and certificate renewal.' \
    | tee "$logs/smoke-result.txt"
cat "$logs/console-bundle.sha256" >>"$logs/smoke-result.txt"
