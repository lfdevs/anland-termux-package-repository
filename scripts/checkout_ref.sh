#!/usr/bin/env bash
set -euo pipefail

if [[ $# -ne 3 ]]; then
    echo "Usage: $0 REPOSITORY_URL REF DESTINATION" >&2
    exit 2
fi

repository_url=$1
ref=$2
destination=$3

if [[ -z "$ref" || "$ref" == -* ]] || ! git check-ref-format --allow-onelevel "$ref"; then
    echo "Invalid Git ref: $ref" >&2
    exit 2
fi

mkdir -p "$(dirname "$destination")"
rm -rf "$destination"
git init --quiet "$destination"
git -C "$destination" remote add origin "$repository_url"
git -C "$destination" fetch --quiet --no-tags --depth=1 origin "$ref"
git -C "$destination" checkout --quiet --detach FETCH_HEAD
