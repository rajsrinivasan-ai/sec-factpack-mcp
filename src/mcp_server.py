"""FastMCP Streamable HTTP server and Starlette ASGI app for sec-factpack-mcp.

Exposes:
- MCP Streamable HTTP endpoint at ``/mcp`` (stateless HTTP mode for Apify Standby & Railway)
- Health & metadata probes at ``GET /health`` and ``GET /``
- Optional JSON REST endpoints at ``/api/v1/*`` guarded by ``FACTPACK_API_KEY`` when set

Strict billing invariant:
``charge_event`` is ONLY called after ``FactPackService`` succeeds and returns
verified non-empty output. Errors and empty results are never billed.
"""

from __future__ import annotations

import hmac
import json
import logging
import math
import os
from contextlib import asynccontextmanager
from typing import Any

from fastmcp import FastMCP
from fastmcp.server.dependencies import get_http_headers
from pydantic import ValidationError
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Mount, Route

from src.billing import EVENT_PRICES_USD, charge_event
from src.models import (
    DISCLAIMER_TEXT,
    ClaimVerificationReport,
    FactPack,
    FalsifiableClaim,
    FilingSectionResult,
)
from src.sec_client import SecEdgarError, TickerNotFoundError
from src.service import FactPackService
from src.xbrl_parser import validate_as_of

logger = logging.getLogger(__name__)

SERVICE_NAME = "sec-factpack-mcp"
SERVICE_VERSION = "0.1.0"

MCP_INSTRUCTIONS = (
    "Deterministic SEC EDGAR financial Fact-Pack, Reverse-DCF valuation, "
    "falsifiable thesis claim monitor, and 10-K/10-Q section extractor. "
    "Every numeric value originates deterministically from SEC EDGAR XBRL facts "
    "or pure Python arithmetic with explicit provenance. "
    "Use get_company_fact_pack for 10-year financial quality & valuation metrics, "
    "verify_falsifiable_claims to check quantitative thesis rules, "
    "get_filing_section to inspect specific 10-K/10-Q narrative items, "
    "list_recent_filings to discover filings, and compare_companies for peer comparison."
)

TOOL_NAMES = [
    "get_company_fact_pack",
    "verify_falsifiable_claims",
    "get_filing_section",
    "list_recent_filings",
    "compare_companies",
]

REST_ENDPOINTS = [
    "/api/v1/fact-pack",
    "/api/v1/claims/verify",
    "/api/v1/filings",
    "/api/v1/filings/section",
    "/api/v1/compare",
]


# ---------------------------------------------------------------------------
# Output & Input Validation Helpers (shared with src/main.py)
# ---------------------------------------------------------------------------


def is_valid_fact_pack(pack: FactPack | None) -> bool:
    """Return True if a FactPack contains verified non-empty SEC data."""
    if pack is None or not pack.meta.cik:
        return False
    return bool(pack.annual_series or pack.quarterly_series or pack.recent_filings)


def is_valid_claim_report(report: ClaimVerificationReport | None) -> bool:
    """Return True if a ClaimVerificationReport contains evaluated claim results."""
    return report is not None and len(report.results) > 0


def is_valid_filing_section(result: FilingSectionResult | None) -> bool:
    """Return True if a FilingSectionResult contains non-empty extracted text."""
    return (
        result is not None
        and result.char_count > 0
        and bool(result.text and result.text.strip())
    )


def is_valid_filing_list(result: dict[str, Any] | None) -> bool:
    """Return True if list_recent_filings returned at least one filing record."""
    if not isinstance(result, dict):
        return False
    filings = result.get("filings")
    return isinstance(filings, list) and len(filings) > 0


def is_valid_company_comparison(result: dict[str, Any] | None) -> bool:
    """Return True if compare_companies returned at least one valid company entry."""
    if not isinstance(result, dict):
        return False
    for key in ("companies", "comparison", "results", "rows"):
        value = result.get(key)
        if isinstance(value, (list, dict)) and len(value) > 0:
            return True
    tickers = result.get("tickers")
    if isinstance(tickers, list) and len(tickers) > 0:
        # Ensure it's not an all-error payload
        errors = result.get("errors")
        if isinstance(errors, (list, dict)) and len(errors) >= len(tickers):
            return False
        return True
    return False


