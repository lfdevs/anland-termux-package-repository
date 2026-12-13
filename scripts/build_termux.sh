#!/usr/bin/env bash
set -euo pipefail

if [[ $# -ne 6 ]]; then
    echo "Usage: $0 PACKAGE REF BUILD_PACKAGE TERMUX_REPOSITORY OUTPUT_DIRECTORY WORK_DIRECTORY" >&2
    exit 2
fi

package=$1
ref=$2
build_package=$3
termux_repository_url=$4
output_directory=$(realpath -m "$5")
work_directory=$(realpath -m "$6")
repository_root=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
termux_repository="$work_directory/termux-packages"

mkdir -p "$work_directory"
rm -rf "$output_directory" "$termux_repository"
mkdir -p "$output_directory"
"$repository_root/scripts/checkout_ref.sh" \
    "$termux_repository_url" "$ref" "$termux_repository"

case "$package" in
    anland|xwayland|kwin|weston)
        build_targets=("$build_package")
        ;;
    mutter)
        mapfile -t build_targets < <(
            sed -e '/^[[:space:]]*#/d' -e '/^[[:space:]]*$/d' \
                "$repository_root/config/termux-mutter-packages.txt"
        )
        if [[ ! " ${build_targets[*]} " =~ [[:space:]]mutter[[:space:]] ]]; then
            echo "The Termux Mutter build list must include mutter" >&2
            exit 1
        fi
        ;;
    *)
        echo "Unsupported Termux package: $package" >&2
        exit 2
        ;;
esac

for build_target in "${build_targets[@]}"; do
    if [[ ! -f "$termux_repository/packages/$build_target/build.sh" \
        && ! -f "$termux_repository/x11-packages/$build_target/build.sh" ]]; then
        echo "Package recipe $build_target is missing from the selected ref $ref" >&2
        exit 1
    fi
done

if [[ ! -x "$termux_repository/scripts/run-docker.sh" ]]; then
    echo "Termux Packages Docker build entrypoint is missing" >&2
    exit 1
fi

docker pull ghcr.io/termux/package-builder:latest
export TERMUX_DOCKER_RUN_EXTRA_ARGS="--volume $output_directory:/home/builder/package-output"

cd "$termux_repository"
./scripts/run-docker.sh ./build-package.sh \
    -I \
    -a aarch64 \
    -o /home/builder/package-output \
    "${build_targets[@]}"

if ! find "$output_directory" -maxdepth 1 -type f -name '*.deb' -print -quit | grep -q .; then
    echo "Termux build produced no .deb packages" >&2
    exit 1
fi

python3 - "$termux_repository" "$package" "$ref" \
    "$termux_repository_url" "$output_directory" <<'PY'
import json
import subprocess
import sys
from pathlib import Path

termux_repo = Path(sys.argv[1])
package, ref, termux_url, output_dir = sys.argv[2:]

def git_commit(repository: Path) -> str:
    return subprocess.check_output(
        ["git", "-C", str(repository), "rev-parse", "HEAD"], text=True
    ).strip()

repositories = [{
    "name": "lfdevs/termux-packages",
    "url": termux_url,
    "ref": ref,
    "commit": git_commit(termux_repo),
}]
metadata = {
    "build_kind": "termux",
    "requested_package": package,
    "repositories": repositories,
}
Path(output_dir, "build-metadata.json").write_text(
    json.dumps(metadata, indent=2, sort_keys=True) + "\n", encoding="utf-8"
)
PY
