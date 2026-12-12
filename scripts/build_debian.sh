#!/usr/bin/env bash
set -euo pipefail

if [[ $# -ne 7 ]]; then
    echo "Usage: $0 DISTRIBUTION PACKAGE REF SOURCE_REPOSITORY CONTAINER_IMAGE OUTPUT_DIRECTORY WORK_DIRECTORY" >&2
    exit 2
fi

distribution=$1
package=$2
ref=$3
source_repository_url=$4
container_image=$5
output_directory=$(realpath -m "$6")
work_directory=$(realpath -m "$7")
repository_root=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
source_directory="$work_directory/source"
ccache_directory="$work_directory/ccache"

case "$distribution" in
    debian|ubuntu) ;;
    *) echo "Unsupported Debian-family distribution: $distribution" >&2; exit 2 ;;
esac

mkdir -p "$work_directory" "$ccache_directory"
rm -rf "$source_directory" "$output_directory"
mkdir -p "$output_directory"
"$repository_root/scripts/checkout_ref.sh" \
    "$source_repository_url" "$ref" "$source_directory"
source_commit=$(git -C "$source_directory" rev-parse HEAD)

docker pull "$container_image"
docker run --rm --platform linux/arm64 --privileged \
    --volume "$work_directory:/workspace" \
    --volume "$ccache_directory:/ccache" \
    --workdir /workspace/source \
    --env PACKAGE="$package" \
    --env DISTRIBUTION="$distribution" \
    --env CCACHE_DIR=/ccache \
    "$container_image" bash -euo pipefail -c '
        if [[ "$DISTRIBUTION" == "debian" ]]; then
            sed -i "s/^Types: deb$/Types: deb deb-src/" /etc/apt/sources.list.d/debian.sources
        else
            sed -i "s/^Types: deb$/Types: deb deb-src/" /etc/apt/sources.list.d/ubuntu.sources
        fi
        apt-get update
        apt-get build-dep -y "$PACKAGE"
        DEBIAN_FRONTEND=noninteractive apt-get install -y \
            build-essential ccache devscripts fakeroot git git-buildpackage \
            pristine-tar quilt
        export PATH="/usr/lib/ccache:$PATH"
        git config --global user.email "actions@github.com"
        git config --global user.name "GitHub Actions"
        git config --global --add safe.directory /workspace/source
        origtargz
        dpkg-parsechangelog -SVersion > /workspace/source-version.txt

        if [[ "$PACKAGE" == "kwin" ]]; then
            git add --all
            if ! git diff --cached --quiet; then
                git commit -m "Add source code"
            fi
        fi

        if [[ "$PACKAGE" == "mutter" ]]; then
            gbp buildpackage -uc -us -jauto \
                --git-builder="debuild --prepend-path=/usr/lib/ccache -i -I" \
                --git-ignore-branch --git-no-pristine-tar
        elif [[ "$PACKAGE" == "weston" ]]; then
            gbp buildpackage -uc -us -jauto \
                --git-ignore-branch --git-no-pristine-tar
        else
            gbp buildpackage -uc -us -jauto --git-ignore-branch
        fi
    '

source_version=$(<"$work_directory/source-version.txt")
python3 - "$work_directory" "$output_directory" "$package" "$ref" \
    "$source_repository_url" "$source_commit" "$source_version" <<'PY'
import json
import shutil
import sys
from pathlib import Path

work_dir, output_dir = map(Path, sys.argv[1:3])
package, ref, repository_url, source_commit, source_version = sys.argv[3:]
for deb in work_dir.glob("*.deb"):
    shutil.copy2(deb, output_dir / deb.name)
if not any(output_dir.glob("*.deb")):
    raise SystemExit("Debian package build produced no .deb files")
metadata = {
    "build_kind": "debian",
    "requested_package": package,
    "source_version": source_version,
    "repositories": [{
        "name": f"lfdevs/{package}",
        "url": repository_url,
        "ref": ref,
        "commit": source_commit,
    }],
}
(output_dir / "build-metadata.json").write_text(
    json.dumps(metadata, indent=2, sort_keys=True) + "\n", encoding="utf-8"
)
PY
