"""Deterministic financial quality metrics, reverse-DCF solver, Fact Pack builder, and claim verifier."""

from __future__ import annotations

import hashlib
import json
import math
import statistics
from datetime import date, datetime, timezone
from typing import Any

from src.models import (
    AnnualFinancialPoint,
    ClaimVerificationReport,
    ClaimVerificationResult,
    DISCLAIMER_TEXT,
    FactPack,
    FactPackMeta,
    FalsifiableClaim,
    FinancialQualitySummary,
    MetricValue,
    Provenance,
    QuarterlyFinancialPoint,
    ValuationSummary,
)
from src.xbrl_parser import (
    extract_filings_from_submissions,
    parse_annual_series,
    parse_quarterly_series,
    validate_as_of,
)

PIPELINE_VERSION = "0.1.0"
FLOAT_EQ_TOLERANCE = 1e-9


def compute_fact_pack_id(payload: dict[str, Any]) -> str:
    """Compute a deterministic content-addressed identifier from canonical sorted JSON."""
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return f"fp_{digest[:12]}"


def _evaluate_dcf_ev(
    fcf: float,
    growth: float,
    wacc: float,
    terminal_growth: float,
    horizon_years: int,
) -> float:
    pv_flows = 0.0
    one_plus_g = 1.0 + growth
    one_plus_wacc = 1.0 + wacc
    for t in range(1, horizon_years + 1):
        pv_flows += (fcf * (one_plus_g**t)) / (one_plus_wacc**t)
    fcf_n = fcf * (one_plus_g**horizon_years)
    terminal_value = (fcf_n * (1.0 + terminal_growth)) / (wacc - terminal_growth)
    pv_terminal = terminal_value / (one_plus_wacc**horizon_years)
    return pv_flows + pv_terminal


def solve_reverse_dcf_implied_growth(
    fcf: float,
    enterprise_value: float,
    wacc: float = 0.10,
    terminal_growth: float = 0.025,
    horizon_years: int = 10,
) -> float | None:
    """Solve deterministically via bisection for constant annual FCF growth rate g in [-0.50, 1.00].

    Solves:
      sum_{t=1..N} FCF*(1+g)^t / (1+wacc)^t
      + (FCF*(1+g)^N * (1+terminal_growth) / (wacc - terminal_growth)) / (1+wacc)^N
      == enterprise_value
    """
    if fcf <= 0 or enterprise_value <= 0 or wacc <= terminal_growth or horizon_years <= 0:
        return None

    lo = -0.50
    hi = 1.00
    ev_lo = _evaluate_dcf_ev(fcf, lo, wacc, terminal_growth, horizon_years)
    ev_hi = _evaluate_dcf_ev(fcf, hi, wacc, terminal_growth, horizon_years)

    if enterprise_value < ev_lo - 1e-6 or enterprise_value > ev_hi + 1e-6:
        return None
    if abs(enterprise_value - ev_lo) <= 1e-6:
        return lo
    if abs(enterprise_value - ev_hi) <= 1e-6:
        return hi

    for _ in range(100):
        mid = (lo + hi) / 2.0
        ev_mid = _evaluate_dcf_ev(fcf, mid, wacc, terminal_growth, horizon_years)
        if abs(ev_mid - enterprise_value) <= 1e-9 or (hi - lo) <= 1e-12:
            return mid
        if ev_mid < enterprise_value:
            lo = mid
        else:
            hi = mid

    return (lo + hi) / 2.0


def _quarters_are_contiguous_year(quarters: list[QuarterlyFinancialPoint]) -> bool:
    """Verify 4 chronologically ordered quarters represent a ~1-year trailing window."""
    if len(quarters) != 4:
        return False
    try:
        dates = [date.fromisoformat(q.period_end) for q in quarters]
    except ValueError:
        return False
    total_span = (dates[-1] - dates[0]).days
    if not (240 <= total_span <= 310):
        return False
    for i in range(1, 4):
        step = (dates[i] - dates[i - 1]).days
        if not (65 <= step <= 115):
            return False
    return True


def _compute_ttm_flow(
    field_name: str,
    quarterly_series: list[QuarterlyFinancialPoint],
    annual_series: list[AnnualFinancialPoint],
) -> tuple[float | None, Provenance]:
    """Compute trailing-12-month flow metric from last 4 quarters or latest annual 10-K fallback."""
    latest_annual = annual_series[-1] if annual_series else None

    if len(quarterly_series) >= 4:
        last4 = quarterly_series[-4:]
        vals = [getattr(q, field_name) for q in last4]
        latest_q = last4[-1]
        q_is_current = latest_annual is None or latest_q.period_end >= latest_annual.period_end
        if q_is_current and all(v is not None for v in vals) and _quarters_are_contiguous_year(last4):
            total = float(sum(vals))  # type: ignore[arg-type]
            return (
                total,
                Provenance(
                    source="derived_factpack",
                    form=latest_q.form,
                    filed=latest_q.filed,
                    period_end=latest_q.period_end,
                    accession_no=latest_q.accession_no,
                    formula=f"sum(last 4 quarters {field_name})",
                    inputs=[f"{q.period_end}:{field_name}" for q in last4],
                ),
            )

    if latest_annual is not None:
        val = getattr(latest_annual, field_name)
        if val is not None:
            tag = latest_annual.tags_used.get(field_name)
            return (
                float(val),
                Provenance(
                    source="sec_edgar_xbrl" if tag else "derived_factpack",
                    tag=tag,
                    form="10-K",
                    filed=latest_annual.filed,
                    period_end=latest_annual.period_end,
                    accession_no=latest_annual.accession_no,
                    formula=f"latest annual {field_name} (FY{latest_annual.fiscal_year})",
                    inputs=[tag] if tag else [f"FY{latest_annual.fiscal_year}:{field_name}"],
                ),
            )

    return (
        None,
        Provenance(
            source="derived_factpack",
            formula=f"TTM {field_name} unavailable",
            inputs=[],
        ),
    )


