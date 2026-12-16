#!/bin/sh
# Install the apt packages listed in packages.txt, expose fd-find as `fd`, clean the apt lists.
set -eu
here="$(dirname "$0")"
export DEBIAN_FRONTEND=noninteractive
apt-get update
sed -e 's/#.*//' -e '/^[[:space:]]*$/d' "$here/packages.txt" | xargs -r apt-get install -y --no-install-recommends
ln -sf "$(command -v fdfind)" /usr/local/bin/fd
rm -rf /var/lib/apt/lists/*
