"""Asynchronous SEC EDGAR HTTP client with rate limiting, retries, and TTL caching."""

from __future__ import annotations

import asyncio
import os
import time
from typing import Any

import httpx

SEC_TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
SEC_SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik}.json"
SEC_COMPANY_FACTS_URL = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json"
SEC_ARCHIVES_URL = "https://www.sec.gov/Archives/edgar/data/{cik_int}/{acc_no_nodash}/{primary_doc}"

RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}


class SecEdgarError(Exception):
    """Base error raised for SEC EDGAR client or data errors."""


class TickerNotFoundError(SecEdgarError):
    """Raised when a ticker symbol cannot be resolved to a SEC CIK."""


class _AsyncRateLimiter:
    """Simple strict-interval async rate limiter enforcing <= max_rps requests/sec."""

    def __init__(self, max_rps: float) -> None:
        if max_rps <= 0:
            raise ValueError("max_rps must be positive")
        self._min_interval = 1.0 / max_rps
        self._lock = asyncio.Lock()
        self._next_allowed = 0.0

    async def acquire(self) -> None:
        async with self._lock:
            now = time.monotonic()
            if now < self._next_allowed:
                await asyncio.sleep(self._next_allowed - now)
                now = time.monotonic()
            self._next_allowed = now + self._min_interval


