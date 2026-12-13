#!/usr/bin/env python3
"""Generate a static site with signed APT indexes from GitHub Releases."""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from email.utils import format_datetime
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener

API_BASE = "https://api.github.com"
REDIRECT_LIMIT = 2000


class SafeGitHubRedirectHandler(HTTPRedirectHandler):
    """Do not forward the GitHub token when an asset request redirects away."""

    def redirect_request(self, request: Request, file_pointer: Any, code: int,
                         message: str, headers: Any, new_url: str) -> Request | None:
        redirected = super().redirect_request(request, file_pointer, code, message, headers, new_url)
        if redirected is not None and urlparse(new_url).hostname != "api.github.com":
            redirected.remove_header("Authorization")
            redirected.remove_header("authorization")
        return redirected


def api_request(url: str, token: str, *, accept: str = "application/vnd.github+json") -> bytes:
    request = Request(url, headers={
        "Accept": accept,
        "Authorization": f"Bearer {token}",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "anland-package-repository-publisher",
    })
    opener = build_opener(SafeGitHubRedirectHandler())
    try:
        with opener.open(request, timeout=60) as response:
            return response.read()
    except (HTTPError, URLError) as error:
        raise RuntimeError(f"GitHub API request failed for {url}: {error}") from error


def list_releases(repository: str, token: str) -> list[dict[str, Any]]:
    releases: list[dict[str, Any]] = []
    page = 1
    while True:
        url = f"{API_BASE}/repos/{repository}/releases?per_page=100&page={page}"
        batch = json.loads(api_request(url, token))
        if not batch:
            break
        releases.extend(batch)
        if len(batch) < 100:
            break
        page += 1
    return [release for release in releases if not release.get("draft")]


def find_asset(release: dict[str, Any], asset_name: str) -> dict[str, Any] | None:
    matches = [asset for asset in release.get("assets", []) if asset.get("name") == asset_name]
    if len(matches) > 1:
        raise ValueError(f"Release {release['tag_name']} has duplicate asset {asset_name!r}")
    return matches[0] if matches else None


def load_manifest(release: dict[str, Any], token: str, manifest_name: str) -> dict[str, Any] | None:
    asset = find_asset(release, manifest_name)
    if asset is None:
        return None
    raw = api_request(asset["url"], token, accept="application/octet-stream")
    try:
        return json.loads(raw)
    except json.JSONDecodeError as error:
        raise ValueError(f"Release {release['tag_name']} has an invalid release manifest") from error


