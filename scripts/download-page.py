#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Write the public index for the tested image's immutable release assets."""

import re
import sys
from pathlib import Path

REPO = "https://github.com/cpeter1207/rpt-advanced-sd-image"
NAME = "rpt-advanced-pi-arm64.img.xz"


def render(tag, checksums):
    if not re.fullmatch(r"image-[1-9][0-9]*-[1-9][0-9]*", tag):
        raise ValueError("expected an image release tag")
    matches = re.findall(rf"^([a-f0-9]{{64}})  {re.escape(NAME)}$", checksums, flags=re.M)
    if len(matches) != 1:
        raise ValueError("the release needs one exact image SHA-256")
    digest = matches[0]
    assets = f"{REPO}/releases/download/{tag}"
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
    Path(sys.argv[3]).write_text(
        render(sys.argv[1], Path(sys.argv[2]).read_text(encoding="ascii")), encoding="utf-8"
    )
