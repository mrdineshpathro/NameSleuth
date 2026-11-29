# NameSleuth

NameSleuth checks public profile URLs across popular services. It uses asynchronous HTTP requests with bounded concurrency and reports `exists` (HTTP 200), `available` (HTTP 404), or an inconclusive/blocked/rate-limited result.

> **Important:** NameSleuth checks public profile-page URLs directly over HTTPS; it does not require API keys or call third-party platform APIs. HTTP responses are only signals: platforms may block automated requests, return soft 404 pages, redirect missing profiles, or change their behavior. A result is not definitive proof that an account exists or that a username can be registered. This is not an exhaustive list of every social website, and it does not scrape profile details or private information. Use responsibly and respect each platform's terms and rate limits. Batch input is capped by default and includes a one-second delay between usernames.

## Install

- Python 3.10+
- `aiohttp`

```bash
python -m pip install .
# Or install the standalone script dependencies directly:
python -m pip install -r requirements.txt
```

Installing the project provides the `namesleuth` terminal command. For development, use `python -m pip install -e .`.

The optional API is local-first and limited to one username per request:

```bash
python -m pip install '.[api]'
NAMESLEUTH_API_TOKEN='set-a-long-random-token' namesleuth-api
# GET /health, POST /check, GET /metrics, and interactive docs at /docs
```

The server binds to `127.0.0.1` by default. Binding to a non-local interface requires `NAMESLEUTH_API_TOKEN`; `/check` has a per-client rate limit and a fixed small concurrency cap. The API does not accept batch usernames or arbitrary target URLs. Docker Compose publishes only on localhost and requires the token to be set.

## Examples

```bash
# One username or a batch; file supports blank lines and # comments
python namesleuth.py dinesh
python namesleuth.py dinesh alice --batch-file usernames.txt
cat usernames.txt | python namesleuth.py --batch-file -

# Machine-readable reports: JSON, JSONL, CSV, TSV, Markdown, or HTML
python namesleuth.py dinesh --format json
python namesleuth.py dinesh --format summary --output summary.json
python namesleuth.py dinesh --format links --output checked-links.txt
python namesleuth.py dinesh --format jsonl --output results.jsonl
python namesleuth.py dinesh alice --output reports/results.csv
python namesleuth.py dinesh --format tsv --output results.tsv
python namesleuth.py dinesh --format markdown --output report.md
python namesleuth.py dinesh --format xml --output report.xml
python namesleuth.py dinesh --format html --html-title 'Dinesh profiles' --output report.html
python namesleuth.py dinesh --format bundle --output reports/dinesh.zip
python namesleuth.py dinesh --format bundle --archive-dir reports/

# Network-behavior and safety controls
python namesleuth.py dinesh --dry-run
# Build public profile links without making any requests
python namesleuth.py dinesh --links-only --platform GitHub --format json --output links.json
# Machine-readable catalogs
python namesleuth.py --list-platforms --format json
python namesleuth.py --list-categories --format json
python namesleuth.py --doctor --format json
python namesleuth.py dinesh --retries 2 --retry-delay 0.5 --timeout 10
python namesleuth.py dinesh alice --batch-delay 2 --max-users 100
python namesleuth.py dinesh --cache .namesleuth-cache.sqlite --cache-ttl 12
python namesleuth.py dinesh --cache .namesleuth-cache.sqlite --offline
python namesleuth.py dinesh --cache .namesleuth-cache.sqlite --stale-cache-fallback
python namesleuth.py --cache .namesleuth-cache.sqlite --cache-stats
python namesleuth.py dinesh --method HEAD --max-redirects 5 --request-delay 0.2 --progress
python namesleuth.py dinesh --proxy http://proxy.example:8080 --header 'X-Trace: demo'
python namesleuth.py dinesh --connect-timeout 3 --read-timeout 6 --retry-on-429
python namesleuth.py dinesh --sort latency --summary-only --only-status exists
python namesleuth.py dinesh --format csv --only-status exists --exclude-status blocked --output existing.csv
python namesleuth.py dinesh --format json --json-indent 0
python namesleuth.py dinesh --category creator --limit-platforms 3 --random-seed 7
python namesleuth.py --list-categories
python namesleuth.py dinesh --no-follow-redirects --explain
python namesleuth.py dinesh --quiet --format json

# Structured batch formats use a configurable username field
python namesleuth.py --batch-file handles.csv --input-format csv --username-column handle
python namesleuth.py --batch-file handles.json --input-format json --username-column handle

# Compare with an earlier JSON report and optionally fail CI if anything changes
python namesleuth.py dinesh --compare previous.json --format json --output current.json
python namesleuth.py dinesh --compare previous.json --fail-on-change

# Platform controls and custom HTTPS targets
python namesleuth.py dinesh --platform GitHub --platform Reddit --exclude-platform Reddit
python namesleuth.py --list-platforms
python namesleuth.py dinesh --platform-config platforms.json
```

A custom `platforms.json` is a JSON list. Each entry has a unique `name`, an HTTPS `url` with exactly one `{username}` placeholder, and an optional lowercase `category`, for example:

```json
[
  {"name": "Code Forge", "url": "https://code.example/u/{username}", "category": "developer"}
]
```

Custom platform URLs must use a fixed, credential-free HTTPS host. Usernames are URL-encoded before insertion.

## Features