def dpkg_version_compare(left: str, right: str) -> int:
    if left == right:
        return 0
    for operator, result in (("gt", 1), ("lt", -1)):
        process = subprocess.run(
            ["dpkg", "--compare-versions", left, operator, right],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if process.returncode == 0:
            return result
        if process.returncode > 1:
            raise ValueError(f"dpkg cannot compare package versions {left!r} and {right!r}")
    raise ValueError(f"dpkg returned no ordering for package versions {left!r} and {right!r}")


def record_release_packages(
    releases: list[dict[str, Any]],
    token: str,
    config: dict[str, Any],
) -> dict[tuple[str, str, str, str, str], dict[str, Any]]:
    manifest_name = config["release_manifest_asset"]
    latest: dict[tuple[str, str, str, str, str], dict[str, Any]] = {}

    for release in releases:
        has_debs = any(asset.get("name", "").endswith(".deb") for asset in release.get("assets", []))
        manifest = load_manifest(release, token, manifest_name)
        if manifest is None:
            if has_debs:
                raise ValueError(f"Release {release['tag_name']} contains .deb files but has no manifest")
            continue
        if manifest.get("schema_version") != 1:
            raise ValueError(f"Release {release['tag_name']} uses an unsupported manifest schema")
        if manifest.get("tag") != release.get("tag_name"):
            raise ValueError(f"Release tag and manifest tag differ for {release['tag_name']}")

        target_info = manifest.get("target", {})
        target_key = f"{target_info.get('distribution')}/{target_info.get('suite')}"
        target = config["targets"].get(target_key)
        if target is None or target.get("repository_backend") != "apt":
            # Leave non-APT targets to their own repository backend.
            continue
        if (target_info.get("component") != target["component"]
                or target_info.get("architecture") != target["architecture"]):
            raise ValueError(f"Release {release['tag_name']} target metadata conflicts with configuration")
        source_package = manifest.get("source_package")
        configured_package = target.get("packages", {}).get(source_package)
        if configured_package is None:
            raise ValueError(f"Release {release['tag_name']} names an unconfigured source package")
        if manifest.get("release_package") != configured_package.get("release_package"):
            raise ValueError(f"Release {release['tag_name']} primary package conflicts with configuration")
        if not isinstance(manifest.get("packages"), list) or not manifest["packages"]:
            raise ValueError(f"Release {release['tag_name']} contains no binary package records")

        primary_package = manifest.get("release_package")
        primary_version: str | None = None
        manifest_filenames = [package.get("filename", "") for package in manifest["packages"]]
        if len(manifest_filenames) != len(set(manifest_filenames)):
            raise ValueError(f"Release {release['tag_name']} has duplicate package filenames")
        release_deb_names = {
            asset.get("name", "") for asset in release.get("assets", [])
            if asset.get("name", "").endswith(".deb")
        }
        if release_deb_names != set(manifest_filenames):
            raise ValueError(f"Release {release['tag_name']} .deb assets differ from its manifest")
        checksum = manifest.get("checksums", {})
        checksum_asset = find_asset(release, "sha256sums.txt")
        if (checksum_asset is None
                or checksum.get("filename") != "sha256sums.txt"
                or checksum_asset.get("size") != checksum.get("size")
                or checksum_asset.get("digest") != f"sha256:{checksum.get('sha256')}"):
            raise ValueError(f"Release {release['tag_name']} has an invalid sha256sums.txt asset")
        seen_packages: set[tuple[str, str]] = set()
        for package in manifest["packages"]:
            name = package.get("package", "")
            version = package.get("version", "")
            architecture = package.get("architecture", "")
            asset_name = package.get("filename", "")
            digest = package.get("sha256", "")
            asset = find_asset(release, asset_name)
            if asset is None:
                raise ValueError(f"Release {release['tag_name']} is missing asset {asset_name!r}")
            if asset.get("size") != package.get("size"):
                raise ValueError(f"Release asset size differs from manifest for {asset_name}")
            if asset.get("digest") != f"sha256:{digest}":
                raise ValueError(f"Release asset SHA-256 differs from manifest for {asset_name}")
            if package.get("asset_url") != asset.get("browser_download_url"):
                raise ValueError(f"Release asset URL differs from manifest for {asset_name}")
            if architecture not in {target["architecture"], "all"}:
                raise ValueError(f"Release {release['tag_name']} has unsupported architecture {architecture!r}")
            if (not name or not version or not digest or not isinstance(package.get("control"), dict)
                    or Path(asset_name).name != asset_name or not asset_name.endswith(".deb")
                    or any(character.isspace() for character in asset_name)):
                raise ValueError(f"Release {release['tag_name']} contains an incomplete package record")
            if (package["control"].get("Package") != name
                    or package["control"].get("Version") != version
                    or package["control"].get("Architecture") != architecture):
                raise ValueError(f"Release control fields disagree with package metadata for {asset_name}")
            if name == primary_package:
                primary_version = version

            package_identity = (name, architecture)
            if package_identity in seen_packages:
                raise ValueError(f"Release {release['tag_name']} repeats package {name}/{architecture}")
            seen_packages.add(package_identity)
            if not asset.get("browser_download_url", "").startswith("https://github.com/"):
                raise ValueError(f"Release asset has an unexpected download URL: {asset_name}")

            key = (
                target_info["distribution"],
                target_info["suite"],
                target_info["component"],
                name,
                architecture,
            )
            candidate = {
                "distribution": target_info["distribution"],
                "suite": target_info["suite"],
                "component": target_info["component"],
                "package": name,
                "version": version,
                "architecture": architecture,
                "filename": asset_name,
                "size": package["size"],
                "sha256": digest,
                "control": package["control"],
                "asset_url": asset["browser_download_url"],
                "tag": release["tag_name"],
                "created_at": release.get("created_at", ""),
            }
            current = latest.get(key)
            if current is None:
                latest[key] = candidate
                continue
            order = dpkg_version_compare(version, current["version"])
            if order > 0:
                latest[key] = candidate
            elif order == 0:
                if digest != current["sha256"]:
                    raise ValueError(
                        "conflicting assets have the same package version: "
                        f"{name} {version} for {target_key}"
                    )
                if (candidate["created_at"], candidate["tag"]) > (current["created_at"], current["tag"]):
                    latest[key] = candidate

        if primary_version is None:
            raise ValueError(f"Release {release['tag_name']} has no primary binary {primary_package!r}")
        expected_tag_version = primary_version.replace(":", "_")
        expected_tag = (
            f"{target_info['distribution']}/{target_info['suite']}/"
            f"{manifest['source_package']}/{expected_tag_version}"
        )
        if release["tag_name"] != expected_tag:
            raise ValueError(f"Release tag does not match package version: expected {expected_tag}")

    return latest


def format_control(fields: dict[str, str]) -> bytes:
    output: list[str] = []
    for key, value in fields.items():
        lines = str(value).split("\n")
        output.append(f"{key}: {lines[0]}")
        output.extend(f" {line}" for line in lines[1:])
    return ("\n".join(output) + "\n").encode("utf-8")


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def apt_pool_filename(tag: str, filename: str) -> str:
    path = f"pool/{tag}/{filename}"
    if re.fullmatch(r"[A-Za-z0-9/._-]+", path):
        return path

    # Avoid escapes such as APT's %2b that Pages may not match in _redirects.
    # Hash the full path so each Release asset keeps its own redirect target.
    path_id = hashlib.sha256(path.encode("utf-8")).hexdigest()
    return f"pool/by-path/{path_id}.deb"


def write_indexes(site: Path, config: dict[str, Any], packages: dict[tuple[str, str, str, str, str], dict[str, Any]]) -> None:
    redirects: dict[str, str] = {}
    suite_targets: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for target in config["targets"].values():
        if target.get("repository_backend") == "apt":
            key = (target["distribution"], target["suite"])
            suite_targets.setdefault(key, []).append(target)

    for (distribution, suite), targets in sorted(suite_targets.items()):
        suite_root = site / distribution / "dists" / suite
        indexed_files: list[Path] = []
        seen_indexes: set[tuple[str, str]] = set()
        components: set[str] = set()
        architectures: set[str] = set()

        for target in sorted(targets, key=lambda item: (item["component"], item["architecture"])):
            component = target["component"]
            architecture = target["architecture"]
            index_key = (component, architecture)
            if index_key in seen_indexes:
                raise ValueError(
                    f"duplicate APT index target for {distribution}/{suite}: "
                    f"{component}/binary-{architecture}"
                )
            seen_indexes.add(index_key)
            components.add(component)
            architectures.add(architecture)

            index_dir = suite_root / component / f"binary-{architecture}"
            index_dir.mkdir(parents=True, exist_ok=True)
            index_items = [
                package for key, package in packages.items()
                if key[:3] == (distribution, suite, component)
                and key[4] in {architecture, "all"}
            ]
            index_items.sort(key=lambda item: (item["package"], item["architecture"], item["version"]))
            stanzas: list[bytes] = []
            for package in index_items:
                apt_filename = apt_pool_filename(package["tag"], package["filename"])
                control = dict(package["control"])
                control["Filename"] = apt_filename
                control["Size"] = str(package["size"])
                control["SHA256"] = package["sha256"]
                stanzas.append(format_control(control).rstrip(b"\n") + b"\n")

                redirect_source = f"/{distribution}/{apt_filename}"
                redirect_url = package["asset_url"]
                if any(character.isspace() for character in redirect_source + redirect_url):
                    raise ValueError(f"redirect path or URL contains whitespace: {redirect_source}")
                existing = redirects.get(redirect_source)
                if existing is not None and existing != redirect_url:
                    raise ValueError(f"conflicting redirect mappings for {redirect_source}")
                redirects[redirect_source] = redirect_url

            packages_data = b"\n\n".join(stanzas)
            packages_path = index_dir / "Packages"
            packages_path.write_bytes(packages_data)
            compressed_path = index_dir / "Packages.gz"
            with compressed_path.open("wb") as compressed_file:
                with gzip.GzipFile(fileobj=compressed_file, mode="wb", mtime=0) as archive:
                    archive.write(packages_data)
            indexed_files.extend((packages_path, compressed_path))

        release_fields = [
            "Origin: Anland",
            "Label: Anland",
            f"Suite: {suite}",
            f"Codename: {suite}",
            "Date: " + format_datetime(datetime.now(timezone.utc), usegmt=True),
            "Architectures: " + " ".join(sorted(architectures)),
            "Components: " + " ".join(sorted(components)),
            "SHA256:",
        ]
        for indexed_file in sorted(indexed_files):
            relative_path = indexed_file.relative_to(suite_root).as_posix()
            release_fields.append(
                f" {sha256_file(indexed_file)} {indexed_file.stat().st_size} {relative_path}"
            )
        release_path = suite_root / "Release"
        release_path.write_text("\n".join(release_fields) + "\n", encoding="utf-8")

    if len(redirects) > REDIRECT_LIMIT:
        raise ValueError(
            f"generated {len(redirects)} Cloudflare Pages redirects; static-rule limit is {REDIRECT_LIMIT}"
        )
    if len(redirects) >= 1800:
        print(f"Warning: generated {len(redirects)} of {REDIRECT_LIMIT} available static redirects", file=sys.stderr)
    redirects_path = site / "_redirects"
    redirects_path.write_text(
        "".join(f"{source} {target} 302\n" for source, target in sorted(redirects.items())),
        encoding="utf-8",
    )
    (site / "index.html").write_text(
        "<!doctype html>\n<html lang=\"en\"><meta charset=\"utf-8\">"
        "<title>Anland APT repositories</title><body>"
        "<h1>Anland APT repositories</h1>"
        "<p>Signed package indexes are available under the distribution paths.</p>"
        "</body></html>\n",
        encoding="utf-8",
    )


def signing_identity(private_key: str, passphrase: str, site: Path) -> str:
    with tempfile.TemporaryDirectory(prefix="anland-gpg-") as home:
        home_path = Path(home)
        home_path.chmod(0o700)
        environment = os.environ.copy()
        environment["GNUPGHOME"] = str(home_path)
        imported = subprocess.run(
            ["gpg", "--batch", "--import"],
            input=private_key,
            text=True,
            capture_output=True,
            env=environment,
            check=False,
        )
        if imported.returncode:
            raise RuntimeError("cannot import APT signing key")
        listing = subprocess.check_output(
            ["gpg", "--batch", "--with-colons", "--list-secret-keys"],
            text=True,
            env=environment,
        )
        fingerprints: list[str] = []
        expect_primary_fingerprint = False
        for line in listing.splitlines():
            fields = line.split(":")
            if fields[0] == "sec":
                expect_primary_fingerprint = True
            elif fields[0] == "ssb":
                expect_primary_fingerprint = False
            elif fields[0] == "fpr" and expect_primary_fingerprint:
                fingerprints.append(fields[9])
                expect_primary_fingerprint = False
        if len(fingerprints) != 1:
            raise ValueError("APT_SIGNING_PRIVATE_KEY must contain exactly one primary secret key")
        fingerprint = fingerprints[0]
        public_key_path = site / "keys" / "anland-archive-keyring.gpg"
        public_key_path.parent.mkdir(parents=True, exist_ok=True)
        public_key = subprocess.check_output(
            ["gpg", "--batch", "--export", fingerprint], env=environment
        )
        public_key_path.write_bytes(public_key)
        public_key_path.chmod(0o644)

        for release_file in sorted(site.glob("*/dists/*/Release")):
            input_passphrase = (passphrase + "\n").encode("utf-8")
            clearsign = subprocess.run(
                [
                    "gpg", "--batch", "--yes", "--pinentry-mode", "loopback",
                    "--passphrase-fd", "0", "--local-user", fingerprint,
                    "--digest-algo", "SHA256", "--clearsign",
                    "--output", str(release_file.parent / "InRelease"), str(release_file),
                ],
                input=input_passphrase,
                capture_output=True,
                env=environment,
                check=False,
            )
            if clearsign.returncode:
                raise RuntimeError("cannot create APT InRelease signature")
            detached = subprocess.run(
                [
                    "gpg", "--batch", "--yes", "--pinentry-mode", "loopback",
                    "--passphrase-fd", "0", "--local-user", fingerprint,
                    "--digest-algo", "SHA256", "--detach-sign",
                    "--output", str(release_file.parent / "Release.gpg"), str(release_file),
                ],
                input=input_passphrase,
                capture_output=True,
                env=environment,
                check=False,
            )
            if detached.returncode:
                raise RuntimeError("cannot create detached APT Release signature")
    return fingerprint


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--output-directory", type=Path, required=True)
    args = parser.parse_args()

    config = json.loads(args.config.read_text(encoding="utf-8"))
    repository = os.environ.get("GITHUB_REPOSITORY", "")
    token = os.environ.get("GH_TOKEN", "")
    private_key = os.environ.get("APT_SIGNING_PRIVATE_KEY", "")
    passphrase = os.environ.get("APT_SIGNING_PASSPHRASE", "")
    if repository != config["repository"]:
        raise ValueError(f"workflow repository {repository!r} does not match configured repository")
    if not token:
        raise ValueError("GH_TOKEN is required")
    if not private_key.strip():
        raise ValueError("APT_SIGNING_PRIVATE_KEY repository secret is empty")

    site = args.output_directory
    site.mkdir(parents=True, exist_ok=True)
    if any(site.iterdir()):
        raise ValueError(f"APT output directory must be empty: {site}")

    releases = list_releases(repository, token)
    packages = record_release_packages(releases, token, config)
    write_indexes(site, config, packages)
    fingerprint = signing_identity(private_key, passphrase, site)
    print(f"Generated signed APT indexes in {site} with key {fingerprint}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, KeyError, json.JSONDecodeError, ValueError, RuntimeError,
            subprocess.SubprocessError) as error:
        print(f"publish_apt: {error}", file=sys.stderr)
        raise SystemExit(1)
