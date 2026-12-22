"""Comprehensive offline unit tests for the deterministic SEC EDGAR core engine."""

from __future__ import annotations

import math
import statistics
import time
from typing import Any

import httpx
import pytest

from src.filing_extractor import extract_filing_section_from_html
from src.metrics import (
    build_fact_pack,
    compute_fact_pack_id,
    solve_reverse_dcf_implied_growth,
    verify_claims,
)
from src.models import FalsifiableClaim
from src.sec_client import SecEdgarClient, TickerNotFoundError
from src.service import FactPackService
from src.xbrl_parser import (
    extract_filings_from_submissions,
    parse_annual_series,
    parse_quarterly_series,
)


def _make_flow_fact(
    val: float,
    start: str,
    end: str,
    filed: str,
    form: str = "10-K",
    fy: int = 2024,
    fp: str = "FY",
    accn: str = "0000320193-24-000100",
) -> dict[str, Any]:
    return {
        "start": start,
        "end": end,
        "val": val,
        "accn": accn,
        "fy": fy,
        "fp": fp,
        "form": form,
        "filed": filed,
    }


def _make_instant_fact(
    val: float,
    end: str,
    filed: str,
    form: str = "10-K",
    fy: int = 2024,
    fp: str = "FY",
    accn: str = "0000320193-24-000100",
) -> dict[str, Any]:
    return {
        "end": end,
        "val": val,
        "accn": accn,
        "fy": fy,
        "fp": fp,
        "form": form,
        "filed": filed,
    }


def _build_synthetic_submissions(cik: str = "0000123456") -> dict[str, Any]:
    return {
        "cik": cik,
        "name": "Acme Compounders Inc.",
        "sic": "7372",
        "sicDescription": "SERVICES-PREPACKAGED SOFTWARE",
        "filings": {
            "recent": {
                "form": ["10-K", "10-Q", "10-K", "8-K"],
                "filingDate": ["2025-02-15", "2024-11-01", "2024-02-15", "2024-01-10"],
                "reportDate": ["2024-12-31", "2024-09-30", "2023-12-31", "2024-01-09"],
                "accessionNumber": [
                    "0000123456-25-000010",
                    "0000123456-24-000088",
                    "0000123456-24-000010",
                    "0000123456-24-000002",
                ],
                "primaryDocument": [
                    "acme-20241231.htm",
                    "acme-20240930.htm",
                    "acme-20231231.htm",
                    "acme-8k.htm",
                ],
                "primaryDocDescription": ["10-K", "10-Q", "10-K", "8-K"],
            }
        },
    }


