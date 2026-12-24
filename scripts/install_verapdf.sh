#!/usr/bin/env bash
# Installs veraPDF in /opt/verapdf, with `verapdf` on the path, after checking
# the release's signature. The container image and CI both use it.
# Needs root, wget, gpg, unzip and a Java runtime.
set -euo pipefail

version=1.28.2
signer=13DD102B4DD69354D12DE5A83184863278B17FE7
answers="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)/verapdf-auto-install.xml"

work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
url="https://software.verapdf.org/releases/${version%.*}/verapdf-greenfield-${version}-installer.zip"
wget -q --tries=3 --timeout=30 -O "$work/installer.zip" "$url"
wget -q --tries=3 --timeout=30 -O "$work/installer.zip.asc" "$url.asc"
wget -q --tries=3 --timeout=30 -O "$work/signing-key" https://software.verapdf.org/keys/KEY

export GNUPGHOME="$work/gnupg"
mkdir -m 700 "$GNUPGHOME"
gpg --batch --import "$work/signing-key"
gpg --batch --status-file "$work/status" --verify "$work/installer.zip.asc" "$work/installer.zip"
grep -F "VALIDSIG $signer" "$work/status"

unzip -q "$work/installer.zip" -d "$work/installer"
bash "$work/installer/verapdf-greenfield-$version/verapdf-install" "$answers"
ln -sf /opt/verapdf/verapdf /usr/local/bin/verapdf
