from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from http.client import IncompleteRead
import json
import math
import os
from pathlib import Path
import random
import re
from ssl import SSLEOFError
import sys
import tempfile
from threading import Lock
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import Request, urlopen

RISKS = ("stable", "candidate", "beta", "edge")
USER_AGENT = "snap-status/0.1 (+https://github.com/popey/snap-status)"
REQUEST_ATTEMPTS = 5
STORE_WORKERS = 3
STORE_REQUEST_INTERVAL = 1.0


class RequestPacer:
    """Share request spacing and server cooldowns across collector threads."""

    def __init__(self, interval: float):
        self.interval = interval
        self._next_request = 0.0
        self._lock = Lock()

    def wait(self) -> None:
        while True:
            with self._lock:
                now = time.monotonic()
                delay = self._next_request - now
                if delay <= 0:
                    self._next_request = now + self.interval
                    return
            # Recheck after sleeping: another worker may extend the cooldown.
            time.sleep(delay)

    def defer(self, delay: float) -> None:
        with self._lock:
            self._next_request = max(self._next_request, time.monotonic() + delay)


STORE_PACER = RequestPacer(STORE_REQUEST_INTERVAL)


def retry_after_seconds(value: str | None) -> float:
    if not value:
        return 0.0
    try:
        seconds = float(value)
    except ValueError:
        try:
            seconds = parsedate_to_datetime(value).timestamp() - time.time()
        except (TypeError, ValueError, OverflowError):
            return 0.0
    return max(0.0, seconds) if math.isfinite(seconds) else 0.0


def _natural_key(value: str) -> list[tuple[int, Any]]:
    tokens = re.findall(r"\d+|[a-z]+", value.lower().lstrip("v"))
    return [(1, int(token)) if token.isdigit() else (0, token) for token in tokens]


