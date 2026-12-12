#!/usr/bin/env python3
"""Create an immutable GitHub Release and attach API-resolved asset URLs."""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import quote

MANIFEST_NAME = "release-manifest.json"
CHECKSUM_NAME = "sha256sums.txt"


def run_gh(arguments: list[str], *, check: bool = True) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(["gh", *arguments], text=True, capture_output=True, check=False)
    if check and result.returncode:
        raise RuntimeError(result.stderr.strip() or result.stdout.strip() or "gh command failed")
    return result


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def core_manifest(manifest: dict[str, Any]) -> dict[str, Any]:
    normalized = copy.deepcopy(manifest)
    for package in normalized.get("packages", []):
        package["asset_url"] = None
    return normalized


def get_release(repository: str, tag: str) -> dict[str, Any] | None:
    endpoint = f"repos/{repository}/releases/tags/{quote(tag, safe='')}"
    response = run_gh(["api", endpoint], check=False)
    if response.returncode:
        if "HTTP 404" in response.stderr or "Not Found" in response.stderr:
            return None
        raise RuntimeError(response.stderr.strip() or "cannot query GitHub Release")
    return json.loads(response.stdout)


def release_assets(release: dict[str, Any]) -> dict[str, dict[str, Any]]:
    assets: dict[str, dict[str, Any]] = {}
    for asset in release.get("assets", []):
        name = asset["name"]
        if name in assets:
            raise ValueError(f"Release contains duplicate asset name {name!r}")
        assets[name] = asset
    return assets


def download_manifest(tag: str, destination: Path) -> dict[str, Any] | None:
    result = run_gh(
        ["release", "download", tag, "--pattern", MANIFEST_NAME, "--dir", str(destination)],
        check=False,
    )
    path = destination / MANIFEST_NAME
    if result.returncode or not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def verify_asset_digest(asset: dict[str, Any], expected_sha256: str, *, fallback_dir: Path, tag: str) -> None:
    api_digest = asset.get("digest")
    if api_digest:
        if api_digest != f"sha256:{expected_sha256}":
            raise ValueError(f"Release asset {asset['name']!r} has a different SHA-256 digest")
        return
    result = run_gh(
        ["release", "download", tag, "--pattern", asset["name"], "--dir", str(fallback_dir)]
    )
    downloaded = fallback_dir / asset["name"]
    if result.returncode or not downloaded.is_file():
        raise RuntimeError(f"cannot verify existing Release asset {asset['name']!r}")
    if sha256_file(downloaded) != expected_sha256:
        raise ValueError(f"Release asset {asset['name']!r} has a different SHA-256 digest")
    downloaded.unlink()


