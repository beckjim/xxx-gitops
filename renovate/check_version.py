#!/usr/bin/env python3
"""Check a pinned Renovate image against the latest stable GitHub release."""
import json
import os
import re
import sys
from urllib.error import URLError
from urllib.request import Request, urlopen

VERSION_RE = re.compile(r"v?(\d+)\.(\d+)\.(\d+)")


def check_version(image):
    tag = image.rsplit("/", 1)[-1].partition(":")[2]
    current = VERSION_RE.fullmatch(tag)
    if not current:
        print("Renovate version check skipped: the image must have a stable X.Y.Z tag.")
        return 0

    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "xxx-gitops-renovate-scan",
    }
    token = os.environ.get("RENOVATE_GITHUB_COM_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = Request(
        "https://api.github.com/repos/renovatebot/renovate/releases/latest",
        headers=headers,
    )
    try:
        with urlopen(request, timeout=10) as response:
            release = json.load(response)
    except (URLError, TimeoutError, json.JSONDecodeError) as error:
        print(f"WARNING: Could not check the latest Renovate release: {error}", file=sys.stderr)
        return 1

    latest = VERSION_RE.fullmatch(str(release.get("tag_name", ""))) if isinstance(release, dict) else None
    if latest is None or release.get("draft") or release.get("prerelease"):
        print("WARNING: GitHub did not return a stable Renovate release.", file=sys.stderr)
        return 1

    current_version = tuple(map(int, current.groups()))
    latest_version = tuple(map(int, latest.groups()))
    if latest_version > current_version:
        print(f"Renovate update available: {tag} -> {latest.group()}")
        print(f"Release notes: https://github.com/renovatebot/renovate/releases/tag/{latest.group()}")
        print("The scan will still use the configured image; update RENOVATE_IMAGE or the pin in scan.sh to upgrade.")
    elif latest_version == current_version:
        print(f"Renovate {tag} is up to date.")
    else:
        print(f"Renovate {tag} is newer than the latest stable release ({latest.group()}).")
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit("Usage: check_version.py <renovate-image>")
    sys.exit(check_version(sys.argv[1]))
