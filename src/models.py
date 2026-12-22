"""Shared Pydantic data contracts for SEC Fact-Pack MCP Server & Apify Actor.

Design principle (from Track D): every numeric value originates deterministically
from SEC EDGAR XBRL facts or deterministic Python arithmetic and carries explicit
provenance. Zero LLM fabrication, impersonal data only.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

DISCLAIMER_TEXT = (
    "Impersonal SEC EDGAR data extraction and deterministic financial calculations "
    "for informational and research purposes only. Not investment advice, "
    "fiduciary advice, or a solicitation to buy or sell any security."
)


class Provenance(BaseModel):
    """Exact SEC EDGAR origin for a single numeric value or computed metric."""

    source: str = Field(..., description="Origin identifier, e.g. 'sec_edgar_xbrl' or 'derived_factpack'")
    tag: str | None = Field(default=None, description="US-GAAP / DEI XBRL tag used, if direct")
    form: str | None = Field(default=None, description="Filing form, e.g. 10-K or 10-Q")
    filed: str | None = Field(default=None, description="SEC filing date YYYY-MM-DD")
    period_end: str | None = Field(default=None, description="Fiscal period end YYYY-MM-DD")
    accession_no: str | None = Field(default=None, description="SEC accession number")
    formula: str | None = Field(default=None, description="Formula used if derived")
    inputs: list[str] = Field(default_factory=list, description="Upstream provenance tags/metrics")


class MetricValue(BaseModel):
    """A numeric metric paired with its unit and deterministic provenance."""

    value: float | None = None
    unit: str = "ratio"
    provenance: Provenance


class FilingRecord(BaseModel):
    """Metadata for a single SEC filing."""

    form: str
    filing_date: str
    report_date: str | None = None
    accession_no: str
    primary_document: str
    primary_doc_description: str | None = None
    edgar_url: str


class AnnualFinancialPoint(BaseModel):
    """Normalized annual financial snapshot for a single fiscal year."""

    fiscal_year: int
    period_end: str
    filed: str
    accession_no: str | None = None
    revenue: float | None = None
    gross_profit: float | None = None
    operating_income: float | None = None
    net_income: float | None = None
    interest_expense: float | None = None
    income_tax_expense: float | None = None
    pretax_income: float | None = None
    operating_cash_flow: float | None = None
    capex: float | None = None
    free_cash_flow: float | None = None
    depreciation_amortization: float | None = None
    ebitda: float | None = None
    cash_and_equivalents: float | None = None
    total_debt: float | None = None
    net_debt: float | None = None
    stockholders_equity: float | None = None
    diluted_shares: float | None = None
    gross_margin: float | None = None
    operating_margin: float | None = None
    fcf_margin: float | None = None
    roic: float | None = None
    tags_used: dict[str, str] = Field(default_factory=dict)


class QuarterlyFinancialPoint(BaseModel):
    """Normalized quarterly (single-quarter or reported) snapshot."""

    period_end: str
    filed: str
    form: str
    fiscal_year: int | None = None
    fiscal_period: str | None = None
    accession_no: str | None = None
    revenue: float | None = None
    gross_profit: float | None = None
    operating_income: float | None = None
    net_income: float | None = None
    operating_cash_flow: float | None = None
    capex: float | None = None
    free_cash_flow: float | None = None
    cash_and_equivalents: float | None = None
    total_debt: float | None = None
    stockholders_equity: float | None = None
    diluted_shares: float | None = None


class FinancialQualitySummary(BaseModel):
    """Track D deterministic financial quality summary metrics."""

    roic_5y_avg: MetricValue
    roic_5y_min: MetricValue
    fcf_margin_5y_avg: MetricValue
    fcf_margin_stdev: MetricValue
    gross_margin_ttm: MetricValue
    gross_margin_5y_avg: MetricValue
    operating_margin_ttm: MetricValue
    revenue_cagr_5y: MetricValue
    revenue_yoy_ttm: MetricValue
    max_revenue_drawdown_10y: MetricValue
    net_debt_to_ebitda: MetricValue
    interest_coverage: MetricValue
    share_count_change_5y: MetricValue
    revenue_ttm: MetricValue
    fcf_ttm: MetricValue
    ebitda_ttm: MetricValue


class ValuationSummary(BaseModel):
    """Deterministic valuation metrics when share_price is supplied."""

    share_price_input: float | None = None
    diluted_shares_latest: MetricValue
    market_cap: MetricValue
    enterprise_value: MetricValue
    ev_ebit: MetricValue
    fcf_yield: MetricValue
    reverse_dcf_implied_growth: MetricValue
    reverse_dcf_assumptions: dict[str, float] = Field(default_factory=dict)


class FactPackMeta(BaseModel):
    """Metadata and content-addressed identifier for a Fact Pack."""

    fact_pack_id: str
    ticker: str
    cik: str
    company_name: str
    sic: str | None = None
    sic_description: str | None = None
    generated_at: str
    as_of: str
    pipeline_version: str = "0.1.0"
    latest_10k_filed: str | None = None
    latest_10q_filed: str | None = None
    disclaimer: str = DISCLAIMER_TEXT


class FactPack(BaseModel):
    """Complete deterministic Track D Company Fact Pack."""

    meta: FactPackMeta
    financial_quality: FinancialQualitySummary
    valuation: ValuationSummary
    supported_claim_metrics: dict[str, float | None]
    annual_series: list[AnnualFinancialPoint]
    quarterly_series: list[QuarterlyFinancialPoint]
    recent_filings: list[FilingRecord]
    warnings: list[str] = Field(default_factory=list)


class FalsifiableClaim(BaseModel):
    """Single machine-checkable claim from Track D monitoring contract."""

    id: str = Field(..., description="Unique claim identifier, e.g. 'fc_1'")
    claim: str = Field(default="", description="Human-readable statement of the claim")
    metric: str = Field(..., description="Metric name from supported_claim_metrics")
    operator: Literal[">=", "<=", ">", "<", "=="]
    threshold: float
    window: str = Field(default="ttm", description="Informational window label, e.g. ttm, 5y_avg")
    on_breach: Literal["invalidate", "review"] = "review"
    rationale: str = ""


class ClaimVerificationResult(BaseModel):
    """Deterministic evaluation result for one falsifiable claim."""

    id: str
    metric: str
    operator: str
    threshold: float
    observed_value: float | None
    status: Literal["pass", "breach_review", "breach_invalidate", "data_unavailable"]
    margin_vs_threshold: float | None = None
    on_breach: str
    provenance: Provenance | None = None
    note: str = ""


class ClaimVerificationReport(BaseModel):
    """Full deterministic verification report for a ticker's claims."""

    ticker: str
    cik: str
    company_name: str
    as_of: str
    fact_pack_id: str
    overall_status: Literal["active", "review_required", "invalidated", "incomplete_data"]
    passed_count: int
    breached_review_count: int
    breached_invalidate_count: int
    unavailable_count: int
    results: list[ClaimVerificationResult]
    disclaimer: str = DISCLAIMER_TEXT


class FilingSectionResult(BaseModel):
    """Extracted text of a 10-K or 10-Q section with exact SEC citation metadata."""

    ticker: str
    cik: str
    company_name: str
    form: str
    section: str
    section_title: str
    filing_date: str
    report_date: str | None = None
    accession_no: str
    edgar_url: str
    char_count: int
    truncated: bool
    text: str
    paragraphs_sample_refs: list[dict[str, Any]] = Field(default_factory=list)
    disclaimer: str = DISCLAIMER_TEXT