def validate_ticker(ticker: Any) -> str:
    """Normalize and validate a non-empty equity ticker string."""
    if not isinstance(ticker, str) or not ticker.strip():
        raise ValueError("ticker must be a non-empty string")
    return ticker.strip().upper()


def validate_fact_pack_params(
    ticker: Any,
    share_price: float | None = None,
    wacc: float = 0.10,
    terminal_growth: float = 0.025,
) -> str:
    """Validate parameters for get_company_fact_pack before calling SEC EDGAR."""
    clean_ticker = validate_ticker(ticker)
    if share_price is not None:
        if isinstance(share_price, bool) or not math.isfinite(share_price) or share_price <= 0:
            raise ValueError("share_price must be a finite number greater than 0")
    if isinstance(wacc, bool) or not math.isfinite(wacc):
        raise ValueError("wacc must be a finite number")
    if isinstance(terminal_growth, bool) or not math.isfinite(terminal_growth):
        raise ValueError("terminal_growth must be a finite number")
    if wacc <= terminal_growth:
        raise ValueError("wacc must be strictly greater than terminal_growth")
    return clean_ticker


def parse_falsifiable_claims(claims: list[dict[str, Any]]) -> list[FalsifiableClaim]:
    """Validate and parse a non-empty list of FalsifiableClaim objects."""
    if not isinstance(claims, list) or len(claims) == 0:
        raise ValueError("claims must be a non-empty list of falsifiable claim objects")
    return [
        claim if isinstance(claim, FalsifiableClaim) else FalsifiableClaim.model_validate(claim)
        for claim in claims
    ]


def validate_tickers_list(
    tickers: list[str],
    *,
    max_count: int | None = None,
) -> list[str]:
    """Normalize and validate a non-empty list of tickers (optionally bounded by max_count)."""
    if not isinstance(tickers, list) or len(tickers) == 0:
        raise ValueError("tickers must be a non-empty list of stock ticker strings")
    cleaned = [validate_ticker(t) for t in tickers]
    if max_count is not None and len(cleaned) > max_count:
        raise ValueError(
            f"tickers must contain at most {max_count} symbols, got {len(cleaned)}"
        )
    return cleaned


def _extract_mcp_request_id() -> str | None:
    """Read Apify Standby request ID from current MCP HTTP headers, if available."""
    try:
        headers = get_http_headers(include={"x-actor-request-id", "x-apify-request-id"})
    except Exception:
        return None
    if not headers:
        return None
    return headers.get("x-actor-request-id") or headers.get("x-apify-request-id")


def _extract_http_request_id(request: Request) -> str | None:
    """Read Apify Standby request ID from an incoming Starlette Request."""
    return request.headers.get("x-actor-request-id") or request.headers.get(
        "x-apify-request-id"
    )


# ---------------------------------------------------------------------------
# FastMCP Server Factory
# ---------------------------------------------------------------------------


