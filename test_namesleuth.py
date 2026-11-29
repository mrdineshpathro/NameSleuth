import asyncio
import hashlib
import io
import json
import os
import tempfile
import unittest
import xml.etree.ElementTree as ET
import zipfile
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import AsyncMock, patch

import namesleuth


class FakeResponse:
    def __init__(self, status, url, headers=None):
        self.status = status
        self.url = url
        self.headers = headers or {}
        self.history = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class FakeSessionContext:
    def __init__(self, session, **kwargs):
        self.session = session
        self.kwargs = kwargs

    async def __aenter__(self):
        return self.session

    async def __aexit__(self, *exc):
        return False


class FakeSession:
    def __init__(self, status=200):
        self.statuses = list(status) if isinstance(status, (list, tuple)) else [status]
        self.requested_url = None
        self.calls = 0
        self.last_method = None
        self.last_kwargs = None

    def get(self, url, **kwargs):
        return self._request("GET", url, **kwargs)

    def head(self, url, **kwargs):
        return self._request("HEAD", url, **kwargs)

    def _request(self, method, url, **kwargs):
        self.requested_url = url
        self.calls += 1
        self.last_method = method
        self.last_kwargs = kwargs
        status = self.statuses[min(self.calls - 1, len(self.statuses) - 1)]
        return FakeResponse(status, url)