def _build_synthetic_company_facts() -> dict[str, Any]:
    """Build 7 years (FY2018-FY2024) of deterministic XBRL facts plus a 2025 restatement."""
    # FY2018 -> FY2024 (includes a 20% drawdown in FY2020 from FY2019 peak: 120 -> 96)
    annual_specs = [
        # (fy, rev, gp, opinc, netinc, int_exp, tax, pretax, ocf, capex, da, cash, lt_debt, st_debt, equity, shares, filed)
        (2018, 100.0, 60.0, 20.0, 15.0, 2.0, 3.6, 18.0, 25.0, 5.0, 4.0, 20.0, 40.0, 5.0, 80.0, 100.0, "2019-02-15"),
        (2019, 120.0, 72.0, 24.0, 18.0, 2.0, 4.4, 22.0, 30.0, 6.0, 5.0, 25.0, 40.0, 5.0, 90.0, 98.0, "2020-02-15"),
        (2020, 96.0, 57.6, 19.2, 14.0, 2.0, 3.44, 17.2, 24.0, 4.8, 4.8, 30.0, 45.0, 5.0, 95.0, 96.0, "2021-02-15"),
        (2021, 130.0, 80.6, 28.6, 21.0, 2.0, 5.32, 26.6, 35.0, 6.4, 5.4, 35.0, 45.0, 5.0, 105.0, 94.0, "2022-02-15"),
        (2022, 150.0, 93.0, 34.5, 26.0, 2.0, 6.5, 32.5, 42.0, 7.5, 5.5, 40.0, 45.0, 5.0, 115.0, 92.0, "2023-02-15"),
        (2023, 175.0, 108.5, 42.0, 32.0, 2.0, 8.0, 40.0, 50.0, 8.0, 6.0, 45.0, 45.0, 5.0, 125.0, 90.0, "2024-02-15"),
        (2024, 200.0, 126.0, 50.0, 38.0, 2.5, 9.5, 47.5, 60.0, 10.0, 10.0, 50.0, 80.0, 10.0, 140.0, 88.2, "2025-02-15"),
    ]

    us_gaap: dict[str, dict[str, Any]] = {}

    def _add(tag: str, unit: str, fact: dict[str, Any]) -> None:
        us_gaap.setdefault(tag, {"units": {}})["units"].setdefault(unit, []).append(fact)

    for (
        fy,
        rev,
        gp,
        opinc,
        netinc,
        int_exp,
        tax,
        pretax,
        ocf,
        capex,
        da,
        cash,
        lt_debt,
        st_debt,
        equity,
        shares,
        filed,
    ) in annual_specs:
        start = f"{fy}-01-01"
        end = f"{fy}-12-31"
        accn = f"0000123456-{str(fy + 1)[2:]}-000010"

        # Test tag fallback across years: FY2018 uses SalesRevenueNet, newer years use ASC 606 tag
        rev_tag = (
            "SalesRevenueNet"
            if fy == 2018
            else "RevenueFromContractWithCustomerExcludingAssessedTax"
        )
        _add(rev_tag, "USD", _make_flow_fact(rev, start, end, filed, "10-K", fy, "FY", accn))
        _add("GrossProfit", "USD", _make_flow_fact(gp, start, end, filed, "10-K", fy, "FY", accn))
        _add("OperatingIncomeLoss", "USD", _make_flow_fact(opinc, start, end, filed, "10-K", fy, "FY", accn))
        _add("NetIncomeLoss", "USD", _make_flow_fact(netinc, start, end, filed, "10-K", fy, "FY", accn))
        _add("InterestExpense", "USD", _make_flow_fact(int_exp, start, end, filed, "10-K", fy, "FY", accn))
        _add("IncomeTaxExpenseBenefit", "USD", _make_flow_fact(tax, start, end, filed, "10-K", fy, "FY", accn))
        _add(
            "IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest",
            "USD",
            _make_flow_fact(pretax, start, end, filed, "10-K", fy, "FY", accn),
        )
        _add(
            "NetCashProvidedByUsedInOperatingActivities",
            "USD",
            _make_flow_fact(ocf, start, end, filed, "10-K", fy, "FY", accn),
        )
        _add(
            "PaymentsToAcquirePropertyPlantAndEquipment",
            "USD",
            _make_flow_fact(capex, start, end, filed, "10-K", fy, "FY", accn),
        )
        _add(
            "DepreciationDepletionAndAmortization",
            "USD",
            _make_flow_fact(da, start, end, filed, "10-K", fy, "FY", accn),
        )

        _add("CashAndCashEquivalentsAtCarryingValue", "USD", _make_instant_fact(cash, end, filed, "10-K", fy, "FY", accn))
        _add("LongTermDebtNoncurrent", "USD", _make_instant_fact(lt_debt, end, filed, "10-K", fy, "FY", accn))
        _add("LongTermDebtCurrent", "USD", _make_instant_fact(st_debt, end, filed, "10-K", fy, "FY", accn))
        _add("StockholdersEquity", "USD", _make_instant_fact(equity, end, filed, "10-K", fy, "FY", accn))
        _add(
            "WeightedAverageNumberOfDilutedSharesOutstanding",
            "shares",
            _make_flow_fact(shares, start, end, filed, "10-K", fy, "FY", accn),
        )

    # Future restatement of FY2023 revenue filed in 2025-02-15 (must NEVER leak when as_of="2024-12-31")
    _add(
        "RevenueFromContractWithCustomerExcludingAssessedTax",
        "USD",
        _make_flow_fact(
            180.0,
            "2023-01-01",
            "2023-12-31",
            "2025-02-15",
            "10-K",
            2024,
            "FY",
            "0000123456-25-000010",
        ),
    )

    return {
        "cik": 123456,
        "entityName": "Acme Compounders Inc.",
        "facts": {"us-gaap": us_gaap},
    }