def create_mcp_server(service: FactPackService | None = None) -> FastMCP:
    """Create and configure the FastMCP server exposing all 5 SEC Fact-Pack tools."""
    svc = service if service is not None else FactPackService()

    mcp = FastMCP(
        name=SERVICE_NAME,
        instructions=MCP_INSTRUCTIONS,
        version=SERVICE_VERSION,
    )

    @mcp.tool(
        name="get_company_fact_pack",
        description=(
            "Build a complete deterministic SEC EDGAR Company Fact Pack for a US public "
            "company ticker: 10-year annual series, quarterly series, TTM quality metrics "
            "(ROIC, FCF margin, gross/operating margins, revenue CAGR/drawdown, Net Debt/EBITDA, "
            "interest coverage, 5Y share count change), optional valuation & Reverse-DCF implied "
            "FCF growth (when share_price is provided), recent filings, and exact XBRL provenance."
        ),
    )
    async def get_company_fact_pack(
        ticker: str,
        as_of: str | None = None,
        share_price: float | None = None,
        wacc: float = 0.10,
        terminal_growth: float = 0.025,
    ) -> dict[str, Any]:
        clean_ticker = validate_fact_pack_params(
            ticker=ticker,
            share_price=share_price,
            wacc=wacc,
            terminal_growth=terminal_growth,
        )
        clean_as_of = validate_as_of(as_of)
        pack = await svc.get_company_fact_pack(
            ticker=clean_ticker,
            as_of=clean_as_of,
            share_price=share_price,
            wacc=wacc,
            terminal_growth=terminal_growth,
        )
        if not is_valid_fact_pack(pack):
            raise ValueError(f"Empty or incomplete Fact Pack returned for {clean_ticker}")

        await charge_event(
            "fact-pack",
            count=1,
            request_id=_extract_mcp_request_id(),
        )
        return pack.model_dump(mode="json")

    @mcp.tool(
        name="verify_falsifiable_claims",
        description=(
            "Deterministically evaluate a list of machine-checkable thesis claims against "
            "a company's SEC EDGAR Fact Pack metrics. Each claim specifies id, metric, "
            "operator ('>=', '<=', '>', '<', '=='), threshold, and on_breach ('review' or "
            "'invalidate'). Returns overall status, per-claim verdicts, margins vs threshold, "
            "and SEC XBRL provenance."
        ),
    )
    async def verify_falsifiable_claims(
        ticker: str,
        claims: list[dict[str, Any]],
        as_of: str | None = None,
    ) -> dict[str, Any]:
        clean_ticker = validate_ticker(ticker)
        clean_as_of = validate_as_of(as_of)
        parsed_claims = parse_falsifiable_claims(claims)
        report = await svc.verify_falsifiable_claims(
            ticker=clean_ticker,
            claims=parsed_claims,
            as_of=clean_as_of,
        )
        if not is_valid_claim_report(report):
            raise ValueError(
                f"No claim verification results produced for {clean_ticker}"
            )

        await charge_event(
            "claim-verify",
            count=1,
            request_id=_extract_mcp_request_id(),
        )
        return report.model_dump(mode="json")

    @mcp.tool(
        name="get_filing_section",
        description=(
            "Extract clean narrative text from a specific SEC 10-K or 10-Q section "
            "(for example Item '1' Business, '1A' Risk Factors, '7' MD&A, '7A' Market Risk) "
            "with exact filing date, accession number, EDGAR URL, and paragraph citations."
        ),
    )
    async def get_filing_section(
        ticker: str,
        form: str = "10-K",
        section: str = "1A",
        max_chars: int = 25000,
        as_of: str | None = None,
    ) -> dict[str, Any]:
        clean_ticker = validate_ticker(ticker)
        clean_as_of = validate_as_of(as_of)
        if max_chars < 100:
            raise ValueError("max_chars must be at least 100")
        result = await svc.get_filing_section(
            ticker=clean_ticker,
            form=form,
            section=section,
            max_chars=max_chars,
            as_of=clean_as_of,
        )
        if not is_valid_filing_section(result):
            raise ValueError(
                f"Empty filing section returned for {clean_ticker} {form} Item {section}"
            )

        await charge_event(
            "filing-section",
            count=1,
            request_id=_extract_mcp_request_id(),
        )
        return result.model_dump(mode="json")

    @mcp.tool(
        name="list_recent_filings",
        description=(
            "List recent SEC EDGAR filings for a company ticker, optionally filtered by "
            "form types (e.g. ['10-K', '10-Q', '8-K']) and point-in-time cutoff date as_of. "
            "Returns filing dates, report dates, accession numbers, and direct EDGAR URLs."
        ),
    )
    async def list_recent_filings(
        ticker: str,
        forms: list[str] | None = None,
        limit: int = 10,
        as_of: str | None = None,
    ) -> dict[str, Any]:
        clean_ticker = validate_ticker(ticker)
        clean_as_of = validate_as_of(as_of)
        if limit < 1:
            raise ValueError("limit must be at least 1")
        result = await svc.list_recent_filings(
            ticker=clean_ticker,
            forms=forms,
            limit=limit,
            as_of=clean_as_of,
        )
        if not is_valid_filing_list(result):
            raise ValueError(f"No SEC filings found for {clean_ticker}")

        await charge_event(
            "filing-list",
            count=1,
            request_id=_extract_mcp_request_id(),
        )
        return result

    @mcp.tool(
        name="compare_companies",
        description=(
            "Compare multiple US public companies side-by-side on deterministic SEC EDGAR "
            "financial quality metrics (ROIC, FCF margin, gross/operating margins, revenue "
            "growth, leverage, interest coverage, and share count change) as of an optional "
            "point-in-time cutoff date."
        ),
    )
    async def compare_companies(
        tickers: list[str],
        as_of: str | None = None,
    ) -> dict[str, Any]:
        clean_tickers = validate_tickers_list(tickers, max_count=5)
        clean_as_of = validate_as_of(as_of)
        result = await svc.compare_companies(
            tickers=clean_tickers,
            as_of=clean_as_of,
        )
        if not is_valid_company_comparison(result):
            raise ValueError(
                f"Empty company comparison returned for tickers {clean_tickers}"
            )

        await charge_event(
            "company-compare",
            count=1,
            request_id=_extract_mcp_request_id(),
        )
        return result

    return mcp


