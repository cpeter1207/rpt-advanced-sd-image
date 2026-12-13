# RPT Advanced Raspberry Pi SD image

This image combines Raspberry Pi OS Lite 64-bit with RPT Advanced, its web console, and the AllStarLink SA818 command-line utility. It uses Raspberry Pi OS's normal FAT boot partition and Debian 13 ARM64 userland.

## First boot

1. Download the compressed image and verify its SHA-256 against the release's SHA256SUMS.
2. Write the image with Raspberry Pi Imager. In OS customization, choose the Pi's hostname, Linux username and a strong unique password. Configure Ethernet or Wi-Fi. You can optionally supply an SSH public key.
3. Boot the Pi. The first enrolled user becomes the protected console owner. The first boot generates SSH host keys, appliance TLS and mTLS identities, a store encryption key, and a blank controller store.
4. Use SSH or the local console to retrieve `/etc/rpt_advanced/appliance-ca.pem` from your Pi. Trust that CA in the client used to access its web console. Use `https://<hostname>.local/` and the Linux username and password to sign in. Keep the hostname stable after enrolment because the browser origin and OIDC issuer use it.
5. Complete the console's first-port setup and add your radio and network registrations when ready.

The image starts with an empty controller site and no active transmitter, network registration, mailbox, custom role, or shared login. Site credentials and device assignments originate on the running appliance. If you skipped Imager user customization, create the first ordinary user at the local console and restart.

The watchdog timer is enabled on the image. It monitors the controller, nginx,
accounts, Wi-Fi, storage, and the appliance TLS certificates. Each Pi generates
its own long-lived root on first boot. Trust that root once. A systemd timer checks
daily and renews the issuing CA, console, and REST credentials at 90 days, before
their 120-day validity ends. Renewing those certificates does not replace the
trusted root, but briefly restarts the controller to load the new credentials.
The root signing key stays on its Pi and is readable only by root. View renewal
activity with `journalctl -u rpt-advanced-image-renew.service` and watchdog activity with
`journalctl -u rpt-advanced-watchdog.service`.

### Inbound services

The image's nftables input policy allows the following from any IPv4 or IPv6 source. The management API's mTLS listener, account socket, OIDC listener, and OAuth2 proxy remain local.

| Service | Ports |
| --- | --- |
| SSH, HTTP redirect, and HTTPS console | TCP 22, 80, 443 |
| AllStarLink IAX | UDP 4569 |
| SIP signaling | UDP 5060, TCP 5060 and 5061 |
| EchoLink | UDP 5198 and 5199 |
| WebRTC and negotiated SIP media | UDP 32768–60999 |
| Local discovery and address assignment | UDP 68, 546, 5353 |

The shipped media range matches the OS ephemeral port range. Firewalls on a router or cloud gateway still govern inbound access to the Pi. Configure service-specific gateway and TURN settings if your network requires them. The first boot enrols WebRTC using the available IPv4 route address. Update the controller's `webrtc_bind_address` if the interface address changes.

### Package upgrades

The image preconfigures the signed USBRadioPlus `trixie` APT source alongside the Raspberry Pi OS sources. The project source uses its own archive key through `Signed-By`. After the network comes online on first boot, the image refreshes package indexes and installs available upgrades in the background. It keeps locally modified package configuration and leaves any reboot to the operator. A failed update retries every five minutes until both steps succeed. Follow progress with `journalctl -u rpt-advanced-image-apt.service`.

For later updates, refresh the indexes before installing available upgrades.

```sh
sudo apt update
sudo apt upgrade
```

APT offers an upgrade when a newer package version is published in the signed archive and can install newly required dependencies from that archive. The image's `packages.json` records the exact project packages installed when the image was built. The image smoke check verifies that the archive offers every package recorded there. [Project package repository](https://cpeter1207.github.io/USBRadioPlus/)

## Build and verify

Run [the image workflow](.github/workflows/image.yml) on an ARM64 GitHub runner. It resolves public component releases through `inputs/components.json`. To reproduce an exact component combination, pass a checked-in manifest path through the manual workflow or run the scripts on an ARM64 Linux system with GNU tools, Docker, and sudo:

```sh
python3 scripts/inputs.py validate packages.json
bash scripts/build-image.sh packages.json .output/result
bash scripts/smoke-image.sh .output/result/rpt-advanced-pi-arm64.img .output/smoke
```

Release package manifests contain a `packages` array of `package`, `version`, `architecture`, `url`, `sha256`, and `source`. Each source identifier indexes a `sources` object with the corresponding source archive's `url` and `sha256`. The installer validates every binary against the digest and its actual Debian control metadata. The console and watchdog packages come from public releases of `cpeter1207/rpt-advanced-web-console` and `cpeter1207/rpt-advanced-watchdog`.

Start image builds manually from the Raspberry Pi SD image workflow in GitHub Actions. Select **Publish** to release the verified image and update the download page. Pull requests run the input and script checks.

The QEMU test boots a disposable copy with a generic AArch64 kernel. It verifies key-based SSH, the actual controller and browser sign-in services, the firewall, HTTPS bundle bytes, unauthenticated API rejection, a PAM-authenticated HAL request, and the active watchdog timer. It refreshes the signed APT indexes and simulates a project package upgrade. A service-specific APT stub exercises first-boot retry and completion while keeping the VM's test packages at their image versions. The generic kernel and temporary login are confined to the VM copy. The distributed Pi image retains its original Pi firmware. Raspberry Pi firmware and radio hardware still require a physical device for acceptance testing.

The verified compressed image, checksum, and release-specific Imager catalog stay in GitHub Releases. GitHub Pages serves the download index and a stable copy of the catalog for the newest published image.

To use Raspberry Pi Imager without downloading an image or generating a catalog, open it with:

```sh
rpi-imager --repo https://cpeter1207.github.io/rpt-advanced-sd-image/imager.json
```

On Windows, add the same `--repo` argument to your Raspberry Pi Imager shortcut. Select your 64-bit model, then **RPT Advanced (64-bit)**. The catalog includes Pi 2 Model B revisions 1.2 and 1.3, Pi 3/4/5, Pi 400/500/500+, Zero 2 W, and Compute Modules Zero/3/3+/4/4S/5. Pi 2 revision 1.1, the original Pi, and Zero/Zero W are 32-bit and cannot boot this image. Imager downloads the selected image and verifies its extracted SHA-256 during writing.

## License and corresponding source

Original image build scripts, systemd files, and first-boot helpers are GPL-2.0-or-later. See [COPYING](COPYING). Bundled components are separately licensed. The image retains the Debian package copyright and notices under `/usr/share/doc`.

Each image release records precise component versions, checksums, and corresponding-source archives in `packages.json` and `cohort.json`. The `debian-package-inventory.tsv` lists the installed Debian and Raspberry Pi source package versions. Obtain their corresponding Debian/Raspberry Pi OS sources using the listed package and version against [Debian Sources](https://sources.debian.org/) and the [Raspberry Pi OS archive](https://archive.raspberrypi.com/debian/). The pinned base release and upstream tools' source locations are in `upstream.json`. The SA818 command keeps its upstream BSD-2-Clause license header.
