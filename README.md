# RPT Advanced Raspberry Pi SD image

This image combines Raspberry Pi OS Lite 64-bit with RPT Advanced, its web console, and the AllStarLink SA818 command-line utility. It uses Raspberry Pi OS's normal FAT boot partition and Debian 13 ARM64 userland.

## First boot

1. Download the compressed image and verify its SHA-256 against the release's SHA256SUMS.
2. Write the image with Raspberry Pi Imager. In OS customization, choose the Pi's hostname, Linux username and a strong unique password. Configure Ethernet or Wi-Fi. You can optionally supply an SSH public key.
3. Boot the Pi. The first enrolled user becomes the protected console owner. The first boot generates SSH host keys, appliance TLS and mTLS identities, separate store and backup encryption keys, and a blank controller store.
4. Use SSH or the local console to retrieve `/etc/rpt_advanced/appliance-ca.pem` from your Pi. Trust that CA in the client used to access its web console. Use `https://<hostname>.local/` and the Linux username and password to sign in. Keep the hostname stable after enrolment because the browser origin and OIDC issuer use it.
5. Complete the console's first-port setup and add your radio and network registrations when ready.

The image starts with an empty controller site and no active transmitter, network registration, mailbox, custom role, or shared login. Site credentials and device assignments originate on the running appliance. If you skipped Imager user customization, create the first ordinary user at the local console and restart.

Open **System Management** as the owner to manage backups, upgrades and service
restarts. You can reach this section even when the controller is offline.
Scheduled backups start disabled. Keep a separate recovery export and a copy
of the backup archive off the appliance.

The station runs independently of the two local HTTPS services. The API
owns the loopback listener on 8443 and communicates with the station through
`/run/rpt-advanced-control/api.sock`. Management uses 8445. If the controller API
restarts, reconnect the console and check the receipt of any outstanding edit
before submitting it again. The station keeps its active configuration.

The watchdog timer is enabled on the image. It monitors the station, API, management, nginx,
accounts, Wi-Fi, storage, and the appliance TLS certificates. Each Pi generates
its own long-lived root on first boot. Trust that root once. A systemd timer checks
daily and renews the issuing CA, console, and REST credentials at 90 days, before
their 120-day validity ends. Renewal retains the trusted root and briefly restarts
the running API and management services to load the new credentials. The
station retains its process and checks the renewed client identities against
the same role assignments.
The root signing key stays on its Pi and is readable only by root. View renewal
activity with `journalctl -u rpt-advanced-watchdog-renew.service` and watchdog activity with
`journalctl -u rpt-advanced-watchdog.service`.

Use `sudo systemctl reload rpt-advanced.service` to apply the working
configuration, including while the controller API is offline. A successful
reload publishes a fresh revision even if the working files are unchanged.
Check `journalctl -u rpt-advanced.service` for the reload receipt.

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

The image preconfigures the signed USBRadioPlus `trixie` APT source alongside the Raspberry Pi OS sources. The project source uses its own archive key through `Signed-By`. After enrolment, initial activation and network startup, the image refreshes package indexes and installs available upgrades in the background. It keeps locally modified package configuration and leaves any reboot to the operator. A failed update retries every five minutes until both steps succeed. Follow progress with `journalctl -u rpt-advanced-image-apt.service`.

For routine updates on an image already provisioned for the separate API,
refresh the indexes before installing updates. Before switching from an
embedded listener, an alpha35 opt-in or an enrolled alpha36 controller to
the gateway release, follow the migration procedure below. Preserve a copy
before connecting an older image with a pending first-boot upgrade. That
image can install newer packages automatically.

```sh
sudo apt update
sudo apt upgrade
```

APT offers an upgrade when a newer package version is published in the signed archive and can install newly required dependencies from that archive. The image's `packages.json` records the exact project packages installed when the image was built. The image smoke check verifies that the archive offers every package recorded there. [Project package repository](https://cpeter1207.github.io/USBRadioPlus/)

## Move an existing image to the separate API or gateways

Plan a maintenance window **before upgrading an older card**. Starting with
controller `0.1.0~alpha30-1`, APT installs the management package and transfers
ownership of `/usr/bin/rpt-advanced-store`. This can also happen during an older
image's pending first-boot upgrade. The former controller restore command
retires at this point. System Management remains disabled until you enrol the
appliance. Cards that received the management package while the older
controller still runs can also be migrated.

**Controller alpha36 removes the embedded listener.** Its API package installs
without enabling or starting the service. Upgrading the packages alone on an
old card can leave the console without a controller API. Migrate from a
working installation before crossing this boundary. If the card already runs
alpha36 without an enrolled API, use the preserved pre-upgrade card as your
source. Do not downgrade the controller alone.

The steps below support earlier images with the embedded listener, cards
already running System Management and alpha35 images that opted into the
separate API. The target release requires at least controller alpha36, API
alpha3, watchdog alpha4 and management alpha4. The CLI, Product and bundled
station adapters must match the controller's exact Debian version.