# ---------------------------------------------------------------------------
# Starlette ASGI App Factory (Standby + Railway + Optional REST API)
# ---------------------------------------------------------------------------


def _check_rest_api_key(request: Request) -> JSONResponse | None:
    """Verify Bearer token against FACTPACK_API_KEY if configured."""
    expected_key = os.environ.get("FACTPACK_API_KEY", "").strip()
    if not expected_key:
        return None

    auth_header = request.headers.get("authorization", "")
    scheme, _, token = auth_header.partition(" ")
    if scheme.lower() != "bearer" or not token or not hmac.compare_digest(token, expected_key):
        return JSONResponse(
            {"error": "unauthorized", "detail": "Invalid or missing Bearer token"},
            status_code=401,
        )
    return None


async def _read_json_or_query(request: Request) -> dict[str, Any]:
    """Parse JSON body for POST requests or query params for GET requests."""
    if request.method == "GET":
        return dict(request.query_params)
    raw_body = await request.body()
    if not raw_body:
        return {}
    try:
        payload = json.loads(raw_body)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON request body: {exc}") from exc
    if not isinstance(payload, dict):
        raise ValueError("JSON request body must be an object")
    return payload


def _parse_optional_float(value: Any, field_name: str) -> float | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise ValueError(f"{field_name} must be a number")
    try:
        parsed = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} must be a number") from exc
    if not math.isfinite(parsed):
        raise ValueError(f"{field_name} must be a finite number")
    return parsed


def _parse_optional_int(value: Any, default: int, field_name: str) -> int:
    if value is None or value == "":
        return default
    if isinstance(value, (bool, float)):
        raise ValueError(f"{field_name} must be an integer")
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} must be an integer") from exc


def _parse_optional_as_of(value: Any) -> str | None:
    if value is None or value == "":
        return None
    return validate_as_of(value)


def _parse_string_list(value: Any) -> list[str] | None:
    if value is None or value == "":
        return None
    if isinstance(value, list):
        return [str(v).strip() for v in value if str(v).strip()]
    if isinstance(value, str):
        return [part.strip() for part in value.split(",") if part.strip()]
    raise ValueError("Expected a list of strings or comma-separated string")


def _error_response(exc: Exception) -> JSONResponse:
    """Map domain exceptions to clean HTTP responses (never billed)."""
    if isinstance(exc, TickerNotFoundError):
        return JSONResponse(
            {"error": "ticker_not_found", "detail": str(exc)},
            status_code=404,
        )
    if isinstance(exc, (ValueError, ValidationError)):
        return JSONResponse(
            {"error": "invalid_request", "detail": str(exc)},
            status_code=400,
        )
    if isinstance(exc, SecEdgarError):
        return JSONResponse(
            {"error": "sec_edgar_error", "detail": str(exc)},
            status_code=502,
        )
    logger.exception("Unhandled error in REST endpoint")
    return JSONResponse(
        {"error": "internal_error", "detail": "Internal server error"},
        status_code=500,
    )