# ---------------------------------------------------------------------------
# 1. Ticker Normalization & Unknown Ticker Handling
# ---------------------------------------------------------------------------


async def test_ticker_normalization_and_unknown_ticker() -> None:
    tickers_payload = {
        "0": {"cik_str": 320193, "ticker": "AAPL", "title": "Apple Inc."},
        "1": {"cik_str": 1067983, "ticker": "BRK-B", "title": "BERKSHIRE HATHAWAY INC"},
        "2": {"cik_str": 1652044, "ticker": "BF.B", "title": "BROWN FORMAN CORP"},
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("company_tickers.json"):
            return httpx.Response(200, json=tickers_payload)
        return httpx.Response(404)

    client = SecEdgarClient(max_rps=100.0)
    client._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        cik, name = await client.resolve_cik("  aapl ")
        assert cik == "0000320193"
        assert name == "Apple Inc."

        # Dot -> Dash normalization (BRK.B resolves BRK-B)
        cik_brk, name_brk = await client.resolve_cik("brk.b")
        assert cik_brk == "0001067983"
        assert "BERKSHIRE" in name_brk

        # Dash -> Dot normalization (BF-B resolves BF.B)
        cik_bf, _ = await client.resolve_cik("BF-B")
        assert cik_bf == "0001652044"

        # Unknown ticker raises TickerNotFoundError
        with pytest.raises(TickerNotFoundError):
            await client.resolve_cik("ZZZZZ_UNKNOWN")

        with pytest.raises(TickerNotFoundError):
            await client.resolve_cik("   ")
    finally:
        await client.aclose()


def test_build_edgar_url() -> None:
    url = SecEdgarClient.build_edgar_url(
        "0000320193", "0000320193-24-000123", "aapl-20240928.htm"
    )
    assert (
        url
        == "https://www.sec.gov/Archives/edgar/data/320193/000032019324000123/aapl-20240928.htm"
    )


# ---------------------------------------------------------------------------
# 2. Strict `as_of` Point-in-Time Filtering & Deterministic `fact_pack_id`
# ---------------------------------------------------------------------------


def test_strict_as_of_point_in_time_filtering_and_deterministic_id() -> None:
    submissions = _build_synthetic_submissions()
    facts = _build_synthetic_company_facts()

    # Cutoff BEFORE 2025-02-15 filing: FY2024 and FY2023 restatement (180.0) MUST NOT leak
    fp_2024_a = build_fact_pack(
        ticker="ACME",
        cik="0000123456",
        submissions=submissions,
        company_facts=facts,
        as_of="2024-12-31",
    )
    time.sleep(0.01)
    fp_2024_b = build_fact_pack(
        ticker="ACME",
        cik="0000123456",
        submissions=submissions,
        company_facts=facts,
        as_of="2024-12-31",
    )

    # Identical as_of + data => identical fact_pack_id despite different generated_at
    assert fp_2024_a.meta.fact_pack_id == fp_2024_b.meta.fact_pack_id
    assert fp_2024_a.meta.fact_pack_id.startswith("fp_")
    assert len(fp_2024_a.meta.fact_pack_id) == 15

    # Verify NO filing or annual point filed after 2024-12-31 leaked
    assert all(f.filing_date <= "2024-12-31" for f in fp_2024_a.recent_filings)
    assert all(p.filed <= "2024-12-31" for p in fp_2024_a.annual_series)
    assert [p.fiscal_year for p in fp_2024_a.annual_series] == [2018, 2019, 2020, 2021, 2022, 2023]
    # FY2023 revenue MUST be originally filed 175.0, NOT the 2025-02-15 restated 180.0
    assert fp_2024_a.annual_series[-1].revenue == 175.0
    assert fp_2024_a.meta.latest_10k_filed == "2024-02-15"

    # Now with as_of="2025-03-01", FY2024 AND the 2025-02-15 restatement of FY2023 appear
    fp_2025 = build_fact_pack(
        ticker="ACME",
        cik="0000123456",
        submissions=submissions,
        company_facts=facts,
        as_of="2025-03-01",
    )
    assert [p.fiscal_year for p in fp_2025.annual_series] == [
        2018,
        2019,
        2020,
        2021,
        2022,
        2023,
        2024,
    ]
    fy2023_restated = next(p for p in fp_2025.annual_series if p.fiscal_year == 2023)
    assert fy2023_restated.revenue == 180.0
    assert fp_2025.meta.fact_pack_id != fp_2024_a.meta.fact_pack_id


# ---------------------------------------------------------------------------
# 3. Core Financial Quality Metrics Calculations
# ---------------------------------------------------------------------------


def test_financial_quality_metrics_exact_calculations() -> None:
    submissions = _build_synthetic_submissions()
    facts = _build_synthetic_company_facts()

    fp = build_fact_pack(
        ticker="ACME",
        cik="0000123456",
        submissions=submissions,
        company_facts=facts,
        as_of="2025-03-01",
    )
    fq = fp.financial_quality

    # Verify FY2024 ROIC:
    # opinc=50, eff_tax = 9.5/47.5 = 0.20 => NOPAT = 40.0
    # equity=140, total_debt=80+10=90, cash=50 => IC = max(140 + 90 - 50, 140) = 180.0
    # ROIC_2024 = 40 / 180 = 0.222222...
    fy2024 = fp.annual_series[-1]
    assert fy2024.fiscal_year == 2024
    assert fy2024.total_debt == 90.0
    assert fy2024.net_debt == 40.0
    assert fy2024.free_cash_flow == 50.0
    assert fy2024.ebitda == 60.0
    assert fy2024.roic == pytest.approx(40.0 / 180.0, rel=1e-9)

    # Check 5y avg and min ROIC over FY2020-FY2024
    expected_roics = [p.roic for p in fp.annual_series[-5:] if p.roic is not None]
    assert len(expected_roics) == 5
    assert fq.roic_5y_avg.value == pytest.approx(sum(expected_roics) / 5.0, rel=1e-9)
    assert fq.roic_5y_min.value == pytest.approx(min(expected_roics), rel=1e-9)

    # Check FCF margin 5y avg & stdev over FY2020-FY2024
    expected_fcf_margins = [p.fcf_margin for p in fp.annual_series[-5:] if p.fcf_margin is not None]
    assert len(expected_fcf_margins) == 5
    assert fq.fcf_margin_5y_avg.value == pytest.approx(sum(expected_fcf_margins) / 5.0, rel=1e-9)
    assert fq.fcf_margin_stdev.value == pytest.approx(statistics.stdev(expected_fcf_margins), rel=1e-9)

    # 5y Revenue CAGR: FY2019 (120) -> FY2024 (200) over 5 years
    expected_cagr_5y = (200.0 / 120.0) ** (1.0 / 5.0) - 1.0
    assert fq.revenue_cagr_5y.value == pytest.approx(expected_cagr_5y, rel=1e-9)

    # 10y Max Revenue Drawdown: Peak 120 (FY2019) -> Trough 96 (FY2020) => (120-96)/120 = 0.20
    assert fq.max_revenue_drawdown_10y.value == pytest.approx(0.20, rel=1e-9)

    # Net Debt / EBITDA: net_debt=40, ebitda=60 => 40/60
    assert fq.net_debt_to_ebitda.value == pytest.approx(40.0 / 60.0, rel=1e-9)

    # Interest Coverage: opinc=50, interest_expense=2.5 => 20.0
    assert fq.interest_coverage.value == pytest.approx(20.0, rel=1e-9)

    # 5y Share Count Change: FY2019 (98.0) -> FY2024 (88.2) => (88.2 - 98.0) / 98.0 = -0.10
    assert fq.share_count_change_5y.value == pytest.approx(-0.10, rel=1e-9)

    # Gross margin TTM & Operating margin TTM (from FY2024)
    assert fq.gross_margin_ttm.value == pytest.approx(126.0 / 200.0, rel=1e-9)
    assert fq.operating_margin_ttm.value == pytest.approx(50.0 / 200.0, rel=1e-9)


# ---------------------------------------------------------------------------
# 4. Reverse DCF Exact Round-Trip & Edge Cases
# ---------------------------------------------------------------------------


def test_reverse_dcf_round_trip_and_invalid_inputs() -> None:
    fcf = 50_000_000.0
    true_g = 0.12
    wacc = 0.10
    terminal_g = 0.025
    horizon = 10

    # Compute exact EV from true_g = 0.12
    pv_flows = sum(fcf * ((1 + true_g) ** t) / ((1 + wacc) ** t) for t in range(1, horizon + 1))
    fcf_n = fcf * ((1 + true_g) ** horizon)
    pv_tv = (fcf_n * (1 + terminal_g) / (wacc - terminal_g)) / ((1 + wacc) ** horizon)
    exact_ev = pv_flows + pv_tv

    recovered = solve_reverse_dcf_implied_growth(
        fcf=fcf,
        enterprise_value=exact_ev,
        wacc=wacc,
        terminal_growth=terminal_g,
        horizon_years=horizon,
    )
    assert recovered is not None
    assert abs(recovered - true_g) < 1e-4
    assert math.isclose(recovered, true_g, abs_tol=1e-6)

    # Negative / zero FCF, non-positive EV, or wacc <= terminal_growth => None
    assert solve_reverse_dcf_implied_growth(fcf=-10.0, enterprise_value=1000.0) is None
    assert solve_reverse_dcf_implied_growth(fcf=0.0, enterprise_value=1000.0) is None
    assert solve_reverse_dcf_implied_growth(fcf=10.0, enterprise_value=0.0) is None
    assert solve_reverse_dcf_implied_growth(fcf=10.0, enterprise_value=1000.0, wacc=0.025, terminal_growth=0.025) is None

    # End-to-end valuation inside build_fact_pack
    submissions = _build_synthetic_submissions()
    facts = _build_synthetic_company_facts()
    fp_val = build_fact_pack(
        ticker="ACME",
        cik="0000123456",
        submissions=submissions,
        company_facts=facts,
        as_of="2025-03-01",
        share_price=15.0,
        wacc=0.10,
        terminal_growth=0.025,
    )
    assert fp_val.valuation.market_cap.value == pytest.approx(15.0 * 88.2, rel=1e-9)
    assert fp_val.valuation.enterprise_value.value == pytest.approx(15.0 * 88.2 + 40.0, rel=1e-9)
    assert fp_val.valuation.reverse_dcf_implied_growth.value is not None
    assert fp_val.supported_claim_metrics["reverse_dcf_implied_growth"] == fp_val.valuation.reverse_dcf_implied_growth.value


# ---------------------------------------------------------------------------
# 5. Falsifiable Claims Verification
# ---------------------------------------------------------------------------


def test_verify_claims_all_statuses() -> None:
    submissions = _build_synthetic_submissions()
    facts = _build_synthetic_company_facts()
    fp = build_fact_pack(
        ticker="ACME",
        cik="0000123456",
        submissions=submissions,
        company_facts=facts,
        as_of="2025-03-01",
    )

    # Mix of pass, breach_review, breach_invalidate, and data_unavailable
    claims = [
        FalsifiableClaim(
            id="fc_pass",
            claim="Interest coverage stays >= 10x",
            metric="interest_coverage",
            operator=">=",
            threshold=10.0,
            on_breach="invalidate",
        ),
        FalsifiableClaim(
            id="fc_review",
            claim="10y max revenue drawdown <= 15%",
            metric="max_revenue_drawdown_10y",
            operator="<=",
            threshold=0.15,
            on_breach="review",
        ),
        FalsifiableClaim(
            id="fc_invalidate",
            claim="ROIC 5y average >= 30%",
            metric="roic_5y_avg",
            operator=">=",
            threshold=0.30,
            on_breach="invalidate",
        ),
        FalsifiableClaim(
            id="fc_unavail_none",
            claim="EV/EBIT <= 20x (no share price provided)",
            metric="ev_ebit",
            operator="<=",
            threshold=20.0,
            on_breach="review",
        ),
        FalsifiableClaim(
            id="fc_unavail_unknown",
            claim="Unknown metric",
            metric="nonexistent_metric",
            operator=">",
            threshold=0.0,
            on_breach="review",
        ),
    ]

    report = verify_claims(fp, claims)
    assert report.overall_status == "invalidated"
    assert report.passed_count == 1
    assert report.breached_review_count == 1
    assert report.breached_invalidate_count == 1
    assert report.unavailable_count == 2

    by_id = {r.id: r for r in report.results}
    assert by_id["fc_pass"].status == "pass"
    assert by_id["fc_pass"].provenance is not None
    assert by_id["fc_review"].status == "breach_review"
    assert by_id["fc_invalidate"].status == "breach_invalidate"
    assert by_id["fc_unavail_none"].status == "data_unavailable"
    assert by_id["fc_unavail_unknown"].status == "data_unavailable"

    # Test overall_status precedence: review_required, incomplete_data, active
    rep_review = verify_claims(fp, [claims[0], claims[1]])
    assert rep_review.overall_status == "review_required"

    rep_incomplete = verify_claims(fp, [claims[0], claims[3]])
    assert rep_incomplete.overall_status == "incomplete_data"

    rep_active = verify_claims(
        fp,
        [
            claims[0],
            FalsifiableClaim(
                id="fc_eq",
                metric="interest_coverage",
                operator="==",
                threshold=20.0,
                on_breach="invalidate",
            ),
        ],
    )
    assert rep_active.overall_status == "active"


# ---------------------------------------------------------------------------
# 6. Filing HTML Section Extractor (TOC Skipping)
# ---------------------------------------------------------------------------


def test_extract_filing_section_skips_table_of_contents() -> None:
    sample_10k_html = """
    <html>
      <head>
        <title>ACME 10-K</title>
        <style>.hidden { display: none; }</style>
        <script>console.log("ignore me");</script>
      </head>
      <body>
        <ix:header><ix:hidden>Hidden XBRL metadata should vanish</ix:hidden></ix:header>
        <h1>TABLE OF CONTENTS</h1>
        <table>
          <tr><td>Item 1. Business</td><td>1</td></tr>
          <tr><td>Item 1A. Risk Factors</td><td>12</td></tr>
          <tr><td>Item 1B. Unresolved Staff Comments</td><td>28</td></tr>
          <tr><td>Item 7. Management's Discussion and Analysis</td><td>30</td></tr>
        </table>

        <h2>Item 1. Business</h2>
        <p>Acme builds deterministic financial software for institutional researchers.</p>

        <h2>Item 1A. Risk Factors</h2>
        <p>Investing in our securities involves substantial risks. Below are the material risks
        that could adversely affect our business, financial condition, and operating results.</p>
        <p>Customer Concentration Risk: A significant portion of our annual recurring revenue
        depends on enterprise contracts with global asset managers and financial institutions.
        Loss of major enterprise accounts could materially reduce revenue and free cash flow.</p>
        <p>Regulatory and Cybersecurity Risk: Failures in data security or changes in SEC
        reporting standards could increase compliance costs and harm our reputation.</p>

        <h2>Item 1B. Unresolved Staff Comments</h2>
        <p>None.</p>
      </body>
    </html>
    """

    title, text, truncated, refs = extract_filing_section_from_html(
        sample_10k_html, form="10-K", section="1A", max_chars=25000
    )

    assert "1A" in title.upper()
    assert truncated is False
    assert "Customer Concentration Risk" in text
    assert "Regulatory and Cybersecurity Risk" in text
    assert "Hidden XBRL metadata" not in text
    assert "console.log" not in text
    # Must NOT have stopped at TOC or leaked Item 1B content
    assert "Unresolved Staff Comments" not in text
    assert len(refs) >= 2
    assert refs[0]["paragraph_index"] == 0
    assert refs[0]["char_start"] == 0

    # Verify truncation behavior
    _, short_text, is_truncated, _ = extract_filing_section_from_html(
        sample_10k_html, form="10-K", section="1A", max_chars=80
    )
    assert is_truncated is True
    assert len(short_text) <= 80


async def test_sec_client_retry_and_ttl_cache() -> None:
    calls = {"tickers": 0, "submissions": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("company_tickers.json"):
            calls["tickers"] += 1
            if calls["tickers"] == 1:
                return httpx.Response(429, headers={"Retry-After": "0.1"})
            return httpx.Response(
                200,
                json={"0": {"cik_str": 123456, "ticker": "ACME", "title": "Acme Compounders Inc."}},
            )
        if "submissions/CIK0000123456.json" in str(request.url):
            calls["submissions"] += 1
            return httpx.Response(200, json=_build_synthetic_submissions())
        return httpx.Response(404)

    client = SecEdgarClient(max_rps=100.0, cache_ttl_seconds=300)
    client._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        cik, _ = await client.resolve_cik("ACME")
        assert cik == "0000123456"
        assert calls["tickers"] == 2  # 1st attempt 429 -> retried and succeeded

        # Second call hits TTL cache (no new HTTP call)
        cik2, _ = await client.resolve_cik("ACME")
        assert cik2 == "0000123456"
        assert calls["tickers"] == 2

        sub1 = await client.get_submissions(cik)
        sub2 = await client.get_submissions(cik)
        assert sub1 == sub2
        assert calls["submissions"] == 1
    finally:
        await client.aclose()


# ---------------------------------------------------------------------------
# 7. Quarterly Series & Service Facade Integration (Offline Mock)
# ---------------------------------------------------------------------------


async def test_service_compare_and_quarterly_series() -> None:
    submissions = _build_synthetic_submissions()
    facts = _build_synthetic_company_facts()
    # Add 4 standalone quarters for FY2024
    q_specs = [
        ("2024-01-01", "2024-03-31", "2024-05-01", "Q1", 45.0, 28.0, 11.0, 14.0, 2.0),
        ("2024-04-01", "2024-06-30", "2024-08-01", "Q2", 48.0, 30.0, 12.0, 15.0, 2.5),
        ("2024-07-01", "2024-09-30", "2024-11-01", "Q3", 52.0, 33.0, 13.0, 16.0, 2.5),
        ("2024-10-01", "2024-12-31", "2025-02-15", "Q4", 55.0, 35.0, 14.0, 15.0, 3.0),
    ]
    us_gaap = facts["facts"]["us-gaap"]
    for start, end, filed, fp_code, rev, gp, opinc, ocf, capex in q_specs:
        form = "10-K" if fp_code == "Q4" else "10-Q"
        us_gaap["RevenueFromContractWithCustomerExcludingAssessedTax"]["units"]["USD"].append(
            _make_flow_fact(rev, start, end, filed, form, 2024, fp_code)
        )
        us_gaap["GrossProfit"]["units"]["USD"].append(
            _make_flow_fact(gp, start, end, filed, form, 2024, fp_code)
        )
        us_gaap["OperatingIncomeLoss"]["units"]["USD"].append(
            _make_flow_fact(opinc, start, end, filed, form, 2024, fp_code)
        )
        us_gaap["NetCashProvidedByUsedInOperatingActivities"]["units"]["USD"].append(
            _make_flow_fact(ocf, start, end, filed, form, 2024, fp_code)
        )
        us_gaap["PaymentsToAcquirePropertyPlantAndEquipment"]["units"]["USD"].append(
            _make_flow_fact(capex, start, end, filed, form, 2024, fp_code)
        )

    q_series = parse_quarterly_series(facts, as_of="2025-03-01", max_quarters=12)
    assert len(q_series) == 4
    assert [q.period_end for q in q_series] == [
        "2024-03-31",
        "2024-06-30",
        "2024-09-30",
        "2024-12-31",
    ]
    assert sum(q.revenue or 0.0 for q in q_series) == pytest.approx(200.0)
    assert sum(q.free_cash_flow or 0.0 for q in q_series) == pytest.approx(50.0)

    # Test FactPackService with mocked SecEdgarClient
    tickers_payload = {
        "0": {"cik_str": 123456, "ticker": "ACME", "title": "Acme Compounders Inc."},
    }

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("company_tickers.json"):
            return httpx.Response(200, json=tickers_payload)
        if "submissions/CIK0000123456.json" in url:
            return httpx.Response(200, json=submissions)
        if "companyfacts/CIK0000123456.json" in url:
            return httpx.Response(200, json=facts)
        return httpx.Response(404)

    client = SecEdgarClient(max_rps=100.0)
    client._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    service = FactPackService(sec_client=client)
    try:
        comp = await service.compare_companies(["ACME"], as_of="2025-03-01")
        assert comp["tickers"] == ["ACME"]
        assert len(comp["companies"]) == 1
        assert comp["comparison_matrix"]["revenue_ttm"]["ACME"] == pytest.approx(200.0)

        with pytest.raises(ValueError):
            await service.compare_companies([])
        with pytest.raises(ValueError):
            await service.compare_companies(["A", "B", "C", "D", "E", "F"])
    finally:
        await client.aclose()


def test_quarterly_diluted_shares_never_ytd_subtracted_on_buybacks() -> None:
    """Regression test: weighted-average diluted shares must NEVER be YTD-subtracted (FY - 9M < 0 on buybacks)."""
    facts = {
        "cik": 320193,
        "entityName": "Buyback Corp",
        "facts": {
            "us-gaap": {
                "Revenues": {
                    "units": {
                        "USD": [
                            {"start": "2025-10-01", "end": "2026-06-30", "val": 300.0, "filed": "2026-07-31", "form": "10-Q", "fy": 2026, "fp": "Q3", "accn": "0001"},
                            {"start": "2025-10-01", "end": "2026-09-30", "val": 400.0, "filed": "2026-11-03", "form": "10-K", "fy": 2026, "fp": "FY", "accn": "0002"},
                        ]
                    }
                },
                "WeightedAverageNumberOfDilutedSharesOutstanding": {
                    "units": {
                        "shares": [
                            {"start": "2025-10-01", "end": "2026-06-30", "val": 15_030_000_000.0, "filed": "2026-07-31", "form": "10-Q", "fy": 2026, "fp": "Q3", "accn": "0001"},
                            {"start": "2025-10-01", "end": "2026-09-30", "val": 15_000_000_000.0, "filed": "2026-11-03", "form": "10-K", "fy": 2026, "fp": "FY", "accn": "0002"},
                        ]
                    }
                },
            },
            "dei": {
                "EntityCommonStockSharesOutstanding": {
                    "units": {
                        "shares": [
                            {"end": "2026-10-15", "val": 14_900_000_000.0, "filed": "2026-11-03", "form": "10-K", "fy": 2026, "fp": "FY", "accn": "0002"},
                        ]
                    }
                }
            },
        },
    }
    q_series = parse_quarterly_series(facts, as_of="2026-12-22")
    assert len(q_series) == 1
    q4 = q_series[0]
    assert q4.period_end == "2026-09-30"
    assert q4.diluted_shares is not None
    assert q4.diluted_shares > 0
    assert q4.diluted_shares == pytest.approx(14_900_000_000.0)