def _latest_balance_value(
    field_name: str,
    quarterly_series: list[QuarterlyFinancialPoint],
    annual_series: list[AnnualFinancialPoint],
) -> tuple[float | None, Provenance]:
    """Get the most recent point-in-time balance sheet or share count value."""
    latest_q = next(
        (q for q in reversed(quarterly_series) if getattr(q, field_name, None) is not None),
        None,
    )
    latest_a = next(
        (a for a in reversed(annual_series) if getattr(a, field_name, None) is not None),
        None,
    )

    if latest_q is not None and (latest_a is None or latest_q.period_end >= latest_a.period_end):
        return (
            float(getattr(latest_q, field_name)),
            Provenance(
                source="sec_edgar_xbrl",
                form=latest_q.form,
                filed=latest_q.filed,
                period_end=latest_q.period_end,
                accession_no=latest_q.accession_no,
                formula=f"latest reported {field_name}",
                inputs=[f"{latest_q.period_end}:{field_name}"],
            ),
        )

    if latest_a is not None:
        tag = latest_a.tags_used.get(field_name)
        return (
            float(getattr(latest_a, field_name)),
            Provenance(
                source="sec_edgar_xbrl" if tag else "derived_factpack",
                tag=tag,
                form="10-K",
                filed=latest_a.filed,
                period_end=latest_a.period_end,
                accession_no=latest_a.accession_no,
                formula=f"latest annual {field_name} (FY{latest_a.fiscal_year})",
                inputs=[tag] if tag else [f"FY{latest_a.fiscal_year}:{field_name}"],
            ),
        )

    return (
        None,
        Provenance(
            source="derived_factpack",
            formula=f"latest {field_name} unavailable",
            inputs=[],
        ),
    )


def _latest_net_debt(
    quarterly_series: list[QuarterlyFinancialPoint],
    annual_series: list[AnnualFinancialPoint],
) -> tuple[float | None, Provenance]:
    latest_q = next(
        (
            q
            for q in reversed(quarterly_series)
            if q.total_debt is not None and q.cash_and_equivalents is not None
        ),
        None,
    )
    latest_a = next(
        (a for a in reversed(annual_series) if a.net_debt is not None),
        None,
    )

    if latest_q is not None and (latest_a is None or latest_q.period_end >= latest_a.period_end):
        val = latest_q.total_debt - latest_q.cash_and_equivalents  # type: ignore[operator]
        return (
            float(val),
            Provenance(
                source="derived_factpack",
                form=latest_q.form,
                filed=latest_q.filed,
                period_end=latest_q.period_end,
                accession_no=latest_q.accession_no,
                formula="total_debt - cash_and_equivalents (latest quarter)",
                inputs=[f"{latest_q.period_end}:total_debt", f"{latest_q.period_end}:cash_and_equivalents"],
            ),
        )

    if latest_a is not None and latest_a.net_debt is not None:
        return (
            float(latest_a.net_debt),
            Provenance(
                source="derived_factpack",
                form="10-K",
                filed=latest_a.filed,
                period_end=latest_a.period_end,
                accession_no=latest_a.accession_no,
                formula=f"total_debt - cash_and_equivalents (FY{latest_a.fiscal_year})",
                inputs=[
                    latest_a.tags_used.get("total_debt", "total_debt"),
                    latest_a.tags_used.get("cash_and_equivalents", "cash_and_equivalents"),
                ],
            ),
        )

    return (
        None,
        Provenance(
            source="derived_factpack",
            formula="net_debt unavailable (missing debt or cash)",
            inputs=[],
        ),
    )


