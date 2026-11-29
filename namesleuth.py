#!/usr/bin/env python3
"""Best-effort asynchronous checks for public username profile URLs."""
from __future__ import annotations

import argparse
import asyncio
import csv
import hashlib
import html
import importlib.util
import io
import json
import os
import random
import re
import sqlite3
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
import zipfile
from collections import Counter
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Callable, Sequence
from urllib.parse import quote, urlsplit

import aiohttp

__version__ = "3.11.0"


@dataclass(frozen=True)
class Platform:
    name: str
    url_pattern: str
    subdomain: bool = False
    category: str = "social"


PLATFORMS: tuple[Platform, ...] = (
    Platform("GitHub", "https://github.com/{username}", category="developer"),
    Platform("Twitter/X", "https://x.com/{username}"),
    Platform("Instagram", "https://www.instagram.com/{username}/", category="creator"),
    Platform("Reddit", "https://www.reddit.com/user/{username}/"),
    Platform("TikTok", "https://www.tiktok.com/@{username}", category="creator"),
    Platform("Pinterest", "https://www.pinterest.com/{username}/", category="creator"),
    Platform("Tumblr", "https://{username}.tumblr.com/", subdomain=True, category="creator"),
    Platform("Medium", "https://medium.com/@{username}", category="publishing"),
    Platform("GitLab", "https://gitlab.com/{username}", category="developer"),
    Platform("Steam", "https://steamcommunity.com/id/{username}", category="gaming"),
    Platform("Twitch", "https://www.twitch.tv/{username}", category="gaming"),
    Platform("LinkedIn", "https://www.linkedin.com/in/{username}", category="professional"),
    Platform("Pastebin", "https://pastebin.com/u/{username}", category="developer"),
    Platform("WordPress", "https://{username}.wordpress.com/", subdomain=True, category="publishing"),
    Platform("Vimeo", "https://vimeo.com/{username}", category="creator"),
    Platform("BuyMeACoffee", "https://www.buymeacoffee.com/{username}", category="creator"),
    Platform("Facebook", "https://www.facebook.com/{username}"),
    Platform("YouTube", "https://www.youtube.com/@{username}", category="creator"),
    Platform("Threads", "https://www.threads.com/@{username}"),
    Platform("Bluesky", "https://bsky.app/profile/{username}"),
    Platform("Telegram", "https://t.me/{username}"),
    Platform("Snapchat", "https://www.snapchat.com/add/{username}", category="creator"),
    Platform("SoundCloud", "https://soundcloud.com/{username}", category="creator"),
    Platform("Behance", "https://www.behance.net/{username}", category="creator"),
    Platform("Dribbble", "https://dribbble.com/{username}", category="creator"),
    Platform("Patreon", "https://www.patreon.com/{username}", category="creator"),
    Platform("Substack", "https://substack.com/@{username}", category="publishing"),
    Platform("DEV Community", "https://dev.to/{username}", category="developer"),
    Platform("Keybase", "https://keybase.io/{username}", category="professional"),
    Platform("VK", "https://vk.com/{username}"),
    Platform("Flickr", "https://www.flickr.com/people/{username}/", category="creator"),
    Platform("Quora", "https://www.quora.com/profile/{username}"),
    Platform("Rumble", "https://rumble.com/user/{username}", category="creator"),
    Platform("Gab", "https://gab.com/{username}"),
    Platform("GETTR", "https://gettr.com/user/{username}"),
    Platform("Minds", "https://www.minds.com/{username}"),
    Platform("Mastodon.social", "https://mastodon.social/@{username}"),
    Platform("Letterboxd", "https://letterboxd.com/{username}/"),
    Platform("Last.fm", "https://www.last.fm/user/{username}", category="creator"),
    Platform("Ravelry", "https://www.ravelry.com/people/{username}"),
    Platform("About.me", "https://about.me/{username}", category="professional"),
    Platform("Odysee", "https://odysee.com/@{username}", category="creator"),
)

USERNAME_RE = re.compile(r"^[\w.-]{1,64}$", re.UNICODE)
HEADER_NAME_RE = re.compile(r"^[!#$%&'*+.^_`|~0-9A-Za-z-]+$")
ANSI = {
    "reset": "\033[0m", "bold": "\033[1m", "green": "\033[92m",
    "red": "\033[91m", "yellow": "\033[93m", "cyan": "\033[96m",
    "gray": "\033[90m",
}
STATUS_RANK = {
    "exists": 0, "available": 1, "unknown": 2, "rate_limited": 3,
    "blocked": 4, "redirected": 5, "timeout": 6, "error": 7, "unsupported": 8, "cache_miss": 9,
}
STATUS_LABELS = {
    "exists": ("EXISTS", "green"), "available": ("NOT FOUND", "red"),
    "unknown": ("UNKNOWN", "gray"), "rate_limited": ("RATE LIMITED", "yellow"),
    "blocked": ("BLOCKED", "yellow"), "redirected": ("REDIRECTED", "yellow"),
    "timeout": ("TIMEOUT", "yellow"), "error": ("ERROR", "yellow"),
    "unsupported": ("SKIPPED", "gray"),
    "cache_miss": ("CACHE MISS", "gray"),
}


@dataclass
class CheckResult:
    platform: str
    username: str
    status: str
    url: str
    status_code: int | None = None
    error: str | None = None
    attempts: int = 1
    elapsed_ms: int = 0
    cached: bool = False
    method: str = "GET"
    cache_stale: bool = False
    redirect_count: int = 0
    content_type: str | None = None
    server: str | None = None
    category: str = "social"


class ResultCache:
    """A small SQLite TTL cache for conclusive HTTP results."""

    def __init__(self, path: Path, ttl_seconds: float) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.ttl_seconds = ttl_seconds
        self.db = sqlite3.connect(path)
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS results (cache_key TEXT PRIMARY KEY, saved_at REAL NOT NULL, payload TEXT NOT NULL)"
        )
        self.db.commit()

    @staticmethod
    def _key(platform: Platform, username: str, method: str = "GET") -> str:
        return f"{platform.name.casefold()}::{username}::{method.upper()}"

    def get(
        self, platform: Platform, username: str, method: str = "GET", *, include_expired: bool = False,
    ) -> CheckResult | None:
        key = self._key(platform, username, method)
        row = self.db.execute("SELECT saved_at, payload FROM results WHERE cache_key = ?", (key,)).fetchone()
        if row is None:
            return None
        saved_at, payload = row
        expired = time.time() - saved_at > self.ttl_seconds
        if expired and not include_expired:
            return None
        result = CheckResult(**json.loads(payload))
        result.cached = True
        result.cache_stale = expired
        return result

    def put(self, result: CheckResult) -> None:
        if result.status not in {"exists", "available"}:
            return
        key = f"{result.platform.casefold()}::{result.username}::{result.method.upper()}"
        self.db.execute(
            "INSERT OR REPLACE INTO results(cache_key, saved_at, payload) VALUES (?, ?, ?)",
            (key, time.time(), json.dumps(asdict(result), ensure_ascii=False)),
        )
        self.db.commit()

    def clear(self) -> int:
        count = self.db.execute("SELECT COUNT(*) FROM results").fetchone()[0]
        self.db.execute("DELETE FROM results")
        self.db.commit()
        return count

    def stats(self) -> dict[str, int]:
        now = time.time()
        total = self.db.execute("SELECT COUNT(*) FROM results").fetchone()[0]
        fresh = self.db.execute(
            "SELECT COUNT(*) FROM results WHERE saved_at >= ?", (now - self.ttl_seconds,)
        ).fetchone()[0]
        return {"entries": total, "fresh": fresh, "expired": total - fresh}

    def close(self) -> None:
        self.db.close()


class RequestPacer:
    """Serialize request starts to enforce a minimum gap across hosts."""

    def __init__(self, interval: float) -> None:
        self.interval = interval
        self.lock = asyncio.Lock()
        self.next_request_at = 0.0

    async def wait(self) -> None:
        if not self.interval:
            return
        async with self.lock:
            delay = self.next_request_at - time.perf_counter()
            if delay > 0:
                await asyncio.sleep(delay)
            self.next_request_at = time.perf_counter() + self.interval


