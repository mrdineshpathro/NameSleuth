"""Optional, locally hosted API for a single bounded NameSleuth check."""
from __future__ import annotations

import asyncio
import hmac
import os
import time
from collections import defaultdict, deque
from typing import Deque

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field

import namesleuth

app = FastAPI(
    title="NameSleuth Local API",
    version=namesleuth.__version__,
    description="Local API for one rate-limited public-profile check at a time.",
)
_RATE_LIMIT = 10
_RATE_WINDOW_SECONDS = 60
_client_requests: dict[str, Deque[float]] = defaultdict(deque)
_request_count = 0
_error_count = 0
_scan_semaphore = asyncio.Semaphore(2)


class CheckRequest(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    platforms: list[str] | None = Field(default=None, max_length=42)


def _authorize(request: Request) -> None:
    expected = os.getenv("NAMESLEUTH_API_TOKEN")
    if not expected:
        peer = request.client.host if request.client else "unknown"
        if peer not in {"127.0.0.1", "::1", "localhost", "testclient"}:
            raise HTTPException(status_code=403, detail="Remote API access requires NAMESLEUTH_API_TOKEN")
        return
    supplied = request.headers.get("Authorization", "")
    scheme, _, token = supplied.partition(" ")
    if scheme.lower() != "bearer" or not hmac.compare_digest(token, expected):
        raise HTTPException(status_code=401, detail="A valid bearer token is required")


def _rate_limit(request: Request) -> None:
    now = time.monotonic()
    peer = request.client.host if request.client else "unknown"
    entries = _client_requests[peer]
    while entries and now - entries[0] >= _RATE_WINDOW_SECONDS:
        entries.popleft()
    if len(entries) >= _RATE_LIMIT:
        raise HTTPException(status_code=429, detail="Local API rate limit exceeded; try again later")
    entries.append(now)


@app.get("/health", tags=["operations"])
async def health() -> dict[str, str]:
    return {"status": "ok", "version": namesleuth.__version__}


@app.get("/metrics", tags=["operations"], response_class=PlainTextResponse)
async def metrics() -> PlainTextResponse:
    return PlainTextResponse(
        "# HELP namesleuth_api_checks_total Accepted API checks\n"
        "# TYPE namesleuth_api_checks_total counter\n"
        f"namesleuth_api_checks_total {_request_count}\n"
        "# HELP namesleuth_api_errors_total API check errors\n"
        "# TYPE namesleuth_api_errors_total counter\n"
        f"namesleuth_api_errors_total {_error_count}\n"
    )


@app.post("/check", tags=["checks"], dependencies=[Depends(_authorize), Depends(_rate_limit)])
async def check(payload: CheckRequest) -> dict:
    global _request_count, _error_count
    try:
        username = namesleuth.validate_username(payload.username)
    except ValueError as exc:
        _error_count += 1
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    lookup = {item.name.casefold(): item for item in namesleuth.PLATFORMS}
    if payload.platforms:
        selected = []
        for name in payload.platforms:
            platform = lookup.get(name.casefold())
            if platform is None:
                raise HTTPException(status_code=422, detail=f"Unsupported platform: {name}")
            if platform not in selected:
                selected.append(platform)
    else:
        selected = list(namesleuth.PLATFORMS)

    async with _scan_semaphore:
        try:
            results = await namesleuth.scan(
                username,
                selected,
                concurrency=4,
                timeout=8.0,
                retries=0,
                request_delay=0.1,
            )
        except Exception as exc:
            _error_count += 1
            raise HTTPException(status_code=502, detail="The scan could not be completed") from exc
    _request_count += 1
    report = namesleuth.build_report(username, results, 0.0)
    return report


def main() -> None:
    try:
        import uvicorn
    except ImportError as exc:
        raise SystemExit("Install the API extra with: pip install 'namesleuth[api]'") from exc

    host = os.getenv("NAMESLEUTH_API_HOST", "127.0.0.1")
    port = int(os.getenv("NAMESLEUTH_API_PORT", "8000"))
    if host not in {"127.0.0.1", "localhost", "::1"} and not os.getenv("NAMESLEUTH_API_TOKEN"):
        raise SystemExit("Binding beyond localhost requires NAMESLEUTH_API_TOKEN")
    uvicorn.run(app, host=host, port=port, access_log=False)


if __name__ == "__main__":
    main()
