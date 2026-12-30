#!/bin/sh
# Checks that a downloaded blood is the release it should be.
#   check-blood.sh VERSION FOLDER
set -eu
version=$1
banner=$("$2/blood" --version)
echo "$banner"
case $banner in
    "blood $version" | "blood $version "*) ;;
    *)
        echo "expected Blood $version" >&2
        exit 1
        ;;
esac