def validate_username(username: str) -> str:
    """Validate a username before inserting it into URLs or filenames."""
    username = username.strip()
    if not USERNAME_RE.fullmatch(username):
        raise ValueError(
            "username must be 1–64 characters and contain only letters, digits, dots, underscores, or hyphens"
        )
    return username


def profile_url(platform: Platform, username: str) -> str:
    """Safely construct a profile URL for a platform."""
    if platform.subdomain:
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,63}", username):
            raise ValueError(f"{platform.name} usernames must be a single DNS label")
        encoded = username
    else:
        encoded = quote(username, safe="")
    return platform.url_pattern.format(username=encoded)


def load_platforms(path: Path) -> list[Platform]:
    """Load additional fixed-host HTTPS profile URL templates from JSON."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"could not load platform config: {exc}") from exc
    if not isinstance(raw, list):
        raise ValueError("platform config must be a JSON list")
    extra: list[Platform] = []
    names = {platform.name.casefold() for platform in PLATFORMS}
    for index, item in enumerate(raw):
        if not isinstance(item, dict) or not {"name", "url"}.issubset(item) or set(item) - {"name", "url", "category"}:
            raise ValueError(f"platform entry {index + 1} requires 'name' and 'url', with optional 'category'")
        name, pattern = item["name"], item["url"]
        category = item.get("category", "custom")
        if not isinstance(category, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,23}", category):
            raise ValueError(f"platform {name!r} has an invalid category")
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 _./+-]{0,39}", name):
            raise ValueError(f"platform entry {index + 1} has an invalid name")
        if name.casefold() in names:
            raise ValueError(f"duplicate platform name: {name}")
        if not isinstance(pattern, str) or pattern.count("{username}") != 1:
            raise ValueError(f"platform {name} URL must contain one '{{username}}' placeholder and no others")
        stripped = pattern.replace("{username}", "")
        if "{" in stripped or "}" in stripped:
            raise ValueError(f"platform {name} URL contains an unsupported placeholder")
        parsed = urlsplit(pattern)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or "{username}" in parsed.netloc:
            raise ValueError(f"platform {name} URL must use HTTPS and a fixed, credential-free host")
        names.add(name.casefold())
        extra.append(Platform(name, pattern, category=category))
    return extra


def parse_retry_after(value: str | None, default: float, cap: float = 30.0) -> float:
    """Read Retry-After as seconds or an HTTP date, bounded to a safe maximum."""
    if not value:
        return min(default, cap)
    try:
        seconds = float(value)
    except ValueError:
        try:
            timestamp = parsedate_to_datetime(value)
            if timestamp.tzinfo is None:
                timestamp = timestamp.replace(tzinfo=timezone.utc)
            seconds = (timestamp - datetime.now(timezone.utc)).total_seconds()
        except (TypeError, ValueError, OverflowError):
            return min(default, cap)
    return min(max(seconds, 0.0), cap)


async def check_username(
    session: aiohttp.ClientSession,
    platform: Platform,
    username: str,
    semaphore: asyncio.Semaphore,
    *,
    retries: int = 1,
    retry_delay: float = 0.4,
    cache: ResultCache | None = None,
    offline: bool = False,
    method: str = "GET",
    max_redirects: int = 10,
    pacer: RequestPacer | None = None,
    retry_rate_limit: bool = False,
    stale_cache_fallback: bool = False,
    proxy: str | None = None,
    custom_headers: dict[str, str] | None = None,
    follow_redirects: bool = True,
) -> CheckResult:
    """Check one profile, retrying transient failures and optionally falling back to stale cache."""
    try:
        url = profile_url(platform, username)
    except ValueError as exc:
        return CheckResult(platform.name, username, "unsupported", "", error=str(exc), method=method, category=platform.category)

    stale_result = None
    if cache is not None:
        cached_result = cache.get(platform, username, method, include_expired=stale_cache_fallback)
        if cached_result is not None:
            if not cached_result.cache_stale:
                return cached_result
            stale_result = cached_result
    if offline:
        if stale_result is not None:
            return replace(stale_result, attempts=0, elapsed_ms=0, error="using expired cache entry in offline mode")
        return CheckResult(platform.name, username, "cache_miss", url, attempts=0, method=method, category=platform.category)

    started = time.perf_counter()
    status = "error"
    last_error: str | None = None
    for attempt in range(1, retries + 2):
        retry_after: float | None = None
        should_retry = False
        try:
            async with semaphore:
                if pacer is not None:
                    await pacer.wait()
                request = session.head if method == "HEAD" else session.get
                request_kwargs: dict[str, object] = {
                    "allow_redirects": follow_redirects,
                    "max_redirects": max_redirects,
                }
                if custom_headers:
                    request_kwargs["headers"] = custom_headers
                if proxy:
                    request_kwargs["proxy"] = proxy
                async with request(url, **request_kwargs) as response:
                    code = response.status
                    if code == 200:
                        status = "exists"
                    elif code == 404:
                        status = "available"
                    elif 300 <= code < 400:
                        status = "redirected"
                    elif code == 429 and retry_rate_limit and attempt <= retries:
                        retry_after = parse_retry_after(
                            response.headers.get("Retry-After"), retry_delay * (2 ** (attempt - 1))
                        )
                        status, should_retry = "retry", True
                    elif code == 429:
                        status = "rate_limited"
                    elif code in {401, 403, 451}:
                        status = "blocked"
                    elif 500 <= code <= 599 and attempt <= retries:
                        retry_after = parse_retry_after(
                            response.headers.get("Retry-After"), retry_delay * (2 ** (attempt - 1))
                        )
                        status, should_retry = "retry", True
                    else:
                        status = "unknown"
                    if status != "retry":
                        elapsed = round((time.perf_counter() - started) * 1000)
                        if stale_result is not None and status not in {"exists", "available"}:
                            return replace(
                                stale_result,
                                attempts=attempt,
                                elapsed_ms=elapsed,
                                error=f"live check inconclusive (HTTP {code}); using stale cache",
                            )
                        result = CheckResult(
                            platform=platform.name,
                            username=username,
                            status=status,
                            url=str(response.url),
                            status_code=code,
                            attempts=attempt,
                            elapsed_ms=elapsed,
                            method=method,
                            redirect_count=len(response.history),
                            content_type=response.headers.get("Content-Type"),
                            server=response.headers.get("Server"),
                            category=platform.category,
                        )
                        if cache is not None:
                            cache.put(result)
                        return result
        except (asyncio.TimeoutError, aiohttp.ServerTimeoutError):
            status, last_error, should_retry = "timeout", "request timed out", True
        except aiohttp.ClientError as exc:
            status, last_error = "error", str(exc)
            should_retry = isinstance(exc, (aiohttp.ClientConnectionError, aiohttp.ServerDisconnectedError))

        if should_retry and attempt <= retries:
            delay = retry_after if retry_after is not None else min(retry_delay * (2 ** (attempt - 1)), 30.0)
            await asyncio.sleep(delay)
            continue
        elapsed = round((time.perf_counter() - started) * 1000)
        if stale_result is not None:
            return replace(
                stale_result,
                attempts=attempt,
                elapsed_ms=elapsed,
                error=f"live check failed ({last_error or status}); using stale cache",
            )
        return CheckResult(
            platform.name, username, status, url, error=last_error,
            attempts=attempt, elapsed_ms=elapsed, method=method, category=platform.category,
        )
    raise AssertionError("retry loop should always return")


async def scan(
    username: str,
    platforms: Sequence[Platform] = PLATFORMS,
    *,
    concurrency: int = 8,
    timeout: float = 8.0,
    retries: int = 1,
    retry_delay: float = 0.4,
    cache: ResultCache | None = None,
    offline: bool = False,
    method: str = "GET",
    max_redirects: int = 10,
    user_agent: str | None = None,
    request_delay: float = 0.0,
    sort_by: str = "status",
    progress_callback: Callable[[int, int, CheckResult], None] | None = None,
    connect_timeout: float | None = None,
    read_timeout: float | None = None,
    proxy: str | None = None,
    custom_headers: dict[str, str] | None = None,
    retry_rate_limit: bool = False,
    stale_cache_fallback: bool = False,
    follow_redirects: bool = True,
) -> list[CheckResult]:
    """Run one check per platform through a bounded, reusable HTTP session."""
    semaphore = asyncio.Semaphore(concurrency)
    pacer = RequestPacer(request_delay)
    client_timeout = aiohttp.ClientTimeout(total=timeout, connect=connect_timeout, sock_read=read_timeout)
    connector = aiohttp.TCPConnector(limit=concurrency, ssl=True)
    headers = {"User-Agent": user_agent or f"NameSleuth/{__version__} (+https://github.com/mrdineshpathro/NameSleuth)"}
    async with aiohttp.ClientSession(timeout=client_timeout, connector=connector, headers=headers) as session:
        tasks = [
            asyncio.create_task(check_username(
                session, platform, username, semaphore,
                retries=retries, retry_delay=retry_delay, cache=cache, offline=offline,
                method=method, max_redirects=max_redirects, pacer=pacer,
                retry_rate_limit=retry_rate_limit, stale_cache_fallback=stale_cache_fallback,
                proxy=proxy, custom_headers=custom_headers, follow_redirects=follow_redirects,
            ))
            for platform in platforms
        ]
        results: list[CheckResult] = []
        total = len(tasks)
        for completed, task in enumerate(asyncio.as_completed(tasks), start=1):
            result = await task
            results.append(result)
            if progress_callback is not None:
                progress_callback(completed, total, result)
    return sort_results(results, sort_by)


def sort_results(results: Sequence[CheckResult], sort_by: str) -> list[CheckResult]:
    if sort_by == "platform":
        key = lambda item: item.platform.casefold()
    elif sort_by == "latency":
        key = lambda item: (item.elapsed_ms, item.platform.casefold())
    else:
        key = lambda item: (STATUS_RANK.get(item.status, 9), item.platform.casefold())
    return sorted(results, key=key)


def summarize(results: Sequence[CheckResult]) -> dict[str, int]:
    counts = Counter(result.status for result in results)
    return {status: counts.get(status, 0) for status in STATUS_RANK}


def color(text: str, color_name: str, enabled: bool) -> str:
    return f"{ANSI[color_name]}{text}{ANSI['reset']}" if enabled else text


def status_explanation(result: CheckResult) -> str:
    if result.cache_stale:
        return "using stale cached response"
    if result.status == "exists":
        return "HTTP 200; profile page responded, not proof of account ownership"
    if result.status == "available":
        return "HTTP 404; not definitive proof the username is registerable"
    if result.status == "redirected":
        return "redirect was not followed"
    if result.status == "rate_limited":
        return "service throttled this request"
    if result.status == "blocked":
        return "service denied or restricted the request"
    if result.status == "cache_miss":
        return "no fresh cached result; offline mode prevented a request"
    return result.error or "HTTP response is inconclusive"


def print_results(
    username: str,
    results: Sequence[CheckResult],
    duration: float,
    use_color: bool,
    summary_only: bool = False,
    only_status: Sequence[str] = (),
    exclude_status: Sequence[str] = (),
    no_summary: bool = False,
    explain: bool = False,
) -> None:
    print(color(f"NameSleuth — results for {username}", "bold", use_color))
    if not summary_only:
        print(f"{'PLATFORM':<17} {'CATEGORY':<14} {'STATUS':<13} {'HTTP':<6} PROFILE / LATENCY / ATTEMPTS")
        print("-" * 96)
        for result in results:
            if (only_status and result.status not in only_status) or result.status in exclude_status:
                continue
            label, tone = STATUS_LABELS.get(result.status, (result.status.upper(), "gray"))
            status = color(label.ljust(13), tone, use_color)
            code = str(result.status_code) if result.status_code is not None else "—"
            cache_mark = " stale-cache" if result.cache_stale else " cache" if result.cached else ""
            details = f"  ({result.error})" if result.error else ""
            metadata = f"  redirects={result.redirect_count}"
            if result.content_type:
                metadata += f" content-type={result.content_type}"
            if result.server:
                metadata += f" server={result.server}"
            explanation = f"  — {status_explanation(result)}" if explain else ""
            print(
                f"{result.platform:<17} {result.category:<14} {status} {code:<6} {result.url}  "
                f"{result.elapsed_ms}ms ×{result.attempts} [{result.method}]{cache_mark}{metadata}{details}{explanation}"
            )
        print("-" * 96)
    if not no_summary:
        counts = summarize(results)
        print("Summary: " + " | ".join(f"{name} {count}" for name, count in counts.items() if count))
    print(f"Finished in {duration:.2f}s. HTTP results are indicative, not definitive account availability.")


def build_report(username: str, results: Sequence[CheckResult], duration: float) -> dict:
    return {
        "schema_version": 1,
        "username": username,
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "scan_time_seconds": round(duration, 3),
        "summary": summarize(results),
        "results": [asdict(result) for result in results],
    }


def json_report(reports: Sequence[dict], duration: float, changes: Sequence[dict] | None = None) -> dict:
    if len(reports) == 1:
        report = dict(reports[0])
        report["total_scan_time_seconds"] = round(duration, 3)
    else:
        aggregate = Counter()
        for item in reports:
            aggregate.update(item["summary"])
        report = {
            "schema_version": 1,
            "usernames": [item["username"] for item in reports],
            "checked_at": datetime.now(timezone.utc).isoformat(),
            "total_scan_time_seconds": round(duration, 3),
            "summary": {status: aggregate.get(status, 0) for status in STATUS_RANK},
            "scans": list(reports),
        }
    if changes is not None:
        report["changes"] = list(changes)
    return report


def summary_report(reports: Sequence[dict], duration: float) -> dict:
    """Build a compact aggregate report without embedding every result row."""
    status_totals: Counter[str] = Counter()
    category_totals: Counter[str] = Counter()
    scans = []
    for report in reports:
        status_totals.update(report.get("summary", {}))
        categories = Counter(item.get("category", "social") for item in report.get("results", []))
        category_totals.update(categories)
        scans.append({
            "username": report["username"],
            "checked_at": report["checked_at"],
            "scan_time_seconds": report["scan_time_seconds"],
            "result_count": len(report.get("results", [])),
            "summary": report.get("summary", {}),
            "by_category": dict(sorted(categories.items())),
        })
    return {
        "schema_version": 1,
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "total_scan_time_seconds": round(duration, 3),
        "result_count": sum(item["result_count"] for item in scans),
        "summary": {status: status_totals.get(status, 0) for status in STATUS_RANK},
        "by_category": dict(sorted(category_totals.items())),
        "scans": scans,
    }


def filter_report_rows(
    reports: Sequence[dict], only_status: Sequence[str] = (), exclude_status: Sequence[str] = (),
) -> list[dict]:
    """Filter detailed rows while preserving original scan summaries."""
    include = set(only_status)
    exclude = set(exclude_status)
    filtered = []
    for report in reports:
        item = dict(report)
        item["results"] = [
            result for result in report.get("results", [])
            if (not include or result.get("status") in include) and result.get("status") not in exclude
        ]
        filtered.append(item)
    return filtered


def profile_link_rows(usernames: Sequence[str], platforms: Sequence[Platform]) -> list[dict[str, str]]:
    rows = []
    for username in usernames:
        for platform in platforms:
            try:
                url = profile_url(platform, username)
            except ValueError:
                continue
            rows.append({"username": username, "platform": platform.name, "category": platform.category, "url": url})
    return rows


def scan_link_rows(reports: Sequence[dict]) -> list[dict[str, str]]:
    return [
        {"username": report["username"], "platform": result["platform"],
         "category": result["category"], "url": result["url"]}
        for report in reports for result in report.get("results", [])
    ]


def spreadsheet_safe(value: object) -> object:
    """Neutralize spreadsheet formula prefixes in CSV/TSV cells."""
    if not isinstance(value, str):
        return value
    if value.startswith(("\t", "\r")) or value.lstrip(" \t\r\n").startswith(("=", "+", "-", "@")):
        return "'" + value
    return value


def render_link_rows(rows: Sequence[dict[str, str]], output_format: str = "links") -> str:
    if output_format == "json":
        return json.dumps(list(rows), indent=2, ensure_ascii=False) + "\n"
    if output_format in {"csv", "tsv"}:
        buffer = io.StringIO(newline="")
        writer = csv.DictWriter(buffer, fieldnames=("username", "platform", "category", "url"),
                                delimiter="\t" if output_format == "tsv" else ",")
        writer.writeheader()
        writer.writerows({key: spreadsheet_safe(value) for key, value in row.items()} for row in rows)
        return buffer.getvalue()
    return "".join(f"{row['username']}\t{row['platform']}\t{row['category']}\t{row['url']}\n" for row in rows)


def compare_statuses(reports: Sequence[dict], baseline: dict) -> list[dict]:
    def flatten(payload: dict) -> dict[tuple[str, str], str]:
        scans = payload.get("scans")
        if scans is None and "results" in payload:
            scans = [payload]
        states = {}
        for item in scans or []:
            username = item.get("username", "")
            for result in item.get("results", []):
                states[(username, result.get("platform", ""))] = result.get("status", "unknown")
        return states

    before = flatten(baseline)
    after = flatten({"scans": reports})
    changes = []
    # Excluded platforms are not considered removals if they were not checked.
    for username, platform in sorted(after):
        old_status = before.get((username, platform))
        new_status = after[(username, platform)]
        if old_status != new_status:
            changes.append({
                "username": username, "platform": platform,
                "previous_status": old_status, "status": new_status,
            })
    return changes


def render_csv(reports: Sequence[dict], changes: Sequence[dict] = (), delimiter: str = ",") -> str:
    buffer = io.StringIO(newline="")
    fields = (
        "username", "platform", "category", "status", "status_code", "url", "error", "attempts",
        "elapsed_ms", "cached", "method", "cache_stale", "redirect_count", "content_type", "server",
        "previous_status",
    )
    writer = csv.DictWriter(buffer, fieldnames=fields, delimiter=delimiter)
    writer.writeheader()
    previous = {(item["username"], item["platform"]): item["previous_status"] for item in changes}
    for report in reports:
        for result in report["results"]:
            row = {"username": report["username"], **result}
            row["previous_status"] = previous.get((report["username"], result["platform"]))
            writer.writerow({key: spreadsheet_safe(value) for key, value in row.items()})
    return buffer.getvalue()


def render_tsv(reports: Sequence[dict], changes: Sequence[dict] = ()) -> str:
    return render_csv(reports, changes, delimiter="\t")


def render_markdown(reports: Sequence[dict], changes: Sequence[dict] = ()) -> str:
    lines = ["# NameSleuth report", "", "| Username | Platform | Category | Status | HTTP | Profile | Method | Latency |", "|---|---|---|---|---:|---|---|---:|"]
    for report in reports:
        for item in report["results"]:
            fields = [report["username"], item["platform"], item["category"], item["status"],
                      str(item["status_code"] or "—"), item["url"], item["method"], f"{item['elapsed_ms']} ms"]
            escaped = [str(value).replace("|", "\\|").replace("\n", " ") for value in fields]
            lines.append("| " + " | ".join(escaped) + " |")
    if changes:
        lines.extend(["", "## Status changes", ""])
        for item in changes:
            old = item["previous_status"] or "new"
            lines.append(f"- **{item['username']} / {item['platform']}**: {old} → {item['status']}")
    lines.append("")
    return "\n".join(lines)


def render_xml(reports: Sequence[dict], changes: Sequence[dict] = ()) -> str:
    root = ET.Element("namesleuth", version=__version__, generated_at=datetime.now(timezone.utc).isoformat())
    for report in reports:
        scan_element = ET.SubElement(root, "scan", username=report["username"], checked_at=report["checked_at"])
        summary = ET.SubElement(scan_element, "summary")
        for status, count in report["summary"].items():
            ET.SubElement(summary, "status", name=status).text = str(count)
        results = ET.SubElement(scan_element, "results")
        for result in report["results"]:
            row = ET.SubElement(results, "result")
            for field, value in result.items():
                child = ET.SubElement(row, field)
                if value is not None:
                    child.text = str(value)
    if changes:
        change_rows = ET.SubElement(root, "changes")
        for change in changes:
            row = ET.SubElement(change_rows, "change")
            for field, value in change.items():
                child = ET.SubElement(row, field)
                if value is not None:
                    child.text = str(value)
    return ET.tostring(root, encoding="unicode", xml_declaration=True)


def render_jsonl(reports: Sequence[dict], changes: Sequence[dict] = ()) -> str:
    changed = {(item["username"], item["platform"]): item for item in changes}
    lines = []
    for report in reports:
        for result in report["results"]:
            row = {"checked_at": report["checked_at"], **result}
            row["change"] = changed.get((report["username"], result["platform"]))
            lines.append(json.dumps(row, ensure_ascii=False))
    return "\n".join(lines) + ("\n" if lines else "")


def render_html(reports: Sequence[dict], changes: Sequence[dict] = (), title: str = "NameSleuth report") -> str:
    rows = []
    totals: Counter[str] = Counter()
    categories: set[str] = set()
    platforms: set[str] = set()
    for report in reports:
        totals.update(report.get("summary", {}))
        for result in report["results"]:
            status_value = str(result["status"])
            category_value = str(result["category"])
            platform_value = str(result["platform"])
            categories.add(category_value)
            platforms.add(platform_value)
            status = html.escape(status_value)
            rows.append(
                "<tr data-order=\"{order}\" data-status=\"{status_attr}\" data-category=\"{category_attr}\" "
                "data-platform=\"{platform_attr}\"><td>{username}</td><td>{platform}</td><td>{category}</td>"
                "<td class=\"{status}\">{status}</td><td>{code}</td><td><a href=\"{url}\" rel=\"noopener noreferrer\">{url}</a></td>"
                "<td>{method}</td><td>{diag}</td><td>{redirects}</td><td>{attempts}</td><td>{elapsed} ms</td></tr>".format(
                    order=len(rows), status_attr=html.escape(status_value, quote=True),
                    category_attr=html.escape(category_value, quote=True),
                    platform_attr=html.escape(platform_value, quote=True),
                    username=html.escape(report["username"]), platform=html.escape(platform_value),
                    category=html.escape(category_value), status=status,
                    code=html.escape(str(result["status_code"] or "—")),
                    url=html.escape(result["url"], quote=True),
                    method=html.escape(result["method"]),
                    diag=html.escape(" / ".join(filter(None, [result["content_type"], result["server"]]))),
                    redirects=html.escape(str(result["redirect_count"])), attempts=html.escape(str(result["attempts"])),
                    elapsed=html.escape(str(result["elapsed_ms"])),
                )
            )
    summary_cards = "".join(
        f'<div class="metric"><span>{html.escape(status.replace("_", " ").title())}</span>'
        f'<strong>{totals.get(status, 0)}</strong></div>'
        for status in STATUS_RANK if totals.get(status, 0)
    )
    status_options = "".join(
        f'<option value="{html.escape(status, quote=True)}">{html.escape(status.replace("_", " ").title())}</option>'
        for status in STATUS_RANK
    )
    category_options = "".join(
        f'<option value="{html.escape(value, quote=True)}">{html.escape(value)}</option>'
        for value in sorted(categories, key=str.casefold)
    )
    platform_options = "".join(
        f'<option value="{html.escape(value, quote=True)}">{html.escape(value)}</option>'
        for value in sorted(platforms, key=str.casefold)
    )
    generated_at = max((str(report.get("checked_at", "")) for report in reports), default="")
    generated_label = (
        f'<p>Latest check: <time datetime="{html.escape(generated_at, quote=True)}">{html.escape(generated_at)}</time></p>'
        if generated_at else ""
    )
    changes_block = ""
    if changes:
        items = "".join(
            "<li>{user} · {platform}: {old} → {new}</li>".format(
                user=html.escape(item["username"]), platform=html.escape(item["platform"]),
                old=html.escape(item["previous_status"] or "new"),
                new=html.escape(item["status"] or "removed"),
            ) for item in changes
        )
        changes_block = f"<h2>Changes from previous report</h2><ul>{items}</ul>"
    title_text = html.escape(title)
    headers = (
        "Username", "Platform", "Category", "Status", "HTTP", "Profile", "Method",
        "Response info", "Redirects", "Attempts", "Latency",
    )
    table_headers = "".join(
        f'<th scope="col" aria-sort="none"><button class="sort-button" type="button" data-column="{index}" '
        f'data-kind="{"number" if index in {4, 8, 9, 10} else "text"}">{html.escape(label)} ↕</button></th>'
        for index, label in enumerate(headers)
    )
    return (
        "<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\"><meta name=\"viewport\" content=\"width=device-width\">\n"
        f"<title>{title_text}</title><style>body{{font:15px system-ui;margin:2rem;color:#172033}}"
        ".metrics{display:flex;flex-wrap:wrap;gap:.7rem;margin:1rem 0}.metric{background:#f2f4f8;border-radius:.6rem;padding:.7rem 1rem;min-width:7rem}"
        ".metric span,.metric strong{display:block}.metric strong{font-size:1.5rem;margin-top:.2rem}"
        ".controls,.actions{display:flex;gap:.7rem;flex-wrap:wrap;align-items:center;margin:1rem 0}"
        ".controls input,.controls select,.actions button{font:inherit;padding:.55rem}.table-wrap{overflow-x:auto}"
        "table{border-collapse:collapse;width:100%}th,td{padding:.65rem;border-bottom:1px solid #d9deea;text-align:left}"
        "th{background:#f2f4f8;position:sticky;top:0}.sort-button{font:inherit;font-weight:600;border:0;background:transparent;cursor:pointer}"
        ".exists{color:#087443}.available{color:#b42318}.unknown,.blocked,.rate_limited,.error,.timeout,.redirected{color:#a15c00}"
        "a{color:#2457c5}#empty-state td{padding:1.5rem;text-align:center;color:#596579}"
        "@media(max-width:700px){body{margin:1rem}.controls label{width:100%}.metric{flex:1;min-width:5rem}}"
        "@media print{body{margin:0;font-size:10pt}.controls,.actions,.metrics{display:none!important}"
        ".table-wrap{overflow:visible}table{font-size:8pt}th{position:static}a{color:inherit;text-decoration:none}}"
        "</style></head><body>\n"
        f"<h1>{title_text}</h1><p>Best-effort status checks; results do not prove account availability.</p>{generated_label}"
        f'<section class="metrics" aria-label="Status totals">{summary_cards}</section>'
        '<div class="controls"><label for="report-search">Search report</label>'
        '<input id="report-search" type="search" placeholder="Username, platform, or URL">'
        '<label for="status-filter">Status</label><select id="status-filter"><option value="">All statuses</option>'
        f'{status_options}</select><label for="category-filter">Category</label><select id="category-filter">'
        f'<option value="">All categories</option>{category_options}</select>'
        '<label for="platform-filter">Platform</label><select id="platform-filter"><option value="">All platforms</option>'
        f'{platform_options}</select><span id="result-count" aria-live="polite">{len(rows)} of {len(rows)} results</span></div>'
        '<div class="actions"><button id="clear-filters" type="button">Clear filters</button>'
        '<button id="print-report" type="button">Print report</button>'
        '<button id="download-csv" type="button">Download filtered CSV</button>'
        '<button id="copy-links" type="button">Copy visible profile links</button>'
        '<span id="action-status" aria-live="polite"></span></div>'
        f'<div class="table-wrap"><table id="results-table"><thead><tr>{table_headers}</tr></thead><tbody>'
        + "".join(rows)
        + '<tr id="empty-state" hidden><td colspan="11">No rows match the current filters.</td></tr>'
        + "</tbody></table></div>" + changes_block
        + '<script>(function(){const table=document.getElementById("results-table");'
        'const body=table.querySelector("tbody");const rows=Array.from(body.querySelectorAll("tr[data-status]"));'
        'const search=document.getElementById("report-search");const status=document.getElementById("status-filter");'
        'const category=document.getElementById("category-filter");const platform=document.getElementById("platform-filter");'
        'const count=document.getElementById("result-count");const empty=document.getElementById("empty-state");'
        'const message=document.getElementById("action-status");function update(){const q=search.value.trim().toLocaleLowerCase();let visible=0;'
        'for(const row of rows){const show=row.textContent.toLocaleLowerCase().includes(q)&&(!status.value||row.dataset.status===status.value)'
        '&&(!category.value||row.dataset.category===category.value)&&(!platform.value||row.dataset.platform===platform.value);'
        'row.hidden=!show;if(show)visible++;}count.textContent=visible+" of "+rows.length+" results";empty.hidden=visible!==0;}'
        'for(const control of [search,status,category,platform])control.addEventListener(control===search?"input":"change",update);'
        'document.getElementById("clear-filters").addEventListener("click",function(){search.value="";status.value="";'
        'category.value="";platform.value="";update();search.focus();});'
        'document.getElementById("print-report").addEventListener("click",function(){window.print();});'
        'for(const button of table.querySelectorAll(".sort-button")){button.addEventListener("click",function(){'
        'const column=Number(button.dataset.column);const kind=button.dataset.kind;const th=button.closest("th");'
        'const asc=th.getAttribute("aria-sort")!=="ascending";for(const header of table.querySelectorAll("th"))header.setAttribute("aria-sort","none");'
        'th.setAttribute("aria-sort",asc?"ascending":"descending");rows.sort(function(a,b){let x=a.cells[column].textContent.trim();'
        'let y=b.cells[column].textContent.trim();if(kind==="number"){x=parseFloat(x)||0;y=parseFloat(y)||0;}else{x=x.toLocaleLowerCase();y=y.toLocaleLowerCase();}'
        'return (x<y?-1:x>y?1:0)*(asc?1:-1);});for(const row of rows)body.appendChild(row);body.appendChild(empty);update();});}'
        'document.getElementById("download-csv").addEventListener("click",function(){const visible=rows.filter(row=>!row.hidden);'
        'const values=[Array.from(table.tHead.rows[0].cells,x=>x.textContent.replace(" ↕", "")),...visible.map(row=>Array.from(row.cells,(cell,index)=>'
        'index===5?(cell.querySelector("a")?.getAttribute("href")||cell.textContent.trim()):cell.textContent.trim()))];'
        'const csv=values.map(row=>row.map(value=>{value=String(value);if(/^[=+@\\-\\t\\r]/.test(value))value="\'"+value;'
        'return "\\\""+value.replaceAll("\\\"","\\\"\\\"")+"\\\"";}).join(",")).join("\\r\\n");'
        'const link=document.createElement("a");const url=URL.createObjectURL(new Blob([csv],{type:"text/csv;charset=utf-8"}));'
        'link.href=url;link.download="namesleuth-filtered.csv";link.click();URL.revokeObjectURL(url);message.textContent="CSV downloaded.";});'
        'document.getElementById("copy-links").addEventListener("click",async function(){const links=rows.filter(row=>!row.hidden)'
        '.map(row=>row.cells[5].querySelector("a")?.getAttribute("href")).filter(Boolean).join("\\n");if(!links){message.textContent="No visible links.";return;}'
        'try{if(navigator.clipboard&&window.isSecureContext){await navigator.clipboard.writeText(links);}else{const box=document.createElement("textarea");'
        'box.value=links;box.style.position="fixed";box.style.opacity="0";document.body.appendChild(box);box.select();'
        'const copied=document.execCommand("copy");box.remove();if(!copied)throw new Error("clipboard unavailable");}message.textContent="Visible links copied.";'
        '}catch(error){message.textContent="Clipboard unavailable in this browser.";}});})();</script>'
        "</body></html>\n"
    )


def render_bundle(
    reports: Sequence[dict],
    duration: float,
    changes: Sequence[dict] | None = None,
    json_indent: int = 2,
    html_title: str = "NameSleuth report",
) -> bytes:
    """Create a portable report archive with HTML, JSON, CSV, and integrity hashes."""
    artifacts = {
        "report.html": render_html(reports, changes or (), title=html_title).encode("utf-8"),
        "report.json": (json.dumps(
            json_report(reports, duration, changes), indent=json_indent, ensure_ascii=False
        ) + "\n").encode("utf-8"),
        "report.csv": render_csv(reports, changes or ()).encode("utf-8"),
    }
    manifest = {
        "name": "NameSleuth report bundle",
        "version": __version__,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "files": [
            {"name": name, "size_bytes": len(content), "sha256": hashlib.sha256(content).hexdigest()}
            for name, content in artifacts.items()
        ],
    }
    artifacts["manifest.json"] = (json.dumps(manifest, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, mode="w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, content in artifacts.items():
            archive.writestr(name, content)
    return buffer.getvalue()


def atomic_write(path: Path, content: str | bytes) -> None:
    """Atomically replace a report file using a private temporary file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as target:
            target.write(content.encode("utf-8") if isinstance(content, str) else content)
            target.flush()
            os.fsync(target.fileno())
        if os.name != "nt":
            os.chmod(temporary_name, 0o600)
        os.replace(temporary_name, path)
    except BaseException:
        try:
            os.unlink(temporary_name)
        except FileNotFoundError:
            pass
        raise


