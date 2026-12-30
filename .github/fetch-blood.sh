#!/bin/sh
# Downloads the official linux-x86_64 archive of a Blood release and checks it.
# It needs a token for gh, so it doesn't run anything from the archive.
# check-blood.sh does that, in a step without the token.
#   fetch-blood.sh VERSION FOLDER
set -eu
version=$1
folder=$2
archive="blood-$version-linux-x86_64.tar.gz"

mkdir -p "$folder"
cd "$folder"
gh release download "v$version" --repo anomalyco/blood --pattern "$archive" --pattern SHA256SUMS.txt
grep -F "  $archive" SHA256SUMS.txt | sha256sum --check --strict -
tar xzf "$archive"
rm "$archive"
