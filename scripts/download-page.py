#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Write the public index for the tested image's immutable release assets."""

import json
import re
import sys
from datetime import date
from pathlib import Path

REPO = "https://github.com/cpeter1207/rpt-advanced-sd-image"
NAME = "rpt-advanced-pi-arm64.img.xz"
CATALOG_URL = "https://cpeter1207.github.io/rpt-advanced-sd-image/imager.json"
MODELS = {
    "pi5-64bit": ("5", "500", "500+", "Compute Module 5"),
    "pi4-64bit": ("4", "400", "Compute Module 4", "Compute Module 4S"),
    "pi3-64bit": (
        "3", "3 Model A+", "3 Model B", "3 Model B+", "Zero 2 W",
        "Compute Module Zero", "Compute Module 3", "Compute Module 3+",
    ),
    "pi2-64bit": ("2 Model B (rev 1.2 or 1.3 only)",),
}


def release_assets(tag):
    if not re.fullmatch(r"image-[1-9][0-9]*-[1-9][0-9]*", tag):
        raise ValueError("expected an image release tag")
    return f"{REPO}/releases/download/{tag}"


def catalog(tag, released, raw_hash, raw_size, packed_size):
    assets = release_assets(tag)
    if not re.fullmatch(r"[a-f0-9]{64}", raw_hash) or min(raw_size, packed_size) <= 0:
        raise ValueError("invalid extracted image hash or image size")
    devices = [
        {"name": f"Raspberry Pi {model}", "tags": [device_tag],
         "matching_type": "exclusive"}
        for device_tag, models in MODELS.items()
        for model in models
    ]
    return {
        "imager": {"devices": devices},
        "os_list": [{
            "name": "RPT Advanced (64-bit)",
            "description": f"Raspberry Pi OS Lite with the RPT Advanced radio controller ({tag}).",
            "url": f"{assets}/{NAME}",
            "extract_size": raw_size,
            "extract_sha256": raw_hash,
            "image_download_size": packed_size,
            "release_date": date.fromisoformat(released).isoformat(),
            "init_format": "cloudinit-rpi",
            "devices": list(MODELS),
        }],
    }


def render(tag, checksums):
    assets = release_assets(tag)
    matches = re.findall(rf"^([a-f0-9]{{64}})  {re.escape(NAME)}$", checksums, flags=re.MULTILINE)
    if len(matches) != 1:
        raise ValueError("the release needs one exact image SHA-256")
    digest = matches[0]
    return f"""<!doctype html>
<html lang="en">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>RPT Advanced Raspberry Pi image</title>
<style>
body {{ font: 1.125rem/1.6 system-ui, sans-serif; color: #171717; margin: 2rem auto; padding: 0 1rem; max-width: 44rem; }}
code {{ overflow-wrap: anywhere; }}
a {{ color: #003c7a; }}
</style>
<main>
<h1>RPT Advanced Raspberry Pi image</h1>
<p>Raspberry Pi OS Lite 64-bit with the standalone radio controller, web console, and SA818 utility.</p>
<h2>Open directly in Raspberry Pi Imager</h2>
<p>Close Imager if it is running, then launch it with the catalog URL:</p>
<p><code>rpi-imager --repo {CATALOG_URL}</code></p>
<p>On Windows, put <code>--repo {CATALOG_URL}</code> after the quoted path to <code>rpi-imager.exe</code> in your Imager shortcut. The same URL always lists the latest published image.</p>
<p>Choose your Pi model, then <strong>RPT Advanced (64-bit)</strong>. Imager downloads and verifies the image when you write the card.</p>
<p>This is a 64-bit image. For Pi 2 Model B, choose it only if the board is revision 1.2 or 1.3. The original Pi, Pi Zero or Zero W, and Pi 2 revision 1.1 cannot boot it.</p>
<p><a href="imager.json">Raspberry Pi Imager catalog</a></p>
<h2>Manual download</h2>
<p><a href="{assets}/{NAME}">Download the ARM64 SD card image</a></p>
<p>Release <code>{tag}</code>. SHA-256 <code>{digest}</code></p>
<ol>
<li>Verify the downloaded file against its SHA-256.</li>
<li>Write the image with Raspberry Pi Imager. Set a hostname, a Linux username and password, and the network connection.</li>
<li>Start the Pi. Sign in to the console at <code>https://&lt;hostname&gt;.local/</code> after trusting the Pi's appliance CA.</li>
</ol>
<ul>
<li><a href="{REPO}/blob/{tag}/README.md">Installation and corresponding source</a></li>
<li><a href="{assets}/packages.json">Package versions and corresponding source archives</a></li>
<li><a href="{assets}/upstream.json">Operating system and bundled tools</a></li>
<li><a href="{assets}/verification.txt">Boot verification</a></li>
<li><a href="{REPO}/releases">Previous image releases</a></li>
</ul>
</main>
</html>
"""


if __name__ == "__main__":
    if sys.argv[1] == "--imager":
        tag, released, raw_hash, raw_size, packed_size, output = sys.argv[2:]
        data = catalog(tag, released, raw_hash, int(raw_size), int(packed_size))
        Path(output).write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    else:
        tag, checksum_file, output = sys.argv[1:]
        Path(output).write_text(render(tag, Path(checksum_file).read_text(encoding="ascii")), encoding="utf-8")