class NameSleuthTests(unittest.IsolatedAsyncioTestCase):
    def test_path_username_is_encoded(self):
        platform = namesleuth.Platform("Example", "https://example.com/u/{username}")
        self.assertEqual(namesleuth.profile_url(platform, "a.b"), "https://example.com/u/a.b")

    def test_username_validation_rejects_url_delimiters(self):
        for username in ("", "../etc", "name/other", "hello world", "a?b"):
            with self.subTest(username=username), self.assertRaises(ValueError):
                namesleuth.validate_username(username)

    def test_subdomain_username_must_be_single_label(self):
        tumblr = next(p for p in namesleuth.PLATFORMS if p.name == "Tumblr")
        with self.assertRaises(ValueError):
            namesleuth.profile_url(tumblr, "has.dot")

    async def test_http_status_mapping_and_url(self):
        platform = namesleuth.Platform("Example", "https://example.com/{username}")
        session = FakeSession(404)
        result = await namesleuth.check_username(session, platform, "person", asyncio.Semaphore(1))
        self.assertEqual(result.status, "available")
        self.assertEqual(result.status_code, 404)
        self.assertEqual(session.requested_url, "https://example.com/person")

    async def test_client_error_becomes_error_result(self):
        platform = namesleuth.Platform("Example", "https://example.com/{username}")
        session = FakeSession()
        with patch.object(session, "get", side_effect=__import__("aiohttp").ClientError("offline")):
            result = await namesleuth.check_username(session, platform, "person", asyncio.Semaphore(1))
        self.assertEqual(result.status, "error")
        self.assertIn("offline", result.error)

    async def test_timeout_becomes_timeout_result(self):
        platform = namesleuth.Platform("Example", "https://example.com/{username}")
        session = FakeSession()
        with patch.object(session, "get", side_effect=asyncio.TimeoutError):
            result = await namesleuth.check_username(
                session, platform, "person", asyncio.Semaphore(1), retries=1, retry_delay=0,
            )
        self.assertEqual(result.status, "timeout")
        self.assertIsNone(result.status_code)

    def test_export_round_trip_includes_structured_results(self):
        result = namesleuth.CheckResult("GitHub", "person", "exists", "https://github.com/person", 200)
        report = namesleuth.build_report("person", [result], 0.25)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "nested" / "result.json"
            namesleuth.write_output(path, "json", [report], 0.25)
            payload = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(payload["username"], "person")
        self.assertEqual(payload["results"][0]["status"], "exists")
        self.assertEqual(payload["summary"]["exists"], 1)
        self.assertEqual(payload["scan_time_seconds"], 0.25)

    def test_batch_args_validate_deduplicate_and_default_export_name(self):
        with tempfile.TemporaryDirectory() as directory:
            batch = Path(directory) / "names.txt"
            batch.write_text("# names\nalice\n\nbob\nalice\n", encoding="utf-8")
            args = namesleuth.parse_args(["alice", "--batch-file", str(batch), "--export"])
        self.assertEqual(args.validated_usernames, ["alice", "bob"])
        self.assertEqual(args.output, Path("username_checks.json"))
        self.assertEqual(args.format, "json")

    def test_csv_export_has_one_row_per_result(self):
        results = [
            namesleuth.CheckResult("GitHub", "person", "exists", "https://github.com/person", 200),
            namesleuth.CheckResult("Reddit", "person", "unknown", "https://reddit.com/user/person", 403),
        ]
        csv_text = namesleuth.render_csv([namesleuth.build_report("person", results, 1.0)])
        self.assertEqual(len(csv_text.strip().splitlines()), 3)
        self.assertIn("GitHub,social,exists,200", csv_text)

    def test_csv_and_tsv_exports_neutralize_spreadsheet_formulas(self):
        report = namesleuth.build_report("=2+2", [
            namesleuth.CheckResult("GitHub", "=2+2", "exists", "https://github.com/=2+2", 200),
        ], 1.0)
        self.assertIn("'=2+2", namesleuth.render_csv([report]))
        self.assertIn("'=2+2", namesleuth.render_tsv([report]))
        link_csv = namesleuth.render_link_rows([
            {"username": "@SUM(A1:A2)", "platform": "Example", "category": "social", "url": "https://example.com/u"}
        ], "csv")
        self.assertIn("'@SUM(A1:A2)", link_csv)

    def test_list_platforms_does_not_require_username(self):
        args = namesleuth.parse_args(["--list-platforms"])
        self.assertEqual(args.validated_usernames, [])
        self.assertEqual(len(namesleuth.PLATFORMS), 42)

    def test_added_social_profiles_use_direct_https_pages(self):
        by_name = {platform.name: platform for platform in namesleuth.PLATFORMS}
        added = {
            "Facebook", "YouTube", "Threads", "Bluesky", "Telegram", "Snapchat", "SoundCloud",
            "Behance", "Dribbble", "Patreon", "Substack", "DEV Community", "Keybase", "VK", "Flickr", "Quora",
        }
        self.assertTrue(added.issubset(by_name))
        for name in added:
            with self.subTest(platform=name):
                url = namesleuth.profile_url(by_name[name], "sample_user")
                self.assertTrue(url.startswith("https://"))
                self.assertNotIn("/api/", url)

    def test_ten_additional_public_profile_templates(self):
        by_name = {platform.name: platform for platform in namesleuth.PLATFORMS}
        added = {"Rumble", "Gab", "GETTR", "Minds", "Mastodon.social", "Letterboxd", "Last.fm", "Ravelry", "About.me", "Odysee"}
        self.assertTrue(added.issubset(by_name))
        for name in added:
            with self.subTest(platform=name):
                self.assertTrue(namesleuth.profile_url(by_name[name], "sample_user").startswith("https://"))

    async def test_transient_server_error_is_retried(self):
        platform = namesleuth.Platform("Example", "https://example.com/{username}")
        session = FakeSession([503, 200])
        result = await namesleuth.check_username(
            session, platform, "person", asyncio.Semaphore(1), retries=1, retry_delay=0,
        )
        self.assertEqual(result.status, "exists")
        self.assertEqual(result.attempts, 2)
        self.assertEqual(session.calls, 2)

    async def test_rate_limit_is_not_misreported_or_retried(self):
        platform = namesleuth.Platform("Example", "https://example.com/{username}")
        session = FakeSession(429)
        result = await namesleuth.check_username(
            session, platform, "person", asyncio.Semaphore(1), retries=3, retry_delay=0,
        )
        self.assertEqual(result.status, "rate_limited")
        self.assertEqual(session.calls, 1)

    async def test_forbidden_response_is_classified_as_blocked(self):
        platform = namesleuth.Platform("Example", "https://example.com/{username}")
        result = await namesleuth.check_username(
            FakeSession(403), platform, "person", asyncio.Semaphore(1), retries=0,
        )
        self.assertEqual(result.status, "blocked")

    def test_sqlite_cache_round_trip_and_ttl_expiry(self):
        platform = namesleuth.Platform("Example", "https://example.com/{username}")
        with tempfile.TemporaryDirectory() as directory:
            cache = namesleuth.ResultCache(Path(directory) / "cache.db", 60)
            result = namesleuth.CheckResult("Example", "person", "exists", "https://example.com/person", 200)
            cache.put(result)
            cached = cache.get(platform, "person")
            self.assertIsNotNone(cached)
            self.assertTrue(cached.cached)
            self.assertEqual(cached.status, "exists")
            cache.ttl_seconds = -1
            self.assertIsNone(cache.get(platform, "person"))
            cache.close()

    async def test_cache_hit_avoids_http_request(self):
        platform = namesleuth.Platform("Example", "https://example.com/{username}")
        with tempfile.TemporaryDirectory() as directory:
            cache = namesleuth.ResultCache(Path(directory) / "cache.db", 60)
            cache.put(namesleuth.CheckResult("Example", "person", "available", "https://example.com/person", 404))
            session = FakeSession(200)
            result = await namesleuth.check_username(
                session, platform, "person", asyncio.Semaphore(1), cache=cache,
            )
            self.assertTrue(result.cached)
            self.assertEqual(result.status, "available")
            self.assertEqual(session.calls, 0)
            cache.close()

    def test_custom_platform_config_requires_safe_https_template(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "platforms.json"
            path.write_text(json.dumps([{"name": "Code Forge", "url": "https://code.example/u/{username}"}]))
            platforms = namesleuth.load_platforms(path)
            self.assertEqual(namesleuth.profile_url(platforms[0], "a/b"), "https://code.example/u/a%2Fb")
            path.write_text(json.dumps([{"name": "Unsafe", "url": "http://example.com/{username}"}]))
            with self.assertRaises(ValueError):
                namesleuth.load_platforms(path)

    def test_cli_can_select_custom_platform(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "platforms.json"
            path.write_text(json.dumps([{"name": "Code Forge", "url": "https://code.example/u/{username}"}]))
            args = namesleuth.parse_args(["alice", "--platform-config", str(path), "--platform", "code forge"])
        self.assertEqual([platform.name for platform in args.selected_platforms], ["Code Forge"])

    def test_html_export_escapes_untrusted_fields(self):
        result = namesleuth.CheckResult("<script>", "person", "exists", "https://example.com/?q=\"bad\"", 200)
        report = namesleuth.build_report("person", [result], 1)
        markup = namesleuth.render_html([report])
        self.assertEqual(markup.count("<script>"), 1)  # only the built-in local filter script
        self.assertIn("&lt;script&gt;", markup)
        self.assertNotIn("<script></td>", markup)

    def test_html_report_has_offline_search_filter_and_status_totals(self):
        reports = [namesleuth.build_report("person", [
            namesleuth.CheckResult("GitHub", "person", "exists", "https://github.com/person", 200),
            namesleuth.CheckResult("Reddit", "person", "blocked", "https://reddit.com/u/person", 403),
        ], 1)]
        markup = namesleuth.render_html(reports)
        self.assertIn('id="report-search"', markup)
        self.assertIn('id="status-filter"', markup)
        self.assertIn('data-status="exists"', markup)
        self.assertIn("Exists</span><strong>1", markup)
        self.assertIn("row.dataset.status===status.value", markup)
        self.assertNotIn("src=\"http", markup)

    def test_html_report_has_ten_additional_local_interaction_features(self):
        report = namesleuth.build_report("person", [
            namesleuth.CheckResult("GitHub", "person", "exists", "https://github.com/person", 200),
        ], 1)
        markup = namesleuth.render_html([report])
        for marker in (
            'id="category-filter"', 'id="platform-filter"', 'id="clear-filters"',
            'class="sort-button"', 'id="empty-state"', 'id="print-report"',
            'id="download-csv"', 'id="copy-links"', '<time datetime=',
            '@media print', '@media(max-width:700px)',
        ):
            with self.subTest(marker=marker):
                self.assertIn(marker, markup)
        self.assertIn('aria-live="polite"', markup)
        self.assertIn("URL.createObjectURL", markup)
        self.assertIn("navigator.clipboard", markup)

    def test_report_bundle_contains_offline_formats_and_verified_manifest(self):
        result = namesleuth.CheckResult("GitHub", "person", "exists", "https://github.com/person", 200)
        report = namesleuth.build_report("person", [result], 0.25)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "report.zip"
            namesleuth.write_output(path, "bundle", [report], 0.25)
            with zipfile.ZipFile(path) as archive:
                self.assertEqual(set(archive.namelist()), {"report.html", "report.json", "report.csv", "manifest.json"})
                manifest = json.loads(archive.read("manifest.json"))
                for item in manifest["files"]:
                    content = archive.read(item["name"])
                    self.assertEqual(item["size_bytes"], len(content))
                    self.assertEqual(item["sha256"], hashlib.sha256(content).hexdigest())
                self.assertIn(b"report-search", archive.read("report.html"))
                self.assertEqual(json.loads(archive.read("report.json"))["username"], "person")

    def test_zip_output_extension_selects_bundle_format(self):
        args = namesleuth.parse_args(["alice", "--output", "reports.zip"])
        self.assertEqual(args.format, "bundle")
        archived = namesleuth.parse_args(["alice", "--format", "bundle", "--archive-dir", "reports"])
        self.assertEqual(archived.output.suffix, ".zip")
        self.assertEqual(archived.format, "bundle")

    def test_summary_report_is_compact_and_includes_category_totals(self):
        reports = [namesleuth.build_report("person", [
            namesleuth.CheckResult("GitHub", "person", "exists", "https://github.com/person", 200, category="developer"),
            namesleuth.CheckResult("Reddit", "person", "blocked", "https://reddit.com/u/person", 403, category="social"),
        ], 0.3)]
        summary = namesleuth.summary_report(reports, 0.3)
        self.assertEqual(summary["schema_version"], 1)
        self.assertEqual(summary["result_count"], 2)
        self.assertEqual(summary["by_category"], {"developer": 1, "social": 1})
        self.assertNotIn("results", summary["scans"][0])

    def test_status_filters_apply_to_details_but_preserve_summary(self):
        report = namesleuth.build_report("person", [
            namesleuth.CheckResult("GitHub", "person", "exists", "https://github.com/person", 200),
            namesleuth.CheckResult("Reddit", "person", "blocked", "https://reddit.com/u/person", 403),
        ], 1)
        included = namesleuth.filter_report_rows([report], only_status=("exists",))
        excluded = namesleuth.filter_report_rows([report], exclude_status=("blocked",))
        for result in (included, excluded):
            self.assertEqual([row["status"] for row in result[0]["results"]], ["exists"])
            self.assertEqual(result[0]["summary"]["blocked"], 1)

    def test_profile_links_can_be_built_without_http_requests(self):
        output = io.StringIO()
        with patch.object(namesleuth.asyncio, "run", side_effect=AssertionError("network path invoked")):
            with redirect_stdout(output):
                status = namesleuth.main(["alice", "--links-only", "--platform", "GitHub"])
        self.assertEqual(status, 0)
        self.assertIn("alice\tGitHub\tdeveloper\thttps://github.com/alice", output.getvalue())

    def test_platform_and_category_catalogs_support_json(self):
        platform_output = io.StringIO()
        with redirect_stdout(platform_output):
            namesleuth.main(["--list-platforms", "--format", "json"])
        platforms = json.loads(platform_output.getvalue())
        self.assertEqual(len(platforms), len(namesleuth.PLATFORMS))
        self.assertIn("url_pattern", platforms[0])
        category_output = io.StringIO()
        with redirect_stdout(category_output):
            namesleuth.main(["--list-categories", "--format", "json"])
        self.assertIn("social", json.loads(category_output.getvalue()))

    def test_doctor_reports_offline_runtime_diagnostics(self):
        output = io.StringIO()
        with patch.object(namesleuth.asyncio, "run", side_effect=AssertionError("network path invoked")):
            with redirect_stdout(output):
                namesleuth.main(["--doctor", "--format", "json"])
        report = json.loads(output.getvalue())
        self.assertEqual(report["status"], "ok")
        self.assertEqual(report["network_requests_made"], 0)
        self.assertEqual(report["built_in_platforms"], len(namesleuth.PLATFORMS))

    def test_report_writes_are_atomic_and_private_on_posix(self):
        result = namesleuth.CheckResult("GitHub", "person", "exists", "https://github.com/person", 200)
        report = namesleuth.build_report("person", [result], 0.1)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "report.json"
            namesleuth.write_output(path, "json", [report], 0.1)
            self.assertEqual(json.loads(path.read_text())["schema_version"], 1)
            self.assertEqual(list(Path(directory).glob(".*.tmp")), [])
            if os.name != "nt":
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_text_output_extension_selects_links_format(self):
        args = namesleuth.parse_args(["alice", "--output", "profile-links.txt"])
        self.assertEqual(args.format, "links")

    def test_jsonl_contains_one_record_per_platform_result(self):
        results = [
            namesleuth.CheckResult("GitHub", "person", "exists", "https://github.com/person", 200),
            namesleuth.CheckResult("Reddit", "person", "unknown", "https://reddit.com/user/person", 403),
        ]
        content = namesleuth.render_jsonl([namesleuth.build_report("person", results, 1)])
        records = [json.loads(line) for line in content.splitlines()]
        self.assertEqual(len(records), 2)
        self.assertEqual(records[0]["username"], "person")

    def test_compare_reports_detects_changes_and_new_platforms_only(self):
        old_results = [
            namesleuth.CheckResult("GitHub", "person", "exists", "https://github.com/person", 200),
            namesleuth.CheckResult("Reddit", "person", "exists", "https://reddit.com/user/person", 200),
        ]
        baseline = namesleuth.json_report([namesleuth.build_report("person", old_results, 1)], 1)
        current = [namesleuth.build_report("person", [
            namesleuth.CheckResult("GitHub", "person", "available", "https://github.com/person", 404),
            namesleuth.CheckResult("Twitch", "person", "exists", "https://twitch.tv/person", 200),
        ], 1)]
        changes = namesleuth.compare_statuses(current, baseline)
        by_platform = {change["platform"]: change for change in changes}
        self.assertEqual(by_platform["GitHub"]["previous_status"], "exists")
        self.assertEqual(by_platform["GitHub"]["status"], "available")
        self.assertIsNone(by_platform["Twitch"]["previous_status"])
        self.assertNotIn("Reddit", by_platform)  # Not scanned this time, so not a removal.

    def test_json_report_can_embed_comparison_changes(self):
        report = namesleuth.build_report("person", [], 1)
        changes = [{"username": "person", "platform": "GitHub", "previous_status": "exists", "status": "available"}]
        payload = namesleuth.json_report([report], 1, changes)
        self.assertEqual(payload["changes"], changes)

    async def test_head_method_and_redirect_cap_are_forwarded(self):
        platform = namesleuth.Platform("Example", "https://example.com/{username}")
        session = FakeSession(200)
        result = await namesleuth.check_username(
            session, platform, "person", asyncio.Semaphore(1), method="HEAD", max_redirects=3,
        )
        self.assertEqual(result.method, "HEAD")
        self.assertEqual(session.last_method, "HEAD")
        self.assertEqual(session.last_kwargs["max_redirects"], 3)

    async def test_request_pacer_waits_between_starts(self):
        pacer = namesleuth.RequestPacer(0.5)
        with patch.object(namesleuth.asyncio, "sleep", new_callable=AsyncMock) as sleep:
            await pacer.wait()
            await pacer.wait()
        sleep.assert_awaited_once()

    async def test_offline_mode_returns_cache_miss_without_request(self):
        platform = namesleuth.Platform("Example", "https://example.com/{username}")
        session = FakeSession()
        result = await namesleuth.check_username(
            session, platform, "person", asyncio.Semaphore(1), offline=True,
        )
        self.assertEqual(result.status, "cache_miss")
        self.assertEqual(session.calls, 0)

    async def test_scan_progress_and_custom_user_agent(self):
        session = FakeSession(200)
        context = FakeSessionContext(session, headers={"User-Agent": "custom-agent"})
        progress = []
        with (
            patch.object(namesleuth.aiohttp, "TCPConnector", return_value=None),
            patch.object(namesleuth.aiohttp, "ClientSession", return_value=context) as client_factory,
        ):
            results = await namesleuth.scan(
                "person", [namesleuth.Platform("One", "https://one.example/{username}"),
                           namesleuth.Platform("Two", "https://two.example/{username}")],
                user_agent="custom-agent", connect_timeout=1.2, read_timeout=2.4,
                proxy="http://proxy.example:8080", custom_headers={"X-Trace": "ok"},
                progress_callback=lambda done, total, result: progress.append((done, total)),
            )
        self.assertEqual(len(results), 2)
        self.assertEqual(progress[-1][0:2], (2, 2))
        self.assertEqual(client_factory.call_args.kwargs["headers"]["User-Agent"], "custom-agent")
        timeout = client_factory.call_args.kwargs["timeout"]
        self.assertEqual(timeout.connect, 1.2)
        self.assertEqual(timeout.sock_read, 2.4)
        self.assertEqual(session.last_kwargs["proxy"], "http://proxy.example:8080")
        self.assertEqual(session.last_kwargs["headers"]["X-Trace"], "ok")

    def test_result_sort_modes(self):
        rows = [
            namesleuth.CheckResult("Zed", "person", "exists", "", elapsed_ms=9),
            namesleuth.CheckResult("Alpha", "person", "available", "", elapsed_ms=3),
        ]
        self.assertEqual([r.platform for r in namesleuth.sort_results(rows, "platform")], ["Alpha", "Zed"])
        self.assertEqual([r.platform for r in namesleuth.sort_results(rows, "latency")], ["Alpha", "Zed"])

    def test_summary_only_hides_profile_rows(self):
        output = io.StringIO()
        rows = [namesleuth.CheckResult("GitHub", "person", "exists", "https://github.com/person", 200)]
        with redirect_stdout(output):
            namesleuth.print_results("person", rows, 0.1, False, summary_only=True)
        self.assertIn("Summary: exists 1", output.getvalue())
        self.assertNotIn("https://github.com/person", output.getvalue())

    def test_cache_stats_and_clear(self):
        platform = namesleuth.Platform("Example", "https://example.com/{username}")
        with tempfile.TemporaryDirectory() as directory:
            cache = namesleuth.ResultCache(Path(directory) / "cache.db", 60)
            cache.put(namesleuth.CheckResult("Example", "person", "exists", "https://example.com/person", 200))
            self.assertEqual(cache.stats(), {"entries": 1, "fresh": 1, "expired": 0})
            self.assertEqual(cache.clear(), 1)
            self.assertIsNone(cache.get(platform, "person"))
            cache.close()

    def test_cache_is_partitioned_by_request_method(self):
        platform = namesleuth.Platform("Example", "https://example.com/{username}")
        with tempfile.TemporaryDirectory() as directory:
            cache = namesleuth.ResultCache(Path(directory) / "cache.db", 60)
            cache.put(namesleuth.CheckResult(
                "Example", "person", "exists", "https://example.com/person", 200, method="GET",
            ))
            self.assertIsNotNone(cache.get(platform, "person", "GET"))
            self.assertIsNone(cache.get(platform, "person", "HEAD"))
            cache.close()

    def test_new_request_and_cache_options_parse(self):
        with tempfile.TemporaryDirectory() as directory:
            db = Path(directory) / "cache.db"
            args = namesleuth.parse_args([
                "person", "--cache", str(db), "--offline", "--method", "HEAD",
                "--max-redirects", "4", "--user-agent", "Test Agent",
                "--request-delay", "0.2", "--progress", "--sort", "latency",
                "--summary-only",
            ])
        self.assertTrue(args.offline)
        self.assertEqual(args.method, "HEAD")
        self.assertEqual(args.max_redirects, 4)
        self.assertEqual(args.user_agent, "Test Agent")
        self.assertEqual(args.request_delay, 0.2)
        self.assertTrue(args.progress)
        self.assertTrue(args.summary_only)
        self.assertEqual(args.sort, "latency")

    def test_cache_stats_command_prints_counts_without_scanning(self):
        with tempfile.TemporaryDirectory() as directory:
            db = Path(directory) / "cache.db"
            cache = namesleuth.ResultCache(db, 60)
            cache.put(namesleuth.CheckResult("Example", "person", "exists", "https://example.com/person", 200))
            cache.close()
            output = io.StringIO()
            with redirect_stdout(output):
                code = namesleuth.main(["--cache", str(db), "--cache-stats"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(output.getvalue())["entries"], 1)

    async def test_proxy_and_custom_header_are_forwarded(self):
        platform = namesleuth.Platform("Example", "https://example.com/{username}")
        session = FakeSession(200)
        await namesleuth.check_username(
            session, platform, "person", asyncio.Semaphore(1),
            proxy="http://proxy.example:8080", custom_headers={"X-Trace": "on"},
        )
        self.assertEqual(session.last_kwargs["proxy"], "http://proxy.example:8080")
        self.assertEqual(session.last_kwargs["headers"]["X-Trace"], "on")

    async def test_retry_on_429_respects_retry_after_seconds(self):
        platform = namesleuth.Platform("Example", "https://example.com/{username}")
        session = FakeSession([429, 200])
        session.get = lambda url, **kwargs: session._request("GET", url, **kwargs)
        original_get = session.get
        def get_with_retry_after(url, **kwargs):
            response = original_get(url, **kwargs)
            response.headers = {"Retry-After": "0"} if session.calls == 1 else {}
            return response
        session.get = get_with_retry_after
        result = await namesleuth.check_username(
            session, platform, "person", asyncio.Semaphore(1),
            retries=1, retry_rate_limit=True, retry_delay=0,
        )
        self.assertEqual(result.status, "exists")
        self.assertEqual(result.attempts, 2)

    def test_retry_after_accepts_seconds_dates_and_caps(self):
        self.assertEqual(namesleuth.parse_retry_after("3", 1), 3)
        self.assertEqual(namesleuth.parse_retry_after("999", 1, cap=30), 30)
        self.assertEqual(namesleuth.parse_retry_after("Thu, 01 Jan 2099 00:00:00 GMT", 1, cap=30), 30)
        self.assertEqual(namesleuth.parse_retry_after("not a date", 2), 2)

    async def test_response_diagnostics_are_recorded(self):
        platform = namesleuth.Platform("Example", "https://example.com/{username}")
        session = FakeSession()
        response = FakeResponse(200, "https://example.com/person", {"Content-Type": "text/html", "Server": "demo"})
        response.history = [object(), object()]
        with patch.object(session, "get", return_value=response):
            result = await namesleuth.check_username(session, platform, "person", asyncio.Semaphore(1))
        self.assertEqual(result.redirect_count, 2)
        self.assertEqual(result.content_type, "text/html")
        self.assertEqual(result.server, "demo")

    async def test_stale_cache_fallback_on_inconclusive_live_response(self):
        platform = namesleuth.Platform("Example", "https://example.com/{username}")
        with tempfile.TemporaryDirectory() as directory:
            cache = namesleuth.ResultCache(Path(directory) / "cache.db", 60)
            cache.put(namesleuth.CheckResult("Example", "person", "exists", "https://example.com/person", 200))
            cache.ttl_seconds = -1
            result = await namesleuth.check_username(
                FakeSession(503), platform, "person", asyncio.Semaphore(1),
                retries=0, cache=cache, stale_cache_fallback=True,
            )
            self.assertEqual(result.status, "exists")
            self.assertTrue(result.cache_stale)
            self.assertIn("using stale cache", result.error)
            cache.close()

    def test_only_status_filters_detail_rows_but_keeps_full_summary(self):
        output = io.StringIO()
        rows = [
            namesleuth.CheckResult("GitHub", "person", "exists", "https://github.com/person", 200),
            namesleuth.CheckResult("Reddit", "person", "available", "https://reddit.com/user/person", 404),
        ]
        with redirect_stdout(output):
            namesleuth.print_results("person", rows, 0.1, False, only_status=["exists"])
        self.assertIn("https://github.com/person", output.getvalue())
        self.assertNotIn("https://reddit.com/user/person", output.getvalue())
        self.assertIn("available 1", output.getvalue())

    def test_json_indent_controls_export_spacing(self):
        report = namesleuth.build_report("person", [], 0)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "result.json"
            namesleuth.write_output(path, "json", [report], 0, json_indent=0)
            content = path.read_text(encoding="utf-8")
        self.assertTrue(content.splitlines()[1].startswith('"schema_version"'))
        self.assertFalse(content.splitlines()[1].startswith('  '))

    def test_proxy_and_custom_headers_are_validated(self):
        self.assertEqual(namesleuth.validate_proxy("http://proxy.example:8080"), "http://proxy.example:8080")
        with self.assertRaises(ValueError):
            namesleuth.validate_proxy("ftp://proxy.example")
        args = namesleuth.parse_args(["person", "--header", "X-Trace: yes"])
        self.assertEqual(args.custom_headers, {"X-Trace": "yes"})

    def test_structured_batch_csv_and_json_inputs(self):
        csv_names = namesleuth.parse_batch_data("handle,other\nalice,x\nbob,y\n", "csv", "handle")
        json_names = namesleuth.parse_batch_data('[{"handle":"alice"},{"handle":"bob"}]', "json", "handle")
        self.assertEqual(csv_names, ["alice", "bob"])
        self.assertEqual(json_names, ["alice", "bob"])

    def test_custom_platform_category_and_category_filter(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "platforms.json"
            path.write_text(json.dumps([{"name": "QA Hub", "url": "https://qa.example/{username}", "category": "testing"}]))
            args = namesleuth.parse_args(["--platform-config", str(path), "--category", "testing", "--dry-run"])
        self.assertEqual([(item.name, item.category) for item in args.selected_platforms], [("QA Hub", "testing")])

    def test_category_listing_needs_no_username(self):
        args = namesleuth.parse_args(["--list-categories"])
        self.assertEqual(args.validated_usernames, [])
        self.assertIn("developer", {platform.category for platform in args.all_platforms})

    def test_seeded_shuffle_is_reproducible_and_limit_applies(self):
        first = namesleuth.parse_args(["person", "--shuffle-platforms", "--random-seed", "7", "--limit-platforms", "4"])
        second = namesleuth.parse_args(["person", "--shuffle-platforms", "--random-seed", "7", "--limit-platforms", "4"])
        self.assertEqual(first.selected_platforms, second.selected_platforms)
        self.assertEqual(len(first.selected_platforms), 4)

    async def test_redirects_can_be_reported_without_following(self):
        platform = namesleuth.Platform("Example", "https://example.com/{username}")
        session = FakeSession(302)
        result = await namesleuth.check_username(
            session, platform, "person", asyncio.Semaphore(1), follow_redirects=False,
        )
        self.assertEqual(result.status, "redirected")
        self.assertFalse(session.last_kwargs["allow_redirects"])

    def test_markdown_and_tsv_reports(self):
        result = namesleuth.CheckResult("GitHub", "person", "exists", "https://example.com/a|b", 200)
        report = namesleuth.build_report("person", [result], 0.1)
        markdown = namesleuth.render_markdown([report])
        tsv = namesleuth.render_tsv([report])
        self.assertIn("| social | exists |", markdown)
        self.assertIn("\\|", markdown)
        self.assertIn("person\tGitHub\tsocial", tsv)

    def test_custom_html_title_is_escaped(self):
        markup = namesleuth.render_html([], title="<hello>")
        self.assertIn("&lt;hello&gt;", markup)
        self.assertNotIn("<title><hello></title>", markup)

    def test_explanation_and_no_summary_table_modes(self):
        result = namesleuth.CheckResult("GitHub", "person", "available", "https://github.com/person", 404)
        output = io.StringIO()
        with redirect_stdout(output):
            namesleuth.print_results("person", [result], 0.1, False, no_summary=True, explain=True)
        self.assertIn("not definitive proof", output.getvalue())
        self.assertNotIn("Summary:", output.getvalue())

    def test_quiet_and_input_format_options_parse(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "batch.csv"
            path.write_text("handle\nalice\n", encoding="utf-8")
            args = namesleuth.parse_args(["--batch-file", str(path), "--input-format", "csv", "--username-column", "handle", "--quiet"])
        self.assertEqual(args.validated_usernames, ["alice"])
        self.assertTrue(args.quiet)

    def test_xml_report_is_well_formed(self):
        result = namesleuth.CheckResult("GitHub", "person", "exists", "https://github.com/person", 200)
        report = namesleuth.build_report("person", [result], 0.1)
        xml_text = namesleuth.render_xml([report])
        root = ET.fromstring(xml_text)
        self.assertEqual(root.findtext("scan/results/result/platform"), "GitHub")

    def test_timestamped_archive_path_uses_selected_format(self):
        with tempfile.TemporaryDirectory() as directory:
            args = namesleuth.parse_args(["person", "--archive-dir", directory, "--format", "xml"])
        self.assertEqual(args.output.parent, Path(directory))
        self.assertTrue(args.output.name.startswith("person_"))
        self.assertEqual(args.output.suffix, ".xml")


if __name__ == "__main__":
    unittest.main()