def write_output(
    path: Path,
    output_format: str,
    reports: Sequence[dict],
    duration: float,
    changes: Sequence[dict] | None = None,
    json_indent: int = 2,
    html_title: str = "NameSleuth report",
) -> None:
    if output_format == "bundle":
        atomic_write(path, render_bundle(reports, duration, changes, json_indent, html_title))
        return
    if output_format == "csv":
        content = render_csv(reports, changes or ())
    elif output_format == "tsv":
        content = render_tsv(reports, changes or ())
    elif output_format == "xml":
        content = render_xml(reports, changes or ())
    elif output_format == "markdown":
        content = render_markdown(reports, changes or ())
    elif output_format == "html":
        content = render_html(reports, changes or (), title=html_title)
    elif output_format == "jsonl":
        content = render_jsonl(reports, changes or ())
    elif output_format == "links":
        content = render_link_rows(scan_link_rows(reports))
    elif output_format == "summary":
        content = json.dumps(summary_report(reports, duration), indent=json_indent, ensure_ascii=False) + "\n"
    else:
        content = json.dumps(
            json_report(reports, duration, changes), indent=json_indent, ensure_ascii=False
        ) + "\n"
    atomic_write(path, content)


def parse_headers(values: Sequence[str], parser: argparse.ArgumentParser) -> dict[str, str]:
    headers: dict[str, str] = {}
    reserved = {"host", "connection", "content-length", "transfer-encoding", "user-agent"}
    for value in values:
        if ":" not in value:
            parser.error(f"invalid --header {value!r}; use NAME:VALUE")
        name, content = value.split(":", 1)
        name, content = name.strip(), content.strip()
        if not HEADER_NAME_RE.fullmatch(name) or any(ch in content for ch in "\r\n"):
            parser.error(f"invalid --header {value!r}")
        if name.casefold() in reserved:
            parser.error(f"header {name!r} is controlled by NameSleuth and cannot be overridden")
        if name.casefold() in {existing.casefold() for existing in headers}:
            parser.error(f"duplicate custom header: {name}")
        headers[name] = content
    return headers


