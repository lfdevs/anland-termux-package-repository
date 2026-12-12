#!/usr/bin/env python3
"""Validate built Debian packages and write the portable release manifest."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

EXCLUDED_SUFFIXES = ("-dev", "-dbgsym", "-dbg", "-tests", "-test")
PACKAGE_NAME = re.compile(r"[a-z0-9][a-z0-9+.-]*\Z")


def parse_control(text: str) -> dict[str, str]:
    fields: dict[str, str] = {}
    current: str | None = None
    for line in text.splitlines():
        if not line:
            continue
        if line[0].isspace():
            if current is None:
                raise ValueError("control data starts with a continuation line")
            fields[current] += "\n" + line[1:]
            continue
        key, separator, value = line.partition(":")
        if not separator or not key:
            raise ValueError(f"malformed control field: {line!r}")
        current = key
        fields[key] = value.lstrip()
    return fields


def is_publishable(fields: dict[str, str]) -> bool:
    name = fields.get("Package", "").lower()
    return not any(name.endswith(suffix) for suffix in EXCLUDED_SUFFIXES)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def write_json(path: Path, data: Any) -> None:
    path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--distribution", required=True)
    parser.add_argument("--suite", required=True)
    parser.add_argument("--component", required=True)
    parser.add_argument("--architecture", required=True)
    parser.add_argument("--package", required=True)
    parser.add_argument("--release-package", required=True)
    parser.add_argument("--ref", required=True)
    parser.add_argument("--input-directory", type=Path, required=True)
    args = parser.parse_args()

    config = json.loads(args.config.read_text(encoding="utf-8"))
    target_key = f"{args.distribution}/{args.suite}"
    target = config["targets"][target_key]
    package_config = target["packages"][args.package]
    if (target["component"] != args.component
            or target["architecture"] != args.architecture
            or package_config["release_package"] != args.release_package):
        raise ValueError("resolved target metadata changed before package validation")

    input_directory: Path = args.input_directory
    metadata_path = input_directory / "build-metadata.json"
    build_metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    if build_metadata.get("requested_package") != args.package:
        raise ValueError("build metadata does not match the requested package")
    repositories = build_metadata.get("repositories")
    if not isinstance(repositories, list) or not repositories:
        raise ValueError("build metadata has no source repository commits")
    if any(repository.get("ref") != args.ref for repository in repositories):
        raise ValueError("a source checkout did not use the requested ref")

    deb_files = sorted(input_directory.glob("*.deb"))
    if not deb_files:
        raise ValueError("the build output contains no .deb files")

    package_records: list[dict[str, Any]] = []
    primary: dict[str, Any] | None = None
    for deb in deb_files:
        control_text = subprocess.check_output(
            ["dpkg-deb", "--field", str(deb)], text=True
        )
        control = parse_control(control_text)
        name = control.get("Package", "")
        version = control.get("Version", "")
        architecture = control.get("Architecture", "")
        if not PACKAGE_NAME.fullmatch(name):
            raise ValueError(f"invalid or missing Package field in {deb.name}")
        if not version or any(character.isspace() for character in version):
            raise ValueError(f"invalid or missing Version field in {deb.name}")
        version_check = subprocess.run(
            ["dpkg", "--validate-version", version], check=False,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        if version_check.returncode:
            raise ValueError(f"invalid Debian version in {deb.name}: {version!r}")
        if architecture not in {args.architecture, "all"}:
            raise ValueError(
                f"{deb.name} has architecture {architecture!r}; "
                f"expected {args.architecture!r} or 'all'"
            )
        if not is_publishable(control):
            deb.unlink()
            continue

        source_field = control.get("Source", "").strip()
        source_name = source_field.split(maxsplit=1)[0] if source_field else name
        record = {
            "package": name,
            "source_package": source_name,
            "version": version,
            "architecture": architecture,
            "filename": deb.name,
            "size": deb.stat().st_size,
            "sha256": sha256_file(deb),
            "control": control,
            "asset_url": None,
        }
        package_records.append(record)
        if name == args.release_package:
            primary = record

    if primary is None:
        raise ValueError(f"no publishable {args.release_package!r} binary package was built")
    if build_metadata.get("build_kind") == "debian":
        source_version = build_metadata.get("source_version")
        if source_version != primary["version"]:
            raise ValueError(
                "built package version does not match debian/changelog: "
                f"{primary['version']!r} != {source_version!r}"
            )
    elif build_metadata.get("build_kind") != "termux":
        raise ValueError(f"unsupported build kind: {build_metadata.get('build_kind')!r}")

    names = [record["filename"] for record in package_records]
    if len(names) != len(set(names)):
        raise ValueError("duplicate .deb asset filenames")
    package_keys = [(record["package"], record["architecture"]) for record in package_records]
    if len(package_keys) != len(set(package_keys)):
        raise ValueError("the build produced duplicate binary package/architecture entries")

    tag_version = primary["version"].replace(":", "_")
    tag = f"{args.distribution}/{args.suite}/{args.package}/{tag_version}"
    check = subprocess.run(
        ["git", "check-ref-format", f"refs/tags/{tag}"],
        check=False,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    if check.returncode:
        raise ValueError(f"package version cannot be represented in a Git tag: {tag!r}")

    checksum_lines = [
        f"{record['sha256']}  {record['filename']}"
        for record in sorted(package_records, key=lambda item: item["filename"])
    ]
    checksum_path = input_directory / "sha256sums.txt"
    checksum_path.write_text("\n".join(checksum_lines) + "\n", encoding="utf-8")
    manifest = {
        "schema_version": 1,
        "target": {
            "distribution": args.distribution,
            "suite": args.suite,
            "component": args.component,
            "architecture": args.architecture,
        },
        "source_package": args.package,
        "release_package": args.release_package,
        "tag": tag,
        "ref": args.ref,
        "repositories": repositories,
        "checksums": {
            "filename": checksum_path.name,
            "size": checksum_path.stat().st_size,
            "sha256": sha256_file(checksum_path),
        },
        "packages": sorted(package_records, key=lambda item: (item["package"], item["architecture"])),
    }
    write_json(input_directory / "release-manifest.json", manifest)
    print(json.dumps({"tag": tag, "package_count": len(package_records)}, sort_keys=True))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, KeyError, json.JSONDecodeError, ValueError, subprocess.CalledProcessError) as error:
        print(f"prepare_release: {error}", file=sys.stderr)
        raise SystemExit(1)