For an enrolled `0.1.0~alpha36-1` image with a working separate API, use
the same offline-copy procedure when upgrading to a newer controller that
requires all four gateway services. Keep both station management channels
enabled. The retired `external-api` selector must be absent. The migration
checks the API, management and watchdog versions before accepting the
source. It stops the API on the clone during package replacement.

On an enrolled card, resolve any management drafts and wait for all management
operations and certificate renewal to finish. Use a window with no scheduled
backups. The migration checks the standard operator, console proxy and
management probe identities. Customized client roles need a separate migration.
Keep the original card offline and keep the backup archives and recovery
export separately.

Use the local console and a trusted copy of the target image release's source
tree. Keep its verified `packages.json` available on separate media. The new
image's first-boot marker belongs only on fresh media. Never add it to an
existing installation. These steps require a working sign-in, the original
appliance CA signing key, a healthy active controller and a completed first-boot
APT run. Resolve any outstanding edits or conflicting automatic upgrades first.

1. From the source tree on the original Pi, run
   `sudo python3 scripts/migrate_image.py checkpoint`. The local record covers
   the package versions (including any staged API), listener selection, helper
   owner, confirmed active revision, identity and key fingerprints. On an
   enrolled card, the checkpoint also records fingerprints for the backup
   key and management ledger. Earlier controllers use `pre-api.json`.
   An enrolled alpha36 image uses `pre-gateways.json`, preserving any
   earlier checkpoint. The record includes any installed gateway and media
   package versions for rollback. Only the listener's current boot ID can
   change across restarts. The schedule, claims and complete submitted history
   must match, including the boot ID in every receipt URL. Shut down immediately
   after the check succeeds.
2. Make a complete offline copy of the card. Secure the original separately.
   Keep only one copy online at a time because both cards have the same
   device identity and keys.
3. Boot the clone and run
   `sudo python3 scripts/migrate_image.py migrate-clone --original-offline /absolute/path/to/packages.json`.
   The script checks signed candidates, simulates the transaction and verifies
   the cached packages before stopping services. A held, missing or changed
   candidate blocks the switch. After stopping the old services, the script
   compares the complete offline package plan with the staged plan. It installs
   the verified downloads without further network access, checks that the
   station and API remain stopped and removes any alpha35 listener selector
   on the clone. It keeps the appliance CA and store keys and assigns HTTPS
   to `rpt-advanced-api.service`. The API receives the server key. The station
   retains the store keys and public client trust information. On an enrolled
   card the script checks both management writer locks and preserves the
   ledger and backup key. A busy worker, pending restore or changed
   checkpoint stops the migration. It checks the active
   revision and both management authentication boundaries after startup.
   If the release includes media preparation, the script checks both workers
   before stopping services. A pending start, a running process, a failed
   service or an existing mask blocks the migration. Leave operator masks
   in place. The script keeps both workers masked on the clone during package
   installation and checks their state again before releasing its own masks.
   Starting the station brings up both workers. Each main process must signal
   readiness to systemd before migration can pass. If migration fails, use the
   rollback procedure below before attempting another upgrade.
4. Sign in again as the owner, open **System Management** and confirm the
   expected station configuration. Keep the original offline until you accept
   the migrated system and verify a new backup.

For rollback, shut down and retain the clone separately. Boot the preserved
original and run `sudo python3 scripts/migrate_image.py verify-rollback` from
the same source tree. Check console sign-in and station operation. This
restores the state at cloning time. Later changes on the clone stay on that
card. Rollback restores the original listener and the original management
enrollment state.

### Replacement media

On the enrolled appliance, use a private removable destination for a new
encrypted recovery export. Run `sudo -v` before the pipeline and enter a
strong passphrase of at least 12 bytes at the prompt. Keep the passphrase
separately.

```sh
systemd-ask-password 'Recovery passphrase' | sudo -n rpt-advanced-management export /absolute/path/to/recovery.bin
```

On a fresh replacement image, customize the Linux account in Imager as
usual. Before first boot, create an empty file named `rpt-advanced-recovery`
in the root of the FAT boot partition. This pauses enrolment while you import
keys. Keep the export off the boot partition. Boot the Pi, sign in locally,
mount the private recovery medium and run `sudo -v` before the import. If the
Pi has already enrolled, use fresh media.

```sh
systemd-ask-password 'Recovery passphrase' | sudo -n rpt-advanced-management import /absolute/path/to/recovery.bin
```

Only after a successful import, remove the empty marker with
`sudo rm /boot/firmware/rpt-advanced-recovery` and restart to enrol with the
recovered store identity and keys. Trust the new appliance CA and use
**System Management** to restore
the selected backup from its destination. The recovery export contains the
keys needed to decrypt the backup. Keep both files available.

## Build and verify

Run [the image workflow](.github/workflows/image.yml) on an ARM64 GitHub runner. It resolves public component releases through `inputs/components.json`. To reproduce an exact component combination, pass a checked-in manifest path through the manual workflow or run the scripts on an ARM64 Linux system with GNU tools, Docker, and sudo:

```sh
python3 scripts/inputs.py validate packages.json
bash scripts/build-image.sh packages.json .output/result
bash scripts/smoke-image.sh .output/result/rpt-advanced-pi-arm64.img .output/smoke
```