def validate_proxy(value: str | None) -> str | None:
    if value is None:
        return None
    parsed = urlsplit(value)
    try:
        _ = parsed.port
    except ValueError as exc:
        raise ValueError(f"invalid proxy URL: {exc}") from exc
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("proxy must be an HTTP(S) URL with a fixed host and no embedded credentials")
    if parsed.query or parsed.fragment:
        raise ValueError("proxy URL cannot contain a query or fragment")
    return value


def parse_batch_data(content: str, input_format: str, column: str) -> list[str]:
    if input_format == "lines":
        return [line.strip() for line in content.splitlines() if line.strip() and not line.lstrip().startswith("#")]
    if input_format == "csv":
        reader = csv.DictReader(io.StringIO(content))
        if not reader.fieldnames or column not in reader.fieldnames:
            raise ValueError(f"CSV has no {column!r} column")
        return [str(row[column]).strip() for row in reader if row.get(column)]
    try:
        data = json.loads(content)
    except json.JSONDecodeError as exc:
        raise ValueError(f"invalid JSON input: {exc}") from exc
    if isinstance(data, dict):
        data = data.get("usernames")
    if not isinstance(data, list):
        raise ValueError("JSON input must be a list of usernames or objects")
    names = []
    for item in data:
        value = item if isinstance(item, str) else item.get(column) if isinstance(item, dict) else None
        if not isinstance(value, str):
            raise ValueError(f"JSON row must be a string or contain a string {column!r} field")
        names.append(value.strip())
    return [name for name in names if name]


