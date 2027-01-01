#!/bin/bash
# SPDX-License-Identifier: GPL-2.0-or-later
# Called as root on the mounted Pi filesystem. Include "." and existing
# directories, which were copied with the builder's credentials in alpha37.
set -euo pipefail
target=${2:?missing mounted image root}
[[ $EUID == 0 && $target == /* && $(realpath -e -- "$target") != / ]]
cd -- "$(dirname -- "$0")/../overlay"
case $1 in
    install)
        tar --numeric-owner --owner=0 --group=0 -cf - . |
            tar -C "$target" --numeric-owner --same-owner --same-permissions -xf -
        ;;
    verify)
        find . -print0 | while IFS= read -r -d '' entry; do
            if [[ $(stat -c '%u:%g' -- "$target/$entry") != 0:0 ]]; then
                echo "Unexpected image ownership: $entry" >&2
                exit 1
            fi
        done
        ;;
    *) exit 2 ;;
esac
