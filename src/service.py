"""High-level async facade for SEC Fact-Pack MCP tools and services."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Any

from src.filing_extractor import extract_filing_section_from_html
from src.metrics import build_fact_pack, verify_claims
from src.models import (
    ClaimVerificationReport,
    DISCLAIMER_TEXT,
    FactPack,
    FalsifiableClaim,
    FilingSectionResult,
    FinancialQualitySummary,
)
from src.sec_client import SecEdgarClient, SecEdgarError
from src.xbrl_parser import extract_filings_from_submissions, validate_as_of


class FactPackService:
    """Async service facade coordinating SEC EDGAR fetching, XBRL parsing, metrics, and extraction."""

    def __init__(self, sec_client: SecEdgarClient | None = None) -> None:
        self._owns_client = sec_client is None
        self.sec_client = sec_client or SecEdgarClient()

    async def aclose(self) -> None:
        if self._owns_client:
            await self.sec_client.aclose()

    async def __aenter__(self) -> FactPackService:
        return self

    async def __aexit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        await self.aclose()

    async def get_company_fact_pack(
        self,
        ticker: str,
        as_of: str | None = None,
        share_price: float | None = None,
        wacc: float = 0.10,
        terminal_growth: float = 0.025,
    ) -> FactPack:
        """Fetch SEC EDGAR data and build a deterministic Company Fact Pack."""
        as_of = validate_as_of(as_of)
        cik, company_name = await self.sec_client.resolve_cik(ticker)
        submissions, company_facts = await asyncio.gather(
            self.sec_client.get_submissions(cik),
            self.sec_client.get_company_facts(cik),
        )
        if isinstance(submissions, dict) and not submissions.get("name") and company_name:
            submissions = {**submissions, "name": company_name}

        return build_fact_pack(
            ticker=ticker,
            cik=cik,
            submissions=submissions,
            company_facts=company_facts,
            as_of=as_of,
            share_price=share_price,
            wacc=wacc,
            terminal_growth=terminal_growth,
        )

    async def verify_falsifiable_claims(
        self,
        ticker: str,
        claims: list[FalsifiableClaim],
        as_of: str | None = None,
        share_price: float | None = None,
        wacc: float = 0.10,
        terminal_growth: float = 0.025,
    ) -> ClaimVerificationReport:
        """Build a company's Fact Pack and deterministically verify falsifiable claims."""
        as_of = validate_as_of(as_of)
        fact_pack = await self.get_company_fact_pack(
            ticker=ticker,
            as_of=as_of,
            share_price=share_price,
            wacc=wacc,
            terminal_growth=terminal_growth,
        )
        return verify_claims(fact_pack=fact_pack, claims=claims)

    async def get_filing_section(
        self,
        ticker: str,
        form: str = "10-K",
        section: str = "1A",
        max_chars: int = 25000,
        as_of: str | None = None,
    ) -> FilingSectionResult:
        """Fetch the latest 10-K or 10-Q filing (<= as_of) and extract the requested section."""
        as_of = validate_as_of(as_of)
        cik, company_name = await self.sec_client.resolve_cik(ticker)
        submissions = await self.sec_client.get_submissions(cik)

        form_upper = form.strip().upper()
        if form_upper == "10-K":
            accepted_forms = ["10-K", "10-K/A"]
        elif form_upper == "10-Q":
            accepted_forms = ["10-Q", "10-Q/A"]
        else:
            accepted_forms = [form_upper]

        filings = extract_filings_from_submissions(
            submissions=submissions,
            cik=cik,
            forms=accepted_forms,
            limit=1,
            as_of=as_of,
        )
        if not filings:
            cutoff_msg = f" on or before {as_of}" if as_of else ""
            raise SecEdgarError(
                f"No {form_upper} filing found for ticker '{ticker.upper()}'{cutoff_msg}"
            )

        filing = filings[0]
        html = await self.sec_client.get_filing_html(
            cik=cik,
            accession_no=filing.accession_no,
            primary_document=filing.primary_document,
        )
        section_title, clean_text, truncated, refs = extract_filing_section_from_html(
            html=html,
            form=filing.form,
            section=section,
            max_chars=max_chars,
        )

        resolved_name = str(submissions.get("name") or company_name or ticker.upper()).strip()
        return FilingSectionResult(
            ticker=ticker.strip().upper(),
            cik=cik,
            company_name=resolved_name,
            form=filing.form,
            section=section.strip().upper(),
            section_title=section_title,
            filing_date=filing.filing_date,
            report_date=filing.report_date,
            accession_no=filing.accession_no,
            edgar_url=filing.edgar_url,
            char_count=len(clean_text),
            truncated=truncated,
            text=clean_text,
            paragraphs_sample_refs=refs,
            disclaimer=DISCLAIMER_TEXT,
        )

    async def list_recent_filings(
        self,
        ticker: str,
        forms: list[str] | None = None,
        limit: int = 10,
        as_of: str | None = None,
    ) -> dict[str, Any]:
        """List recent SEC filings for a ticker with optional form and as_of filtering."""
        as_of = validate_as_of(as_of)
        cik, company_name = await self.sec_client.resolve_cik(ticker)
        submissions = await self.sec_client.get_submissions(cik)
        filings = extract_filings_from_submissions(
            submissions=submissions,
            cik=cik,
            forms=forms,
            limit=limit,
            as_of=as_of,
        )
        resolved_name = str(submissions.get("name") or company_name or ticker.upper()).strip()
        return {
            "ticker": ticker.strip().upper(),
            "cik": cik,
            "company_name": resolved_name,
            "as_of": as_of or datetime.now(timezone.utc).strftime("%Y-%m-%d"),
            "count": len(filings),
            "filings": [f.model_dump() for f in filings],
            "disclaimer": DISCLAIMER_TEXT,
        }

    async def compare_companies(
        self,
        tickers: list[str],
        as_of: str | None = None,
    ) -> dict[str, Any]:
        """Concurrently fetch Fact Packs for 1-5 companies and return side-by-side quality metrics."""
        as_of = validate_as_of(as_of)
        cleaned_tickers = [t.strip().upper() for t in tickers if t and t.strip()]
        if not (1 <= len(cleaned_tickers) <= 5):
            raise ValueError("compare_companies requires between 1 and 5 non-empty tickers")

        fact_packs = await asyncio.gather(
            *(self.get_company_fact_pack(t, as_of=as_of) for t in cleaned_tickers)
        )

        metric_names = list(FinancialQualitySummary.model_fields.keys())
        companies_summary: list[dict[str, Any]] = []
        comparison_matrix: dict[str, dict[str, float | None]] = {
            name: {} for name in metric_names
        }

        for fp in fact_packs:
            metrics_values: dict[str, float | None] = {}
            metrics_provenance: dict[str, dict[str, Any]] = {}
            for name in metric_names:
                mv = getattr(fp.financial_quality, name)
                metrics_values[name] = mv.value
                metrics_provenance[name] = mv.provenance.model_dump()
                comparison_matrix[name][fp.meta.ticker] = mv.value

            companies_summary.append(
                {
                    "ticker": fp.meta.ticker,
                    "cik": fp.meta.cik,
                    "company_name": fp.meta.company_name,
                    "fact_pack_id": fp.meta.fact_pack_id,
                    "as_of": fp.meta.as_of,
                    "latest_10k_filed": fp.meta.latest_10k_filed,
                    "latest_10q_filed": fp.meta.latest_10q_filed,
                    "metrics": metrics_values,
                    "provenance": metrics_provenance,
                }
            )

        return {
            "as_of": as_of or datetime.now(timezone.utc).strftime("%Y-%m-%d"),
            "tickers": [fp.meta.ticker for fp in fact_packs],
            "companies": companies_summary,
            "comparison_matrix": comparison_matrix,
            "disclaimer": DISCLAIMER_TEXT,
        }