def read_usernames(args: argparse.Namespace, parser: argparse.ArgumentParser) -> list[str]:
    names = list(args.usernames)
    if len(names) > args.max_users:
        parser.error(f"input contains more than {args.max_users} usernames")
    if args.batch_file:
        try:
            if args.batch_file == "-":
                content = sys.stdin.read(10 * 1024 * 1024 + 1)
            else:
                with Path(args.batch_file).open("rb") as source:
                    raw = source.read(10 * 1024 * 1024 + 1)
                content = raw.decode("utf-8")
            if len(content.encode("utf-8")) > 10 * 1024 * 1024:
                parser.error("batch input exceeds the 10 MiB size limit")
            names.extend(parse_batch_data(content, args.input_format, args.username_column))
        except (OSError, UnicodeError, ValueError) as exc:
            parser.error(f"could not read batch file {args.batch_file}: {exc}")
    if not names:
        names = ["dinesh"]
    if len(names) > args.max_users:
        parser.error(f"input contains more than {args.max_users} usernames")
    validated = []
    for name in names:
        try:
            validated.append(validate_username(name))
        except ValueError as exc:
            parser.error(f"invalid username {name!r}: {exc}")
    return list(dict.fromkeys(validated))


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Check public profile URLs for usernames (best-effort results)."
    )
    parser.add_argument("usernames", nargs="*", help="one or more usernames (default: dinesh)")
    parser.add_argument("--batch-file", metavar="FILE", help="read usernames from a file; use - for stdin")
    parser.add_argument("--input-format", choices=("lines", "csv", "json"), default="lines",
                        help="format used by --batch-file (default: lines)")
    parser.add_argument("--username-column", default="username", help="field/column name for CSV or JSON objects")
    parser.add_argument("--export", "--json", nargs="?", const="", dest="legacy_export", metavar="FILE",
                        help="write a JSON report; without FILE choose a default filename")
    parser.add_argument("--output", type=Path, help="write results to a file")
    parser.add_argument("--archive-dir", type=Path, help="save a timestamped report in this directory")
    parser.add_argument("--format", choices=("table", "json", "jsonl", "csv", "tsv", "xml", "markdown", "html", "bundle", "summary", "links"), default="table")
    parser.add_argument("--html-title", default="NameSleuth report", help="title used in HTML reports")
    parser.add_argument("--timeout", type=float, default=8.0, help="total request timeout in seconds")
    parser.add_argument("--connect-timeout", type=float, help="connection timeout in seconds")
    parser.add_argument("--read-timeout", type=float, help="socket read timeout in seconds")
    parser.add_argument("--retries", type=int, default=1, help="retries for transient errors (0–5)")
    parser.add_argument("--retry-delay", type=float, default=0.4, help="initial exponential retry delay")
    parser.add_argument("--retry-on-429", action="store_true", help="retry HTTP 429 using Retry-After when provided")
    parser.add_argument("--concurrency", type=int, default=8, help="simultaneous requests per username (max 64)")
    parser.add_argument("--batch-delay", type=float, default=1.0, help="pause between usernames")
    parser.add_argument("--max-users", type=int, default=250, help="maximum input usernames")
    parser.add_argument("--cache", type=Path, metavar="DB", help="enable SQLite result cache")
    parser.add_argument("--cache-ttl", type=float, default=24.0, help="cache lifetime in hours")
    parser.add_argument("--offline", action="store_true", help="use only fresh cache results")
    parser.add_argument("--stale-cache-fallback", action="store_true", help="serve expired cache results when a live check is inconclusive")
    parser.add_argument("--clear-cache", action="store_true", help="clear cache before scanning")
    parser.add_argument("--cache-stats", action="store_true", help="show cache entry counts and exit")
    parser.add_argument("--method", choices=("GET", "HEAD"), default="GET")
    parser.add_argument("--max-redirects", type=int, default=10, help="maximum redirects to follow (0–50)")
    parser.add_argument("--no-follow-redirects", action="store_true", help="report 3xx responses without following them")
    parser.add_argument("--user-agent", help="override the HTTP User-Agent")
    parser.add_argument("--header", action="append", default=[], metavar="NAME:VALUE", help="add a request header; repeatable")
    parser.add_argument("--proxy", help="HTTP(S) proxy URL without embedded credentials")
    parser.add_argument("--request-delay", type=float, default=0.0, help="minimum seconds between request starts")
    parser.add_argument("--progress", action="store_true", help="show per-platform progress on stderr")
    parser.add_argument("--quiet", action="store_true", help="suppress terminal tables and save messages")
    parser.add_argument("--summary-only", action="store_true", help="show only summary counts in table mode")
    parser.add_argument("--no-summary", action="store_true", help="hide summary counts in table mode")
    parser.add_argument("--explain", action="store_true", help="show an interpretation note per table row")
    parser.add_argument("--only-status", action="append", choices=tuple(STATUS_RANK), help="include only these statuses in detailed rows/exports")
    parser.add_argument("--exclude-status", action="append", choices=tuple(STATUS_RANK), help="omit these statuses from detailed rows/exports")
    parser.add_argument("--sort", choices=("status", "platform", "latency"), default="status")
    parser.add_argument("--category", action="append", dest="categories", help="include a platform category; repeatable")
    parser.add_argument("--list-categories", action="store_true", help="list category names and exit")
    parser.add_argument("--shuffle-platforms", action="store_true", help="randomize platform order")
    parser.add_argument("--random-seed", type=int, help="seed platform shuffling for reproducibility")
    parser.add_argument("--limit-platforms", type=int, help="check only the first N selected platforms")
    parser.add_argument("--json-indent", type=int, default=2, help="JSON indentation (0–8 spaces)")
    parser.add_argument("--platform-config", type=Path, help="JSON file containing extra HTTPS platform URL templates")
    parser.add_argument("--platform", action="append", dest="platform_names", metavar="NAME")
    parser.add_argument("--exclude-platform", action="append", dest="excluded_platform_names", metavar="NAME")
    parser.add_argument("--fail-on-status", action="append", choices=tuple(STATUS_RANK))
    parser.add_argument("--dry-run", action="store_true", help="show target URLs without network requests")
    parser.add_argument("--links-only", action="store_true", help="export selected profile URLs without making requests")
    parser.add_argument("--compare", type=Path, metavar="REPORT", help="compare with a previous JSON report")
    parser.add_argument("--fail-on-change", action="store_true")
    parser.add_argument("--list-platforms", action="store_true")
    parser.add_argument("--doctor", action="store_true", help="show offline environment diagnostics")
    parser.add_argument("--no-color", action="store_true")
    parser.add_argument("--version", action="version", version=f"NameSleuth {__version__}")
    args = parser.parse_args(argv)

    if args.timeout <= 0 or any(value is not None and value <= 0 for value in (args.connect_timeout, args.read_timeout)):
        parser.error("all timeout values must be greater than zero")
    if not 0 <= args.retries <= 5:
        parser.error("--retries must be between 0 and 5")
    if args.retry_delay < 0 or args.batch_delay < 0 or args.request_delay < 0:
        parser.error("retry, batch, and request delays cannot be negative")
    if not 1 <= args.concurrency <= 64 or args.max_users < 1:
        parser.error("--concurrency must be 1–64 and --max-users must be positive")
    if args.cache_ttl <= 0:
        parser.error("--cache-ttl must be greater than zero")
    if not 0 <= args.max_redirects <= 50:
        parser.error("--max-redirects must be between 0 and 50")
    if not 0 <= args.json_indent <= 8:
        parser.error("--json-indent must be between 0 and 8")
    if args.user_agent is not None and (
        not args.user_agent.strip() or len(args.user_agent) > 256 or "\r" in args.user_agent or "\n" in args.user_agent
    ):
        parser.error("--user-agent must be 1–256 characters and contain no line breaks")
    if (args.offline or args.stale_cache_fallback or args.clear_cache or args.cache_stats) and not args.cache:
        parser.error("cache options require --cache DB")
    if args.clear_cache and args.cache_stats:
        parser.error("--clear-cache and --cache-stats cannot be used together")
    if args.offline and args.clear_cache:
        parser.error("--offline cannot be combined with --clear-cache")
    table_only = args.output is None and args.legacy_export is None and args.format == "table"
    if args.summary_only and not table_only:
        parser.error("--summary-only is available only for terminal table output")
    if args.no_summary and not table_only:
        parser.error("--no-summary is available only for terminal table output")
    if args.explain and not table_only:
        parser.error("--explain is available only for terminal table output")
    if set(args.only_status or ()).intersection(args.exclude_status or ()):
        parser.error("a status cannot be both included and excluded")
    if args.limit_platforms is not None and args.limit_platforms < 1:
        parser.error("--limit-platforms must be at least 1")
    if not args.html_title.strip() or len(args.html_title) > 120:
        parser.error("--html-title must be 1–120 characters")
    if args.fail_on_change and not args.compare:
        parser.error("--fail-on-change requires --compare REPORT")
    if args.dry_run and args.compare:
        parser.error("--compare cannot be combined with --dry-run")
    if args.output and args.legacy_export is not None:
        parser.error("use either --output or --export, not both")
    if args.archive_dir and (args.output or args.legacy_export is not None):
        parser.error("use either --archive-dir or --output/--export")
    if args.format == "bundle" and args.output is None and args.archive_dir is None:
        parser.error("--format bundle requires --output FILE or --archive-dir DIR")
    if args.legacy_export is not None:
        args.output = Path(args.legacy_export) if args.legacy_export else None
        args.format = "json"
    if args.output and args.format == "table":
        args.format = {".csv": "csv", ".tsv": "tsv", ".xml": "xml", ".md": "markdown", ".html": "html", ".htm": "html", ".jsonl": "jsonl", ".zip": "bundle", ".txt": "links"}.get(
            args.output.suffix.lower(), "json"
        )
    if args.links_only:
        if args.compare or args.fail_on_change:
            parser.error("--links-only cannot be combined with report comparison options")
        if args.only_status or args.exclude_status:
            parser.error("status filters cannot be used with --links-only")
        if args.format == "table":
            args.format = "links"
        if args.format not in {"links", "json", "csv", "tsv"}:
            parser.error("--links-only supports only links, JSON, CSV, or TSV output")
    try:
        args.proxy = validate_proxy(args.proxy)
    except ValueError as exc:
        parser.error(str(exc))
    args.custom_headers = parse_headers(args.header, parser)

    extra = []
    if args.platform_config:
        try:
            extra = load_platforms(args.platform_config)
        except ValueError as exc:
            parser.error(str(exc))
    args.all_platforms = [*PLATFORMS, *extra]
    lookup = {platform.name.casefold(): platform for platform in args.all_platforms}
    if args.platform_names:
        unknown = [name for name in args.platform_names if name.casefold() not in lookup]
        if unknown:
            parser.error(f"unknown platform(s): {', '.join(unknown)}")
        selected = list(dict.fromkeys(lookup[name.casefold()] for name in args.platform_names))
    else:
        selected = list(args.all_platforms)
    exclusions = [name.casefold() for name in (args.excluded_platform_names or [])]
    unknown_exclusions = [name for name in (args.excluded_platform_names or []) if name.casefold() not in lookup]
    if unknown_exclusions:
        parser.error(f"unknown excluded platform(s): {', '.join(unknown_exclusions)}")
    category_lookup = {platform.category.casefold() for platform in args.all_platforms}
    requested_categories = [category.casefold() for category in (args.categories or [])]
    unknown_categories = [category for category in (args.categories or []) if category.casefold() not in category_lookup]
    if unknown_categories:
        parser.error(f"unknown category/categories: {', '.join(unknown_categories)}; choices: {', '.join(sorted(category_lookup))}")
    if requested_categories:
        selected = [platform for platform in selected if platform.category.casefold() in requested_categories]
    args.selected_platforms = [platform for platform in selected if platform.name.casefold() not in exclusions]
    if args.shuffle_platforms or args.random_seed is not None:
        random.Random(args.random_seed).shuffle(args.selected_platforms)
    if args.limit_platforms is not None:
        args.selected_platforms = args.selected_platforms[:args.limit_platforms]
    args.validated_usernames = [] if args.list_platforms or args.list_categories or args.cache_stats or args.doctor else read_usernames(args, parser)
    if len(args.validated_usernames) > args.max_users:
        parser.error(f"input contains {len(args.validated_usernames)} usernames; limit is {args.max_users}")
    if args.legacy_export == "":
        default_file = f"username_check_{args.validated_usernames[0]}.json" if len(args.validated_usernames) == 1 else "username_checks.json"
        args.output = Path(default_file)
    if args.archive_dir:
        if args.format == "table":
            args.format = "links" if args.links_only else "json"
        suffix = {"json": ".json", "jsonl": ".jsonl", "csv": ".csv", "tsv": ".tsv",
                  "xml": ".xml", "markdown": ".md", "html": ".html", "bundle": ".zip",
                  "summary": ".summary.json", "links": ".txt"}[args.format]
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        stem = args.validated_usernames[0] if len(args.validated_usernames) == 1 else "batch"
        args.output = args.archive_dir / f"{stem}_{stamp}{suffix}"
    return args


