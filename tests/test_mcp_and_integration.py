"""Adversarial QA, MCP Streamable HTTP, REST Auth, Batch Actor, and Config Integration Tests."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from src.billing import EVENT_PRICES_USD, charge_event
from src.main import VALID_BATCH_MODES, get_server_port, is_server_mode, run_batch
from src.mcp_server import TOOL_NAMES, create_asgi_app
from src.metrics import build_fact_pack, verify_claims
from src.models import (
    ClaimVerificationReport,
    FactPack,
    FalsifiableClaim,
    FilingSectionResult,
    FinancialQualitySummary,
)
from src.sec_client import SecEdgarClient, SecEdgarError, TickerNotFoundError
from src.service import FactPackService
from src.xbrl_parser import (
    extract_filings_from_submissions,
    parse_annual_series,
    parse_quarterly_series,
    validate_as_of,
)
from tests.test_core_engine import (
    _build_synthetic_company_facts,
    _build_synthetic_submissions,
    _make_flow_fact,
    _make_instant_fact,
)

REPO_ROOT = Path(__file__).resolve().parent.parent

MCP_HEADERS = {
    "Accept": "application/json, text/event-stream",
    "Content-Type": "application/json",
}


# ---------------------------------------------------------------------------
# Helpers & Fixtures
# ---------------------------------------------------------------------------


def _parse_mcp_response(response: httpx.Response) -> dict[str, Any]:
    """Parse either direct JSON or text/event-stream SSE MCP Streamable HTTP responses."""
    ctype = response.headers.get("content-type", "")
    if "application/json" in ctype:
        return response.json()
    if "text/event-stream" in ctype:
        messages: list[dict[str, Any]] = []
        for line in response.text.splitlines():
            if line.startswith("data:"):
                payload = line[len("data:") :].strip()
                if payload:
                    messages.append(json.loads(payload))
        assert messages, f"No SSE data payload in MCP response: {response.text!r}"
        return messages[-1]
    raise AssertionError(f"Unexpected MCP content-type {ctype!r}: {response.text!r}")


def _extract_mcp_tool_json(rpc_payload: dict[str, Any]) -> dict[str, Any]:
    """Extract structured JSON returned by a successful MCP tools/call result."""
    assert "result" in rpc_payload, f"Expected JSON-RPC result, got: {rpc_payload}"
    result = rpc_payload["result"]
    assert not result.get("isError", False), f"Tool returned error: {result}"
    if "structuredContent" in result and isinstance(result["structuredContent"], dict):
        return result["structuredContent"]
    content = result.get("content") or []
    assert content and content[0].get("type") == "text"
    return json.loads(content[0]["text"])


def _is_mcp_error(rpc_payload: dict[str, Any]) -> bool:
    """Return True if a JSON-RPC tools/call response signals an error."""
    if "error" in rpc_payload:
        return True
    result = rpc_payload.get("result")
    return isinstance(result, dict) and bool(result.get("isError"))


def _make_sample_fact_pack(ticker: str = "ACME", as_of: str = "2025-03-01") -> FactPack:
    return build_fact_pack(
        ticker=ticker,
        cik="0000123456",
        submissions=_build_synthetic_submissions(),
        company_facts=_build_synthetic_company_facts(),
        as_of=as_of,
    )


def _make_sample_filing_section(ticker: str = "ACME") -> FilingSectionResult:
    return FilingSectionResult(
        ticker=ticker,
        cik="0000123456",
        company_name="Acme Compounders Inc.",
        form="10-K",
        section="1A",
        section_title="Item 1A. Risk Factors",
        filing_date="2025-02-15",
        report_date="2024-12-31",
        accession_no="0000123456-25-000010",
        edgar_url="https://www.sec.gov/Archives/edgar/data/123456/000012345625000010/acme-20241231.htm",
        char_count=128,
        truncated=False,
        text="Item 1A. Risk Factors\n\nCustomer concentration and regulatory risks could materially impact future cash flows.",
        paragraphs_sample_refs=[
            {"paragraph_index": 0, "char_start": 0, "char_end": 21, "preview": "Item 1A. Risk Factors"}
        ],
    )


def _make_sample_filing_list(ticker: str = "ACME") -> dict[str, Any]:
    filings = extract_filings_from_submissions(
        _build_synthetic_submissions(), cik="0000123456", limit=10, as_of="2025-03-01"
    )
    return {
        "ticker": ticker,
        "cik": "0000123456",
        "company_name": "Acme Compounders Inc.",
        "as_of": "2025-03-01",
        "count": len(filings),
        "filings": [f.model_dump() for f in filings],
    }


def _make_sample_compare(tickers: list[str]) -> dict[str, Any]:
    return {
        "as_of": "2025-03-01",
        "tickers": tickers,
        "companies": [
            {
                "ticker": t,
                "cik": "0000123456",
                "company_name": f"{t} Corp",
                "fact_pack_id": f"fp_{t.lower():0<12}"[:15],
                "metrics": {"roic_5y_avg": 0.22},
            }
            for t in tickers
        ],
        "comparison_matrix": {"roic_5y_avg": {t: 0.22 for t in tickers}},
    }


def _build_mock_service() -> MagicMock:
    """Create a FactPackService mock that returns realistic, valid responses for all 5 operations."""
    svc = MagicMock(spec=FactPackService)
    sample_pack = _make_sample_fact_pack("ACME")

    async def _get_fp(
        ticker: str,
        as_of: str | None = None,
        share_price: float | None = None,
        wacc: float = 0.10,
        terminal_growth: float = 0.025,
    ) -> FactPack:
        if ticker.upper() == "UNKNOWN":
            raise TickerNotFoundError(f"Ticker '{ticker}' not found")
        if ticker.upper() == "EDGARERR":
            raise SecEdgarError("SEC EDGAR returned HTTP 503")
        return build_fact_pack(
            ticker=ticker,
            cik="0000123456",
            submissions=_build_synthetic_submissions(),
            company_facts=_build_synthetic_company_facts(),
            as_of=as_of or "2025-03-01",
            share_price=share_price,
            wacc=wacc,
            terminal_growth=terminal_growth,
        )

    async def _verify(
        ticker: str,
        claims: list[FalsifiableClaim],
        as_of: str | None = None,
    ) -> ClaimVerificationReport:
        if ticker.upper() == "UNKNOWN":
            raise TickerNotFoundError(f"Ticker '{ticker}' not found")
        if ticker.upper() == "EDGARERR":
            raise SecEdgarError("SEC EDGAR timeout")
        return verify_claims(sample_pack, claims)

    async def _section(
        ticker: str,
        form: str = "10-K",
        section: str = "1A",
        max_chars: int = 25000,
        as_of: str | None = None,
    ) -> FilingSectionResult:
        if ticker.upper() == "UNKNOWN":
            raise TickerNotFoundError(f"Ticker '{ticker}' not found")
        if ticker.upper() == "EDGARERR":
            raise SecEdgarError("No 10-K filing found")
        return _make_sample_filing_section(ticker)

    async def _list_filings(
        ticker: str,
        forms: list[str] | None = None,
        limit: int = 10,
        as_of: str | None = None,
    ) -> dict[str, Any]:
        if ticker.upper() == "UNKNOWN":
            raise TickerNotFoundError(f"Ticker '{ticker}' not found")
        if ticker.upper() == "EDGARERR":
            raise SecEdgarError("SEC EDGAR 502")
        return _make_sample_filing_list(ticker)

    async def _compare(
        tickers: list[str],
        as_of: str | None = None,
    ) -> dict[str, Any]:
        if any(t.upper() == "UNKNOWN" for t in tickers):
            raise TickerNotFoundError("Ticker 'UNKNOWN' not found")
        if any(t.upper() == "EDGARERR" for t in tickers):
            raise SecEdgarError("SEC EDGAR 503")
        return _make_sample_compare(tickers)

    svc.get_company_fact_pack = AsyncMock(side_effect=_get_fp)
    svc.verify_falsifiable_claims = AsyncMock(side_effect=_verify)
    svc.get_filing_section = AsyncMock(side_effect=_section)
    svc.list_recent_filings = AsyncMock(side_effect=_list_filings)
    svc.compare_companies = AsyncMock(side_effect=_compare)
    svc.aclose = AsyncMock()
    return svc


def _build_single_year_facts(
    *,
    revenue: float = 200.0,
    gross_profit: float = 120.0,
    operating_income: float = 50.0,
    net_income: float = 35.0,
    interest_expense: float | None = 2.5,
    income_tax_expense: float = 9.5,
    pretax_income: float = 47.5,
    ocf: float = 60.0,
    capex: float = 10.0,
    da: float = 10.0,
    cash: float = 20.0,
    lt_debt: float = 100.0,
    st_debt: float = 0.0,
    equity: float = 100.0,
    shares: float = 50.0,
) -> dict[str, Any]:
    """Build a minimal 1-year companyfacts JSON for targeted adversarial edge-case tests."""
    start, end, filed = "2024-01-01", "2024-12-31", "2025-02-15"
    accn = "0000123456-25-000010"
    us_gaap: dict[str, Any] = {}

    def _add(tag: str, unit: str, fact: dict[str, Any]) -> None:
        us_gaap.setdefault(tag, {"units": {}})["units"].setdefault(unit, []).append(fact)

    _add("RevenueFromContractWithCustomerExcludingAssessedTax", "USD", _make_flow_fact(revenue, start, end, filed, "10-K", 2024, "FY", accn))
    _add("GrossProfit", "USD", _make_flow_fact(gross_profit, start, end, filed, "10-K", 2024, "FY", accn))
    _add("OperatingIncomeLoss", "USD", _make_flow_fact(operating_income, start, end, filed, "10-K", 2024, "FY", accn))
    _add("NetIncomeLoss", "USD", _make_flow_fact(net_income, start, end, filed, "10-K", 2024, "FY", accn))
    if interest_expense is not None:
        _add("InterestExpense", "USD", _make_flow_fact(interest_expense, start, end, filed, "10-K", 2024, "FY", accn))
    _add("IncomeTaxExpenseBenefit", "USD", _make_flow_fact(income_tax_expense, start, end, filed, "10-K", 2024, "FY", accn))
    _add(
        "IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest",
        "USD",
        _make_flow_fact(pretax_income, start, end, filed, "10-K", 2024, "FY", accn),
    )
    _add("NetCashProvidedByUsedInOperatingActivities", "USD", _make_flow_fact(ocf, start, end, filed, "10-K", 2024, "FY", accn))
    _add("PaymentsToAcquirePropertyPlantAndEquipment", "USD", _make_flow_fact(capex, start, end, filed, "10-K", 2024, "FY", accn))
    _add("DepreciationDepletionAndAmortization", "USD", _make_flow_fact(da, start, end, filed, "10-K", 2024, "FY", accn))
    _add("CashAndCashEquivalentsAtCarryingValue", "USD", _make_instant_fact(cash, end, filed, "10-K", 2024, "FY", accn))
    _add("LongTermDebtNoncurrent", "USD", _make_instant_fact(lt_debt, end, filed, "10-K", 2024, "FY", accn))
    if st_debt:
        _add("LongTermDebtCurrent", "USD", _make_instant_fact(st_debt, end, filed, "10-K", 2024, "FY", accn))
    _add("StockholdersEquity", "USD", _make_instant_fact(equity, end, filed, "10-K", 2024, "FY", accn))
    _add(
        "WeightedAverageNumberOfDilutedSharesOutstanding",
        "shares",
        _make_flow_fact(shares, start, end, filed, "10-K", 2024, "FY", accn),
    )
    return {
        "cik": 123456,
        "entityName": "EdgeCase Corp",
        "facts": {"us-gaap": us_gaap},
    }


# ---------------------------------------------------------------------------
# 1. MCP Streamable HTTP Protocol (/mcp), /health, and /
# ---------------------------------------------------------------------------


async def test_health_and_root_endpoints(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FACTPACK_API_KEY", "secret-token-123")
    app = create_asgi_app(service=_build_mock_service())

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # /health and / must stay 200 OK even when FACTPACK_API_KEY is configured
            r_health = await client.get("/health")
            assert r_health.status_code == 200
            body_health = r_health.json()
            assert body_health["status"] == "ok"
            assert body_health["service"] == "sec-factpack-mcp"

            r_root = await client.get("/")
            assert r_root.status_code == 200
            body_root = r_root.json()
            assert body_root["status"] == "ok"
            assert body_root["mcp_endpoint"] == "/mcp"
            assert body_root["transport"] == "streamable-http"
            assert set(body_root["tools"]) == set(TOOL_NAMES)
            assert body_root["pricing_usd"] == EVENT_PRICES_USD


async def test_mcp_tools_list_returns_all_five_tools_with_schemas() -> None:
    app = create_asgi_app(service=_build_mock_service())

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            r_init = await client.post(
                "/mcp",
                headers=MCP_HEADERS,
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {},
                        "clientInfo": {"name": "qa-client", "version": "1.0"},
                    },
                },
            )
            assert r_init.status_code == 200
            init_data = _parse_mcp_response(r_init)
            assert "result" in init_data

            r_list = await client.post(
                "/mcp",
                headers=MCP_HEADERS,
                json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            )
            assert r_list.status_code == 200
            list_data = _parse_mcp_response(r_list)
            tools = list_data["result"]["tools"]
            by_name = {t["name"]: t for t in tools}

            assert set(by_name.keys()) == {
                "get_company_fact_pack",
                "verify_falsifiable_claims",
                "get_filing_section",
                "list_recent_filings",
                "compare_companies",
            }
            for name, tool in by_name.items():
                assert tool.get("description"), f"Tool {name} missing description"
                schema = tool.get("inputSchema")
                assert isinstance(schema, dict), f"Tool {name} missing inputSchema"
                assert schema.get("type") == "object"
                assert isinstance(schema.get("properties"), dict)
                assert len(schema["properties"]) >= 1

            assert "ticker" in by_name["get_company_fact_pack"]["inputSchema"]["required"]
            assert {"ticker", "claims"} <= set(
                by_name["verify_falsifiable_claims"]["inputSchema"]["required"]
            )
            assert "ticker" in by_name["get_filing_section"]["inputSchema"]["required"]
            assert "ticker" in by_name["list_recent_filings"]["inputSchema"]["required"]
            assert "tickers" in by_name["compare_companies"]["inputSchema"]["required"]


async def test_mcp_tools_call_all_five_tools_and_request_id_forwarding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    charge_spy = AsyncMock(return_value={"charged": True, "mode": "apify_ppe"})
    monkeypatch.setattr("src.mcp_server.charge_event", charge_spy)

    app = create_asgi_app(service=_build_mock_service())

    tool_calls = [
        (
            "get_company_fact_pack",
            {"ticker": "acme", "as_of": "2025-03-01", "share_price": 15.0},
            "fact-pack",
            "req-mcp-001",
        ),
        (
            "verify_falsifiable_claims",
            {
                "ticker": "ACME",
                "claims": [
                    {
                        "id": "fc_1",
                        "metric": "interest_coverage",
                        "operator": ">=",
                        "threshold": 10.0,
                        "on_breach": "invalidate",
                    }
                ],
                "as_of": "2025-03-01",
            },
            "claim-verify",
            "req-mcp-002",
        ),
        (
            "get_filing_section",
            {"ticker": "ACME", "form": "10-K", "section": "1A", "max_chars": 5000},
            "filing-section",
            "req-mcp-003",
        ),
        (
            "list_recent_filings",
            {"ticker": "ACME", "forms": ["10-K", "10-Q"], "limit": 5},
            "filing-list",
            "req-mcp-004",
        ),
        (
            "compare_companies",
            {"tickers": ["ACME", "MSFT"], "as_of": "2025-03-01"},
            "company-compare",
            "req-mcp-005",
        ),
    ]

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            for idx, (tool_name, arguments, expected_event, req_id) in enumerate(tool_calls, start=10):
                charge_spy.reset_mock()
                resp = await client.post(
                    "/mcp",
                    headers={**MCP_HEADERS, "X-Actor-Request-ID": req_id},
                    json={
                        "jsonrpc": "2.0",
                        "id": idx,
                        "method": "tools/call",
                        "params": {"name": tool_name, "arguments": arguments},
                    },
                )
                assert resp.status_code == 200
                rpc_data = _parse_mcp_response(resp)
                payload = _extract_mcp_tool_json(rpc_data)
                assert isinstance(payload, dict)

                charge_spy.assert_awaited_once_with(
                    expected_event,
                    count=1,
                    request_id=req_id,
                )


async def test_mcp_tools_call_zero_charges_on_errors_and_invalid_inputs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    charge_spy = AsyncMock(return_value={"charged": True, "mode": "apify_ppe"})
    monkeypatch.setattr("src.mcp_server.charge_event", charge_spy)

    svc = _build_mock_service()
    app = create_asgi_app(service=svc)

    error_cases = [
        # TickerNotFoundError
        ("get_company_fact_pack", {"ticker": "UNKNOWN"}),
        ("verify_falsifiable_claims", {"ticker": "UNKNOWN", "claims": [{"id": "c1", "metric": "roic_5y_avg", "operator": ">=", "threshold": 0.1}]}),
        ("get_filing_section", {"ticker": "UNKNOWN"}),
        ("list_recent_filings", {"ticker": "UNKNOWN"}),
        ("compare_companies", {"tickers": ["ACME", "UNKNOWN"]}),
        # SecEdgarError
        ("get_company_fact_pack", {"ticker": "EDGARERR"}),
        ("get_filing_section", {"ticker": "EDGARERR"}),
        ("list_recent_filings", {"ticker": "EDGARERR"}),
        # ValueError / validation failures
        ("get_company_fact_pack", {"ticker": "   "}),
        ("get_company_fact_pack", {"ticker": "ACME", "share_price": -5.0}),
        ("get_company_fact_pack", {"ticker": "ACME", "wacc": 0.02, "terminal_growth": 0.03}),
        ("get_company_fact_pack", {"ticker": "ACME", "as_of": "not-a-date"}),
        ("get_company_fact_pack", {"ticker": "ACME", "as_of": "2026-99-99"}),
        ("verify_falsifiable_claims", {"ticker": "ACME", "claims": []}),
        ("verify_falsifiable_claims", {"ticker": "ACME", "claims": [{"id": "c1", "metric": "roic_5y_avg", "operator": "!=", "threshold": 0.1}]}),
        ("get_filing_section", {"ticker": "ACME", "max_chars": 50}),
        ("list_recent_filings", {"ticker": "ACME", "limit": 0}),
        ("compare_companies", {"tickers": []}),
        ("compare_companies", {"tickers": ["A", "B", "C", "D", "E", "F"]}),
        ("compare_companies", {"tickers": ["ACME"], "as_of": "2025-02-30"}),
    ]

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            for idx, (tool_name, arguments) in enumerate(error_cases, start=100):
                resp = await client.post(
                    "/mcp",
                    headers={**MCP_HEADERS, "X-Actor-Request-ID": f"req-err-{idx}"},
                    json={
                        "jsonrpc": "2.0",
                        "id": idx,
                        "method": "tools/call",
                        "params": {"name": tool_name, "arguments": arguments},
                    },
                )
                assert resp.status_code == 200
                rpc_data = _parse_mcp_response(resp)
                assert _is_mcp_error(rpc_data), f"Expected error for {tool_name}({arguments}), got {rpc_data}"

    assert charge_spy.await_count == 0


# ---------------------------------------------------------------------------
# 2. REST Endpoints (/api/v1/*) & Bearer Auth
# ---------------------------------------------------------------------------


async def test_rest_auth_and_all_endpoints_success(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FACTPACK_API_KEY", "top-secret-key")
    charge_spy = AsyncMock(return_value={"charged": True, "mode": "apify_ppe"})
    monkeypatch.setattr("src.mcp_server.charge_event", charge_spy)

    app = create_asgi_app(service=_build_mock_service())

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # Missing token -> 401
            r_no_auth = await client.post("/api/v1/fact-pack", json={"ticker": "ACME"})
            assert r_no_auth.status_code == 401

            # Wrong Bearer token -> 401
            r_bad_auth = await client.post(
                "/api/v1/fact-pack",
                headers={"Authorization": "Bearer wrong-key"},
                json={"ticker": "ACME"},
            )
            assert r_bad_auth.status_code == 401

            # Non-Bearer scheme -> 401
            r_basic = await client.post(
                "/api/v1/fact-pack",
                headers={"Authorization": "Basic top-secret-key"},
                json={"ticker": "ACME"},
            )
            assert r_basic.status_code == 401
            assert charge_spy.await_count == 0

            auth_headers = {
                "Authorization": "Bearer top-secret-key",
                "X-Actor-Request-ID": "rest-req-42",
            }

            # All 5 REST endpoints succeed with valid Bearer token
            r1 = await client.post(
                "/api/v1/fact-pack",
                headers=auth_headers,
                json={"ticker": "ACME", "as_of": "2025-03-01", "share_price": 20.0},
            )
            assert r1.status_code == 200
            assert r1.json()["meta"]["ticker"] == "ACME"

            r2 = await client.post(
                "/api/v1/claims/verify",
                headers=auth_headers,
                json={
                    "ticker": "ACME",
                    "claims": [
                        {"id": "c1", "metric": "interest_coverage", "operator": ">=", "threshold": 5.0}
                    ],
                },
            )
            assert r2.status_code == 200
            assert r2.json()["overall_status"] == "active"

            r3 = await client.post(
                "/api/v1/filings",
                headers=auth_headers,
                json={"ticker": "ACME", "forms": ["10-K"], "limit": 5},
            )
            assert r3.status_code == 200
            assert r3.json()["count"] >= 1

            r4 = await client.post(
                "/api/v1/filings/section",
                headers=auth_headers,
                json={"ticker": "ACME", "form": "10-K", "section": "1A", "max_chars": 1000},
            )
            assert r4.status_code == 200
            assert r4.json()["char_count"] > 0

            r5 = await client.post(
                "/api/v1/compare",
                headers=auth_headers,
                json={"tickers": ["ACME", "MSFT"], "as_of": "2025-03-01"},
            )
            assert r5.status_code == 200
            assert r5.json()["tickers"] == ["ACME", "MSFT"]

            expected_events = [
                "fact-pack",
                "claim-verify",
                "filing-list",
                "filing-section",
                "company-compare",
            ]
            actual_calls = [
                (c.args[0], c.kwargs.get("count"), c.kwargs.get("request_id"))
                for c in charge_spy.await_args_list
            ]
            assert actual_calls == [(ev, 1, "rest-req-42") for ev in expected_events]


async def test_rest_error_status_codes_and_zero_charges(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FACTPACK_API_KEY", raising=False)
    charge_spy = AsyncMock(return_value={"charged": True, "mode": "apify_ppe"})
    monkeypatch.setattr("src.mcp_server.charge_event", charge_spy)

    svc = _build_mock_service()
    app = create_asgi_app(service=svc)

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # Unknown ticker -> 404 with 0 charges
            r_404 = await client.post("/api/v1/fact-pack", json={"ticker": "UNKNOWN"})
            assert r_404.status_code == 404
            assert r_404.json()["error"] == "ticker_not_found"

            # Upstream SEC EDGAR error -> 502 with 0 charges
            r_502 = await client.post("/api/v1/fact-pack", json={"ticker": "EDGARERR"})
            assert r_502.status_code == 502
            assert r_502.json()["error"] == "sec_edgar_error"

            # Invalid payloads -> 400 with 0 charges
            bad_requests = [
                ("/api/v1/fact-pack", {"ticker": None}),
                ("/api/v1/fact-pack", {"ticker": 12345}),
                ("/api/v1/fact-pack", {"ticker": "   "}),
                ("/api/v1/fact-pack", {"ticker": "ACME", "share_price": True}),
                ("/api/v1/fact-pack", {"ticker": "ACME", "share_price": -10}),
                ("/api/v1/fact-pack", {"ticker": "ACME", "as_of": "not-a-date"}),
                ("/api/v1/fact-pack", {"ticker": "ACME", "as_of": "2026-99-99"}),
                ("/api/v1/claims/verify", {"ticker": "ACME", "claims": []}),
                ("/api/v1/claims/verify", {"ticker": None, "claims": [{"id": "c1", "metric": "roic_5y_avg", "operator": ">=", "threshold": 0.1}]}),
                ("/api/v1/filings", {"ticker": "ACME", "limit": 0}),
                ("/api/v1/filings", {"ticker": "ACME", "limit": 2.5}),
                ("/api/v1/filings/section", {"ticker": "ACME", "max_chars": 50}),
                ("/api/v1/compare", {"tickers": []}),
                ("/api/v1/compare", {"tickers": ["A", "B", "C", "D", "E", "F"]}),
                ("/api/v1/compare", {"tickers": ["ACME"], "as_of": "2025-02-29"}),
            ]
            for path, body in bad_requests:
                r = await client.post(path, json=body)
                assert r.status_code in (400, 422), f"Expected 400/422 for {path} {body}, got {r.status_code} {r.text}"

            # Malformed JSON body -> 400
            r_bad_json = await client.post(
                "/api/v1/fact-pack",
                content=b"{not-valid-json",
                headers={"Content-Type": "application/json"},
            )
            assert r_bad_json.status_code == 400

    assert charge_spy.await_count == 0


# ---------------------------------------------------------------------------
# 3. Apify Batch Mode (src/main.py) & Billing Wrapper (src/billing.py)
# ---------------------------------------------------------------------------


async def test_batch_mode_all_five_modes_charge_strictly_once_per_valid_output(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    svc = _build_mock_service()
    charge_spy = AsyncMock(return_value={"charged": True, "mode": "apify_ppe"})
    push_spy = AsyncMock()
    fail_spy = AsyncMock()

    monkeypatch.setattr("src.main.charge_event", charge_spy)
    monkeypatch.setattr("src.main.Actor.push_data", push_spy)
    monkeypatch.setattr("src.main.Actor.fail", fail_spy)

    mode_cases: list[tuple[dict[str, Any], str]] = [
        (
            {"mode": "fact_pack", "tickers": ["ACME"], "share_price": 20.0, "as_of": "2025-03-01"},
            "fact-pack",
        ),
        (
            {
                "mode": "verify_claims",
                "tickers": ["ACME"],
                "claims": [
                    {"id": "c1", "metric": "interest_coverage", "operator": ">=", "threshold": 10.0}
                ],
                "as_of": "2025-03-01",
            },
            "claim-verify",
        ),
        (
            {"mode": "filing_section", "tickers": ["ACME"], "form": "10-K", "section": "1A", "max_chars": 2000},
            "filing-section",
        ),
        (
            {"mode": "list_filings", "tickers": ["ACME"], "forms": ["10-K"], "limit": 5},
            "filing-list",
        ),
        (
            {"mode": "compare_companies", "tickers": ["ACME", "MSFT"], "as_of": "2025-03-01"},
            "company-compare",
        ),
    ]

    for actor_input, expected_event in mode_cases:
        charge_spy.reset_mock()
        push_spy.reset_mock()
        fail_spy.reset_mock()
        monkeypatch.setattr("src.main.Actor.get_input", AsyncMock(return_value=actor_input))

        pushed = await run_batch(service=svc)
        assert len(pushed) == 1
        assert "error" not in pushed[0]
        push_spy.assert_awaited_once()
        charge_spy.assert_awaited_once_with(expected_event, count=1)
        fail_spy.assert_not_awaited()


async def test_batch_mode_zero_charges_on_invalid_tickers_empty_results_and_bad_inputs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    svc = _build_mock_service()
    charge_spy = AsyncMock(return_value={"charged": True, "mode": "apify_ppe"})
    push_spy = AsyncMock()
    fail_spy = AsyncMock()

    monkeypatch.setattr("src.main.charge_event", charge_spy)
    monkeypatch.setattr("src.main.Actor.push_data", push_spy)
    monkeypatch.setattr("src.main.Actor.fail", fail_spy)

    # 1) Mixed valid + unknown ticker: charges strictly once for ACME, 0 times for UNKNOWN
    monkeypatch.setattr(
        "src.main.Actor.get_input",
        AsyncMock(return_value={"mode": "fact_pack", "tickers": ["ACME", "UNKNOWN"], "wacc": None, "terminal_growth": None}),
    )
    pushed = await run_batch(service=svc)
    assert len(pushed) == 2
    assert pushed[0]["meta"]["ticker"] == "ACME"
    assert pushed[1]["charged"] is False
    assert pushed[1]["ticker"] == "UNKNOWN"
    charge_spy.assert_awaited_once_with("fact-pack", count=1)

    # 2) Empty filing list result -> 0 charges
    charge_spy.reset_mock()
    empty_svc = _build_mock_service()
    empty_svc.list_recent_filings = AsyncMock(
        return_value={"ticker": "ACME", "cik": "0000123456", "count": 0, "filings": []}
    )
    monkeypatch.setattr(
        "src.main.Actor.get_input",
        AsyncMock(return_value={"mode": "list_filings", "tickers": ["ACME"], "limit": None}),
    )
    pushed_empty = await run_batch(service=empty_svc)
    assert len(pushed_empty) == 1
    assert pushed_empty[0]["charged"] is False
    assert charge_spy.await_count == 0

    # 3) compare_companies with >5 tickers -> 0 charges, never calls svc.compare_companies
    charge_spy.reset_mock()
    svc.compare_companies.reset_mock()
    monkeypatch.setattr(
        "src.main.Actor.get_input",
        AsyncMock(return_value={"mode": "compare_companies", "tickers": ["A", "B", "C", "D", "E", "F"]}),
    )
    pushed_cmp = await run_batch(service=svc)
    assert len(pushed_cmp) == 1
    assert pushed_cmp[0]["charged"] is False
    assert charge_spy.await_count == 0
    svc.compare_companies.assert_not_awaited()

    # 4) Invalid as_of -> Actor.fail called, 0 charges
    charge_spy.reset_mock()
    fail_spy.reset_mock()
    monkeypatch.setattr(
        "src.main.Actor.get_input",
        AsyncMock(return_value={"mode": "fact_pack", "tickers": ["ACME"], "as_of": "2026-99-99"}),
    )
    pushed_bad_date = await run_batch(service=svc)
    assert pushed_bad_date == []
    fail_spy.assert_awaited_once()
    assert charge_spy.await_count == 0

    # 5) Invalid mode -> Actor.fail called, 0 charges
    fail_spy.reset_mock()
    monkeypatch.setattr(
        "src.main.Actor.get_input",
        AsyncMock(return_value={"mode": "bogus_mode", "tickers": ["ACME"]}),
    )
    assert await run_batch(service=svc) == []
    fail_spy.assert_awaited_once()
    assert charge_spy.await_count == 0


async def test_billing_wrapper_ppe_and_standalone_modes(monkeypatch: pytest.MonkeyPatch) -> None:
    # Standalone mode -> no-op, does not call Actor.charge
    monkeypatch.delenv("ACTOR_TEST_PAY_PER_EVENT", raising=False)
    monkeypatch.setattr("src.billing.Actor.is_at_home", lambda: False)
    actor_charge_spy = AsyncMock()
    monkeypatch.setattr("src.billing.Actor.charge", actor_charge_spy)

    res_standalone = await charge_event("fact-pack", count=1, request_id="req-1")
    assert res_standalone["charged"] is False
    assert res_standalone["mode"] == "standalone"
    actor_charge_spy.assert_not_awaited()

    # Apify PPE mode -> forwards event_name, count, request_id, idempotency_key to Actor.charge
    monkeypatch.setenv("ACTOR_TEST_PAY_PER_EVENT", "true")
    actor_charge_spy.return_value = SimpleNamespace(
        charged_count=1, event_charge_limit_reached=False
    )
    res_ppe = await charge_event(
        "claim-verify",
        count=1,
        request_id="req-xyz",
        idempotency_key="idem-xyz",
    )
    assert res_ppe["charged"] is True
    assert res_ppe["mode"] == "apify_ppe"
    assert res_ppe["total_usd"] == pytest.approx(0.02)
    actor_charge_spy.assert_awaited_once_with(
        event_name="claim-verify",
        count=1,
        idempotency_key="idem-xyz",
        request_id="req-xyz",
    )

    # Validation guards
    with pytest.raises(ValueError):
        await charge_event("nonexistent-event")
    with pytest.raises(ValueError):
        await charge_event("fact-pack", count=0)
    with pytest.raises(ValueError):
        await charge_event("fact-pack", count=True)  # type: ignore[arg-type]


def test_server_mode_and_port_detection(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in ("APIFY_META_ORIGIN", "FACTPACK_SERVER_MODE", "FACTPACK_BATCH_MODE", "PORT", "APIFY_CONTAINER_PORT"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr("src.main.Actor.is_at_home", lambda: False)

    assert is_server_mode() is False
    assert get_server_port() == 3000

    monkeypatch.setenv("PORT", "8080")
    assert is_server_mode() is True
    assert get_server_port() == 8080

    monkeypatch.setenv("FACTPACK_BATCH_MODE", "true")
    assert is_server_mode() is False

    monkeypatch.setenv("APIFY_META_ORIGIN", "STANDBY")
    monkeypatch.setenv("APIFY_CONTAINER_PORT", "4321")
    assert is_server_mode() is True
    assert get_server_port() == 4321


# ---------------------------------------------------------------------------
# 4. Adversarial Financial & Edge-Case Attacks
# ---------------------------------------------------------------------------


def test_adversarial_negative_stockholders_equity_roic_no_crash_or_sign_inversion() -> None:
    submissions = _build_synthetic_submissions()

    # Case A: Heavy buyback company with negative equity (-50) but positive debt-funded IC (-50 + 100 - 10 = +40)
    facts_buyback = _build_single_year_facts(
        operating_income=20.0,
        pretax_income=16.0,
        income_tax_expense=3.2,  # 20% tax => NOPAT = 16.0
        equity=-50.0,
        lt_debt=100.0,
        cash=10.0,
    )
    fp_a = build_fact_pack("BUYB", "0000123456", submissions, facts_buyback, as_of="2025-03-01")
    assert fp_a.annual_series[-1].roic == pytest.approx(16.0 / 40.0, rel=1e-9)
    assert fp_a.financial_quality.roic_5y_avg.value == pytest.approx(0.40, rel=1e-9)

    # Case B: Deeply negative equity (-200) + negative operating income (-30) -> IC <= 0 => ROIC must be None (NOT positive!)
    facts_inverted_trap = _build_single_year_facts(
        operating_income=-30.0,
        pretax_income=-35.0,
        income_tax_expense=0.0,
        equity=-200.0,
        lt_debt=50.0,
        cash=10.0,
    )
    fp_b = build_fact_pack("TRAP", "0000123456", submissions, facts_inverted_trap, as_of="2025-03-01")
    assert fp_b.annual_series[-1].roic is None
    assert fp_b.financial_quality.roic_5y_avg.value is None
    assert fp_b.financial_quality.roic_5y_min.value is None

    # Case C: Exact zero invested capital (equity=-50, debt=50, cash=0) -> ROIC is None, no ZeroDivisionError
    facts_zero_ic = _build_single_year_facts(
        operating_income=20.0,
        equity=-50.0,
        lt_debt=50.0,
        cash=0.0,
    )
    fp_c = build_fact_pack("ZEROIC", "0000123456", submissions, facts_zero_ic, as_of="2025-03-01")
    assert fp_c.annual_series[-1].roic is None


def test_adversarial_zero_and_negative_ebitda_net_debt_to_ebitda_is_none() -> None:
    submissions = _build_synthetic_submissions()

    # Zero EBITDA: operating_income=-10, da=10 -> ebitda=0.0
    facts_zero_ebitda = _build_single_year_facts(
        operating_income=-10.0,
        da=10.0,
        lt_debt=100.0,
        cash=20.0,
    )
    fp_zero = build_fact_pack("ZEB", "0000123456", submissions, facts_zero_ebitda, as_of="2025-03-01")
    assert fp_zero.annual_series[-1].ebitda == pytest.approx(0.0)
    assert fp_zero.financial_quality.net_debt_to_ebitda.value is None

    # Negative EBITDA: operating_income=-50, da=10 -> ebitda=-40.0
    facts_neg_ebitda = _build_single_year_facts(
        operating_income=-50.0,
        da=10.0,
        lt_debt=100.0,
        cash=20.0,
    )
    fp_neg = build_fact_pack("NEB", "0000123456", submissions, facts_neg_ebitda, as_of="2025-03-01")
    assert fp_neg.annual_series[-1].ebitda == pytest.approx(-40.0)
    assert fp_neg.financial_quality.net_debt_to_ebitda.value is None


def test_adversarial_zero_and_negative_interest_expense() -> None:
    submissions = _build_synthetic_submissions()

    # Zero interest expense -> None (no ZeroDivisionError)
    facts_zero_int = _build_single_year_facts(operating_income=50.0, interest_expense=0.0)
    fp_zero = build_fact_pack("ZINT", "0000123456", submissions, facts_zero_int, as_of="2025-03-01")
    assert fp_zero.financial_quality.interest_coverage.value is None

    # Negative interest expense (expense sign convention) -> safe positive coverage, no ZeroDivisionError
    facts_neg_int = _build_single_year_facts(operating_income=50.0, interest_expense=-2.5)
    fp_neg = build_fact_pack("NINT", "0000123456", submissions, facts_neg_int, as_of="2025-03-01")
    assert fp_neg.financial_quality.interest_coverage.value == pytest.approx(20.0, rel=1e-9)


@pytest.mark.parametrize(
    "bad_as_of",
    [
        "not-a-date",
        "2026-99-99",
        "2025-02-29",  # non-leap year
        "2025-02-30",
        "2025-2-5",  # non-zero-padded breaks lexicographic comparison
        "2025-02-15T12:00:00Z",
        "2025/02/15",
        "",
        "   ",
    ],
)
def test_invalid_as_of_rejected_across_core_parsers(bad_as_of: str) -> None:
    submissions = _build_synthetic_submissions()
    facts = _build_synthetic_company_facts()

    with pytest.raises(ValueError, match="as_of"):
        validate_as_of(bad_as_of)

    with pytest.raises(ValueError, match="as_of"):
        extract_filings_from_submissions(submissions, cik="0000123456", as_of=bad_as_of)

    with pytest.raises(ValueError, match="as_of"):
        parse_annual_series(facts, as_of=bad_as_of)

    with pytest.raises(ValueError, match="as_of"):
        parse_quarterly_series(facts, as_of=bad_as_of)

    with pytest.raises(ValueError, match="as_of"):
        build_fact_pack("ACME", "0000123456", submissions, facts, as_of=bad_as_of)


def test_valid_as_of_leap_year_accepted() -> None:
    assert validate_as_of("2024-02-29") == "2024-02-29"
    assert validate_as_of(None) is None


async def test_service_rejects_invalid_as_of_before_calling_sec_client() -> None:
    mock_client = MagicMock(spec=SecEdgarClient)
    mock_client.resolve_cik = AsyncMock()
    svc = FactPackService(sec_client=mock_client)

    with pytest.raises(ValueError, match="as_of"):
        await svc.get_company_fact_pack("ACME", as_of="not-a-date")
    with pytest.raises(ValueError, match="as_of"):
        await svc.list_recent_filings("ACME", as_of="2026-99-99")
    with pytest.raises(ValueError, match="as_of"):
        await svc.get_filing_section("ACME", as_of="2025-02-30")
    with pytest.raises(ValueError, match="as_of"):
        await svc.compare_companies(["ACME"], as_of="invalid")

    mock_client.resolve_cik.assert_not_awaited()


def test_sec_client_reads_sec_edgar_user_agent_env_var(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SEC_USER_AGENT", raising=False)
    monkeypatch.setenv("SEC_EDGAR_USER_AGENT", "CustomApp/2.0 (qa@example.com)")
    client = SecEdgarClient()
    assert client.user_agent == "CustomApp/2.0 (qa@example.com)"


# ---------------------------------------------------------------------------
# 5. Config, Apify Manifests, Billing Parity, and n8n Template Validation
# ---------------------------------------------------------------------------


def test_actor_manifests_billing_parity_and_n8n_template_validity() -> None:
    # 1. All .actor/*.json and railway.json are valid JSON
    actor_json = json.loads((REPO_ROOT / ".actor" / "actor.json").read_text(encoding="utf-8"))
    input_schema = json.loads((REPO_ROOT / ".actor" / "input_schema.json").read_text(encoding="utf-8"))
    pay_per_event = json.loads((REPO_ROOT / ".actor" / "pay_per_event.json").read_text(encoding="utf-8"))
    railway_json = json.loads((REPO_ROOT / "railway.json").read_text(encoding="utf-8"))
    n8n_template = json.loads(
        (REPO_ROOT / "templates" / "n8n-sec-thesis-monitor.json").read_text(encoding="utf-8")
    )

    # 2. actor.json sanity
    assert actor_json["usesStandbyMode"] is True
    assert actor_json["webServerMcpPath"] == "/mcp"
    assert (REPO_ROOT / "Dockerfile").is_file()
    assert (REPO_ROOT / "README.md").is_file()
    assert railway_json["deploy"]["healthcheckPath"] == "/health"

    # 3. input_schema.json modes match VALID_BATCH_MODES 1:1
    schema_modes = set(input_schema["properties"]["mode"]["enum"])
    assert schema_modes == set(VALID_BATCH_MODES)

    # 4. Every event_name and price in src/billing.py matches .actor/pay_per_event.json 1:1
    assert set(EVENT_PRICES_USD.keys()) == set(pay_per_event.keys())
    for event_name, price_usd in EVENT_PRICES_USD.items():
        ppe_entry = pay_per_event[event_name]
        assert ppe_entry["eventPriceUsd"] == pytest.approx(price_usd)
        assert ppe_entry.get("eventTitle")
        assert ppe_entry.get("eventDescription")

    # 5. n8n template structure, connections, and claim metric names
    nodes = n8n_template.get("nodes")
    connections = n8n_template.get("connections")
    assert isinstance(nodes, list) and len(nodes) >= 5
    assert isinstance(connections, dict) and len(connections) >= 4

    node_names = {n["name"] for n in nodes}
    for source_name, conn_map in connections.items():
        assert source_name in node_names, f"Unknown source node {source_name!r}"
        for branch_list in conn_map.get("main", []):
            for edge in branch_list:
                assert edge["node"] in node_names, f"Unknown target node {edge['node']!r}"

    # Verify metrics referenced in Watchlist Config exist in FinancialQualitySummary
    watchlist_node = next(n for n in nodes if n["name"] == "Watchlist Config")
    js_code = watchlist_node["parameters"]["jsCode"]
    valid_metrics = set(FinancialQualitySummary.model_fields.keys())
    for metric in (
        "roic_5y_avg",
        "fcf_margin_5y_avg",
        "net_debt_to_ebitda",
        "gross_margin_ttm",
        "revenue_yoy_ttm",
    ):
        assert metric in js_code
        assert metric in valid_metrics

    actor_node = next(n for n in nodes if n["name"] == "Run SEC Fact-Pack Actor")
    assert "verify_claims" in actor_node["parameters"]["jsonBody"]
