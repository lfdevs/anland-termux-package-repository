#!/usr/bin/env python3
"""Validate a distribution/suite/package selection and expose its metadata."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path
from typing import Any


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path, default=Path("config/targets.json"))
    parser.add_argument("--distribution", required=True)
    parser.add_argument("--suite", required=True)
    parser.add_argument("--package", required=True)
    parser.add_argument("--ref", required=True)
    args = parser.parse_args()

    if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", args.distribution):
        parser.error("distribution contains unsupported characters")
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", args.suite):
        parser.error("suite contains unsupported characters")
    if not args.ref or args.ref != args.ref.strip() or "\n" in args.ref or "\r" in args.ref:
        parser.error("ref must be a non-empty Git branch, tag, or commit")
    if args.ref.startswith("-") or not re.fullmatch(r"[A-Za-z0-9._/+@{}-]+", args.ref):
        parser.error("ref contains unsupported characters")

    try:
        config: dict[str, Any] = json.loads(args.config.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        parser.error(f"cannot read target configuration: {error}")

    target_key = f"{args.distribution}/{args.suite}"
    target = config.get("targets", {}).get(target_key)
    if target is None:
        configured = ", ".join(sorted(config.get("targets", {})))
        parser.error(f"unsupported target {target_key!r}; configured targets: {configured}")
    package_config = target.get("packages", {}).get(args.package)
    if package_config is None:
        parser.error(f"unsupported package {args.package!r} for {target_key}")

    result: dict[str, str] = {
        "distribution": target["distribution"],
        "suite": target["suite"],
        "component": target["component"],
        "architecture": target["architecture"],
        "build_kind": target["build_kind"],
        "repository_backend": target.get("repository_backend", "apt"),
        "package": args.package,
        "release_package": package_config["release_package"],
        "build_package": package_config.get("build_package", args.package),
        "ref": args.ref,
        "repository": config["repository"],
        "pages_branch": config["pages_branch"],
        "apt_base_url": config["apt_base_url"],
        "release_manifest_asset": config["release_manifest_asset"],
    }
    if target["build_kind"] == "termux":
        result["source_repository"] = target["source_repository"]
        result["recommended_ref"] = target.get("recommended_refs", {}).get(args.package, "")
    else:
        result["source_repository"] = target["source_repository_template"].format(package=args.package)
        result["container_image"] = target["container_image"]
        result["recommended_ref"] = ""

    output_path = os.environ.get("GITHUB_OUTPUT")
    if output_path:
        with open(output_path, "a", encoding="utf-8") as stream:
            for key, value in result.items():
                stream.write(f"{key}={value}\n")
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (KeyError, ValueError) as error:
        print(f"resolve_target: {error}", file=sys.stderr)
        raise SystemExit(1)