def create_asgi_app(service: FactPackService | None = None) -> Starlette:
    """Create the combined Starlette ASGI application for Standby, Railway, and tests."""
    owns_service = service is None
    svc = service if service is not None else FactPackService()
    mcp = create_mcp_server(service=svc)
    mcp_app = mcp.http_app(
        path="/mcp",
        stateless_http=True,
        transport="streamable-http",
    )

    @asynccontextmanager
    async def lifespan(app: Starlette):
        async with mcp_app.lifespan(app):
            try:
                yield
            finally:
                if owns_service:
                    await svc.aclose()

    async def health_endpoint(request: Request) -> JSONResponse:
        return JSONResponse(
            {
                "status": "ok",
                "service": SERVICE_NAME,
                "version": SERVICE_VERSION,
            }
        )

    async def root_endpoint(request: Request) -> JSONResponse:
        return JSONResponse(
            {
                "status": "ok",
                "service": SERVICE_NAME,
                "version": SERVICE_VERSION,
                "mcp_endpoint": "/mcp",
                "transport": "streamable-http",
                "health_endpoint": "/health",
                "tools": TOOL_NAMES,
                "rest_endpoints": REST_ENDPOINTS,
                "pricing_usd": EVENT_PRICES_USD,
                "disclaimer": DISCLAIMER_TEXT,
            }
        )

    async def rest_fact_pack(request: Request) -> JSONResponse:
        auth_err = _check_rest_api_key(request)
        if auth_err is not None:
            return auth_err
        try:
            data = await _read_json_or_query(request)
            share_price = _parse_optional_float(data.get("share_price"), "share_price")
            wacc = _parse_optional_float(data.get("wacc"), "wacc")
            terminal_growth = _parse_optional_float(
                data.get("terminal_growth"), "terminal_growth"
            )
            wacc_val = 0.10 if wacc is None else wacc
            tg_val = 0.025 if terminal_growth is None else terminal_growth
            clean_ticker = validate_fact_pack_params(
                ticker=data.get("ticker"),
                share_price=share_price,
                wacc=wacc_val,
                terminal_growth=tg_val,
            )
            as_of = _parse_optional_as_of(data.get("as_of"))
            pack = await svc.get_company_fact_pack(
                ticker=clean_ticker,
                as_of=as_of,
                share_price=share_price,
                wacc=wacc_val,
                terminal_growth=tg_val,
            )
            if not is_valid_fact_pack(pack):
                return JSONResponse(
                    {
                        "error": "empty_result",
                        "detail": f"Empty Fact Pack returned for {clean_ticker}",
                    },
                    status_code=404,
                )
            await charge_event(
                "fact-pack",
                count=1,
                request_id=_extract_http_request_id(request),
            )
            return JSONResponse(pack.model_dump(mode="json"))
        except Exception as exc:
            return _error_response(exc)

    async def rest_verify_claims(request: Request) -> JSONResponse:
        auth_err = _check_rest_api_key(request)
        if auth_err is not None:
            return auth_err
        try:
            data = await _read_json_or_query(request)
            clean_ticker = validate_ticker(data.get("ticker"))
            as_of = _parse_optional_as_of(data.get("as_of"))
            parsed_claims = parse_falsifiable_claims(data.get("claims"))
            report = await svc.verify_falsifiable_claims(
                ticker=clean_ticker,
                claims=parsed_claims,
                as_of=as_of,
            )
            if not is_valid_claim_report(report):
                return JSONResponse(
                    {
                        "error": "empty_result",
                        "detail": f"No verification results returned for {clean_ticker}",
                    },
                    status_code=404,
                )
            await charge_event(
                "claim-verify",
                count=1,
                request_id=_extract_http_request_id(request),
            )
            return JSONResponse(report.model_dump(mode="json"))
        except Exception as exc:
            return _error_response(exc)

    async def rest_list_filings(request: Request) -> JSONResponse:
        auth_err = _check_rest_api_key(request)
        if auth_err is not None:
            return auth_err
        try:
            data = await _read_json_or_query(request)
            clean_ticker = validate_ticker(data.get("ticker"))
            as_of = _parse_optional_as_of(data.get("as_of"))
            forms = _parse_string_list(data.get("forms"))
            limit = _parse_optional_int(data.get("limit"), 10, "limit")
            if limit < 1:
                raise ValueError("limit must be at least 1")
            result = await svc.list_recent_filings(
                ticker=clean_ticker,
                forms=forms,
                limit=limit,
                as_of=as_of,
            )
            if not is_valid_filing_list(result):
                return JSONResponse(
                    {
                        "error": "empty_result",
                        "detail": f"No SEC filings found for {clean_ticker}",
                    },
                    status_code=404,
                )
            await charge_event(
                "filing-list",
                count=1,
                request_id=_extract_http_request_id(request),
            )
            return JSONResponse(result)
        except Exception as exc:
            return _error_response(exc)

    async def rest_filing_section(request: Request) -> JSONResponse:
        auth_err = _check_rest_api_key(request)
        if auth_err is not None:
            return auth_err
        try:
            data = await _read_json_or_query(request)
            clean_ticker = validate_ticker(data.get("ticker"))
            as_of = _parse_optional_as_of(data.get("as_of"))
            form = str(data.get("form") or "10-K").strip()
            section = str(data.get("section") or "1A").strip()
            max_chars = _parse_optional_int(data.get("max_chars"), 25000, "max_chars")
            if max_chars < 100:
                raise ValueError("max_chars must be at least 100")
            result = await svc.get_filing_section(
                ticker=clean_ticker,
                form=form,
                section=section,
                max_chars=max_chars,
                as_of=as_of,
            )
            if not is_valid_filing_section(result):
                return JSONResponse(
                    {
                        "error": "empty_result",
                        "detail": f"Empty filing section for {clean_ticker} {form} Item {section}",
                    },
                    status_code=404,
                )
            await charge_event(
                "filing-section",
                count=1,
                request_id=_extract_http_request_id(request),
            )
            return JSONResponse(result.model_dump(mode="json"))
        except Exception as exc:
            return _error_response(exc)

    async def rest_compare(request: Request) -> JSONResponse:
        auth_err = _check_rest_api_key(request)
        if auth_err is not None:
            return auth_err
        try:
            data = await _read_json_or_query(request)
            raw_tickers = _parse_string_list(data.get("tickers"))
            clean_tickers = validate_tickers_list(raw_tickers or [], max_count=5)
            as_of = _parse_optional_as_of(data.get("as_of"))
            result = await svc.compare_companies(
                tickers=clean_tickers,
                as_of=as_of,
            )
            if not is_valid_company_comparison(result):
                return JSONResponse(
                    {
                        "error": "empty_result",
                        "detail": f"Empty comparison result for {clean_tickers}",
                    },
                    status_code=404,
                )
            await charge_event(
                "company-compare",
                count=1,
                request_id=_extract_http_request_id(request),
            )
            return JSONResponse(result)
        except Exception as exc:
            return _error_response(exc)

    routes = [
        Route("/health", health_endpoint, methods=["GET"]),
        Route("/", root_endpoint, methods=["GET"]),
        Route("/api/v1/fact-pack", rest_fact_pack, methods=["POST", "GET"]),
        Route("/api/v1/claims/verify", rest_verify_claims, methods=["POST"]),
        Route("/api/v1/filings", rest_list_filings, methods=["POST", "GET"]),
        Route("/api/v1/filings/section", rest_filing_section, methods=["POST", "GET"]),
        Route("/api/v1/compare", rest_compare, methods=["POST", "GET"]),
        Mount("/", app=mcp_app),
    ]

    app = Starlette(routes=routes, lifespan=lifespan)
    app.state.service = svc
    app.state.mcp = mcp
    return app