async def run_scans(args: argparse.Namespace) -> tuple[list[dict], float]:
    start = time.perf_counter()
    reports = []
    cache = ResultCache(args.cache, args.cache_ttl * 3600) if args.cache else None
    try:
        if cache is not None and args.clear_cache:
            print(f"Cleared {cache.clear()} cached result(s).", file=sys.stderr)
        for index, username in enumerate(args.validated_usernames, start=1):
            if len(args.validated_usernames) > 1 and args.format == "table" and not args.quiet:
                print(f"[{index}/{len(args.validated_usernames)}] Checking {username}…")
            item_start = time.perf_counter()
            progress_callback = None
            if args.progress and not args.quiet:
                def progress_callback(done: int, total: int, result: CheckResult) -> None:
                    ending = "\n" if done == total else ""
                    print(f"\r{username}: {done}/{total} {result.platform} — {result.status}",
                          end=ending, file=sys.stderr, flush=True)
            results = await scan(
                username, args.selected_platforms, concurrency=args.concurrency,
                timeout=args.timeout, retries=args.retries, retry_delay=args.retry_delay,
                cache=cache, offline=args.offline, method=args.method,
                max_redirects=args.max_redirects, user_agent=args.user_agent,
                request_delay=args.request_delay, sort_by=args.sort,
                progress_callback=progress_callback, connect_timeout=args.connect_timeout,
                read_timeout=args.read_timeout, proxy=args.proxy, custom_headers=args.custom_headers,
                retry_rate_limit=args.retry_on_429, stale_cache_fallback=args.stale_cache_fallback,
                follow_redirects=not args.no_follow_redirects,
            )
            duration = time.perf_counter() - item_start
            reports.append(build_report(username, results, duration))
            if args.format == "table" and not args.quiet:
                print_results(
                    username, results, duration, sys.stdout.isatty() and not args.no_color,
                    summary_only=args.summary_only, only_status=args.only_status or (),
                    exclude_status=args.exclude_status or (), no_summary=args.no_summary, explain=args.explain,
                )
            if index < len(args.validated_usernames) and args.batch_delay:
                await asyncio.sleep(args.batch_delay)
    finally:
        if cache is not None:
            cache.close()
    return reports, time.perf_counter() - start


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    if args.cache_stats:
        cache = ResultCache(args.cache, args.cache_ttl * 3600)
        try:
            print(json.dumps(cache.stats(), indent=args.json_indent))
        finally:
            cache.close()
        return 0
    if args.doctor:
        api_extra = all(importlib.util.find_spec(name) is not None for name in ("fastapi", "uvicorn"))
        diagnostics = {
            "status": "ok",
            "version": __version__,
            "python_version": sys.version.split()[0],
            "aiohttp_version": aiohttp.__version__,
            "built_in_platforms": len(PLATFORMS),
            "available_platforms": len(args.all_platforms),
            "optional_api_extra_installed": api_extra,
            "network_requests_made": 0,
        }
        if args.format == "json":
            print(json.dumps(diagnostics, indent=args.json_indent, ensure_ascii=False))
        else:
            for key, value in diagnostics.items():
                print(f"{key.replace('_', ' ').title()}: {value}")
        return 0
    if args.list_categories:
        categories = sorted({platform.category for platform in args.all_platforms})
        if args.format == "json":
            print(json.dumps(categories, indent=args.json_indent, ensure_ascii=False))
        else:
            print("Supported categories:")
            for category in categories:
                print(f"- {category}")
        return 0
    if args.list_platforms:
        if args.format == "json":
            print(json.dumps([asdict(platform) for platform in args.all_platforms], indent=args.json_indent, ensure_ascii=False))
        else:
            print("Supported platforms:")
            for platform in args.all_platforms:
                print(f"- {platform.name} [{platform.category}]")
        return 0
    if args.links_only:
        link_rows = profile_link_rows(args.validated_usernames, args.selected_platforms)
        content = render_link_rows(link_rows, args.format)
        if args.output is not None:
            atomic_write(args.output, content)
            if not args.quiet:
                print(f"Saved {len(link_rows)} profile link(s) to {args.output}")
        else:
            sys.stdout.write(content)
        return 0
    if args.dry_run:
        for username in args.validated_usernames:
            print(f"{username}:")
            for platform in args.selected_platforms:
                try:
                    print(f"  {platform.name:<17} [{platform.category}] {profile_url(platform, username)}")
                except ValueError as exc:
                    print(f"  {platform.name:<17} SKIPPED ({exc})")
        print("Dry run: no network requests made.")
        return 0

    baseline = None
    if args.compare:
        try:
            baseline = json.loads(args.compare.read_text(encoding="utf-8"))
            if not isinstance(baseline, dict) or not ("scans" in baseline or "results" in baseline):
                raise ValueError("expected a NameSleuth JSON report with result rows")
            scans = baseline.get("scans", [baseline])
            if not isinstance(scans, list) or any(
                not isinstance(item, dict) or not isinstance(item.get("results"), list) for item in scans
            ):
                raise ValueError("comparison report has an invalid scans/results structure")
        except (OSError, UnicodeError, json.JSONDecodeError, ValueError) as exc:
            print(f"Could not read comparison report: {exc}", file=sys.stderr)
            return 2
    try:
        reports, duration = asyncio.run(run_scans(args))
    except KeyboardInterrupt:
        print("\nScan interrupted.", file=sys.stderr)
        return 130
    changes = compare_statuses(reports, baseline) if baseline is not None else None
    if changes is not None and not args.quiet:
        print(f"Status changes since baseline: {len(changes)}", file=sys.stderr)
    detailed_reports = filter_report_rows(reports, args.only_status or (), args.exclude_status or ())

    if args.format == "json" and args.output is None:
        print(json.dumps(json_report(detailed_reports, duration, changes), indent=args.json_indent, ensure_ascii=False))
    elif args.format == "summary" and args.output is None:
        print(json.dumps(summary_report(reports, duration), indent=args.json_indent, ensure_ascii=False))
    elif args.format == "links" and args.output is None:
        sys.stdout.write(render_link_rows(scan_link_rows(detailed_reports)))
    elif args.format == "csv" and args.output is None:
        sys.stdout.write(render_csv(detailed_reports, changes or ()))
    elif args.format == "tsv" and args.output is None:
        sys.stdout.write(render_tsv(detailed_reports, changes or ()))
    elif args.format == "xml" and args.output is None:
        sys.stdout.write(render_xml(detailed_reports, changes or ()))
    elif args.format == "markdown" and args.output is None:
        sys.stdout.write(render_markdown(detailed_reports, changes or ()))
    elif args.format == "html" and args.output is None:
        sys.stdout.write(render_html(detailed_reports, changes or (), title=args.html_title))
    elif args.format == "jsonl" and args.output is None:
        sys.stdout.write(render_jsonl(detailed_reports, changes or ()))
    elif args.output is not None:
        output_reports = reports if args.format == "summary" else detailed_reports
        write_output(
            args.output, args.format, output_reports, duration, changes,
            json_indent=args.json_indent, html_title=args.html_title,
        )
        if not args.quiet:
            print(f"Saved {args.format.upper()} report to {args.output}")
    failures = {result["status"] for report in reports for result in report["results"]}
    if args.fail_on_status and failures.intersection(args.fail_on_status):
        return 1
    if args.fail_on_change and changes:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