def collapse_channels(channel_map: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    grouped: dict[str, list[str]] = {risk: [] for risk in RISKS}
    for entry in channel_map:
        channel = entry.get("channel") or {}
        risk = channel.get("risk")
        track = channel.get("track") or str(channel.get("name", "")).split("/", 1)[0]
        version = entry.get("version")
        if risk in grouped and track == "latest" and version:
            grouped[risk].append(str(version))

    result: dict[str, dict[str, Any]] = {}
    for risk, values in grouped.items():
        if not values:
            result[risk] = {"version": None, "versions": []}
            continue
        counts = Counter(values)
        primary = max(counts, key=lambda value: (counts[value], _natural_key(value)))
        variants = [primary] + sorted(
            (value for value in counts if value != primary), key=_natural_key, reverse=True
        )
        result[risk] = {"version": primary, "versions": variants}
    return result


def merge_inventory(configured: list[dict[str, Any]], discovered: list[str]) -> list[dict[str, Any]]:
    by_name = {entry["name"]: dict(entry) for entry in configured}
    for name in discovered:
        by_name.setdefault(name, {"name": name})
    return [by_name[name] for name in sorted(by_name)]


def tracking_for_entry(entry: dict[str, Any]) -> dict[str, str]:
    tracking = dict(entry.get("tracking") or {"mode": "automatic"})
    for key, value in tracking.items():
        if not isinstance(key, str) or not isinstance(value, str):
            raise ValueError(f"Tracking metadata {key!r} for {entry['name']} must be a string")
    if tracking.get("mode") not in {"automatic", "manual", "static"}:
        raise ValueError(f"Unsupported tracking mode for {entry['name']}: {tracking.get('mode')}")
    return tracking


def parse_upstream_payload(provider: str, payload: dict[str, Any]) -> str:
    if provider in {"github", "codeberg"}:
        value = payload.get("tag_name") or payload.get("name")
    elif provider == "npm":
        value = payload.get("version")
    else:
        raise ValueError(f"Unsupported upstream provider: {provider}")
    if not value:
        raise ValueError(f"No version in {provider} response")
    value = str(value)
    if not re.search(r"\d", value):
        raise ValueError(f"Non-version tag in {provider} response: {value}")
    return value


def request_json(url: str, headers: dict[str, str] | None = None) -> Any:
    is_store = urlsplit(url).hostname == "api.snapcraft.io"
    merged = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    if headers:
        merged.update(headers)
    for attempt in range(REQUEST_ATTEMPTS):
        if is_store:
            STORE_PACER.wait()
        delay = 2 ** attempt
        try:
            with urlopen(Request(url, headers=merged), timeout=30) as response:
                return json.load(response)
        except HTTPError as error:
            retry_after = retry_after_seconds(
                error.headers.get("Retry-After") if error.headers else None
            )
            if is_store and error.code == 429:
                # A runner can already be rate-limited at the initial lookup.
                # Pause all workers, including when this request has no retries left.
                delay = max(min(30 * 2 ** attempt, 120), retry_after)
                STORE_PACER.defer(delay + random.uniform(0, 0.5))
                print(
                    f"Snap Store HTTP 429 (attempt {attempt + 1}/{REQUEST_ATTEMPTS}); "
                    f"pausing Store requests for {delay:.1f}s",
                    file=sys.stderr,
                )
                if attempt == REQUEST_ATTEMPTS - 1:
                    raise
                continue
            if error.code not in {429, 500, 502, 503, 504} or attempt == REQUEST_ATTEMPTS - 1:
                raise
            delay = max(delay, retry_after)
        except (URLError, TimeoutError, ConnectionError, IncompleteRead, SSLEOFError):
            # urllib wraps connection/TLS failures in URLError; response reads
            # can also raise timeouts, connection errors, or incomplete reads.
            if attempt == REQUEST_ATTEMPTS - 1:
                raise
        time.sleep(delay + random.uniform(0, 0.5))
    raise AssertionError("retry loop exhausted")


def discover_store_snaps(publisher: str) -> list[str]:
    payload = request_json(
        f"https://api.snapcraft.io/v2/snaps/find?publisher={quote(publisher)}",
        {"Snap-Device-Series": "16"},
    )
    return sorted(item["name"] for item in payload.get("results", []))


def fetch_store_snap(name: str) -> dict[str, Any]:
    empty = {risk: {"version": None, "versions": []} for risk in RISKS}
    try:
        payload = request_json(
            f"https://api.snapcraft.io/v2/snaps/info/{quote(name)}",
            {"Snap-Device-Series": "16"},
        )
    except HTTPError as error:
        if error.code == 404:
            return {
                "title": name,
                "storeUrl": f"https://snapcraft.io/{name}",
                "channels": empty,
                "storeError": "Not currently published",
            }
        raise
    snap = payload.get("snap") or {}
    return {
        "title": snap.get("title") or name,
        "storeUrl": snap.get("store-url") or f"https://snapcraft.io/{name}",
        "channels": collapse_channels(payload.get("channel-map") or []),
        "storeError": None,
    }


def fetch_upstream(config: dict[str, Any] | None) -> dict[str, Any]:
    if not config:
        return {"version": None, "url": None, "error": "Upstream not configured"}
    provider = config["provider"]
    token = os.environ.get("GITHUB_TOKEN")
    try:
        if provider == "github":
            repo = config["repo"]
            headers = {"Accept": "application/vnd.github+json"}
            if token:
                headers["Authorization"] = f"Bearer {token}"
            try:
                payload = request_json(f"https://api.github.com/repos/{repo}/releases/latest", headers)
            except HTTPError as error:
                if error.code != 404:
                    raise
                tags = request_json(f"https://api.github.com/repos/{repo}/tags?per_page=1", headers)
                if not tags:
                    raise ValueError("No releases or tags found")
                payload = {"tag_name": tags[0]["name"]}
            return {
                "version": parse_upstream_payload(provider, payload),
                "url": f"https://github.com/{repo}/releases",
                "error": None,
            }
        if provider == "codeberg":
            repo = config["repo"]
            payload = request_json(f"https://codeberg.org/api/v1/repos/{repo}/releases/latest")
            return {
                "version": parse_upstream_payload(provider, payload),
                "url": f"https://codeberg.org/{repo}/releases",
                "error": None,
            }
        if provider == "npm":
            package = config["package"]
            payload = request_json(f"https://registry.npmjs.org/{quote(package, safe='')}/latest")
            return {
                "version": parse_upstream_payload(provider, payload),
                "url": f"https://www.npmjs.com/package/{package}",
                "error": None,
            }
        raise ValueError(f"Unsupported provider: {provider}")
    except Exception as error:  # each snap should fail independently
        return {"version": None, "url": None, "error": str(error)}


def collect_snap(entry: dict[str, Any]) -> dict[str, Any]:
    name = entry["name"]
    tracking = tracking_for_entry(entry)
    try:
        store = fetch_store_snap(name)
    except Exception as error:
        store = {
            "title": name,
            "storeUrl": f"https://snapcraft.io/{name}",
            "channels": {risk: {"version": None, "versions": []} for risk in RISKS},
            "storeError": str(error),
        }
    if tracking["mode"] == "automatic":
        upstream = fetch_upstream(entry.get("upstream"))
    else:
        upstream = {"version": None, "url": tracking.get("url"), "error": None}
    result = {
        "name": name,
        "title": entry.get("title") or store["title"],
        "storeUrl": store["storeUrl"],
        "channels": store["channels"],
        "storeError": store["storeError"],
        "upstream": upstream,
    }
    if tracking["mode"] != "automatic":
        result["tracking"] = tracking
    return result


def collect(config_path: Path) -> dict[str, Any]:
    config = json.loads(config_path.read_text())
    discovered = discover_store_snaps(config["publisher"])
    inventory = merge_inventory(config["snaps"], discovered)
    snaps: list[dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=STORE_WORKERS) as pool:
        futures = {pool.submit(collect_snap, entry): entry for entry in inventory}
        for future in as_completed(futures):
            entry = futures[future]
            name = entry["name"]
            try:
                snaps.append(future.result())
            except Exception as error:
                tracking = tracking_for_entry(entry)
                snaps.append({
                    "name": name,
                    "title": name,
                    "storeUrl": f"https://snapcraft.io/{name}",
                    "channels": {risk: {"version": None, "versions": []} for risk in RISKS},
                    "storeError": str(error),
                    "upstream": {
                        "version": None,
                        "url": tracking.get("url") if tracking["mode"] != "automatic" else None,
                        "error": "Collection failed" if tracking["mode"] == "automatic" else None,
                    },
                    "tracking": tracking,
                })
    snaps.sort(key=lambda item: item["title"].casefold())
    return {
        "generatedAt": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "publisher": config["publisher"],
        "count": len(snaps),
        "snaps": snaps,
    }


def validate_collection(payload: dict[str, Any], max_store_failure_ratio: float = 0.1) -> None:
    """Reject broadly degraded snapshots so they cannot replace healthy production data."""
    snaps = payload["snaps"]
    failures = [item for item in snaps if item["storeError"]]
    allowed = max(2, math.floor(len(snaps) * max_store_failure_ratio))
    if len(failures) > allowed:
        examples = "; ".join(
            f"{item['name']}: {item['storeError']}" for item in failures[:5]
        )
        raise RuntimeError(
            f"Store data quality gate failed: {len(failures)}/{len(snaps)} requests failed "
            f"(allowed {allowed}; examples: {examples})"
        )


def write_atomic(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False) as handle:
        json.dump(payload, handle, indent=2)
        handle.write("\n")
        temp_path = Path(handle.name)
    temp_path.replace(path)


def main() -> None:
    parser = argparse.ArgumentParser(description="Collect Snap Store and upstream versions")
    parser.add_argument("--config", type=Path, default=Path("config/snaps.json"))
    parser.add_argument("--output", type=Path, default=Path("public/data.json"))
    args = parser.parse_args()
    payload = collect(args.config)
    validate_collection(payload)
    write_atomic(args.output, payload)
    errors = sum(
        bool(item["storeError"] or item["upstream"]["error"])
        for item in payload["snaps"]
    )
    print(f"Collected {payload['count']} snaps ({errors} with incomplete data) -> {args.output}")


if __name__ == "__main__":
    main()
