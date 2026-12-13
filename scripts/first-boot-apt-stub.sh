#!/bin/sh
# SPDX-License-Identifier: GPL-2.0-or-later
set -eu

test "$DEBIAN_FRONTEND" = noninteractive
printf '%s\n' "$*" >> "$STATE_DIRECTORY/apt-calls"
for operation do :; done
case "$operation" in
    update|upgrade) ;;
    *) exit 2 ;;
esac
failure="$STATE_DIRECTORY/fail-$operation"
if [ -f "$failure" ]; then
    rm -- "$failure"
    exit 100
fi