def expected_asset_hashes(directory: Path, manifest: dict[str, Any]) -> dict[str, str]:
    expected: dict[str, str] = {}
    for package in manifest["packages"]:
        path = directory / package["filename"]
        if path.stat().st_size != package.get("size"):
            raise ValueError(f"package size differs from manifest: {package['filename']}")
        expected[package["filename"]] = package["sha256"]
    checksum = manifest.get("checksums", {})
    checksum_path = directory / CHECKSUM_NAME
    if checksum.get("filename") != CHECKSUM_NAME:
        raise ValueError("release manifest does not describe sha256sums.txt")
    checksum_sha256 = sha256_file(checksum_path)
    if checksum.get("sha256") != checksum_sha256 or checksum.get("size") != checksum_path.stat().st_size:
        raise ValueError("sha256sums.txt does not match the release manifest")
    expected[CHECKSUM_NAME] = checksum_sha256
    expected[MANIFEST_NAME] = sha256_file(directory / MANIFEST_NAME)
    return expected


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--input-directory", type=Path, required=True)
    args = parser.parse_args()

    repository = os.environ.get("GITHUB_REPOSITORY")
    target_sha = os.environ.get("GITHUB_SHA")
    if not repository or not target_sha or not os.environ.get("GH_TOKEN"):
        raise ValueError("GITHUB_REPOSITORY, GITHUB_SHA, and GH_TOKEN are required")
    config = json.loads(args.config.read_text(encoding="utf-8"))
    directory: Path = args.input_directory
    manifest_path = directory / MANIFEST_NAME
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    tag = manifest["tag"]
    if manifest.get("schema_version") != 1:
        raise ValueError("unsupported release manifest schema")
    if not tag.startswith(f"{manifest['target']['distribution']}/{manifest['target']['suite']}/"):
        raise ValueError("Release tag does not match its target metadata")

    target = config["targets"][f"{manifest['target']['distribution']}/{manifest['target']['suite']}"]
    package_config = target.get("packages", {}).get(manifest.get("source_package"))
    if (target["component"] != manifest["target"]["component"]
            or target["architecture"] != manifest["target"]["architecture"]
            or package_config is None
            or package_config["release_package"] != manifest.get("release_package")):
        raise ValueError("Release manifest target does not match target configuration")
    primary = [
        package for package in manifest.get("packages", [])
        if package.get("package") == manifest.get("release_package")
    ]
    if len(primary) != 1:
        raise ValueError("Release manifest must contain one primary binary package")
    expected_tag = (
        f"{manifest['target']['distribution']}/{manifest['target']['suite']}/"
        f"{manifest['source_package']}/{primary[0]['version'].replace(':', '_')}"
    )
    if manifest.get("tag") != expected_tag:
        raise ValueError(f"Release manifest tag does not match package version: {expected_tag}")

    hashes = expected_asset_hashes(directory, manifest)
    for filename, expected_digest in hashes.items():
        path = directory / filename
        if not path.is_file() or sha256_file(path) != expected_digest:
            raise ValueError(f"Release input asset failed hash validation: {filename}")

    # The build artifact is the complete, immutable input set for this tag.
    expected_names = set(hashes)
    release = get_release(repository, tag)
    if release is None:
        notes = (
            f"Anland package build for {manifest['target']['distribution']}/"
            f"{manifest['target']['suite']}.\n\n"
            f"Source package: {manifest['source_package']}\n"
            f"Source ref: {manifest['ref']}\n"
        )
        paths = [str(directory / name) for name in sorted(expected_names)]
        run_gh([
            "release", "create", tag, *paths,
            "--target", target_sha,
            "--title", tag,
            "--notes", notes,
        ])
        release = get_release(repository, tag)
        if release is None:
            raise RuntimeError("GitHub reported successful creation but the Release is missing")

    existing_manifest: dict[str, Any] | None
    with tempfile.TemporaryDirectory(prefix="anland-release-") as temporary:
        temporary_path = Path(temporary)
        assets = release_assets(release)
        existing_manifest = download_manifest(tag, temporary_path)
        if MANIFEST_NAME in assets and existing_manifest is None:
            raise RuntimeError("cannot read the existing release manifest")
        unexpected = set(assets) - expected_names
        if unexpected:
            raise ValueError(f"Release contains unexpected assets: {', '.join(sorted(unexpected))}")

        if existing_manifest is not None:
            if core_manifest(existing_manifest) != core_manifest(manifest):
                raise ValueError("the existing tag has different release metadata; bump the package version")

        for name, expected_digest in hashes.items():
            asset = assets.get(name)
            if asset is not None:
                if name != MANIFEST_NAME:
                    verify_asset_digest(asset, expected_digest, fallback_dir=temporary_path, tag=tag)
                continue
            # Only missing assets are uploaded. Existing assets are never replaced.
            run_gh(["release", "upload", tag, str(directory / name)])

    release = get_release(repository, tag)
    if release is None:
        raise RuntimeError("Release disappeared while uploading assets")
    assets = release_assets(release)
    if set(assets) != expected_names:
        raise ValueError("Release asset set is incomplete after upload")

    final_manifest = copy.deepcopy(manifest)
    with tempfile.TemporaryDirectory(prefix="anland-release-verify-") as temporary:
        for package in final_manifest["packages"]:
            asset = assets.get(package["filename"])
            if asset is None or not asset.get("browser_download_url"):
                raise ValueError(f"GitHub did not return a download URL for {package['filename']}")
            verify_asset_digest(
                asset,
                package["sha256"],
                fallback_dir=Path(temporary),
                tag=tag,
            )
            package["asset_url"] = asset["browser_download_url"]

    manifest_path.write_text(
        json.dumps(final_manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    # The manifest is the final asset and carries the URLs returned by the API.
    run_gh(["release", "upload", tag, str(manifest_path), "--clobber"])
    release = get_release(repository, tag)
    final_asset = release_assets(release)[MANIFEST_NAME] if release else None
    if final_asset is None:
        raise RuntimeError("final release manifest was not published")
    with tempfile.TemporaryDirectory(prefix="anland-release-final-") as temporary:
        verify_asset_digest(
            final_asset,
            sha256_file(manifest_path),
            fallback_dir=Path(temporary),
            tag=tag,
        )
    print(json.dumps({"tag": tag, "asset_count": len(expected_names)}, sort_keys=True))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, KeyError, json.JSONDecodeError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        print(f"publish_release: {error}", file=sys.stderr)
        raise SystemExit(1)
