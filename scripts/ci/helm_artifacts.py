#!/usr/bin/env python3
"""Resolve pinned Helm releases and download GitHub assets with fresh redirects."""

import argparse
import hashlib
import re
import time
import uuid
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlsplit, urlunsplit
from urllib.request import Request, urlopen

import yaml


def download(url):
    source = urlsplit(url)
    if source.scheme != "https" or not source.hostname:
        raise ValueError("Artifact sources must use HTTPS")
    release_asset = source.hostname == "github.com" and "/releases/download/" in source.path
    for attempt in range(3):
        target = url
        if release_asset:
            separator = "&" if source.query else ""
            query = f"{source.query}{separator}ci_download={uuid.uuid4().hex}"
            target = urlunsplit(source._replace(query=query))
        request = Request(target, headers={"Cache-Control": "no-cache", "User-Agent": "gitops-ci"})
        try:
            with urlopen(request, timeout=45) as response:
                if urlsplit(response.geturl()).scheme != "https":
                    raise ValueError("Artifact download redirected away from HTTPS")
                return response.read()
        except HTTPError as exc:
            # A cached GitHub redirect can point to an expired signed asset URL.
            retryable = exc.code == 429 or 500 <= exc.code <= 599 or (release_asset and exc.code == 618)
            if not retryable or attempt == 2:
                raise RuntimeError(f"Artifact download returned HTTP {exc.code} for {source.path}") from None
        except (URLError, TimeoutError):
            if attempt == 2:
                raise RuntimeError(f"Artifact download timed out or could not connect for {source.path}") from None
        time.sleep(2**attempt)


def chart_entry(repository, chart, version):
    index = yaml.safe_load(download(repository.rstrip("/") + "/index.yaml"))
    matches = [
        entry for entry in index["entries"].get(chart, [])
        if str(entry["version"]) == str(version)
    ]
    if len(matches) != 1:
        raise ValueError(f"Expected one index entry for {chart} {version}, found {len(matches)}")
    return matches[0]


def fetch_chart(repository, chart, version, destination):
    entry = chart_entry(repository, chart, version)
    digest = entry.get("digest", "").removeprefix("sha256:")
    if not re.fullmatch(r"[a-fA-F0-9]{64}", digest):
        raise ValueError(f"Missing SHA-256 for {chart} {version}")
    url = urljoin(repository.rstrip("/") + "/", entry["urls"][0])
    package = download(url)
    if hashlib.sha256(package).hexdigest() != digest.lower():
        raise ValueError(f"SHA-256 mismatch for {chart} {version}")
    destination.write_bytes(package)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    version = commands.add_parser("app-version")
    version.add_argument("repository")
    version.add_argument("chart")
    version.add_argument("version")
    asset = commands.add_parser("release-asset")
    asset.add_argument("url")
    asset.add_argument("destination", type=Path)
    args = parser.parse_args()
    if args.command == "app-version":
        entry = chart_entry(args.repository, args.chart, args.version)
        if not entry.get("appVersion"):
            parser.error("The chart index entry has no appVersion")
        print(entry["appVersion"])
    else:
        args.destination.write_bytes(download(args.url))


if __name__ == "__main__":
    main()