def build_fact_pack(
    ticker: str,
    cik: str,
    submissions: dict[str, Any],
    company_facts: dict[str, Any],
    as_of: str | None = None,
    share_price: float | None = None,
    wacc: float = 0.10,
    terminal_growth: float = 0.025,
) -> FactPack:
    """Build a complete deterministic Track D Company Fact Pack with provenance and content-addressed ID."""
    as_of = validate_as_of(as_of)
    ticker_norm = ticker.strip().upper()
    cik_padded = str(cik).strip().zfill(10)
    effective_as_of = as_of or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    generated_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")

    recent_filings = extract_filings_from_submissions(
        submissions, cik=cik_padded, forms=None, limit=20, as_of=as_of
    )
    annual_series = parse_annual_series(company_facts, as_of=as_of, max_years=10)
    quarterly_series = parse_quarterly_series(company_facts, as_of=as_of, max_quarters=12)

    latest_10k_list = extract_filings_from_submissions(
        submissions, cik=cik_padded, forms=["10-K", "10-K/A"], limit=1, as_of=as_of
    )
    latest_10q_list = extract_filings_from_submissions(
        submissions, cik=cik_padded, forms=["10-Q", "10-Q/A"], limit=1, as_of=as_of
    )
    latest_10k_filed = latest_10k_list[0].filing_date if latest_10k_list else None
    latest_10q_filed = latest_10q_list[0].filing_date if latest_10q_list else None

    warnings: list[str] = []
    if not annual_series:
        warnings.append("No annual 10-K XBRL series available on or before as_of date.")
    if not quarterly_series:
        warnings.append("No quarterly XBRL series available on or before as_of date.")

    last5_annual = annual_series[-5:]
    latest_annual = annual_series[-1] if annual_series else None

    # --- 1. ROIC 5y avg & min ---
    roic_points = [p for p in last5_annual if p.roic is not None]
    if roic_points:
        roic_vals = [float(p.roic) for p in roic_points]  # type: ignore[arg-type]
        roic_5y_avg = MetricValue(
            value=sum(roic_vals) / len(roic_vals),
            unit="ratio",
            provenance=Provenance(
                source="derived_factpack",
                form="10-K",
                filed=roic_points[-1].filed,
                period_end=roic_points[-1].period_end,
                accession_no=roic_points[-1].accession_no,
                formula=f"mean(roic over last {len(roic_points)} fiscal years)",
                inputs=[f"FY{p.fiscal_year}:roic" for p in roic_points],
            ),
        )
        min_roic_pt = min(roic_points, key=lambda p: float(p.roic))  # type: ignore[arg-type]
        roic_5y_min = MetricValue(
            value=float(min_roic_pt.roic),  # type: ignore[arg-type]
            unit="ratio",
            provenance=Provenance(
                source="derived_factpack",
                form="10-K",
                filed=min_roic_pt.filed,
                period_end=min_roic_pt.period_end,
                accession_no=min_roic_pt.accession_no,
                formula=f"min(roic over last {len(roic_points)} fiscal years)",
                inputs=[f"FY{p.fiscal_year}:roic" for p in roic_points],
            ),
        )
    else:
        roic_5y_avg = MetricValue(
            value=None,
            unit="ratio",
            provenance=Provenance(source="derived_factpack", formula="roic_5y_avg unavailable"),
        )
        roic_5y_min = MetricValue(
            value=None,
            unit="ratio",
            provenance=Provenance(source="derived_factpack", formula="roic_5y_min unavailable"),
        )

    # --- 2. FCF margin 5y avg & stdev ---
    fcf_margin_points = [p for p in last5_annual if p.fcf_margin is not None]
    if fcf_margin_points:
        fcf_m_vals = [float(p.fcf_margin) for p in fcf_margin_points]  # type: ignore[arg-type]
        fcf_margin_5y_avg = MetricValue(
            value=sum(fcf_m_vals) / len(fcf_m_vals),
            unit="ratio",
            provenance=Provenance(
                source="derived_factpack",
                form="10-K",
                filed=fcf_margin_points[-1].filed,
                period_end=fcf_margin_points[-1].period_end,
                accession_no=fcf_margin_points[-1].accession_no,
                formula=f"mean(fcf_margin over last {len(fcf_margin_points)} fiscal years)",
                inputs=[f"FY{p.fiscal_year}:fcf_margin" for p in fcf_margin_points],
            ),
        )
        stdev_val = statistics.stdev(fcf_m_vals) if len(fcf_m_vals) >= 2 else None
        fcf_margin_stdev = MetricValue(
            value=stdev_val,
            unit="ratio",
            provenance=Provenance(
                source="derived_factpack",
                form="10-K",
                filed=fcf_margin_points[-1].filed,
                period_end=fcf_margin_points[-1].period_end,
                accession_no=fcf_margin_points[-1].accession_no,
                formula=f"sample stdev(fcf_margin over last {len(fcf_margin_points)} fiscal years)",
                inputs=[f"FY{p.fiscal_year}:fcf_margin" for p in fcf_margin_points],
            ),
        )
    else:
        fcf_margin_5y_avg = MetricValue(
            value=None,
            unit="ratio",
            provenance=Provenance(source="derived_factpack", formula="fcf_margin_5y_avg unavailable"),
        )
        fcf_margin_stdev = MetricValue(
            value=None,
            unit="ratio",
            provenance=Provenance(source="derived_factpack", formula="fcf_margin_stdev unavailable"),
        )

    # --- 3. TTM Revenue, Gross Profit, Operating Income, FCF, EBITDA ---
    rev_ttm_val, rev_ttm_prov = _compute_ttm_flow("revenue", quarterly_series, annual_series)
    gp_ttm_val, gp_ttm_prov = _compute_ttm_flow("gross_profit", quarterly_series, annual_series)
    opinc_ttm_val, opinc_ttm_prov = _compute_ttm_flow(
        "operating_income", quarterly_series, annual_series
    )
    fcf_ttm_val, fcf_ttm_prov = _compute_ttm_flow("free_cash_flow", quarterly_series, annual_series)

    # EBITDA TTM: use latest annual EBITDA (DA is frequently omitted from 10-Q cash flow detail)
    if latest_annual is not None and latest_annual.ebitda is not None:
        ebitda_ttm_val: float | None = float(latest_annual.ebitda)
        ebitda_ttm_prov = Provenance(
            source="derived_factpack",
            form="10-K",
            filed=latest_annual.filed,
            period_end=latest_annual.period_end,
            accession_no=latest_annual.accession_no,
            formula=f"operating_income + abs(depreciation_amortization) (FY{latest_annual.fiscal_year})",
            inputs=[
                latest_annual.tags_used.get("operating_income", "operating_income"),
                latest_annual.tags_used.get(
                    "depreciation_amortization", "depreciation_amortization"
                ),
            ],
        )
    else:
        ebitda_ttm_val = None
        ebitda_ttm_prov = Provenance(
            source="derived_factpack",
            formula="ebitda_ttm unavailable",
            inputs=[],
        )

    revenue_ttm = MetricValue(value=rev_ttm_val, unit="USD", provenance=rev_ttm_prov)
    fcf_ttm = MetricValue(value=fcf_ttm_val, unit="USD", provenance=fcf_ttm_prov)
    ebitda_ttm = MetricValue(value=ebitda_ttm_val, unit="USD", provenance=ebitda_ttm_prov)

    # --- 4. Gross Margin TTM, Gross Margin 5y Avg, Operating Margin TTM ---
    gm_ttm_val = (
        gp_ttm_val / rev_ttm_val
        if gp_ttm_val is not None and rev_ttm_val is not None and rev_ttm_val > 0
        else None
    )
    gross_margin_ttm = MetricValue(
        value=gm_ttm_val,
        unit="ratio",
        provenance=Provenance(
            source="derived_factpack",
            form=rev_ttm_prov.form,
            filed=rev_ttm_prov.filed,
            period_end=rev_ttm_prov.period_end,
            accession_no=rev_ttm_prov.accession_no,
            formula="gross_profit_ttm / revenue_ttm",
            inputs=gp_ttm_prov.inputs + rev_ttm_prov.inputs,
        ),
    )

    gm_points = [p for p in last5_annual if p.gross_margin is not None]
    if gm_points:
        gm_vals = [float(p.gross_margin) for p in gm_points]  # type: ignore[arg-type]
        gross_margin_5y_avg = MetricValue(
            value=sum(gm_vals) / len(gm_vals),
            unit="ratio",
            provenance=Provenance(
                source="derived_factpack",
                form="10-K",
                filed=gm_points[-1].filed,
                period_end=gm_points[-1].period_end,
                accession_no=gm_points[-1].accession_no,
                formula=f"mean(gross_margin over last {len(gm_points)} fiscal years)",
                inputs=[f"FY{p.fiscal_year}:gross_margin" for p in gm_points],
            ),
        )
    else:
        gross_margin_5y_avg = MetricValue(
            value=None,
            unit="ratio",
            provenance=Provenance(source="derived_factpack", formula="gross_margin_5y_avg unavailable"),
        )

    opm_ttm_val = (
        opinc_ttm_val / rev_ttm_val
        if opinc_ttm_val is not None and rev_ttm_val is not None and rev_ttm_val > 0
        else None
    )
    operating_margin_ttm = MetricValue(
        value=opm_ttm_val,
        unit="ratio",
        provenance=Provenance(
            source="derived_factpack",
            form=rev_ttm_prov.form,
            filed=rev_ttm_prov.filed,
            period_end=rev_ttm_prov.period_end,
            accession_no=rev_ttm_prov.accession_no,
            formula="operating_income_ttm / revenue_ttm",
            inputs=opinc_ttm_prov.inputs + rev_ttm_prov.inputs,
        ),
    )

    # --- 5. Revenue CAGR 5y ---
    pos_rev_annual = [p for p in annual_series if p.revenue is not None and p.revenue > 0]
    if len(pos_rev_annual) >= 2:
        p_end = pos_rev_annual[-1]
        p_start = pos_rev_annual[-6] if len(pos_rev_annual) >= 6 else pos_rev_annual[0]
        n_years = p_end.fiscal_year - p_start.fiscal_year
        cagr_val = (
            (float(p_end.revenue) / float(p_start.revenue)) ** (1.0 / n_years) - 1.0  # type: ignore[arg-type]
            if n_years > 0
            else None
        )
        revenue_cagr_5y = MetricValue(
            value=cagr_val,
            unit="ratio",
            provenance=Provenance(
                source="derived_factpack",
                form="10-K",
                filed=p_end.filed,
                period_end=p_end.period_end,
                accession_no=p_end.accession_no,
                formula=f"(revenue_FY{p_end.fiscal_year} / revenue_FY{p_start.fiscal_year})^(1/{n_years}) - 1",
                inputs=[f"FY{p_start.fiscal_year}:revenue", f"FY{p_end.fiscal_year}:revenue"],
            ),
        )
    else:
        revenue_cagr_5y = MetricValue(
            value=None,
            unit="ratio",
            provenance=Provenance(source="derived_factpack", formula="revenue_cagr_5y unavailable"),
        )

    # --- 6. Revenue YoY TTM ---
    rev_yoy_val: float | None = None
    rev_yoy_prov = Provenance(source="derived_factpack", formula="revenue_yoy_ttm unavailable")
    if len(quarterly_series) >= 8:
        curr4 = quarterly_series[-4:]
        prev4 = quarterly_series[-8:-4]
        if (
            all(q.revenue is not None for q in curr4)
            and all(q.revenue is not None for q in prev4)
            and _quarters_are_contiguous_year(curr4)
            and _quarters_are_contiguous_year(prev4)
        ):
            curr_sum = sum(float(q.revenue) for q in curr4)  # type: ignore[arg-type]
            prev_sum = sum(float(q.revenue) for q in prev4)  # type: ignore[arg-type]
            if prev_sum > 0:
                rev_yoy_val = (curr_sum / prev_sum) - 1.0
                rev_yoy_prov = Provenance(
                    source="derived_factpack",
                    form=curr4[-1].form,
                    filed=curr4[-1].filed,
                    period_end=curr4[-1].period_end,
                    accession_no=curr4[-1].accession_no,
                    formula="(sum(last 4Q revenue) / sum(prior 4Q revenue)) - 1",
                    inputs=[f"{q.period_end}:revenue" for q in prev4 + curr4],
                )
    if rev_yoy_val is None and len(pos_rev_annual) >= 2:
        p_curr = pos_rev_annual[-1]
        p_prev = pos_rev_annual[-2]
        rev_yoy_val = (float(p_curr.revenue) / float(p_prev.revenue)) - 1.0  # type: ignore[arg-type]
        rev_yoy_prov = Provenance(
            source="derived_factpack",
            form="10-K",
            filed=p_curr.filed,
            period_end=p_curr.period_end,
            accession_no=p_curr.accession_no,
            formula=f"(revenue_FY{p_curr.fiscal_year} / revenue_FY{p_prev.fiscal_year}) - 1",
            inputs=[f"FY{p_prev.fiscal_year}:revenue", f"FY{p_curr.fiscal_year}:revenue"],
        )
    revenue_yoy_ttm = MetricValue(value=rev_yoy_val, unit="ratio", provenance=rev_yoy_prov)

    # --- 7. Max Revenue Drawdown 10y (non-negative peak-to-trough ratio) ---
    rev_10y = [p for p in annual_series[-10:] if p.revenue is not None and p.revenue > 0]
    if rev_10y:
        peak = float(rev_10y[0].revenue)  # type: ignore[arg-type]
        max_dd = 0.0
        for pt in rev_10y:
            rev = float(pt.revenue)  # type: ignore[arg-type]
            if rev > peak:
                peak = rev
            dd = (peak - rev) / peak
            if dd > max_dd:
                max_dd = dd
        max_revenue_drawdown_10y = MetricValue(
            value=max_dd,
            unit="ratio",
            provenance=Provenance(
                source="derived_factpack",
                form="10-K",
                filed=rev_10y[-1].filed,
                period_end=rev_10y[-1].period_end,
                accession_no=rev_10y[-1].accession_no,
                formula="max((peak_revenue - revenue) / peak_revenue) over up to 10 fiscal years",
                inputs=[f"FY{p.fiscal_year}:revenue" for p in rev_10y],
            ),
        )
    else:
        max_revenue_drawdown_10y = MetricValue(
            value=None,
            unit="ratio",
            provenance=Provenance(
                source="derived_factpack", formula="max_revenue_drawdown_10y unavailable"
            ),
        )

    # --- 8. Net Debt / EBITDA ---
    net_debt_val, net_debt_prov = _latest_net_debt(quarterly_series, annual_series)
    if net_debt_val is not None and ebitda_ttm_val is not None and ebitda_ttm_val > 0:
        net_debt_to_ebitda = MetricValue(
            value=net_debt_val / ebitda_ttm_val,
            unit="multiple",
            provenance=Provenance(
                source="derived_factpack",
                form=net_debt_prov.form,
                filed=net_debt_prov.filed,
                period_end=net_debt_prov.period_end,
                accession_no=net_debt_prov.accession_no,
                formula="net_debt / ebitda_ttm",
                inputs=net_debt_prov.inputs + ebitda_ttm_prov.inputs,
            ),
        )
    else:
        net_debt_to_ebitda = MetricValue(
            value=None,
            unit="multiple",
            provenance=Provenance(
                source="derived_factpack",
                formula="net_debt_to_ebitda unavailable",
                inputs=[],
            ),
        )

    # --- 9. Interest Coverage ---
    if (
        latest_annual is not None
        and latest_annual.operating_income is not None
        and latest_annual.interest_expense is not None
        and abs(latest_annual.interest_expense) > 0
    ):
        interest_coverage = MetricValue(
            value=latest_annual.operating_income / abs(latest_annual.interest_expense),
            unit="multiple",
            provenance=Provenance(
                source="derived_factpack",
                form="10-K",
                filed=latest_annual.filed,
                period_end=latest_annual.period_end,
                accession_no=latest_annual.accession_no,
                formula=f"operating_income / abs(interest_expense) (FY{latest_annual.fiscal_year})",
                inputs=[
                    latest_annual.tags_used.get("operating_income", "operating_income"),
                    latest_annual.tags_used.get("interest_expense", "interest_expense"),
                ],
            ),
        )
    else:
        interest_coverage = MetricValue(
            value=None,
            unit="multiple",
            provenance=Provenance(
                source="derived_factpack", formula="interest_coverage unavailable"
            ),
        )

    # --- 10. Share Count Change 5y ---
    share_annual = [p for p in annual_series if p.diluted_shares is not None and p.diluted_shares > 0]
    if len(share_annual) >= 2:
        s_end = share_annual[-1]
        s_start = share_annual[-6] if len(share_annual) >= 6 else share_annual[0]
        share_change_val = (
            float(s_end.diluted_shares) - float(s_start.diluted_shares)  # type: ignore[arg-type]
        ) / float(s_start.diluted_shares)  # type: ignore[arg-type]
        share_count_change_5y = MetricValue(
            value=share_change_val,
            unit="ratio",
            provenance=Provenance(
                source="derived_factpack",
                form="10-K",
                filed=s_end.filed,
                period_end=s_end.period_end,
                accession_no=s_end.accession_no,
                formula=f"(diluted_shares_FY{s_end.fiscal_year} - diluted_shares_FY{s_start.fiscal_year}) / diluted_shares_FY{s_start.fiscal_year}",
                inputs=[
                    f"FY{s_start.fiscal_year}:diluted_shares",
                    f"FY{s_end.fiscal_year}:diluted_shares",
                ],
            ),
        )
    else:
        share_count_change_5y = MetricValue(
            value=None,
            unit="ratio",
            provenance=Provenance(
                source="derived_factpack", formula="share_count_change_5y unavailable"
            ),
        )

    financial_quality = FinancialQualitySummary(
        roic_5y_avg=roic_5y_avg,
        roic_5y_min=roic_5y_min,
        fcf_margin_5y_avg=fcf_margin_5y_avg,
        fcf_margin_stdev=fcf_margin_stdev,
        gross_margin_ttm=gross_margin_ttm,
        gross_margin_5y_avg=gross_margin_5y_avg,
        operating_margin_ttm=operating_margin_ttm,
        revenue_cagr_5y=revenue_cagr_5y,
        revenue_yoy_ttm=revenue_yoy_ttm,
        max_revenue_drawdown_10y=max_revenue_drawdown_10y,
        net_debt_to_ebitda=net_debt_to_ebitda,
        interest_coverage=interest_coverage,
        share_count_change_5y=share_count_change_5y,
        revenue_ttm=revenue_ttm,
        fcf_ttm=fcf_ttm,
        ebitda_ttm=ebitda_ttm,
    )

    # --- 11. Valuation Summary & Reverse DCF ---
    shares_val, shares_prov = _latest_balance_value(
        "diluted_shares", quarterly_series, annual_series
    )
    diluted_shares_latest = MetricValue(
        value=shares_val, unit="shares", provenance=shares_prov
    )
    assumptions = {
        "wacc": float(wacc),
        "terminal_growth": float(terminal_growth),
        "horizon_years": 10.0,
    }

    market_cap_val: float | None = None
    ev_val: float | None = None
    ev_ebit_val: float | None = None
    fcf_yield_val: float | None = None
    rev_dcf_val: float | None = None

    if (
        share_price is not None
        and math.isfinite(share_price)
        and share_price > 0
        and shares_val is not None
        and shares_val > 0
    ):
        market_cap_val = float(share_price) * shares_val
        if net_debt_val is not None:
            ev_val = market_cap_val + net_debt_val
            ev_formula = "market_cap + net_debt"
            ev_inputs = ["market_cap"] + net_debt_prov.inputs
        else:
            ev_val = market_cap_val
            ev_formula = "market_cap (net_debt unavailable; assumed 0)"
            ev_inputs = ["market_cap"]
            warnings.append("Enterprise value approximated as market_cap because net_debt was unavailable.")

        if opinc_ttm_val is not None and opinc_ttm_val > 0 and ev_val is not None:
            ev_ebit_val = ev_val / opinc_ttm_val
        if fcf_ttm_val is not None and market_cap_val > 0:
            fcf_yield_val = fcf_ttm_val / market_cap_val
        if fcf_ttm_val is not None and ev_val is not None:
            rev_dcf_val = solve_reverse_dcf_implied_growth(
                fcf=fcf_ttm_val,
                enterprise_value=ev_val,
                wacc=wacc,
                terminal_growth=terminal_growth,
                horizon_years=10,
            )

        market_cap = MetricValue(
            value=market_cap_val,
            unit="USD",
            provenance=Provenance(
                source="derived_factpack",
                form=shares_prov.form,
                filed=shares_prov.filed,
                period_end=shares_prov.period_end,
                accession_no=shares_prov.accession_no,
                formula="share_price_input * diluted_shares_latest",
                inputs=["share_price_input"] + shares_prov.inputs,
            ),
        )
        enterprise_value = MetricValue(
            value=ev_val,
            unit="USD",
            provenance=Provenance(
                source="derived_factpack",
                form=net_debt_prov.form or shares_prov.form,
                filed=net_debt_prov.filed or shares_prov.filed,
                period_end=net_debt_prov.period_end or shares_prov.period_end,
                accession_no=net_debt_prov.accession_no or shares_prov.accession_no,
                formula=ev_formula,
                inputs=ev_inputs,
            ),
        )
        ev_ebit = MetricValue(
            value=ev_ebit_val,
            unit="multiple",
            provenance=Provenance(
                source="derived_factpack",
                form=opinc_ttm_prov.form,
                filed=opinc_ttm_prov.filed,
                period_end=opinc_ttm_prov.period_end,
                accession_no=opinc_ttm_prov.accession_no,
                formula="enterprise_value / operating_income_ttm",
                inputs=["enterprise_value"] + opinc_ttm_prov.inputs,
            ),
        )
        fcf_yield = MetricValue(
            value=fcf_yield_val,
            unit="ratio",
            provenance=Provenance(
                source="derived_factpack",
                form=fcf_ttm_prov.form,
                filed=fcf_ttm_prov.filed,
                period_end=fcf_ttm_prov.period_end,
                accession_no=fcf_ttm_prov.accession_no,
                formula="fcf_ttm / market_cap",
                inputs=["fcf_ttm", "market_cap"],
            ),
        )
        reverse_dcf_implied_growth = MetricValue(
            value=rev_dcf_val,
            unit="ratio",
            provenance=Provenance(
                source="derived_factpack",
                form=fcf_ttm_prov.form,
                filed=fcf_ttm_prov.filed,
                period_end=fcf_ttm_prov.period_end,
                accession_no=fcf_ttm_prov.accession_no,
                formula=(
                    f"bisection(g in [-0.50, 1.00]: 10y DCF(fcf_ttm, wacc={wacc}, "
                    f"terminal_growth={terminal_growth}) == enterprise_value)"
                ),
                inputs=["fcf_ttm", "enterprise_value"],
            ),
        )
    else:
        reason = (
            "share_price not provided"
            if share_price is None
            else "invalid share_price or missing diluted_shares"
        )
        market_cap = MetricValue(
            value=None,
            unit="USD",
            provenance=Provenance(source="derived_factpack", formula=f"market_cap unavailable ({reason})"),
        )
        enterprise_value = MetricValue(
            value=None,
            unit="USD",
            provenance=Provenance(source="derived_factpack", formula=f"enterprise_value unavailable ({reason})"),
        )
        ev_ebit = MetricValue(
            value=None,
            unit="multiple",
            provenance=Provenance(source="derived_factpack", formula=f"ev_ebit unavailable ({reason})"),
        )
        fcf_yield = MetricValue(
            value=None,
            unit="ratio",
            provenance=Provenance(source="derived_factpack", formula=f"fcf_yield unavailable ({reason})"),
        )
        reverse_dcf_implied_growth = MetricValue(
            value=None,
            unit="ratio",
            provenance=Provenance(
                source="derived_factpack",
                formula=f"reverse_dcf_implied_growth unavailable ({reason})",
            ),
        )

    valuation = ValuationSummary(
        share_price_input=share_price,
        diluted_shares_latest=diluted_shares_latest,
        market_cap=market_cap,
        enterprise_value=enterprise_value,
        ev_ebit=ev_ebit,
        fcf_yield=fcf_yield,
        reverse_dcf_implied_growth=reverse_dcf_implied_growth,
        reverse_dcf_assumptions=assumptions,
    )

    supported_claim_metrics: dict[str, float | None] = {
        field_name: getattr(financial_quality, field_name).value
        for field_name in FinancialQualitySummary.model_fields
    }
    supported_claim_metrics.update(
        {
            "ev_ebit": valuation.ev_ebit.value,
            "fcf_yield": valuation.fcf_yield.value,
            "reverse_dcf_implied_growth": valuation.reverse_dcf_implied_growth.value,
            "market_cap": valuation.market_cap.value,
            "enterprise_value": valuation.enterprise_value.value,
        }
    )

    company_name = (
        str(submissions.get("name") or company_facts.get("entityName") or ticker_norm).strip()
    )
    sic = str(submissions["sic"]) if submissions.get("sic") is not None else None
    sic_description = (
        str(submissions["sicDescription"])
        if submissions.get("sicDescription") is not None
        else None
    )

    # Deterministic content-addressed ID excluding generated_at
    deterministic_payload = {
        "ticker": ticker_norm,
        "cik": cik_padded,
        "company_name": company_name,
        "as_of": effective_as_of,
        "pipeline_version": PIPELINE_VERSION,
        "latest_10k_filed": latest_10k_filed,
        "latest_10q_filed": latest_10q_filed,
        "financial_quality": financial_quality.model_dump(),
        "valuation": valuation.model_dump(),
        "supported_claim_metrics": supported_claim_metrics,
        "annual_series": [p.model_dump() for p in annual_series],
        "quarterly_series": [q.model_dump() for q in quarterly_series],
        "recent_filings": [f.model_dump() for f in recent_filings],
    }
    fact_pack_id = compute_fact_pack_id(deterministic_payload)

    meta = FactPackMeta(
        fact_pack_id=fact_pack_id,
        ticker=ticker_norm,
        cik=cik_padded,
        company_name=company_name,
        sic=sic,
        sic_description=sic_description,
        generated_at=generated_at,
        as_of=effective_as_of,
        pipeline_version=PIPELINE_VERSION,
        latest_10k_filed=latest_10k_filed,
        latest_10q_filed=latest_10q_filed,
        disclaimer=DISCLAIMER_TEXT,
    )

    return FactPack(
        meta=meta,
        financial_quality=financial_quality,
        valuation=valuation,
        supported_claim_metrics=supported_claim_metrics,
        annual_series=annual_series,
        quarterly_series=quarterly_series,
        recent_filings=recent_filings,
        warnings=warnings,
    )