Release package manifests contain a `packages` array of `package`, `version`, `architecture`, `url`, `sha256`, and `source`. Each source identifier indexes a `sources` object with the corresponding source archive's `url` and `sha256`. The installer validates every binary against the digest and its actual Debian control metadata. The console and watchdog packages come from public releases of `cpeter1207/rpt-advanced-web-console` and `cpeter1207/rpt-advanced-watchdog`.

The resolver reads the verified Standalone package's Debian dependencies.
The alpha36 image keeps its original package selection. A controller that
requires all four gateway services selects the AllStarLink, EchoLink, Phone
and WebRTC releases together with gateway PCM, SIP and Sofia. Product's
own dependencies select the media library and en-US catalog independently.
A mandatory versioned Standalone dependency on `rpt-advanced-media`
selects both preparation services, the same-release crosspoint and the
independently published `librptadvmedia1` facade. The image verifies the
worker dependencies against the signed package set and APT install plan.
After startup, smoke and migration checks require both media and speech
units to report ready. The controller owns their activation.
Partial gateway dependencies and release events for inactive
components fail before image construction. If the controller no longer
bundles Sofia, `inputs/sofia.json` identifies the runtime and matching
source from the original release. The image and migration checks require
exact signed versions for this set. Later compatible 1.x catalog updates
can be installed independently through APT.

The Standalone image excludes the Asterisk application and its control
adapter. Automatic resolution filters them out. A supplied image manifest
containing either package fails validation. Before booting the disposable
image, the smoke check also simulates a fresh install against the signed
APT indexes. It removes manifest packages from a temporary copy of dpkg
status, requests the exact station and service versions and resolves the
remaining manifest packages under the normal upgrade policy. It rejects
missing packages and Asterisk dependencies. The installed package database
stays unchanged. The upgrade and migration simulations check the package
versions APT selects and reject Asterisk dependencies before installation.

The management and API packages each require a source archive from the matching component tag in the [controller releases](https://github.com/cpeter1207/rpt_advanced/releases). Select the `management/v…` or `api/v…` tag for the version recorded in the image cohort. The image build verifies each package and its source archive against that release manifest.

Start image builds manually from the Raspberry Pi SD image workflow in GitHub Actions. Select **Publish** to release the verified image and update the download page. Pull requests run the input and script checks.

If the release is available but the page failed to deploy, select **Only refresh the download page** on `main`. Leave **Publish** off and the package manifest blank. This verifies the latest released Imager catalog against its checksums and republishes the index. It never builds an image or creates a release. Each deployment selects its own attempt’s artifact so earlier uploads can be retained.

The QEMU test boots a disposable copy with a generic AArch64 kernel. It verifies key-based SSH, controller and browser sign-in services, the firewall, HTTPS bundle bytes, unauthenticated API rejection, a PAM-authenticated HAL request and the active watchdog timer. It checks management access, backup receipts across restarts and credential renewal. It stops the API during a station reload and verifies port 8443 closes. It also kills the station process in the guest and checks that the replacement recovers the same revision without restarting the API.

The test refreshes the signed APT indexes, checks the selected package hashes and simulates a project package upgrade. A service-specific APT stub exercises first-boot retry and completion while keeping the VM's test packages at their image versions. The generic kernel and temporary login are confined to the VM copy. The distributed Pi image retains its original Pi firmware. Raspberry Pi firmware and radio hardware still require a physical device for acceptance testing.

The verified compressed image, checksum, and release-specific Imager catalog stay in GitHub Releases. GitHub Pages serves the download index and a stable copy of the catalog for the newest published image.

To use Raspberry Pi Imager without downloading an image or generating a catalog, open it with:

```sh
rpi-imager --repo https://cpeter1207.github.io/rpt-advanced-sd-image/imager.json
```

On Windows, add the same `--repo` argument to your Raspberry Pi Imager shortcut. Select your 64-bit model, then **RPT Advanced (64-bit)**. The catalog includes Pi 2 Model B revisions 1.2 and 1.3, Pi 3/4/5, Pi 400/500/500+, Zero 2 W, and Compute Modules Zero/3/3+/4/4S/5. Pi 2 revision 1.1, the original Pi, and Zero/Zero W are 32-bit and cannot boot this image. Imager downloads the selected image and verifies its extracted SHA-256 during writing.

## License and corresponding source

Original image build scripts, systemd files, and first-boot helpers are GPL-2.0-or-later. See [COPYING](COPYING). Bundled components are separately licensed. The image retains the Debian package copyright and notices under `/usr/share/doc`.

Each image release records precise component versions, checksums, and corresponding-source archives in `packages.json` and `cohort.json`. The `debian-package-inventory.tsv` lists the installed Debian and Raspberry Pi source package versions. Obtain their corresponding Debian/Raspberry Pi OS sources using the listed package and version against [Debian Sources](https://sources.debian.org/) and the [Raspberry Pi OS archive](https://archive.raspberrypi.com/debian/). The pinned base release and upstream tools' source locations are in `upstream.json`. The SA818 command keeps its upstream BSD-2-Clause license header.