- 42 built-in public profile endpoints plus user-defined HTTPS URL templates, including Facebook, YouTube, Threads, Bluesky, Telegram, Snapchat, SoundCloud, Behance, Dribbble, Patreon, Substack, DEV Community, Keybase, VK, Flickr, Quora, Rumble, Gab, GETTR, Minds, Mastodon.social, Letterboxd, Last.fm, Ravelry, About.me, and Odysee. Mastodon support checks the mastodon.social instance only; federated usernames are not globally searchable.
- Async requests with bounded concurrency, total/connect/read timeouts, limited exponential retries, and `Retry-After` support for transient server errors. HTTP 429 is not retried unless `--retry-on-429` is explicitly enabled.
- Status classification for exists, not found, unknown, rate-limited, blocked, timeout, error, and unsupported; each report includes attempts and elapsed time.
- Batch usernames from arguments, text, CSV, JSON, or stdin; choose a CSV/JSON field, ignore text comments, deduplicate, enforce a 10 MiB input cap, and configure inter-user delay.
- Optional SQLite result cache with TTL; only conclusive 200/404 results are cached. Supports offline-only scans, stale-cache fallback on inconclusive checks, clearing, and cache statistics.
- Configurable GET/HEAD requests, redirect caps with redirect counts, custom User-Agent/headers, HTTP(S) proxy support, minimum inter-request pacing, and response server/content-type diagnostics.
- Live per-platform progress to stderr, sorting by status/platform/latency, summary-only output, and status-filtered table rows; JSON indentation is configurable.
- Platform categories and category filtering, deterministic/random platform shuffling, platform-count limits, inclusion/exclusion, safe dry run, and category listing.
- Optional redirect following with an explicit `redirected` result; terminal explanations, quiet/no-summary modes, and status detail filters.
- Fail-on-status exit policy and JSON report comparisons with optional fail-on-change.
- Table, JSON (schema-versioned), compact summary JSON, JSON Lines, CSV, TSV, XML, Markdown, links-only, and escaped standalone HTML reports with custom titles; HTML includes offline search, status/category/platform filters, sortable columns, summary cards, print layout, filtered CSV download, and profile-link copying. Portable ZIP bundles include interactive HTML, JSON, CSV, and a SHA-256 integrity manifest. Optional timestamped local archives include platform categories.
- Generate public profile links offline with `--links-only`; export platform/category catalogs as JSON and inspect the local runtime with `--doctor`. Include/exclude status filters work with detailed exports while aggregate summaries remain intact. CSV/TSV exports neutralize spreadsheet formula prefixes. Report files are written atomically and use private permissions on POSIX systems.
- Optional local-first REST API with `/health`, `/check`, `/metrics`, and OpenAPI docs; bearer-token support, one username per request, and in-memory per-client rate limiting.
- Docker image/Compose deployment, version command, automatic terminal colors, and safe username/URL validation.

## Options

- `--batch-file FILE`: read additional names; `-` reads stdin. `--input-format lines|csv|json` and `--username-column FIELD` select structured input.
- `--format table|json|summary|jsonl|csv|tsv|xml|markdown|html|bundle|links`: output format (default table). `summary` emits compact status/category counts; `links` emits profile URLs. `bundle` needs `--output FILE` or `--archive-dir DIR` and packages interactive HTML, JSON, CSV, and a SHA-256 manifest into a ZIP.
- `--links-only`: generate selected profile URL records without any HTTP requests; supports `links`, JSON, CSV, and TSV output. `--list-platforms --format json` and `--list-categories --format json` emit machine-readable catalogs.
- `--html-title TEXT`: customize the HTML page title; `--archive-dir DIR` creates timestamped files.
- `--output FILE`: save report; `.csv`, `.tsv`, `.md`, `.html`, `.jsonl`, `.zip`, and `.txt` extensions select matching formats when `--format` is omitted. Writes are atomic; on POSIX, report files are owner-readable/writable only.
- `--export [FILE]` / `--json [FILE]`: compatibility shorthand for JSON.
- `--platform NAME` / `--exclude-platform NAME`: repeatable platform selectors.
- `--category NAME`, `--list-categories`, `--shuffle-platforms`, `--random-seed N`, `--limit-platforms N`.
- `--platform-config FILE`: add custom HTTPS targets (optional category); `--list-platforms` displays names and categories (use `--format json` for structured data); `--doctor` prints offline environment diagnostics.
- `--timeout SECONDS`, `--connect-timeout SECONDS`, `--read-timeout SECONDS`, `--retries N` (0–5), `--retry-delay SECONDS`, `--retry-on-429`, `--concurrency N` (1–64).
- `--batch-delay SECONDS` (default 1), `--max-users N` (default 250).
- `--cache DB`, `--cache-ttl HOURS` (default 24), `--offline`, `--stale-cache-fallback`, `--clear-cache`, `--cache-stats`.
- `--method GET|HEAD`, `--max-redirects N` (0–50), `--user-agent TEXT`, repeatable `--header NAME:VALUE`, `--proxy HTTP(S)_URL`, `--request-delay SECONDS`.
- `--progress`, `--quiet`, `--sort status|platform|latency`, `--summary-only`, `--no-summary`, `--explain`, repeatable `--only-status STATUS` and `--exclude-status STATUS` (detailed rows/exports; aggregate counts stay complete), `--json-indent N` (0–8).
- `--no-follow-redirects`: show 3xx responses as `redirected` instead of following them.
- `--dry-run`, `--compare REPORT`, `--fail-on-change`, `--fail-on-status STATUS`, `--version`, `--no-color`.

Run offline tests with `python -m unittest -v`.