def _lookup_metric_provenance(fact_pack: FactPack, metric: str) -> Provenance | None:
    if metric in FinancialQualitySummary.model_fields:
        return getattr(fact_pack.financial_quality, metric).provenance
    if metric in ValuationSummary.model_fields:
        attr = getattr(fact_pack.valuation, metric)
        if isinstance(attr, MetricValue):
            return attr.provenance
    return None


def verify_claims(
    fact_pack: FactPack,
    claims: list[FalsifiableClaim],
) -> ClaimVerificationReport:
    """Deterministically evaluate a list of falsifiable claims against a FactPack."""
    results: list[ClaimVerificationResult] = []
    passed_count = 0
    breached_review_count = 0
    breached_invalidate_count = 0
    unavailable_count = 0

    for claim in claims:
        provenance = _lookup_metric_provenance(fact_pack, claim.metric)
        if claim.metric not in fact_pack.supported_claim_metrics:
            unavailable_count += 1
            results.append(
                ClaimVerificationResult(
                    id=claim.id,
                    metric=claim.metric,
                    operator=claim.operator,
                    threshold=claim.threshold,
                    observed_value=None,
                    status="data_unavailable",
                    margin_vs_threshold=None,
                    on_breach=claim.on_breach,
                    provenance=provenance,
                    note=f"Metric '{claim.metric}' is not in supported_claim_metrics.",
                )
            )
            continue

        observed = fact_pack.supported_claim_metrics[claim.metric]
        if observed is None:
            unavailable_count += 1
            results.append(
                ClaimVerificationResult(
                    id=claim.id,
                    metric=claim.metric,
                    operator=claim.operator,
                    threshold=claim.threshold,
                    observed_value=None,
                    status="data_unavailable",
                    margin_vs_threshold=None,
                    on_breach=claim.on_breach,
                    provenance=provenance,
                    note=f"Observed value for '{claim.metric}' is unavailable.",
                )
            )
            continue

        op = claim.operator
        thr = claim.threshold
        if op == ">=":
            passed = observed >= thr
        elif op == "<=":
            passed = observed <= thr
        elif op == ">":
            passed = observed > thr
        elif op == "<":
            passed = observed < thr
        elif op == "==":
            passed = abs(observed - thr) <= FLOAT_EQ_TOLERANCE
        else:
            passed = False

        margin = observed - thr
        if passed:
            status = "pass"
            passed_count += 1
            note = f"Passed: {observed:.6g} {op} {thr:.6g}"
        elif claim.on_breach == "invalidate":
            status = "breach_invalidate"
            breached_invalidate_count += 1
            note = f"Invalidation breach: observed {observed:.6g}, expected {op} {thr:.6g}"
        else:
            status = "breach_review"
            breached_review_count += 1
            note = f"Review breach: observed {observed:.6g}, expected {op} {thr:.6g}"

        results.append(
            ClaimVerificationResult(
                id=claim.id,
                metric=claim.metric,
                operator=op,
                threshold=thr,
                observed_value=observed,
                status=status,
                margin_vs_threshold=margin,
                on_breach=claim.on_breach,
                provenance=provenance,
                note=note,
            )
        )

    if breached_invalidate_count > 0:
        overall_status = "invalidated"
    elif breached_review_count > 0:
        overall_status = "review_required"
    elif unavailable_count > 0:
        overall_status = "incomplete_data"
    else:
        overall_status = "active"

    return ClaimVerificationReport(
        ticker=fact_pack.meta.ticker,
        cik=fact_pack.meta.cik,
        company_name=fact_pack.meta.company_name,
        as_of=fact_pack.meta.as_of,
        fact_pack_id=fact_pack.meta.fact_pack_id,
        overall_status=overall_status,
        passed_count=passed_count,
        breached_review_count=breached_review_count,
        breached_invalidate_count=breached_invalidate_count,
        unavailable_count=unavailable_count,
        results=results,
        disclaimer=DISCLAIMER_TEXT,
    )