class SecEdgarClient:
    """Async SEC EDGAR client with polite User-Agent, rate limiting, retries, and TTL cache."""

    def __init__(
        self,
        user_agent: str | None = None,
        max_rps: float = 8.0,
        cache_ttl_seconds: int = 3600,
        timeout: float = 30.0,
        max_retries: int = 3,
    ) -> None:
        self.user_agent = (
            user_agent
            or os.environ.get("SEC_EDGAR_USER_AGENT")
            or os.environ.get("SEC_USER_AGENT")
            or "FactPackMCP/0.1 (contact@studiogen.ai)"
        )
        self.max_rps = max_rps
        self.cache_ttl_seconds = cache_ttl_seconds
        self.timeout = timeout
        self.max_retries = max_retries

        self._rate_limiter = _AsyncRateLimiter(max_rps=max_rps)
        self._cache: dict[str, tuple[float, Any]] = {}
        self._client: httpx.AsyncClient | None = None

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                headers={
                    "User-Agent": self.user_agent,
                    "Accept-Encoding": "gzip, deflate",
                },
                timeout=httpx.Timeout(self.timeout),
                follow_redirects=True,
            )
        return self._client

    async def aclose(self) -> None:
        """Close the underlying HTTP client."""
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()
        self._client = None

    async def __aenter__(self) -> SecEdgarClient:
        return self

    async def __aexit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        await self.aclose()

    def _cache_get(self, key: str) -> Any | None:
        entry = self._cache.get(key)
        if entry is None:
            return None
        expires_at, value = entry
        if time.monotonic() >= expires_at:
            self._cache.pop(key, None)
            return None
        return value

    def _cache_set(self, key: str, value: Any) -> None:
        if self.cache_ttl_seconds > 0:
            self._cache[key] = (time.monotonic() + self.cache_ttl_seconds, value)

    @staticmethod
    def pad_cik(cik: str | int) -> str:
        """Format a CIK as a 10-digit zero-padded string."""
        cleaned = str(cik).strip()
        if not cleaned.isdigit():
            raise SecEdgarError(f"Invalid CIK value: {cik!r}")
        return cleaned.zfill(10)

    @staticmethod
    def build_edgar_url(cik: str, accession_no: str, primary_document: str) -> str:
        """Build the canonical SEC Archives URL for a filing document."""
        cik_int = str(int(str(cik).strip()))
        acc_clean = accession_no.strip().replace("-", "")
        doc_clean = primary_document.strip().lstrip("/")
        return SEC_ARCHIVES_URL.format(
            cik_int=cik_int,
            acc_no_nodash=acc_clean,
            primary_doc=doc_clean,
        )

    async def _request(self, url: str) -> httpx.Response:
        client = self._get_client()
        last_exc: Exception | None = None

        for attempt in range(self.max_retries + 1):
            await self._rate_limiter.acquire()
            try:
                response = await client.get(url)
            except (httpx.TransportError, httpx.TimeoutException) as exc:
                last_exc = exc
                if attempt < self.max_retries:
                    backoff = 0.5 * (2**attempt)
                    await asyncio.sleep(backoff)
                    continue
                raise SecEdgarError(f"Network error fetching {url}: {exc}") from exc

            if response.status_code in RETRYABLE_STATUS_CODES:
                if attempt < self.max_retries:
                    retry_after = response.headers.get("Retry-After")
                    delay = 0.5 * (2**attempt)
                    if retry_after is not None:
                        try:
                            delay = min(max(float(retry_after), 0.1), 10.0)
                        except ValueError:
                            pass
                    await asyncio.sleep(delay)
                    continue
                raise SecEdgarError(
                    f"SEC EDGAR returned HTTP {response.status_code} for {url} "
                    f"after {self.max_retries + 1} attempts"
                )

            if response.status_code >= 400:
                raise SecEdgarError(
                    f"SEC EDGAR returned HTTP {response.status_code} for {url}"
                )

            return response

        raise SecEdgarError(f"Failed fetching {url}: {last_exc}")

    async def _get_json(self, url: str, cache_key: str) -> Any:
        cached = self._cache_get(cache_key)
        if cached is not None:
            return cached
        response = await self._request(url)
        try:
            data = response.json()
        except ValueError as exc:
            raise SecEdgarError(f"Invalid JSON from SEC EDGAR at {url}") from exc
        self._cache_set(cache_key, data)
        return data

    async def _get_company_tickers_index(self) -> dict[str, tuple[str, str]]:
        """Return uppercase ticker -> (10-digit CIK, company title) lookup dict."""
        index_cache_key = "company_tickers_index"
        cached_index = self._cache_get(index_cache_key)
        if cached_index is not None:
            return cached_index

        raw = await self._get_json(SEC_TICKERS_URL, cache_key="company_tickers.json")
        entries = raw.values() if isinstance(raw, dict) else raw

        index: dict[str, tuple[str, str]] = {}
        for item in entries:
            if not isinstance(item, dict):
                continue
            sym = str(item.get("ticker", "")).strip().upper()
            cik_val = item.get("cik_str")
            title = str(item.get("title", "")).strip()
            if not sym or cik_val is None:
                continue
            try:
                padded_cik = self.pad_cik(cik_val)
            except SecEdgarError:
                continue
            index[sym] = (padded_cik, title)

        self._cache_set(index_cache_key, index)
        return index

    async def resolve_cik(self, ticker: str) -> tuple[str, str]:
        """Resolve a ticker symbol to (10-digit zero-padded CIK, company name).

        Normalizes ticker to uppercase and supports '.' vs '-' variants (e.g. BRK.B / BRK-B).
        """
        normalized = ticker.strip().upper()
        if not normalized:
            raise TickerNotFoundError("Ticker symbol cannot be empty")

        index = await self._get_company_tickers_index()
        candidates = [
            normalized,
            normalized.replace(".", "-"),
            normalized.replace("-", "."),
        ]
        for candidate in candidates:
            if candidate in index:
                return index[candidate]

        raise TickerNotFoundError(
            f"Ticker '{ticker}' not found in SEC EDGAR company_tickers.json"
        )

    async def get_submissions(self, cik: str) -> dict[str, Any]:
        """Fetch and cache submissions/CIK{cik}.json for a 10-digit CIK."""
        padded = self.pad_cik(cik)
        url = SEC_SUBMISSIONS_URL.format(cik=padded)
        data = await self._get_json(url, cache_key=f"submissions/CIK{padded}.json")
        if not isinstance(data, dict):
            raise SecEdgarError(f"Unexpected submissions payload for CIK {padded}")
        return data

    async def get_company_facts(self, cik: str) -> dict[str, Any]:
        """Fetch and cache companyfacts/CIK{cik}.json for a 10-digit CIK."""
        padded = self.pad_cik(cik)
        url = SEC_COMPANY_FACTS_URL.format(cik=padded)
        data = await self._get_json(url, cache_key=f"companyfacts/CIK{padded}.json")
        if not isinstance(data, dict):
            raise SecEdgarError(f"Unexpected companyfacts payload for CIK {padded}")
        return data

    async def get_filing_html(
        self,
        cik: str,
        accession_no: str,
        primary_document: str,
    ) -> str:
        """Fetch the raw HTML content of a specific SEC filing document."""
        url = self.build_edgar_url(cik, accession_no, primary_document)
        cache_key = f"filing_html:{url}"
        cached = self._cache_get(cache_key)
        if cached is not None:
            return cached
        response = await self._request(url)
        html = response.text
        self._cache_set(cache_key, html)
        return html
